"""Runtime regression tests for credential-sensitive auth logging (PR #233).

Every test drives real auth functions (``login``, ``callback`` and its worker
helpers, ``_verify_google_token``, ``google_auth``) against a real file-backed
SQLite database through the shared callback harness, injects failures whose
exception text embeds known sentinel values, and asserts on the actual
captured log records: fixed message + stable ``event`` identifier, no
exception text, no traceback (``exc_info``), and no sentinel / API key / API
secret / access token / ciphertext in any auth log record.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from fastapi import HTTPException

import app.routers.auth as auth_mod
from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.config import settings
from app.identity import BrokerToken, UserSession, hash_session_id
from app.routers.deps import SessionContext
from app.services import token_store

from tests._auth_callback_harness import (  # noqa: F401  (fixtures)
    ACCESS_TOKEN_LOG_SENTINEL,
    ACCESS_TOKEN_NEW,
    CIPHERTEXT_LOG_SENTINEL,
    OLD_SESSION_TOKEN,
    USER_API_KEY_LOG_SENTINEL,
    USER_API_SECRET_LOG_SENTINEL,
    USER_A_KEY,
    USER_A_SECRET,
    FakeAdapter,
    FakeGateway,
    ThreadGate,
    TestSession,
    auth_db,
    bound_state,
    db,
    engine,
    make_bound_session,
    make_user,
    no_cli_token_cache,
    store_user_credentials,
    tmp_db_path,
    wait_for_thread_event,
)


AUTH_LOGGER = "app.routers.auth"
SENTINELS = (
    USER_API_KEY_LOG_SENTINEL,
    USER_API_SECRET_LOG_SENTINEL,
    ACCESS_TOKEN_LOG_SENTINEL,
    CIPHERTEXT_LOG_SENTINEL,
)
SENTINEL_PAYLOAD = " ".join(SENTINELS)


def _auth_records(caplog):
    return [r for r in caplog.records if r.name == AUTH_LOGGER]


def _auth_events(caplog):
    return [getattr(r, "event", None) for r in _auth_records(caplog)]


def _all_forbidden(*extra):
    return (*SENTINELS, *extra)


def _assert_logs_sanitized(caplog, forbidden=(), *, expected_event=None):
    """Assert every auth log record is a fixed message + stable event only."""
    records = _auth_records(caplog)
    assert records, "expected at least one auth log record"
    if expected_event is not None:
        assert expected_event in _auth_events(caplog)
    assert "Traceback (most recent call last)" not in caplog.text
    for record in records:
        assert record.exc_info is None, (
            f"exc_info must not be attached: {record.getMessage()!r}"
        )
        assert record.exc_text is None, (
            f"exc_text must not be attached: {record.getMessage()!r}"
        )
        rendered = record.getMessage()
        fields = repr(record.__dict__)
        for marker in forbidden:
            assert marker not in rendered, (
                f"{marker!r} leaked into log message {rendered!r}"
            )
            assert marker not in fields, (
                f"{marker!r} leaked into log record fields for {rendered!r}"
            )
    for marker in forbidden:
        assert marker not in caplog.text


def _new_sessions(verify, bound_sid):
    return (
        verify.query(UserSession)
        .filter(UserSession.session_hash != hash_session_id(bound_sid))
        .all()
    )


def _setup_bound_login(db, monkeypatch, account_id="broker-log"):
    user = make_user(db, account_id)
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    sid = make_bound_session(db, user, create_record=True)
    state = bound_state(sid)
    adapter = FakeAdapter(exchange_token=ACCESS_TOKEN_NEW, account_id=account_id)
    gw = FakeGateway(adapter)
    monkeypatch.setattr("app.routers.auth.gateway", gw)
    return user, sid, state, gw


# ---------------------------------------------------------------------------
# Test A — credential resolution failure (callback worker thread)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_credential_resolution_failure_logs_event_without_exception_or_secrets(
    db, TestSession, auth_db, monkeypatch, caplog
):
    _user, bound_sid, state, gw = _setup_bound_login(
        db, monkeypatch, "broker-log-resolve"
    )

    def exploding_resolver(*_args, **_kwargs):
        raise RuntimeError(
            "worker exploded: "
            f"key={USER_API_KEY_LOG_SENTINEL} "
            f"secret={USER_API_SECRET_LOG_SENTINEL} "
            f"token={ACCESS_TOKEN_LOG_SENTINEL} "
            f"ciphertext={CIPHERTEXT_LOG_SENTINEL}"
        )

    monkeypatch.setattr(
        "app.routers.auth.resolve_user_credentials", exploding_resolver
    )

    with caplog.at_level(logging.DEBUG, logger=AUTH_LOGGER):
        resp = await auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")

    assert resp.status_code == 307
    location = resp.headers["location"]
    assert location == (
        f"{settings.FRONTEND_ORIGIN}?login_error=credential_resolution_failed"
    )
    assert "worker exploded" not in location
    for sentinel in SENTINELS:
        assert sentinel not in location
    assert gw.calls == []

    _assert_logs_sanitized(
        caplog,
        _all_forbidden("worker exploded", USER_A_KEY, USER_A_SECRET),
        expected_event="auth.callback.credential_resolution_failed",
    )
    assert "Credential resolution failed for bound session" in caplog.text
    assert token_store.get_token(bound_sid) == OLD_SESSION_TOKEN


# ---------------------------------------------------------------------------
# Test B — persistence worker failure during cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b_persistence_worker_failure_during_cancellation_logs_event_without_exception(
    db, TestSession, auth_db, monkeypatch, caplog
):
    _user, bound_sid, state, _gw = _setup_bound_login(
        db, monkeypatch, "broker-log-persist-cancel"
    )

    gate = ThreadGate()

    def failing_persist(*_args, **_kwargs):
        gate.entered.set()
        gate.wait_release()
        raise RuntimeError(f"persistence worker exploded: {SENTINEL_PAYLOAD}")

    cleanup_spy = []
    monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", failing_persist)
    monkeypatch.setattr(
        auth_mod,
        "_discard_cancelled_login_sync",
        lambda sid: cleanup_spy.append(sid),
    )

    with caplog.at_level(logging.DEBUG, logger=AUTH_LOGGER):
        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(gate.entered)
        task.cancel()
        gate.open()
        # The original cancellation propagates, NOT the worker's RuntimeError.
        with pytest.raises(asyncio.CancelledError):
            await task

    _assert_logs_sanitized(
        caplog,
        _all_forbidden(
            "persistence worker exploded", USER_A_KEY, USER_A_SECRET
        ),
        expected_event="auth.callback.persistence_worker_failed",
    )
    assert "OAuth persistence worker failed during cancellation" in caplog.text
    assert cleanup_spy == []  # nothing persisted -> no cleanup worker
    assert token_store.get_session_count() == 1
    assert token_store.get_token(bound_sid) == OLD_SESSION_TOKEN
    with TestSession() as verify:
        assert _new_sessions(verify, bound_sid) == []
        assert verify.query(BrokerToken).count() == 0


# ---------------------------------------------------------------------------
# Test C — cleanup worker failure during cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c_cleanup_worker_failure_during_cancellation_logs_event_without_exception(
    db, TestSession, auth_db, monkeypatch, caplog
):
    _user, bound_sid, state, _gw = _setup_bound_login(
        db, monkeypatch, "broker-log-cleanup-cancel"
    )

    persist_gate = ThreadGate()
    cleanup_gate = ThreadGate()
    cleanup_calls = []
    real_persist = auth_mod._persist_oauth_identity_sync

    def gated_persist(*args, **kwargs):
        persist_gate.entered.set()
        persist_gate.wait_release()
        return real_persist(*args, **kwargs)

    def failing_cleanup(session_id):
        cleanup_calls.append(session_id)
        cleanup_gate.entered.set()
        cleanup_gate.wait_release()
        raise RuntimeError(f"cleanup worker exploded: {SENTINEL_PAYLOAD}")

    monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", gated_persist)
    monkeypatch.setattr(auth_mod, "_discard_cancelled_login_sync", failing_cleanup)

    with caplog.at_level(logging.DEBUG, logger=AUTH_LOGGER):
        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(persist_gate.entered)
        task.cancel()
        persist_gate.open()
        await wait_for_thread_event(cleanup_gate.entered)

        # Repeated cancellation while the failing cleanup is still running:
        # still a single cleanup worker and the callback keeps waiting on it.
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(cleanup_calls) == 1
        assert not task.done()

        cleanup_gate.open()
        with pytest.raises(asyncio.CancelledError):
            await task

    _assert_logs_sanitized(
        caplog,
        _all_forbidden("cleanup worker exploded", USER_A_KEY, USER_A_SECRET),
        expected_event="auth.callback.cleanup_worker_failed",
    )
    assert "Cleanup after cancelled OAuth callback failed" in caplog.text
    assert len(cleanup_calls) == 1
    assert token_store.get_token(bound_sid) == OLD_SESSION_TOKEN
    # Cleanup truly failed: it is NOT represented as success; the
    # worker-committed session is still live (in memory and DB) and its
    # token is not revoked/cleared.
    with TestSession() as verify:
        new_rows = _new_sessions(verify, bound_sid)
        assert len(new_rows) == 1
        assert new_rows[0].revoked_at is None
        assert verify.query(BrokerToken).one().broker_token_encrypted is not None


# ---------------------------------------------------------------------------
# Test D — parametrized safe-logging regression across affected paths
# ---------------------------------------------------------------------------


def _b64url_for_auth_padding(obj: dict) -> str:
    """Encode JSON so ``encoded + "=="`` is valid for _verify_google_token."""
    raw = json.dumps(obj).encode("utf-8")
    while len(raw) % 3 != 1:
        raw += b" "
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _check_exchange_record(records):
    exchange = [
        r
        for r in records
        if getattr(r, "event", None) == "auth.callback.token_exchange_failed"
    ]
    assert len(exchange) == 1
    assert exchange[0].error_code == "UPSTREAM_ERROR"
    assert exchange[0].status_code == 502


async def _scenario_login_credential_resolution_failure(
    db, _TestSession, _auth_db, monkeypatch
):
    user = make_user(db, "broker-log-login")
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    sid = make_bound_session(db, user, create_record=True)
    gw = FakeGateway(FakeAdapter())
    monkeypatch.setattr("app.routers.auth.gateway", gw)

    def exploding_resolver(*_args, **_kwargs):
        raise RuntimeError(f"login resolver exploded: {SENTINEL_PAYLOAD}")

    monkeypatch.setattr(
        "app.routers.auth.resolve_user_credentials", exploding_resolver
    )

    resp = auth_mod.login(
        broker="UPSTOX", session=SessionContext(session_id=sid, source="header")
    )

    assert resp.status_code == 307
    assert resp.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error=credential_resolution_failed"
    )
    assert gw.calls == []
    return (
        "auth.login.credential_resolution_failed",
        _all_forbidden(
            "login resolver exploded", USER_A_KEY, USER_A_SECRET, OLD_SESSION_TOKEN
        ),
        None,
    )


async def _scenario_broker_exchange_error(db, _TestSession, _auth_db, monkeypatch):
    _user, _bound_sid, state, gw = _setup_bound_login(
        db, monkeypatch, "broker-log-brokererr"
    )
    upstream_message = f"upstream rejected request: {SENTINEL_PAYLOAD}"

    async def exploding_exchange(_code):
        raise BrokerError(
            BrokerErrorCode.UPSTREAM_ERROR,
            upstream_message,
            status_code=502,
        )

    gw.adapter.exchange_authorization_code = exploding_exchange

    resp = await auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")

    assert resp.status_code == 307
    # The redirect carries only the vetted static login-failure message for
    # the canonical error code. BrokerError.message (which may echo provider
    # text) is never reflected to the browser or interpolated into logs.
    login_error = "Upstox login failed. Please try again later."
    assert resp.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error={quote(login_error)}"
    )
    assert "upstream rejected request" not in resp.headers["location"]
    for token in (
        "USER_API_KEY_LOG_SENTINEL",
        "USER_API_SECRET_LOG_SENTINEL",
        "ACCESS_TOKEN_LOG_SENTINEL",
        "CIPHERTEXT_LOG_SENTINEL",
    ):
        assert token not in resp.headers["location"]
    return (
        "auth.callback.token_exchange_failed",
        _all_forbidden(
            "upstream rejected request",
            USER_A_KEY,
            USER_A_SECRET,
            ACCESS_TOKEN_NEW,
        ),
        _check_exchange_record,
    )


async def _scenario_persistence_failure(db, _TestSession, _auth_db, monkeypatch):
    _user, _bound_sid, state, _gw = _setup_bound_login(
        db, monkeypatch, "broker-log-persist-failure"
    )

    def failing_persist(*_args, **_kwargs):
        raise RuntimeError(f"persistence exploded: {SENTINEL_PAYLOAD}")

    monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", failing_persist)

    resp = await auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")

    assert resp.status_code == 307
    assert resp.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error=account_setup_failed"
    )
    return (
        "auth.callback.persistence_failed",
        _all_forbidden("persistence exploded", USER_A_KEY, USER_A_SECRET),
        None,
    )


async def _scenario_persist_cleanup_failure(db, _TestSession, _auth_db, monkeypatch):
    make_user(db, "broker-log-persist-cleanup")
    monkeypatch.setattr(
        token_store, "set_token", lambda *_a, **_k: "session-id-log-test"
    )

    def failing_create(*_args, **_kwargs):
        raise RuntimeError(f"session record exploded: {SENTINEL_PAYLOAD}")

    def failing_clear(_session_id):
        raise RuntimeError(f"token clear exploded: {SENTINEL_PAYLOAD}")

    monkeypatch.setattr(auth_mod, "create_session_record", failing_create)
    monkeypatch.setattr(token_store, "clear_token", failing_clear)

    profile = {
        "data": {
            "user_id": "broker-log-persist-cleanup",
            "email": "persist-cleanup@example.test",
            "user_name": "Persist Cleanup",
            "broker": "UPSTOX",
            "is_active": True,
        }
    }
    with pytest.raises(RuntimeError, match="session record exploded"):
        auth_mod._persist_oauth_identity_sync(
            profile,
            "UPSTOX",
            "broker-log-persist-cleanup",
            ACCESS_TOKEN_NEW,
            datetime.now(timezone.utc) + timedelta(hours=1),
        )
    return (
        "auth.callback.persist_cleanup_failed",
        _all_forbidden("session record exploded", "token clear exploded"),
        None,
    )


async def _scenario_google_token_verification_failure(
    db, _TestSession, _auth_db, monkeypatch
):
    assert db is not None
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "log-test-google-client-id")
    nonce = "expected-nonce-log-test"
    credential = ".".join(
        (
            _b64url_for_auth_padding({"alg": "RS256", "kid": "kid-log-test"}),
            _b64url_for_auth_padding(
                {
                    "iss": "https://accounts.google.com",
                    "nonce": nonce,
                    "sub": "google-sub-log-test",
                }
            ),
            "signature-not-used",
        )
    )

    def exploding_urlopen(*_args, **_kwargs):
        raise RuntimeError(f"jwks fetch exploded: {SENTINEL_PAYLOAD}")

    monkeypatch.setattr("urllib.request.urlopen", exploding_urlopen)

    assert auth_mod._verify_google_token(credential, expected_nonce=nonce) is None
    return (
        "auth.google.token_verification_failed",
        _all_forbidden("jwks fetch exploded", credential, nonce),
        None,
    )


async def _scenario_google_invalid_issuer_not_logged(
    db, _TestSession, _auth_db, monkeypatch
):
    assert db is not None
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "log-test-google-client-id")
    nonce = "expected-nonce-log-test"
    bad_issuer = f"https://evil.example.test/{USER_API_KEY_LOG_SENTINEL}"
    credential = ".".join(
        (
            _b64url_for_auth_padding({"alg": "RS256", "kid": "kid-log-test"}),
            _b64url_for_auth_padding(
                {
                    "iss": bad_issuer,
                    "nonce": nonce,
                    "sub": "google-sub-log-test",
                }
            ),
            "signature-not-used",
        )
    )

    assert auth_mod._verify_google_token(credential, expected_nonce=nonce) is None
    return (
        "auth.google.token_rejected_invalid_issuer",
        _all_forbidden("evil.example.test", bad_issuer, credential, nonce),
        None,
    )


async def _scenario_google_user_link_failure(db, _TestSession, _auth_db, monkeypatch):
    state = token_store.create_google_oauth_state()
    credential = f"fake-google-credential-{USER_API_KEY_LOG_SENTINEL}"
    monkeypatch.setattr(
        auth_mod,
        "_verify_google_token",
        lambda credential, expected_nonce: {
            "sub": "google-sub-log-link",
            "email": "log-link@example.test",
            "name": "Log Link",
        },
    )

    def exploding_link(*_args, **_kwargs):
        raise RuntimeError(f"user link exploded: {SENTINEL_PAYLOAD}")

    monkeypatch.setattr(auth_mod, "get_or_create_user_from_google", exploding_link)

    with pytest.raises(HTTPException) as exc_info:
        auth_mod.google_auth(credential=credential, state=state, db=db)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Account creation failed"
    return (
        "auth.google.user_link_failed",
        _all_forbidden("user link exploded", credential),
        None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        _scenario_login_credential_resolution_failure,
        _scenario_broker_exchange_error,
        _scenario_persistence_failure,
        _scenario_persist_cleanup_failure,
        _scenario_google_token_verification_failure,
        _scenario_google_invalid_issuer_not_logged,
        _scenario_google_user_link_failure,
    ],
    ids=[
        "login-credential-resolution",
        "callback-broker-exchange",
        "callback-persistence-failure",
        "callback-persist-cleanup-failure",
        "google-token-verification",
        "google-invalid-issuer",
        "google-user-link",
    ],
)
async def test_d_safe_logging_regression_across_credential_sensitive_paths(
    scenario, db, TestSession, auth_db, monkeypatch, caplog
):
    with caplog.at_level(logging.DEBUG, logger=AUTH_LOGGER):
        expected_event, forbidden, check_records = await scenario(
            db, TestSession, auth_db, monkeypatch
        )

    _assert_logs_sanitized(caplog, forbidden, expected_event=expected_event)
    records = _auth_records(caplog)
    # Every record emitted on these paths is a fixed message (no %-args)
    # carrying a stable event identifier.
    for record in records:
        assert getattr(record, "event", None), (
            f"auth log record missing event identifier: {record.getMessage()!r}"
        )
        assert record.args == ()
    if check_records is not None:
        check_records(records)
