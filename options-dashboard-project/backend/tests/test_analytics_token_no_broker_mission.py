"""Regression tests for the no-eligible-broker Analytics Token path.

Verifies that a platform user without an eligible connected Upstox broker
connection cannot submit an Analytics Token: the correct no-broker response
is returned, provider validation is never invoked, no token is stored, and
another user's connection cannot satisfy the ownership lookup.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from app.db import Base, SessionLocal
from app.identity import BrokerConnection, User, create_session_record, get_analytics_token
from app.services import token_store
from app.services.analytics_token_validation import AnalyticsTokenValidation, VALID


def _db():
    setup_db = SessionLocal()
    try:
        Base.metadata.create_all(setup_db.get_bind())
    finally:
        setup_db.close()
    return SessionLocal()


def _platform_session_without_broker():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active", identity_source="google"))
        db.flush()
        sid = token_store.set_token(f"platform:{user_id}:x", persist_to_db=False)
        create_session_record(db, user_id, sid, session_type="platform")
        db.commit()
        return user_id, sid
    finally:
        db.close()


def _platform_session_with_other_users_broker():
    """User A has no broker; user B has a connected broker."""
    db = _db()
    try:
        user_a = str(uuid4())
        user_b = str(uuid4())
        db.add(User(id=user_a, status="active", identity_source="google"))
        db.add(User(id=user_b, status="active", identity_source="google"))
        db.flush()
        # Eligible broker belongs to user B only.
        db.add(
            BrokerConnection(
                id=str(uuid4()),
                user_id=user_b,
                broker="UPSTOX",
                broker_account_id="b-broker",
                status="connected",
                connected_at=datetime.now(timezone.utc),
            )
        )
        db.flush()
        sid_a = token_store.set_token(f"platform:{user_a}:x", persist_to_db=False)
        create_session_record(db, user_a, sid_a, session_type="platform")
        db.commit()
        return user_a, sid_a
    finally:
        db.close()


def test_no_broker_returns_404_and_does_not_validate(monkeypatch):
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
    assert "No connected Upstox broker connection" in resp.json()["detail"]
    mock.assert_not_called()


def test_no_broker_stores_no_token(monkeypatch):
    from app.main import app

    user_id, sid = _platform_session_without_broker()
    mock = AsyncMock(return_value=AnalyticsTokenValidation(VALID))
    monkeypatch.setattr("app.routers.auth.validate_upstox_analytics_token", mock)

    client = TestClient(app)
    client.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "token"},
        headers={"X-Session-Id": sid},
    )

    db = _db()
    try:
        tok = get_analytics_token(db, user_id, "UPSTOX")
        assert tok is None
    finally:
        db.close()


def test_other_users_broker_does_not_satisfy_ownership(monkeypatch):
    from app.main import app

    user_a, sid_a = _platform_session_with_other_users_broker()
    mock = AsyncMock(return_value=AnalyticsTokenValidation(VALID))
    monkeypatch.setattr("app.routers.auth.validate_upstox_analytics_token", mock)

    client = TestClient(app)
    resp = client.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": "token"},
        headers={"X-Session-Id": sid_a},
    )
    assert resp.status_code == 404
    mock.assert_not_called()

    db = _db()
    try:
        assert get_analytics_token(db, user_a, "UPSTOX") is None
    finally:
        db.close()
