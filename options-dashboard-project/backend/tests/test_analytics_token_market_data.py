"""End-to-end regression tests: Google/email platform session + Upstox Analytics Token.

These tests cover the complete read-only market-data flow:
  - canonical token resolution (broker OAuth first, else owned Analytics Token)
  - provider validation on connect/status
  - source-aware auth failure semantics (Analytics 401 -> 403, no logout)
  - strict user ownership and read-only separation
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.db import Base, SessionLocal
from app.identity import (
    BrokerConnection,
    User,
    create_session_record,
    get_analytics_token,
    get_active_session,
)
from app.services import token_store, upstox
from app.services.analytics_token_validation import (
    ENTITLEMENT,
    FORBIDDEN,
    INVALID,
    UNAVAILABLE,
    VALID,
    AnalyticsTokenValidation,
    clear_validation_cache,
)
from app.services.upstox import UpstoxError
from app.routers.deps import _resolve_user


@pytest.fixture(autouse=True)
def _tables_and_clean_tokens():
    Base.metadata.create_all(SessionLocal().get_bind())
    token_store.clear_token()
    clear_validation_cache()
    yield
    token_store.clear_token()
    clear_validation_cache()


def _make_platform_user(identity_source: str = "google"):
    db = SessionLocal()
    try:
        user = User(
            id=str(uuid4()),
            status="active",
            identity_source=identity_source,
            broker_provider=None,
        )
        db.add(user)
        db.flush()
        # Eligible connected Upstox broker connection required before Analytics
        # Token validation can run.
        db.add(
            BrokerConnection(
                id=str(uuid4()),
                user_id=user.id,
                broker="UPSTOX",
                broker_account_id="eligible-broker",
                status="connected",
                is_default=False,
                connected_at=datetime.now(timezone.utc),
            )
        )
        db.flush()
        session_id = token_store.set_token(
            f"{'google' if identity_source == 'google' else 'email'}:{user.id}:token",
            persist_to_db=False,
        )
        create_session_record(db, user.id, session_id, session_type="platform")
        db.commit()
        return user.id, session_id
    finally:
        db.close()


def _store_token(user_id: str, token: str) -> str:
    db = SessionLocal()
    try:
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="data-only",
            status="connected",
            data_status="active",
            data_source="analytics_token",
            connected_at=datetime.now(timezone.utc),
        )
        db.add(conn)
        db.flush()
        from app.crypto import encrypt

        conn.broker_analytics_token_encrypted = encrypt(token)
        db.commit()
        return conn.id
    finally:
        db.close()


def _client():
    from app.main import app

    return TestClient(app)


# ---------------------------------------------------------------------------
# Provider validation on connect and status
# ---------------------------------------------------------------------------


def test_connect_rejects_invalid_token_without_storing(monkeypatch):
    user_id, session_id = _make_platform_user()
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(
            return_value=AnalyticsTokenValidation(
                INVALID, "Upstox rejected this Analytics Token as invalid or expired."
            )
        ),
    )
    resp = _client().post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "bad-token"},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 400
    assert "invalid or expired" in resp.json()["detail"]
    db = SessionLocal()
    try:
        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()


def test_connect_rejects_provider_entitlement_error_as_403_without_storing(monkeypatch):
    user_id, session_id = _make_platform_user()
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(
            return_value=AnalyticsTokenValidation(
                ENTITLEMENT,
                "Upstox accepted this token but refused market-data access (HTTP 403).",
            )
        ),
    )
    resp = _client().post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "token-without-plan"},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 403
    assert "refused market-data access" in resp.json()["detail"]
    assert "invalid or expired" not in resp.json()["detail"]
    db = SessionLocal()
    try:
        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()


def test_connect_rejects_generic_403_without_claiming_entitlement(monkeypatch):
    user_id, session_id = _make_platform_user()
    token = "generic-forbidden-connect-token"
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(403, "Forbidden")),
    )
    resp = _client().post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": token},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert "HTTP 403" in detail
    assert "entitlement" not in detail.lower()
    assert "upstox plus" not in detail.lower()
    assert "invalid or expired" not in detail.lower()
    assert token not in detail
    db = SessionLocal()
    try:
        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()


def test_connect_returns_502_when_provider_unavailable_and_does_not_store(monkeypatch):
    user_id, session_id = _make_platform_user()
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(return_value=AnalyticsTokenValidation(UNAVAILABLE, "Try again.")),
    )
    resp = _client().post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "token"},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 502
    db = SessionLocal()
    try:
        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()


def test_connect_validates_and_returns_connected_state(monkeypatch):
    user_id, session_id = _make_platform_user()
    validate = AsyncMock(return_value=AnalyticsTokenValidation(VALID))
    monkeypatch.setattr("app.routers.auth.validate_upstox_analytics_token", validate)
    resp = _client().post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "  good-token  "},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_analytics_token"] is True
    assert body["valid"] is True
    assert body["status"] == "connected"
    assert "good-token" not in str(body)
    validate.assert_awaited_once_with("good-token")
    db = SessionLocal()
    try:
        assert get_analytics_token(db, user_id, "UPSTOX") == "good-token"
    finally:
        db.close()


def test_status_reports_invalid_for_provider_401(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "revoked-token")
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(
            return_value=AnalyticsTokenValidation(
                INVALID, "Upstox rejected this Analytics Token as invalid or expired."
            )
        ),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_analytics_token"] is True
    assert body["valid"] is False
    assert body["status"] == "invalid"
    assert "revoked-token" not in str(body)


def test_status_reports_provider_entitlement_separately_from_invalid(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "unentitled-token")
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(
            return_value=AnalyticsTokenValidation(
                ENTITLEMENT,
                "Upstox accepted this token but refused market-data access (HTTP 403).",
            )
        ),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_analytics_token"] is True
    assert body["valid"] is False
    assert body["status"] == "entitlement"
    assert "refused market-data access" in body["message"]
    assert "invalid or expired" not in body["message"]


def test_status_reports_generic_403_as_forbidden(monkeypatch):
    user_id, session_id = _make_platform_user()
    token = "generic-forbidden-status-token"
    _store_token(user_id, token)
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(403, "Access denied")),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_analytics_token"] is True
    assert body["valid"] is False
    assert body["status"] == "forbidden"
    assert "HTTP 403" in body["message"]
    assert "entitlement" not in body["message"].lower()
    assert "invalid or expired" not in body["message"].lower()
    assert token not in str(body)


def test_status_reports_explicit_entitlement_code(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "entitlement-code-status-token")
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(403, "Forbidden", error_code="UDAPI1149")
        ),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "entitlement"
    assert body["valid"] is False
    assert "Upstox Plus plan entitlement" in body["message"]
    assert "invalid or expired" not in body["message"].lower()


def test_status_reports_explicit_plus_plan_message_as_entitlement(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "plus-message-status-token")
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(403, "Upstox Plus plan required")
        ),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "entitlement"
    assert "Upstox Plus plan entitlement" in body["message"]


def test_status_payload_keys_are_consistent(monkeypatch):
    user_id, session_id = _make_platform_user()
    expected_keys = {
        "has_analytics_token",
        "valid",
        "status",
        "broker",
        "connection_id",
        "message",
    }
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    assert set(resp.json()) == expected_keys

    _store_token(user_id, "shape-token")
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(return_value=AnalyticsTokenValidation(VALID)),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    assert set(resp.json()) == expected_keys


def test_status_validation_is_cached_between_page_loads(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "cached-status-token")
    mock = AsyncMock(return_value={"data": []})
    monkeypatch.setattr(upstox, "get_option_contracts", mock)
    client = _client()

    for _ in range(3):
        resp = client.get(
            "/auth/analytics-token/status?broker=UPSTOX",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "connected"

    assert mock.await_count == 1


@pytest.mark.asyncio
async def test_concurrent_status_validations_share_one_upstream_call(monkeypatch):
    import asyncio

    from app.services.analytics_token_validation import validate_upstox_analytics_token

    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_contracts(_token, _instrument_key):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"data": []}

    monkeypatch.setattr(upstox, "get_option_contracts", slow_contracts)
    first = asyncio.create_task(validate_upstox_analytics_token("shared-token"))
    await started.wait()
    second = asyncio.create_task(validate_upstox_analytics_token("shared-token"))
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, second)

    assert [result.status for result in results] == [VALID, VALID]
    assert calls == 1


def test_status_validation_caches_generic_forbidden_result(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "cached-forbidden-token")
    mock = AsyncMock(side_effect=UpstoxError(403, "Forbidden"))
    monkeypatch.setattr(upstox, "get_option_contracts", mock)
    client = _client()

    for _ in range(3):
        resp = client.get(
            "/auth/analytics-token/status?broker=UPSTOX",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "forbidden"

    assert mock.await_count == 1


def test_status_reports_unverified_when_provider_unavailable(monkeypatch):
    user_id, session_id = _make_platform_user()
    _store_token(user_id, "stored-token")
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(return_value=AnalyticsTokenValidation(UNAVAILABLE, "Try again.")),
    )
    resp = _client().get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_analytics_token"] is True
    assert body["valid"] is None
    assert body["status"] == "unverified"


def test_upstox_error_details_preserves_code_and_message():
    import httpx

    from app.services.upstox import _error_details

    response = httpx.Response(
        403,
        json={
            "status": "error",
            "errors": [
                {
                    "errorCode": "UDAPI1149",
                    "message": "Upstox Plus plan required",
                }
            ],
        },
    )
    message, code = _error_details(response)
    assert message == "Upstox Plus plan required"
    assert code == "UDAPI1149"


def test_adapter_preserves_provider_error_code_in_metadata(monkeypatch):
    from app.brokers.adapters.upstox.adapter import UpstoxAdapter
    from app.brokers.domain.errors import BrokerError

    adapter = UpstoxAdapter(
        "adapter-token",
        contracts_fetcher=AsyncMock(
            side_effect=UpstoxError(
                403, "Upstox Plus plan required", error_code="UDAPI1149"
            )
        ),
    )
    with pytest.raises(BrokerError) as exc_info:
        awaitable_result(adapter.get_option_contracts("NIFTY"))
    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Upstox Plus plan required"
    assert exc_info.value.metadata["provider_error_code"] == "UDAPI1149"


def test_validation_service_classifies_provider_failures(monkeypatch):
    from app.services.analytics_token_validation import validate_upstox_analytics_token

    monkeypatch.setattr(
        upstox, "get_option_contracts", AsyncMock(return_value={"data": []})
    )
    assert (awaitable_result(validate_upstox_analytics_token("ok"))).status == VALID

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(
                401, "Invalid token used to access API", error_code="UDAPI100050"
            )
        ),
    )
    invalid = awaitable_result(validate_upstox_analytics_token("bad-credentials"))
    assert invalid.status == INVALID
    assert "invalid or expired" in invalid.message

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(403, "Forbidden")),
    )
    forbidden = awaitable_result(validate_upstox_analytics_token("generic-forbidden"))
    assert forbidden.status == FORBIDDEN
    assert "HTTP 403" in forbidden.message
    assert "entitlement" not in forbidden.message.lower()
    assert "invalid or expired" not in forbidden.message.lower()

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(403, "Forbidden", error_code="UDAPI1149")
        ),
    )
    entitlement = awaitable_result(validate_upstox_analytics_token("entitlement-code"))
    assert entitlement.status == ENTITLEMENT
    assert "Upstox Plus plan entitlement" in entitlement.message
    assert "invalid or expired" not in entitlement.message.lower()

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(403, "Upstox Plus plan subscription required")
        ),
    )
    entitlement_text = awaitable_result(
        validate_upstox_analytics_token("entitlement-message")
    )
    assert entitlement_text.status == ENTITLEMENT

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(
                403, "Invalid token used to access API", error_code="UDAPI100050"
            )
        ),
    )
    invalid_code = awaitable_result(validate_upstox_analytics_token("invalid-code"))
    assert invalid_code.status == INVALID

    for index, error in enumerate(
        [
            UpstoxError(500, "upstream error"),
            UpstoxError(503, "service unavailable"),
            UpstoxError(429, "rate limit exceeded"),
            TimeoutError("provider timeout"),
        ]
    ):
        monkeypatch.setattr(
            upstox,
            "get_option_contracts",
            AsyncMock(side_effect=error),
        )
        result = awaitable_result(
            validate_upstox_analytics_token(f"temporary-{index}")
        )
        assert result.status == UNAVAILABLE
        assert "temporarily unavailable" in result.message


def test_validation_service_timeout_is_unavailable(monkeypatch):
    import asyncio

    from app.services import analytics_token_validation
    from app.services.analytics_token_validation import validate_upstox_analytics_token

    async def slow_contracts(_token, _instrument_key):
        await asyncio.sleep(1)
        return {"data": []}

    monkeypatch.setattr(upstox, "get_option_contracts", slow_contracts)
    monkeypatch.setattr(
        analytics_token_validation, "_VALIDATION_TIMEOUT_SECONDS", 0.01
    )
    result = awaitable_result(validate_upstox_analytics_token("timed-out-token"))
    assert result.status == UNAVAILABLE
    assert "temporarily unavailable" in result.message


def awaitable_result(coro):
    """Run a coroutine in a sync test that already uses an event loop."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # TestClient's portal may leave a loop; create a separate loop safely.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# ---------------------------------------------------------------------------
# Read-only market data access via platform session + Analytics Token
# ---------------------------------------------------------------------------


def test_google_session_with_owned_analytics_token_can_fetch_expiries(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "analytics-token-1")
    mock = AsyncMock(return_value={"data": [{"expiry": "2026-09-24"}]})
    monkeypatch.setattr(upstox, "get_option_contracts", mock)

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 200
    assert resp.json()["expiries"] == ["2026-09-24"]
    mock.assert_awaited_once()
    assert mock.await_args.args[0] == "analytics-token-1"


def test_google_session_without_analytics_token_still_gets_403():
    _, session_id = _make_platform_user("google")
    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 403
    assert "No broker token" in resp.json()["detail"]


def test_analytics_token_fallback_is_strictly_user_scoped(monkeypatch):
    _, user_a_session = _make_platform_user("google")
    user_b_id, _ = _make_platform_user("google")
    _store_token(user_b_id, "user-b-token")
    mock = AsyncMock(return_value={"data": [{"expiry": "2026-09-24"}]})
    monkeypatch.setattr(upstox, "get_option_contracts", mock)

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": user_a_session}
    )
    assert resp.status_code == 403
    mock.assert_not_awaited()


def test_broker_oauth_token_takes_priority_over_analytics_token(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "analytics-token")
    broker_session = token_store.set_token("broker-oauth-token")
    db = SessionLocal()
    try:
        # The user_id in the session record must point to the same platform
        # user; Authorization by broker token still wins in resolution.
        create_session_record(db, user_id, broker_session)
        db.commit()
    finally:
        db.close()
    mock = AsyncMock(return_value={"data": [{"expiry": "2026-09-24"}]})
    monkeypatch.setattr(upstox, "get_option_contracts", mock)

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": broker_session}
    )
    assert resp.status_code == 200
    assert mock.await_args.args[0] == "broker-oauth-token"


def test_google_session_analytics_token_can_fetch_chain(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "analytics-token-2")
    raw = {
        "data": [
            {
                "strike_price": 25000,
                "underlying_spot_price": 25010.5,
                "call_options": {"market_data": {"ltp": 120.0, "oi": 500}},
                "put_options": {"market_data": {"ltp": 95.0, "oi": 300}},
            }
        ]
    }
    mock = AsyncMock(return_value=raw)
    monkeypatch.setattr(upstox, "get_option_chain", mock)

    resp = _client().get(
        "/chains/NIFTY",
        params={"expiry_date": "2026-09-24"},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    assert resp.json()["chain"][0]["strike"] == 25000
    assert mock.await_args.args[0] == "analytics-token-2"


def test_analytics_token_provider_401_returns_403_and_keeps_platform_session(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    connection_id = _store_token(user_id, "expired-analytics-token")
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(401, "Invalid token")),
    )

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 403
    assert "Replace the Analytics Token" in resp.json()["detail"]
    assert token_store.get_token(session_id) is not None
    db = SessionLocal()
    try:
        assert get_active_session(db, session_id) is not None
        assert get_analytics_token(db, user_id, "UPSTOX") == "expired-analytics-token"
        conn = db.query(BrokerConnection).filter(BrokerConnection.id == connection_id).one()
        assert conn.status == "connected"
    finally:
        db.close()


def test_google_session_with_analytics_token_can_fetch_live_gex(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "analytics-live-gex")
    raw = {
        "data": [
            {
                "strike_price": 25000,
                "underlying_spot_price": 25010.5,
                "call_options": {
                    "market_data": {"ltp": 120.0, "oi": 500},
                    "option_greeks": {"gamma": 0.002},
                },
                "put_options": {
                    "market_data": {"ltp": 95.0, "oi": 300},
                    "option_greeks": {"gamma": 0.001},
                },
            }
        ]
    }
    mock = AsyncMock(return_value=raw)
    monkeypatch.setattr(upstox, "get_option_chain", mock)

    resp = _client().get(
        "/gex/live?expiry_date=2026-09-24",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    assert mock.await_args.args[0] == "analytics-live-gex"


def test_google_session_with_analytics_token_websocket_uses_token(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "analytics-ws")
    raw = {
        "data": [
            {
                "strike_price": 25000,
                "underlying_spot_price": 25010.5,
                "call_options": {"market_data": {"ltp": 120.0, "oi": 500}},
                "put_options": {"market_data": {"ltp": 95.0, "oi": 300}},
            }
        ]
    }
    mock = AsyncMock(return_value=raw)
    monkeypatch.setattr(upstox, "get_option_chain", mock)
    monkeypatch.setattr(
        upstox, "get_option_contracts", AsyncMock(return_value={"data": []})
    )

    client = _client()
    with client.websocket_connect(
        "/chains/ws/NIFTY?expiry_date=2026-09-24",
        subprotocols=["options-dashboard-session", session_id],
    ) as ws:
        body = ws.receive_json()
    assert body["symbol"] == "NIFTY"
    assert mock.await_args.args[0] == "analytics-ws"


def test_google_session_manual_gex_capture_uses_analytics_token(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "analytics-capture")
    raw = {"data": [{"strike_price": 25000}]}
    mock = AsyncMock(return_value=raw)
    monkeypatch.setattr(upstox, "get_option_chain", mock)
    captured = {}

    def fake_capture_once(
        self,
        db,
        chain,
        *,
        expiry=None,
        symbol=None,
        owner_id=None,
        connection_id=None,
        data_source=None,
    ):
        captured.update(
            owner_id=owner_id,
            connection_id=connection_id,
            data_source=data_source,
            expiry=expiry,
            symbol=symbol,
        )
        return {"status": "ok", "snapshot_id": 1}

    monkeypatch.setattr(
        "app.services.gex_capture.GexCaptureService.capture_once", fake_capture_once
    )

    resp = _client().post(
        "/gex/capture?symbol=NIFTY&expiry_date=2026-09-24",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    assert mock.await_args.args[0] == "analytics-capture"
    assert captured["owner_id"] == user_id
    assert captured["data_source"] == "analytics_token"
    assert captured["connection_id"] is not None


def test_google_session_with_analytics_token_can_read_stored_candles():
    _, session_id = _make_platform_user("google")
    resp = _client().get(
        "/candles?symbol=NIFTY&interval=3min&limit=10",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 200
    assert resp.json()["symbol"] == "NIFTY"


def test_analytics_token_entitlement_rejection_is_not_reported_as_invalid(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "unentitled-live-token")
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(
            side_effect=UpstoxError(403, "Forbidden", error_code="UDAPI1149")
        ),
    )

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 403
    assert "Upstox Plus plan entitlement" in resp.json()["detail"]
    assert "invalid or expired" not in resp.json()["detail"]


def test_analytics_token_generic_403_rejection_is_not_reported_as_entitlement(
    monkeypatch,
):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "generic-forbidden-live-token")
    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(403, "Forbidden")),
    )

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert "HTTP 403" in detail
    assert "entitlement" not in detail.lower()
    assert "upstox plus" not in detail.lower()
    assert "invalid or expired" not in detail.lower()


def test_live_gex_generic_403_is_reported_as_forbidden(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "generic-forbidden-gex-token")
    monkeypatch.setattr(
        upstox,
        "get_option_chain",
        AsyncMock(side_effect=UpstoxError(403, "Access denied")),
    )

    resp = _client().get(
        "/gex/live?expiry_date=2026-09-24",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert "HTTP 403" in detail
    assert "entitlement" not in detail.lower()
    assert "invalid or expired" not in detail.lower()


def test_gex_capture_entitlement_code_returns_plan_message(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "entitlement-capture-token")
    monkeypatch.setattr(
        upstox,
        "get_option_chain",
        AsyncMock(
            side_effect=UpstoxError(403, "Forbidden", error_code="UDAPI1149")
        ),
    )

    resp = _client().post(
        "/gex/capture?symbol=NIFTY&expiry_date=2026-09-24",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 403
    assert "Upstox Plus plan entitlement" in resp.json()["detail"]


def test_scenario_matrix_analytics_token_rejection_returns_403_without_logout(monkeypatch):
    user_id, session_id = _make_platform_user("google")
    _store_token(user_id, "scenario-token")
    from app.routers import chains
    from app.services.upstox_client import UpstoxAuthenticationError

    monkeypatch.setattr(
        chains._scenario_matrix_service,
        "get_matrix",
        AsyncMock(side_effect=UpstoxAuthenticationError("Invalid token")),
    )
    resp = _client().get(
        "/chains/NIFTY/scenario-matrix?expiry_date=2026-09-24",
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 403
    assert "Replace the Analytics Token" in resp.json()["detail"]
    assert token_store.get_token(session_id) is not None


def test_google_session_without_market_data_ws_closes_4403():
    _, session_id = _make_platform_user("google")
    client = _client()
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            "/chains/ws/NIFTY?expiry_date=2026-09-24",
            subprotocols=["options-dashboard-session", session_id],
        ) as ws:
            ws.receive_json()
    assert exc_info.value.code == 4403


# ---------------------------------------------------------------------------
# Platform session metadata survives cache loss / restart
# ---------------------------------------------------------------------------


def _google_login(monkeypatch, *, sub: str, email: str):
    monkeypatch.setattr(
        "app.routers.auth._verify_google_token",
        lambda credential, expected_nonce: {
            "sub": sub,
            "email": email,
            "name": "Platform Test",
        },
    )
    resp = _client().post(
        "/auth/google",
        json={"credential": "test-jwt", "state": token_store.create_google_oauth_state()},
    )
    assert resp.status_code == 200
    body = resp.json()
    return body["session_id"], body["user"]["user_id"]


def _drop_memory_session(session_id: str):
    token_store._sessions.pop(session_id, None)  # simulate backend restart
    assert token_store._sessions.get(session_id) is None


def test_new_google_session_survives_cache_loss_and_uses_analytics_token(monkeypatch):
    unique = uuid4().hex
    session_id, user_id = _google_login(
        monkeypatch,
        sub=f"google-{unique}",
        email=f"google-{unique}@example.com",
    )
    _drop_memory_session(session_id)
    assert token_store.get_token(session_id) is None
    _store_token(user_id, "new-google-analytics-token")
    mock = AsyncMock(return_value={"data": [{"expiry": "2026-12-31"}]})
    monkeypatch.setattr(upstox, "get_option_contracts", mock)

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 200
    assert mock.await_args.args[0] == "new-google-analytics-token"


def test_google_linked_upstox_session_survives_cache_loss(monkeypatch):
    unique = uuid4().hex
    email = f"linked-{unique}@example.com"
    db = SessionLocal()
    try:
        user_id = str(uuid4())
        db.add(
            User(
                id=user_id,
                email=email,
                status="active",
                identity_source="upstox",
                broker_provider="UPSTOX",
                broker_user_id=f"broker-{unique}",
            )
        )
        db.commit()
    finally:
        db.close()

    session_id, logged_in_user_id = _google_login(
        monkeypatch, sub=f"google-{unique}", email=email
    )
    assert logged_in_user_id == user_id
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).one()
        assert user.identity_source == "upstox"
        assert user.google_sub == f"google-{unique}"
    finally:
        db.close()

    _drop_memory_session(session_id)
    assert token_store.get_token(session_id) is None
    db = SessionLocal()
    try:
        resolved = _resolve_user(db, session_id)
        assert resolved.user_id == user_id
        assert resolved.access_token is None
    finally:
        db.close()

    _store_token(user_id, "linked-upstox-analytics-token")
    mock = AsyncMock(return_value={"data": [{"expiry": "2026-12-31"}]})
    monkeypatch.setattr(upstox, "get_option_contracts", mock)
    client = _client()
    assert client.get(
        "/auth/status", headers={"X-Session-Id": session_id}
    ).json() == {"logged_in": True}
    assert client.get(
        "/auth/me", headers={"X-Session-Id": session_id}
    ).status_code == 200
    resp = client.get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 200
    assert mock.await_args.args[0] == "linked-upstox-analytics-token"
    assert client.post(
        "/auth/logout", headers={"X-Session-Id": session_id}
    ).status_code == 200


@pytest.mark.parametrize(
    "mutation,expected_status",
    [
        ("expired", 401),
        ("revoked", 401),
        ("suspended", 403),
    ],
)
def test_platform_session_rejects_invalid_state_after_cache_loss(
    monkeypatch, mutation, expected_status
):
    unique = uuid4().hex
    session_id, user_id = _google_login(
        monkeypatch,
        sub=f"google-{unique}",
        email=f"invalid-{unique}@example.com",
    )
    _drop_memory_session(session_id)
    db = SessionLocal()
    try:
        session = get_active_session(db, session_id)
        if mutation == "expired":
            session.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
        elif mutation == "revoked":
            session.revoked_at = datetime.now(timezone.utc)
        else:
            user = db.query(User).filter(User.id == user_id).one()
            user.status = "suspended"
        db.commit()
        with pytest.raises(HTTPException) as exc_info:
            _resolve_user(db, session_id)
        assert exc_info.value.status_code == expected_status
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Analytics Token deletion targets the connection reported by status
# ---------------------------------------------------------------------------


def _make_connection(
    db,
    user_id: str,
    *,
    is_default: bool,
    token: str | None = None,
    broker_account_id: str = "acct",
):
    from app.crypto import encrypt

    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user_id,
        broker="UPSTOX",
        broker_account_id=broker_account_id,
        is_default=is_default,
        status="connected",
        data_status="active" if token else "inactive",
        data_source="analytics_token" if token else None,
        broker_analytics_token_encrypted=encrypt(token) if token else None,
        connected_at=datetime.now(timezone.utc),
    )
    db.add(conn)
    db.flush()
    return conn.id


def _seed_default_and_nondefault_tokens(user_id: str):
    db = SessionLocal()
    try:
        default_id = _make_connection(
            db, user_id, is_default=True, token=None, broker_account_id="default"
        )
        nondefault_id = _make_connection(
            db,
            user_id,
            is_default=False,
            token="reported-nondefault-token",
            broker_account_id="nondefault",
        )
        db.commit()
        return default_id, nondefault_id
    finally:
        db.close()


@pytest.mark.parametrize("send_connection_id", [False, True])
def test_delete_removes_reported_nondefault_analytics_token(
    monkeypatch, send_connection_id
):
    user_id, session_id = _make_platform_user("google")
    default_id, nondefault_id = _seed_default_and_nondefault_tokens(user_id)
    monkeypatch.setattr(
        "app.routers.auth.validate_upstox_analytics_token",
        AsyncMock(return_value=AnalyticsTokenValidation(VALID)),
    )
    client = _client()
    status_resp = client.get(
        "/auth/analytics-token/status?broker=UPSTOX",
        headers={"X-Session-Id": session_id},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["connection_id"] == nondefault_id

    params = {"broker": "UPSTOX"}
    if send_connection_id:
        params["connection_id"] = status_resp.json()["connection_id"]
    delete_resp = client.delete(
        "/auth/analytics-token",
        params=params,
        headers={"X-Session-Id": session_id},
    )
    assert delete_resp.status_code == 200

    db = SessionLocal()
    try:
        default = db.query(BrokerConnection).filter(BrokerConnection.id == default_id).one()
        nondefault = db.query(BrokerConnection).filter(BrokerConnection.id == nondefault_id).one()
        assert default.broker_analytics_token_encrypted is None
        assert nondefault.broker_analytics_token_encrypted is None
        assert nondefault.data_status == "inactive"
        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()


def test_delete_with_unrelated_connection_id_does_not_remove_reported_token():
    user_id, session_id = _make_platform_user("google")
    default_id, nondefault_id = _seed_default_and_nondefault_tokens(user_id)
    client = _client()
    resp = client.delete(
        "/auth/analytics-token",
        params={"broker": "UPSTOX", "connection_id": default_id},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 404
    db = SessionLocal()
    try:
        nondefault = db.query(BrokerConnection).filter(BrokerConnection.id == nondefault_id).one()
        assert get_analytics_token(db, user_id, "UPSTOX") == "reported-nondefault-token"
        assert nondefault.broker_analytics_token_encrypted is not None
    finally:
        db.close()


def test_delete_cannot_remove_another_users_token():
    owner_id, _ = _make_platform_user("google")
    _, attacker_session = _make_platform_user("google")
    db = SessionLocal()
    try:
        victim_connection_id = _make_connection(
            db,
            owner_id,
            is_default=True,
            token="victim-token",
            broker_account_id="victim",
        )
        db.commit()
    finally:
        db.close()

    resp = _client().delete(
        "/auth/analytics-token",
        params={"broker": "UPSTOX", "connection_id": victim_connection_id},
        headers={"X-Session-Id": attacker_session},
    )
    assert resp.status_code == 404
    db = SessionLocal()
    try:
        assert get_analytics_token(db, owner_id, "UPSTOX") == "victim-token"
    finally:
        db.close()
