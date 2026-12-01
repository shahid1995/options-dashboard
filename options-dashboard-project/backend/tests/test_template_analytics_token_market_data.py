"""Strategy Template market data must use the saved Upstox Analytics Token.

Regression coverage for the Strategy Template paths missed by the initial
Analytics Token fix: ``/paper/templates/{id}/resolve``,
``/paper/templates/{id}/execute/preview`` and ``/paper/templates/{id}/execute``
handed the daily OAuth session token to Upstox, so a user with a valid saved
Analytics Token still needed daily OAuth reauthentication for template work.

All Upstox traffic is mocked — no live broker credentials, no real orders.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.brokers.adapters.upstox.adapter import UpstoxAdapter
from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.db import Base, get_db
from app.identity import store_analytics_token
from app.main import app
from app.models import PaperOrder, Position, StrategyExecution
from app.services import token_store
from tests.test_helpers import create_test_identity

# Reuse the seeded values and mock helpers from the paper Analytics Token suite.
from tests.test_paper_analytics_token_market_data import (  # noqa: F401
    ANALYTICS_TOKEN,
    EXPIRY,
    LOT,
    OAUTH_BROKER_TOKEN,
    QUOTES,
    SESSION_TOKEN,
    chain_payload,
    exec_payload,
    make_connection,
    market_status_obj,
    seed_user,
)

# Day 34: template execution goes through the genuine Day-28 -> Day-33 chain.
from tests.day34_seeding import day34_gated_seeding  # noqa: F401  (autouse fixture)

OTHER_SESSION_TOKEN = "session-token-secret-EEEE"


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture()
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        token_store.clear_token()


@pytest.fixture()
def upstox_calls():
    """Capture the credential Upstox actually received, per endpoint."""
    calls = {
        "chain_token": [],
        "contracts_token": [],
        "status_token": [],
        "reject_auth": False,
        "market": "open",
    }

    def _maybe_reject():
        if calls["reject_auth"]:
            raise BrokerError(
                BrokerErrorCode.TOKEN_EXPIRED, "Upstox session expired or unauthorized."
            )

    async def fake_chain(token, instrument_key, expiry):
        calls["chain_token"].append(token)
        _maybe_reject()
        return chain_payload(expiry, QUOTES.get(expiry, {}))

    async def fake_contracts(token, instrument_key, *args, **kwargs):
        calls["contracts_token"].append(token)
        _maybe_reject()
        return {"data": [{"expiry": EXPIRY}]}

    async def fake_status(token, *args, **kwargs):
        calls["status_token"].append(token)
        return market_status_obj(calls["market"])

    with patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=fake_chain)
    ), patch(
        "app.services.upstox.get_option_contracts",
        new=AsyncMock(side_effect=fake_contracts),
    ), patch(
        "app.routers.paper.get_market_status", new=AsyncMock(side_effect=fake_status)
    ):
        yield calls


def headers(session_id: str) -> dict:
    return {"X-Session-Id": session_id}


def _create_template(client, session_id, strike=24350.0, expiry=EXPIRY, name="ATM Call"):
    """Create a fixed-strike/fixed-expiry template via the real API."""
    resp = client.post(
        "/paper/templates",
        headers=headers(session_id),
        json={
            "name": name,
            "symbol": "NIFTY",
            "legs": [
                {
                    "action": "buy",
                    "option_type": "call",
                    "strike": strike,
                    "expiry": expiry,
                    "quantity": 1,
                    "lot_size": LOT,
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _execute_template(client, session_id, template_id, client_order_id="tpl-exec-1"):
    return client.post(
        f"/paper/templates/{template_id}/execute",
        headers=headers(session_id),
        json={
            "client_order_id": client_order_id,
            "starting_capital": 500000,
            "confirmed_strikes": {0: 24350.0},
            "confirmed_expiries": {0: EXPIRY},
        },
    )


def _db_counts(db) -> dict:
    return {
        "executions": db.query(StrategyExecution).count(),
        "orders": db.query(PaperOrder).count(),
        "positions": db.query(Position).count(),
    }


# ---- 1. resolution ----------------------------------------------------------


def test_template_resolution_uses_analytics_token(client, db_session, upstox_calls):
    """POST /paper/templates/{id}/resolve reads the chain with the Analytics Token."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)

    upstox_calls["chain_token"].clear()
    upstox_calls["contracts_token"].clear()
    resp = client.post(f"/paper/templates/{template_id}/resolve", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "RESOLVED"
    assert body["legs"][0]["current_price"] == 125.25
    # Expiry discovery and the option chain both used the saved Analytics Token.
    assert set(upstox_calls["contracts_token"]) == {ANALYTICS_TOKEN}
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]


# ---- 2. execution preview ---------------------------------------------------


def test_template_preview_uses_analytics_token(client, db_session, upstox_calls):
    """POST /paper/templates/{id}/execute/preview resolves with the Analytics Token."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)

    upstox_calls["chain_token"].clear()
    upstox_calls["contracts_token"].clear()
    resp = client.post(
        f"/paper/templates/{template_id}/execute/preview", headers=headers(session_id)
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "UNCHANGED"
    assert body["legs"][0]["resolved_strike"] == 24350.0
    assert set(upstox_calls["contracts_token"]) == {ANALYTICS_TOKEN}
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]


# ---- 3. execution: market status --------------------------------------------


def test_template_execution_uses_analytics_token_for_market_status(
    client, db_session, upstox_calls
):
    """The market-open gate reads market status with the Analytics Token."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)

    resp = _execute_template(client, session_id, template_id, "tpl-status-1")

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "FILLED"
    assert upstox_calls["status_token"], "market status was never checked"
    assert set(upstox_calls["status_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["status_token"]


# ---- 4. execution: expiry + chain -------------------------------------------


def test_template_execution_uses_analytics_token_for_expiry_and_chain(
    client, db_session, upstox_calls
):
    """Fresh expiry discovery and option-chain retrieval use the Analytics Token."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)

    resp = _execute_template(client, session_id, template_id, "tpl-chain-1")

    assert resp.status_code == 200, resp.text
    assert upstox_calls["contracts_token"], "expiry discovery was never requested"
    assert upstox_calls["chain_token"], "option chain was never requested"
    assert set(upstox_calls["contracts_token"]) == {ANALYTICS_TOKEN}
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]
    assert SESSION_TOKEN not in upstox_calls["contracts_token"]


# ---- 5. execution: fill prices ----------------------------------------------


def test_template_execution_fill_price_uses_analytics_token(
    client, db_session, upstox_calls
):
    """The authoritative fill price comes from the chain read with that token."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)

    resp = _execute_template(client, session_id, template_id, "tpl-fill-1")

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "FILLED"
    # Every chain read during the execution carried the Analytics Token only.
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    order = (
        db_session.query(PaperOrder)
        .filter(PaperOrder.client_order_id == "tpl-fill-1:0")
        .one()
    )
    assert order.status == "FILLED"
    assert order.fill_price == 125.25
    assert order.strike == 24350.0


# ---- 6. OAuth fallback ------------------------------------------------------


def test_template_resolution_falls_back_to_oauth(client, db_session, upstox_calls):
    """Without an Analytics Token the canonical OAuth credential is used."""
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    db_session.commit()
    template_id = _create_template(client, session_id)

    upstox_calls["chain_token"].clear()
    upstox_calls["contracts_token"].clear()
    resp = client.post(f"/paper/templates/{template_id}/resolve", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "RESOLVED"
    assert set(upstox_calls["contracts_token"]) == {OAUTH_BROKER_TOKEN}
    assert set(upstox_calls["chain_token"]) == {OAUTH_BROKER_TOKEN}
    # The platform session token is never handed to Upstox.
    assert SESSION_TOKEN not in upstox_calls["chain_token"]
    assert SESSION_TOKEN not in upstox_calls["contracts_token"]


# ---- 7. user isolation ------------------------------------------------------


def test_template_analytics_token_is_user_scoped(client, db_session, upstox_calls):
    """One user's template work never uses another user's Analytics Token."""
    # User A: legacy session only (no saved Analytics Token).
    session_a, _uid_a = create_test_identity(db_session, SESSION_TOKEN)
    db_session.commit()
    template_a = _create_template(client, session_a, name="A Strat")

    # User B: has a saved Analytics Token.
    session_b, _uid_b = seed_user(
        db_session, session_token=OTHER_SESSION_TOKEN, analytics_token=ANALYTICS_TOKEN
    )
    template_b = _create_template(client, session_b, name="B Strat")

    upstox_calls["chain_token"].clear()
    upstox_calls["contracts_token"].clear()
    resp_a = client.post(f"/paper/templates/{template_a}/resolve", headers=headers(session_a))
    assert resp_a.status_code == 200, resp_a.text
    assert set(upstox_calls["chain_token"]) == {SESSION_TOKEN}
    assert ANALYTICS_TOKEN not in upstox_calls["chain_token"]

    upstox_calls["chain_token"].clear()
    upstox_calls["contracts_token"].clear()
    resp_b = client.post(f"/paper/templates/{template_b}/resolve", headers=headers(session_b))
    assert resp_b.status_code == 200, resp_b.text
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert OTHER_SESSION_TOKEN not in upstox_calls["chain_token"]


# ---- 9. preview has no side effects -----------------------------------------


def test_template_preview_creates_no_execution_records(client, db_session, upstox_calls):
    """Preview performs live reads only: zero execution/order/position writes."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)
    before = _db_counts(db_session)

    resp = client.post(
        f"/paper/templates/{template_id}/execute/preview", headers=headers(session_id)
    )

    assert resp.status_code == 200, resp.text
    assert _db_counts(db_session) == before
    assert before == {"executions": 0, "orders": 0, "positions": 0}


# ---- 8. rejected Analytics Token diagnostic ---------------------------------


def test_rejected_analytics_token_in_template_resolve_is_actionable(
    client, db_session, upstox_calls
):
    """A configured-but-rejected token yields a safe diagnostic, no OAuth swap."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    make_connection(db_session, _uid, oauth_token=OAUTH_BROKER_TOKEN, is_default=False)
    db_session.commit()
    template_id = _create_template(client, session_id)
    upstox_calls["reject_auth"] = True

    resp = client.post(f"/paper/templates/{template_id}/resolve", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "FAILED"
    assert len(body["errors"]) == 1
    error = body["errors"][0]
    assert error.startswith("MARKET_DATA_UNAUTHORIZED:"), error
    assert "Analytics Token" in error
    # No secret is ever echoed back, and OAuth was not silently substituted.
    assert ANALYTICS_TOKEN not in resp.text
    assert OAUTH_BROKER_TOKEN not in resp.text
    assert set(upstox_calls["contracts_token"]) == {ANALYTICS_TOKEN}
    assert not upstox_calls["chain_token"] or set(upstox_calls["chain_token"]) == {
        ANALYTICS_TOKEN
    }


def test_rejected_analytics_token_in_template_preview_is_actionable(
    client, db_session, upstox_calls
):
    """Preview keeps its 200 + FAILED contract and writes nothing."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)
    before = _db_counts(db_session)
    upstox_calls["reject_auth"] = True

    resp = client.post(
        f"/paper/templates/{template_id}/execute/preview", headers=headers(session_id)
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "FAILED"
    assert body["errors"][0].startswith("MARKET_DATA_UNAUTHORIZED:")
    assert "Analytics Token" in body["errors"][0]
    assert ANALYTICS_TOKEN not in resp.text
    assert _db_counts(db_session) == before


def test_rejected_analytics_token_in_template_execution_blocks_502(
    client, db_session, upstox_calls
):
    """Execution fails closed with an actionable 502 and zero records."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)
    before = _db_counts(db_session)
    upstox_calls["reject_auth"] = True

    resp = _execute_template(client, session_id, template_id, "tpl-reject-1")

    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert detail.startswith("MARKET_DATA_UNAUTHORIZED:"), detail
    assert "Analytics Token" in detail
    assert ANALYTICS_TOKEN not in resp.text
    assert _db_counts(db_session) == before


# ---- 10. simulated execution only -------------------------------------------


def test_template_execution_never_places_broker_orders(client, db_session, upstox_calls):
    """The Analytics Token only reads market data; no real order is placed."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    template_id = _create_template(client, session_id)

    with patch.object(
        UpstoxAdapter, "place_order", MagicMock(side_effect=AssertionError("real order"))
    ) as place_one, patch.object(
        UpstoxAdapter, "place_orders", MagicMock(side_effect=AssertionError("real orders"))
    ) as place_many:
        resp = _execute_template(client, session_id, template_id, "tpl-sim-1")

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "FILLED"
    place_one.assert_not_called()
    place_many.assert_not_called()


# ---- /paper/exit-intent Analytics Token coverage ----------------------------


def test_exit_intent_market_data_uses_analytics_token(client, db_session, upstox_calls):
    """Bulk exit on a Strategy Template position reads prices with that token."""
    from app.services.execution_intent import (
        ExecutionMode,
        ExecutionResult,
        ExecutionStatus,
    )

    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    # Open a real paper position through the simulated engine.
    entry = client.post(
        "/paper/executions", headers=headers(session_id), json=exec_payload("ei-entry-1")
    )
    assert entry.status_code == 200, entry.text
    assert db_session.query(Position).filter(Position.net_quantity > 0).count() == 1

    upstox_calls["chain_token"].clear()
    upstox_calls["contracts_token"].clear()
    upstox_calls["status_token"].clear()

    mock_router = MagicMock()
    mock_router.execute_intent = AsyncMock(
        return_value=ExecutionResult(
            intent_id="ei-intent-1",
            status=ExecutionStatus.SUCCESS,
            mode=ExecutionMode.PAPER,
            targets_succeeded=1,
            results=[],
        )
    )
    with patch("app.services.execution_intent.ExecutionRouter", return_value=mock_router):
        resp = client.post(
            "/paper/exit-intent",
            headers=headers(session_id),
            json={
                "client_order_id": "ei-exit-token-1",
                "scope": "PORTFOLIO",
                "quantity_mode": "ALL",
            },
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "SUCCESS"
    assert set(upstox_calls["status_token"]) == {ANALYTICS_TOKEN}
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]
