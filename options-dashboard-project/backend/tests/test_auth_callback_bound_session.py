"""Behavioral tests for the bound-session GET /auth/callback route (PR #233).

These drive the real FastAPI route through httpx's ASGI transport against a
real (file-backed SQLite) database. Only the broker gateway and the optional
CLI token cache are test doubles. They verify credential resolution from the
bound session, successful persistence, and that invalid sessions never reach
the broker adapter with empty/platform credentials.
"""

from __future__ import annotations

import logging

import httpx
import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.crypto import decrypt
from app.identity import BrokerConnection, BrokerToken, User, UserSession, hash_session_id
from app.main import app
from app.services import token_store

from tests._auth_callback_harness import (  # noqa: F401  (fixtures)
    ACCESS_TOKEN_NEW,
    OLD_SESSION_TOKEN,
    REDIRECT_URI,
    USER_A_KEY,
    USER_A_SECRET,
    USER_B_KEY,
    USER_B_SECRET,
    FakeAdapter,
    FakeGateway,
    auth_db,
    bound_state,
    create_connection_with_ciphertext,
    db,
    engine,
    make_bound_session,
    make_user,
    no_cli_token_cache,
    store_user_credentials,
    tmp_db_path,
    TestSession,
)


ALL_SECRETS = (
    USER_A_KEY, USER_A_SECRET, USER_B_KEY, USER_B_SECRET,
    ACCESS_TOKEN_NEW, OLD_SESSION_TOKEN,
)


def _assert_no_secrets(text: str, extra=()):
    for secret in (*ALL_SECRETS, *extra):
        assert secret not in text


async def _get_callback(state: str, code: str = "auth-code") -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(
            "/auth/callback", params={"code": code, "state": state}
        )


class TestBoundSessionSuccess:
    @pytest.mark.asyncio
    async def test_bound_session_selects_owner_credentials_for_exchange_and_profile_and_persists(
        self, db, TestSession, auth_db, monkeypatch
    ):
        user_a = make_user(db, "broker-a", email="a@example.test")
        store_user_credentials(db, user_a, USER_A_KEY, USER_A_SECRET)
        user_b = make_user(db, "broker-b", email="b@example.test")
        store_user_credentials(db, user_b, USER_B_KEY, USER_B_SECRET)

        sid_a = make_bound_session(db, user_a, token=OLD_SESSION_TOKEN)
        state = bound_state(sid_a)

        adapter = FakeAdapter(
            exchange_token=ACCESS_TOKEN_NEW,
            account_id="broker-a",
            profile={
                "data": {
                    "user_id": "broker-a",
                    "email": "a@example.test",
                    "user_name": "User A",
                    "broker": "UPSTOX",
                    "is_active": True,
                }
            },
        )
        gw = FakeGateway(adapter)
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state, code="code-A")

        assert resp.status_code == 307
        cookie_sid = resp.cookies.get("session_id")
        assert cookie_sid and cookie_sid != sid_a
        assert resp.headers["location"] == (
            f"{settings.FRONTEND_ORIGIN}/dashboard#session_id={cookie_sid}"
        )
        # Cookie flags.
        set_cookie = resp.headers.get_list("set-cookie") if hasattr(resp.headers, "get_list") else resp.headers.get_list("set-cookie")
        cookie_header = " ".join(set_cookie).lower()
        assert "httponly" in cookie_header
        assert "secure" in cookie_header
        assert "samesite=none" in cookie_header.replace(" ", "")

        # Adapter receives THIS bound user's credentials for BOTH exchange and
        # profile lookup (no cross-user leakage, no platform fallback).
        assert len(gw.calls) == 2
        first_broker, first_kwargs = gw.calls[0]
        second_broker, second_kwargs = gw.calls[1]
        assert first_broker == "UPSTOX" == second_broker
        expected_creds = {
            "api_key": USER_A_KEY,
            "api_secret": USER_A_SECRET,
            "redirect_uri": REDIRECT_URI,
        }
        assert first_kwargs == expected_creds
        assert second_kwargs == {"access_token": ACCESS_TOKEN_NEW, **expected_creds}
        assert adapter.exchange_codes == ["code-A"]
        assert adapter.profile_calls == 1
        for _broker, kwargs in gw.calls:
            assert USER_B_KEY not in str(kwargs)
            assert USER_B_SECRET not in str(kwargs)

        # In-memory token is bound to the returned session id.
        assert token_store.get_token(cookie_sid) == ACCESS_TOKEN_NEW

        # Persisted state, verified through a NEW database session.
        with TestSession() as verify:
            user = verify.query(User).filter(User.broker_user_id == "broker-a").one()
            assert user.id == user_a.id
            assert verify.query(User).filter(User.broker_user_id == "broker-b").one().id == user_b.id

            conn = (
                verify.query(BrokerConnection)
                .filter(BrokerConnection.user_id == user_a.id, BrokerConnection.broker == "UPSTOX")
                .one()
            )
            assert conn.broker_account_id == "broker-a"
            assert conn.status == "connected"
            # Stored credential ciphertext is untouched (still user A's).
            assert decrypt(conn.broker_api_key_encrypted) == USER_A_KEY

            token_row = (
                verify.query(BrokerToken)
                .filter(BrokerToken.session_hash == hash_session_id(cookie_sid))
                .one()
            )
            assert token_row.connection_id == conn.id
            assert decrypt(token_row.broker_token_encrypted) == ACCESS_TOKEN_NEW

            session_row = (
                verify.query(UserSession)
                .filter(UserSession.session_hash == hash_session_id(cookie_sid))
                .one()
            )
            assert session_row.user_id == user_a.id
            assert session_row.broker_connection_id == conn.id
            assert session_row.revoked_at is None

            # User B owns no new token/session from this callback.
            assert (
                verify.query(BrokerToken)
                .filter(BrokerToken.session_hash == hash_session_id(cookie_sid))
                .one()
                .connection_id
                != verify.query(BrokerConnection)
                .filter(BrokerConnection.user_id == user_b.id)
                .one()
                .id
            )
            assert verify.query(UserSession).count() == 2  # old sid_a + new sid

    @pytest.mark.asyncio
    async def test_bound_session_with_genuinely_absent_credentials_uses_documented_fallback(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-nocreds")
        sid = make_bound_session(db, user)
        state = bound_state(sid)

        adapter = FakeAdapter(exchange_token="tok-NOSECRET", account_id="broker-nocreds")
        gw = FakeGateway(adapter)
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state)

        assert resp.status_code == 307
        assert resp.cookies.get("session_id")
        # Documented fallback: no stored credentials -> adapter created without
        # per-user credentials (platform credentials), never another user's.
        assert gw.calls == [("UPSTOX", {}), ("UPSTOX", {"access_token": "tok-NOSECRET"})]


class TestBoundSessionCredentialResolutionFailures:
    @staticmethod
    def _assert_rejected(resp, gw, extra_secrets=()):
        assert resp.status_code == 307
        location = resp.headers["location"]
        assert location == f"{settings.FRONTEND_ORIGIN}?login_error=credential_resolution_failed"
        # Invalid bound session: the broker adapter is NEVER created.
        assert gw.calls == []
        _assert_no_secrets(location, extra_secrets)
        _assert_no_secrets(resp.text, extra_secrets)

    @pytest.mark.asyncio
    async def test_expired_bound_session_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-expired")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user, expired=True)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw)

    @pytest.mark.asyncio
    async def test_revoked_bound_session_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-revoked")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user, revoked=True)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw)

    @pytest.mark.asyncio
    async def test_missing_bound_session_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-missing")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        # Token exists in memory but no UserSession row was ever created.
        sid = make_bound_session(db, user, create_record=False)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw)

    @pytest.mark.asyncio
    async def test_database_query_failure_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-dberr")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        def broken_lookup(_db, _sid):
            raise OperationalError("SELECT", {}, Exception("db down: " + USER_A_KEY))

        monkeypatch.setattr("app.routers.auth.get_active_session", broken_lookup)

        resp = await _get_callback(state)

        # Fail closed and do NOT leak the exception text (which here embeds a
        # secret on purpose to prove it cannot reach the response).
        self._assert_rejected(resp, gw)

    @pytest.mark.asyncio
    async def test_malformed_encryption_configuration_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-badcfg")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        malformed = 'json:["unterminated'
        monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", malformed)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw, extra_secrets=(malformed, settings.TOKEN_ENCRYPTION_KEY))

    @pytest.mark.asyncio
    async def test_missing_encryption_key_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        import app.crypto as crypto_mod

        user = make_user(db, "broker-nokey")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        # State is already signed (HMAC key cached on first use above).
        assert token_store._state_hmac_key is not None
        monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_KEY", "")
        monkeypatch.setattr(crypto_mod, "_fernet_instance", None)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw)

    @pytest.mark.asyncio
    async def test_invalid_ciphertext_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-badcipher")
        ciphertext = "snenc:v2:AAAA:not-a-valid-fernet-token"
        create_connection_with_ciphertext(db, user, api_key_ciphertext=ciphertext)
        sid = make_bound_session(db, user)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw, extra_secrets=(ciphertext,))

    @pytest.mark.asyncio
    async def test_empty_decrypted_api_key_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        from app.crypto import encrypt

        user = make_user(db, "broker-emptykey")
        empty_cipher = encrypt("")
        create_connection_with_ciphertext(
            db, user,
            api_key_ciphertext=empty_cipher,
            api_secret_ciphertext=encrypt(USER_A_SECRET),
        )
        sid = make_bound_session(db, user)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw, extra_secrets=(empty_cipher,))

    @pytest.mark.asyncio
    async def test_unexpected_worker_exception_is_rejected_without_adapter(
        self, db, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-workererr")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        def exploding_resolver(*_args, **_kwargs):
            raise RuntimeError("worker exploded: " + USER_A_KEY)

        monkeypatch.setattr("app.routers.auth.resolve_user_credentials", exploding_resolver)

        resp = await _get_callback(state)

        self._assert_rejected(resp, gw)
        assert "worker exploded" not in resp.text

    @pytest.mark.asyncio
    async def test_rejection_is_logged_and_no_secret_reaches_logs(
        self, db, auth_db, monkeypatch, caplog
    ):
        user = make_user(db, "broker-logcheck")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        sid = make_bound_session(db, user, revoked=True)
        state = bound_state(sid)
        gw = FakeGateway(FakeAdapter())
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
            resp = await _get_callback(state)

        self._assert_rejected(resp, gw)
        assert "Credential resolution failed" in caplog.text or "credential_resolution_failed" in caplog.text
        for secret in ALL_SECRETS:
            assert secret not in caplog.text