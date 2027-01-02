from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from app.db import Base, SessionLocal
from app.identity import BrokerConnection, User, create_session_record
from app.services import token_store
from app.services.analytics_token_validation import AnalyticsTokenValidation, VALID


def _db():
    setup_db = SessionLocal()
    try:
        Base.metadata.create_all(setup_db.get_bind())
    finally:
        setup_db.close()
    return SessionLocal()


def _platform_session_with_broker():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="acct",
            status="connected",
            connected_at=datetime.now(timezone.utc),
        )
        db.add(conn)
        db.flush()
        sid = token_store.set_token(f"platform:{user_id}:x", persist_to_db=False)
        create_session_record(db, user_id, sid, session_type="platform")
        db.commit()
        return user_id, sid
    finally:
        db.close()


def _platform_session_without_broker():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = token_store.set_token(f"platform:{user_id}:x", persist_to_db=False)
        create_session_record(db, user_id, sid, session_type="platform")
        db.commit()
        return user_id, sid
    finally:
        db.close()


def test_no_broker_does_not_call_upstox(monkeypatch):
    from app.main import app

    user_id, sid = _platform_session_without_broker()
    mock = AsyncMock(return_value=AnalyticsTokenValidation(VALID))
    monkeypatch.setattr("app.routers.auth.validate_upstox_analytics_token", mock)

    client = TestClient(app)
    resp = client.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "token"},
        headers={"X-Session-Id": sid},
    )
    assert resp.status_code == 404
    mock.assert_not_called()


def test_with_broker_calls_upstox_once(monkeypatch):
    from app.main import app

    user_id, sid = _platform_session_with_broker()
    mock = AsyncMock(return_value=AnalyticsTokenValidation(VALID))
    monkeypatch.setattr("app.routers.auth.validate_upstox_analytics_token", mock)

    client = TestClient(app)
    resp = client.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "token"},
        headers={"X-Session-Id": sid},
    )
    assert resp.status_code == 200
    mock.assert_awaited_once()