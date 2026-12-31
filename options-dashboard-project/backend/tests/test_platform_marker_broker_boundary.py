"""Package B regression: platform identity markers are never broker tokens.

Covers the shared token_store helpers and every consumer that previously read
the raw token cache:

  * warm cached email:/google: markers (fast path);
  * cold platform-only sessions (durable UserSession, no broker token);
  * warm and cold valid broker tokens (still accepted and forwarded);
  * missing / expired / revoked / unknown sessions (401 / WS 4401);
  * chains.require_token(+_async), live_gex._require_token(+_async),
    /gex/live, deps._resolve_user and the chains WebSocket;
  * no marker, broker token or full session ID leaks in errors/logs/close
    frames.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.identity import (
    UserSession,
    create_session_record,
    hash_session_id,
    revoke_session,
)
from app.main import app
from app.routers import chains, deps, live_gex
from app.services import token_store

from tests._auth_callback_harness import (  # noqa: F401  (fixtures)
    USER_A_KEY,
    USER_A_SECRET,
    TestSession,
    auth_db,
    db,
    engine,
    make_user,
    store_user_credentials,
    tmp_db_path,
)

BROKER_TOKEN = "broker-access-token-BOUNDARY-SECRET"
WS_PATH = "/chains/ws/NIFTY?expiry_date=2026-12-31"


@pytest.fixture
def client(auth_db):
    return TestClient(app)


def _platform_session(db: Session, provider: str) -> tuple[str, str, str]:
    """Create a durable platform-only session with a warm identity marker."""
    user = make_user(db, f"platform-{provider}-{uuid4().hex}")
    marker = f"{provider}:{user.id}:PLATFORM_MARKER_SECRET_SENTINEL"
    sid = token_store.set_token(marker, persist_to_db=False)
    create_session_record(db, user.id, sid)
    db.commit()
    assert token_store.get_token(sid) == marker
    return sid, marker, user.id


def _broker_session(db: Session, suffix: str = "b") -> tuple[str, str, str]:
    """Create a durable broker session with an encrypted broker token."""
    user = make_user(db, f"broker-{suffix}-{uuid4().hex}")
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    token = f"{BROKER_TOKEN}-{suffix}"
    sid = token_store.set_token(token, persist_to_db=True)
    create_session_record(db, user.id, sid)
    db.commit()
    return sid, token, user.id


def _go_cold(sid: str) -> None:
    token_store._sessions.pop(sid, None)  # pylint: disable=protected-access
    assert sid not in token_store._sessions


def _assert_no_disclosure(text: str, sid: str, *secrets_: str) -> None:
    assert sid not in text
    for secret in secrets_:
        assert secret not in text


def _ws_close_code(client: TestClient, path: str, session_id: str | None) -> int:
    headers = {"cookie": f"session_id={session_id}"} if session_id else {}
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(path, headers=headers) as ws:
            ws.receive_json()
    return exc_info.value.code


# ---------------------------------------------------------------------------
# Shared token_store helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["email", "google"])
def test_helpers_distinguish_markers_from_broker_tokens(provider):
    marker = f"{provider}:{uuid4()}:secret-marker"
    sid = token_store.set_token(marker, persist_to_db=False)

    assert token_store.is_platform_session_marker(marker) is True
    assert token_store.is_broker_token(marker) is False
    # Raw lookup still returns the cached identity marker (used for login
    # status); broker lookups must never return it.
    assert token_store.get_token(sid) == marker
    assert token_store.get_broker_token(sid) is None

    assert token_store.is_platform_session_marker("broker-token") is False
    assert token_store.is_broker_token("broker-token") is True
    assert token_store.is_platform_session_marker(None) is False
    assert token_store.is_broker_token(None) is False
    assert token_store.is_broker_token("") is False
    assert token_store.is_broker_token(123) is False  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["email", "google"])
async def test_async_helper_rejects_warm_and_cold_markers(provider, db, auth_db):
    sid, marker, _uid = _platform_session(db, provider)

    assert await token_store.get_broker_token_async(sid) is None
    assert token_store.get_broker_token(sid) is None
    # Raw async lookup still exposes the marker for platform identity checks.
    assert await token_store.get_token_async(sid) == marker

    _go_cold(sid)
    assert await token_store.get_broker_token_async(sid) is None
    assert token_store.get_broker_token(sid) is None


# ---------------------------------------------------------------------------
# chains / live_gex / deps helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["email", "google"])
@pytest.mark.parametrize("cold", [False, True])
async def test_platform_markers_rejected_as_403_everywhere(
    provider, cold, db, auth_db, caplog
):
    sid, marker, uid = _platform_session(db, provider)
    if cold:
        _go_cold(sid)

    with caplog.at_level(logging.DEBUG):
        for call in (
            lambda: chains.require_token(sid),
            lambda: live_gex._require_token(sid),
        ):
            with pytest.raises(HTTPException) as exc_info:
                call()
            assert exc_info.value.status_code == 403
            _assert_no_disclosure(str(exc_info.value.detail), sid, marker)

        for coro_call in (
            chains.require_token_async(sid),
            live_gex._require_token_async(sid),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await coro_call
            assert exc_info.value.status_code == 403
            _assert_no_disclosure(str(exc_info.value.detail), sid, marker)

        resolved = deps._resolve_user(db, sid)
    assert resolved.user_id == uid
    assert resolved.access_token is None

    _assert_no_disclosure(caplog.text, sid, marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["email", "google"])
@pytest.mark.parametrize("cold", [False, True])
async def test_live_gex_endpoint_rejects_platform_markers_without_broker_call(
    provider, cold, db, auth_db, client, monkeypatch
):
    sid, marker, _uid = _platform_session(db, provider)
    if cold:
        _go_cold(sid)

    def _no_gateway(*_args, **_kwargs):
        raise AssertionError("broker gateway must not be called without a broker token")

    monkeypatch.setattr(live_gex.gateway, "create", _no_gateway)
    resp = client.get(
        "/gex/live",
        params={"symbol": "NIFTY", "expiry_date": "2026-12-31"},
        headers={"X-Session-Id": sid},
    )
    assert resp.status_code == 403
    assert "No broker token" in resp.json()["detail"]
    _assert_no_disclosure(resp.text, sid, marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_valid_broker_token_still_accepted_warm_and_cold(cold, db, auth_db):
    sid, token, uid = _broker_session(db, f"accept-{cold}")
    if cold:
        _go_cold(sid)

    assert token_store.get_broker_token(sid) == token
    assert await token_store.get_broker_token_async(sid) == token

    assert chains.require_token(sid) == token
    assert await chains.require_token_async(sid) == token
    assert live_gex._require_token(sid) == token
    assert await live_gex._require_token_async(sid) == token

    resolved = deps._resolve_user(db, sid)
    assert resolved.user_id == uid
    assert resolved.access_token == token


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["email", "google"])
async def test_revoked_or_expired_platform_session_is_401_not_403(
    provider, db, auth_db
):
    sid, marker, _uid = _platform_session(db, provider)
    revoke_session(db, sid)
    db.commit()

    # Warm marker remains cached, but the durable session is revoked: the
    # marker is still rejected as a broker token and the session is invalid.
    assert token_store.get_token(sid) == marker
    for call in (lambda: chains.require_token(sid), lambda: live_gex._require_token(sid)):
        with pytest.raises(HTTPException) as exc_info:
            call()
        assert exc_info.value.status_code == 401
    for coro_call in (
        chains.require_token_async(sid),
        live_gex._require_token_async(sid),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await coro_call
        assert exc_info.value.status_code == 401

    with pytest.raises(HTTPException) as exc_info:
        deps._resolve_user(db, sid)
    assert exc_info.value.status_code == 401

    # Expired durable session behaves the same.
    sid2, _marker2, _uid2 = _platform_session(db, provider)
    record = (
        db.query(UserSession)
        .filter(UserSession.session_hash == hash_session_id(sid2))
        .one()
    )
    record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()
    with pytest.raises(HTTPException) as expired_exc:
        await chains.require_token_async(sid2)
    assert expired_exc.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("sid_factory", [lambda: None, lambda: "", lambda: "unknown-" + uuid4().hex])
async def test_missing_and_unknown_sessions_are_401(sid_factory):
    sid = sid_factory()
    for call in (lambda: chains.require_token(sid), lambda: live_gex._require_token(sid)):
        with pytest.raises(HTTPException) as exc_info:
            call()
        assert exc_info.value.status_code == 401
    for coro_call in (
        chains.require_token_async(sid),
        live_gex._require_token_async(sid),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await coro_call
        assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_revoked_broker_session_has_no_broker_token_left(db, auth_db):
    sid, _token, _uid = _broker_session(db, "revoked")
    token_store.clear_token(sid)
    revoke_session(db, sid)
    db.commit()

    assert token_store.get_broker_token(sid) is None
    assert await token_store.get_broker_token_async(sid) is None
    with pytest.raises(HTTPException) as exc_info:
        await chains.require_token_async(sid)
    assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# Chains WebSocket close-code convention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["email", "google"])
@pytest.mark.parametrize("cold", [False, True])
def test_ws_platform_marker_closes_4403_without_broker_call(
    provider, cold, db, auth_db, client, monkeypatch
):
    sid, marker, _uid = _platform_session(db, provider)
    if cold:
        _go_cold(sid)

    def _no_gateway(*_args, **_kwargs):
        raise AssertionError("broker gateway must not be called without a broker token")

    monkeypatch.setattr(chains.gateway, "create", _no_gateway)
    assert _ws_close_code(client, WS_PATH, sid) == 4403
    assert token_store.get_token(sid) == (None if cold else marker)


@pytest.mark.parametrize("provider", ["email", "google"])
def test_ws_revoked_platform_session_closes_4401(
    provider, db, auth_db, client, monkeypatch
):
    sid, _marker, _uid = _platform_session(db, provider)
    revoke_session(db, sid)
    db.commit()

    def _no_gateway(*_args, **_kwargs):
        raise AssertionError("broker gateway must not be called for a revoked session")

    monkeypatch.setattr(chains.gateway, "create", _no_gateway)
    assert _ws_close_code(client, WS_PATH, sid) == 4401


def test_ws_unknown_and_missing_session_closes_4401(client):
    assert _ws_close_code(client, WS_PATH, None) == 4401
    assert _ws_close_code(client, WS_PATH, "unknown-" + uuid4().hex) == 4401


@pytest.mark.parametrize("cold", [False, True])
def test_ws_forwards_only_real_broker_token_warm_and_cold(
    cold, db, auth_db, client, monkeypatch
):
    sid, token, _uid = _broker_session(db, f"ws-{cold}")
    if cold:
        _go_cold(sid)
    seen: list[object] = []

    class _Adapter:
        async def get_option_contracts(self, _symbol):
            raise BrokerError(
                BrokerErrorCode.UPSTREAM_ERROR, "safe", status_code=500
            )

        async def get_option_chain(self, _symbol, _expiry):
            raise BrokerError(
                BrokerErrorCode.UPSTREAM_ERROR, "safe", status_code=500
            )

    def _create(_broker_id, **kwargs):
        seen.append(kwargs.get("access_token"))
        return _Adapter()

    monkeypatch.setattr(chains.gateway, "create", _create)
    # Fail the market-feed import path cleanly so the socket falls back to
    # the polling loop, which uses the broker adapter directly.
    import app.services.upstox_market_feed as feed_mod

    class _NoFeed:
        def __init__(self, **_kwargs):
            raise RuntimeError("feed disabled in test")

    monkeypatch.setattr(feed_mod, "UpstoxMarketFeed", _NoFeed)
    assert _ws_close_code(client, WS_PATH, sid) == 4502
    assert seen
    assert all(value == token for value in seen)
    assert token not in ("email:", "google:")
