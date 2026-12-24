import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture
def client(db_session):
    def override_get_db():
        yield db_session
    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def logged_in(client, db_session):
    from tests.test_helpers import create_test_identity
    session_id, _ = create_test_identity(db_session, "tok-smoke")
    return session_id


async def _fake_market_data(db, u):
    return SimpleNamespace(token="tok", source=None)


def test_manual_ack_flow(client, logged_in, db_session):
    headers = {"X-Session-Id": logged_in}
    EXPIRY = "2026-09-25"
    payload = {
        "client_order_id": "smoke-ack-0001",
        "symbol": "NIFTY",
        "strategy_tag": "Custom",
        "starting_capital": 500000,
        "legs": [{
            "symbol": "NIFTY", "expiration_date": EXPIRY,
            "strike_price": 20000.0, "option_type": "call",
            "action": "buy", "quantity": 1, "lot_size": 50,
        }],
    }
    with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
         patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
         patch("app.routers.paper.require_market_data_credential_async", side_effect=_fake_market_data):
        mp.return_value = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}
        a = client.post("/paper/executions/assess", headers=headers, json=payload)
        assert a.status_code == 200, a.text
        assessment = a.json()
        # The assessment response exposes the exact token-bound consent context.
        assert assessment["origin"] == "manual"
        assert assessment["candidate_id"] is None
        assert assessment["risk_status"] == "MISSING"
        assert assessment["candidate_backed"] is False
        assert assessment["opportunity_available"] is False
        assert assessment["day32_status"] == "UNAVAILABLE"
        assert assessment["day33_status"] == "UNAVAILABLE"
        assessment_token = assessment["assessment_token"]
        # acknowledge
        ack = client.post("/paper/executions/acknowledge", headers=headers, json={**payload, "assessment_token": assessment_token, "acknowledged": True})
        assert ack.status_code == 200, ack.text
        token = ack.json()["acknowledgement_token"]
        payload2 = dict(payload, acknowledgement_token=token)
        r = client.post("/paper/executions", headers=headers, json=payload2)
        assert r.status_code == 200, r.text

    payload3 = dict(payload, client_order_id="smoke-ack-0002")
    with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
         patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
         patch("app.routers.paper.require_market_data_credential_async", side_effect=_fake_market_data):
        mp.return_value = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}
        r2 = client.post("/paper/executions", headers=headers, json=payload3)
        assert r2.status_code == 409
        assert "MANUAL_ACKNOWLEDGEMENT_REQUIRED" in r2.json()["detail"]
