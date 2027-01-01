"""End-to-end regression tests: Google/email platform session + Upstox Analytics Token.

These tests cover the complete read-only market-data flow:
  - canonical token resolution (broker OAuth first, else owned Analytics Token)
  - provider validation on connect/status
  - source-aware auth failure semantics (Analytics 401 -> 403, no logout)
  - strict user ownership and read-only separation
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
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
    INVALID,
    UNAVAILABLE,
    VALID,
    AnalyticsTokenValidation,
    clear_validation_cache,
)
from app.services.upstox import UpstoxError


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
        session_id = token_store.set_token(
            f"{'google' if identity_source == 'google' else 'email'}:{user.id}:token",
            persist_to_db=False,
        )
        create_session_record(db, user.id, session_id)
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


def test_validation_service_classifies_401_403_and_transport_failures(monkeypatch):
    from app.services.analytics_token_validation import validate_upstox_analytics_token

    monkeypatch.setattr(
        upstox, "get_option_contracts", AsyncMock(return_value={"data": []})
    )
    assert (awaitable_result(validate_upstox_analytics_token("ok"))).status == VALID

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(401, "Invalid token")),
    )
    invalid = awaitable_result(validate_upstox_analytics_token("bad-credentials"))
    assert invalid.status == INVALID
    assert "invalid or expired" in invalid.message

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(403, "Forbidden")),
    )
    entitlement = awaitable_result(validate_upstox_analytics_token("no-entitlement"))
    assert entitlement.status == ENTITLEMENT
    assert "refused market-data access" in entitlement.message
    assert "invalid or expired" not in entitlement.message

    monkeypatch.setattr(
        upstox,
        "get_option_contracts",
        AsyncMock(side_effect=UpstoxError(500, "upstream error")),
    )
    assert (
        awaitable_result(validate_upstox_analytics_token("unknown")).status
        == UNAVAILABLE
    )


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
        AsyncMock(side_effect=UpstoxError(403, "Forbidden")),
    )

    resp = _client().get(
        "/chains/NIFTY/expiries", headers={"X-Session-Id": session_id}
    )
    assert resp.status_code == 403
    assert "refused market-data access" in resp.json()["detail"]
    assert "invalid or expired" not in resp.json()["detail"]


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
