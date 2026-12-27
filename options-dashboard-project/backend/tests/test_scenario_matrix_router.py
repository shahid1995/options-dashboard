"""Scenario-matrix router tests (ADR-023) with mocked service."""

import secrets
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal
from app.identity import User, create_session_record
from app.main import app
from app.routers import chains
from app.services import token_store
from app.services.upstox_client import UpstoxAuthenticationError
from app.services.upstream_budget import matrix_upstream_budget

EXPIRY = "2026-12-29"


@pytest.fixture
def client():
    return TestClient(app)


def _create_broker_session(client, *, user_status="active"):
    Base.metadata.create_all(bind=SessionLocal().get_bind())
    session_id = token_store.set_token("tok-xyz", persist_to_db=True)
    db = SessionLocal()
    try:
        user = User(
            id=str(uuid4()),
            email=f"broker-{uuid4().hex}@example.test",
            status=user_status,
            identity_source="upstox",
            broker_provider="UPSTOX",
            broker_user_id=f"broker-{uuid4().hex}",
        )
        db.add(user)
        db.flush()
        create_session_record(db, user.id, session_id)
        db.commit()
    finally:
        db.close()
    client.cookies.set("session_id", session_id)
    return session_id


@pytest.fixture
def logged_in(client):
    return _create_broker_session(client)


def fake_payload():
    return {
        "status": "unavailable",
        "reason": "insufficient_history",
        "message": "Not enough aligned 3-minute history.",
        "symbol": "NIFTY",
        "expiry_date": EXPIRY,
        "interval": "3min",
        "as_of": None,
        "universe": None,
        "columns": [],
        "rows": [],
    }


def test_matrix_unknown_symbol_returns_404(client, logged_in):
    resp = client.get("/chains/UNKNOWN/scenario-matrix", params={"expiry_date": EXPIRY})
    assert resp.status_code == 404
    assert "Unknown symbol" in resp.json()["detail"]


def test_matrix_requires_expiry_date(client, logged_in):
    resp = client.get("/chains/NIFTY/scenario-matrix")
    assert resp.status_code == 422


def test_matrix_rejects_malformed_expiry(client, logged_in):
    resp = client.get("/chains/NIFTY/scenario-matrix", params={"expiry_date": "29-12-2026"})
    assert resp.status_code == 422
    assert "YYYY-MM-DD" in resp.json()["detail"]


def test_matrix_requires_login(client):
    resp = client.get("/chains/NIFTY/scenario-matrix", params={"expiry_date": EXPIRY})
    assert resp.status_code == 401
    assert "Not logged in" in resp.json()["detail"]


def test_matrix_suspended_user_with_broker_token_returns_403_without_side_effects(client):
    session_id = _create_broker_session(client, user_status="suspended")
    service_mock = AsyncMock(wraps=chains._scenario_matrix_service.get_matrix)
    rate_limit_mock = MagicMock()
    budget_mock = MagicMock(wraps=matrix_upstream_budget.try_acquire)
    with (
        patch.object(chains._scenario_matrix_service, "get_matrix", service_mock),
        patch.object(chains.rate_limiter, "check", rate_limit_mock),
        patch.object(matrix_upstream_budget, "try_acquire", budget_mock),
        patch("httpx.AsyncClient.request", new_callable=AsyncMock) as request_mock,
    ):
        resp = client.get(
            "/chains/NIFTY/scenario-matrix",
            params={"expiry_date": EXPIRY},
        )

    assert resp.status_code == 403
    assert "account is not active" in resp.json()["detail"]
    service_mock.assert_not_awaited()
    rate_limit_mock.assert_not_called()
    budget_mock.assert_not_called()
    request_mock.assert_not_awaited()
    assert token_store.get_token(session_id) == "tok-xyz"


def _assert_matrix_marker_rejected_without_side_effects(client, session_id, marker):
    service_mock = AsyncMock(wraps=chains._scenario_matrix_service.get_matrix)
    rate_limit_mock = MagicMock()
    budget_mock = MagicMock(wraps=matrix_upstream_budget.try_acquire)
    with (
        patch.object(chains._scenario_matrix_service, "get_matrix", service_mock),
        patch.object(chains.rate_limiter, "check", rate_limit_mock),
        patch.object(matrix_upstream_budget, "try_acquire", budget_mock),
        patch("httpx.AsyncClient.request", new_callable=AsyncMock) as request_mock,
    ):
        resp = client.get(
            "/chains/NIFTY/scenario-matrix",
            params={"expiry_date": EXPIRY},
            headers={"X-Session-Id": session_id},
        )

    assert resp.status_code == 403
    assert "No broker token" in resp.json()["detail"]
    service_mock.assert_not_awaited()
    rate_limit_mock.assert_not_called()
    budget_mock.assert_not_called()
    request_mock.assert_not_awaited()
    # The platform session identity marker must not be cleared as if it were
    # an expired broker token.
    assert token_store.get_token(session_id) == marker


def test_matrix_real_email_platform_marker_returns_403_without_budget_or_clearing(client):
    Base.metadata.create_all(bind=SessionLocal().get_bind())
    email = f"platform-{uuid4().hex}@example.test"
    registered = client.post("/auth/register", json={"email": email, "password": "password123"})
    assert registered.status_code == 200
    login = client.post("/auth/login-email", json={"email": email, "password": "password123"})
    assert login.status_code == 200
    session_id = login.json()["session_id"]
    marker = token_store.get_token(session_id)
    assert marker.startswith("email:")

    _assert_matrix_marker_rejected_without_side_effects(client, session_id, marker)


def test_matrix_real_google_platform_marker_returns_403_without_budget_or_clearing(
    client, monkeypatch
):
    Base.metadata.create_all(bind=SessionLocal().get_bind())
    google_user = {
        "sub": f"google-sub-{uuid4().hex}",
        "email": f"platform-{uuid4().hex}@example.test",
        "name": "Platform User",
    }
    monkeypatch.setattr(
        "app.routers.auth._verify_google_token",
        lambda credential, expected_nonce: google_user,
    )
    state = token_store.create_google_oauth_state()
    login = client.post("/auth/google", json={"credential": "fake-jwt", "state": state})
    assert login.status_code == 200
    session_id = login.json()["session_id"]
    marker = token_store.get_token(session_id)
    assert marker.startswith("google:")

    _assert_matrix_marker_rejected_without_side_effects(client, session_id, marker)


def test_matrix_platform_session_without_broker_token_returns_403(client):
    Base.metadata.create_all(bind=SessionLocal().get_bind())
    session_id = secrets.token_urlsafe(32)
    db = SessionLocal()
    try:
        user = User(
            id=str(uuid4()),
            email=f"platform-{uuid4().hex}@example.test",
            status="active",
            identity_source="email",
            broker_provider=None,
        )
        db.add(user)
        db.flush()
        create_session_record(db, user.id, session_id)
        db.commit()
    finally:
        db.close()

    resp = client.get(
        "/chains/NIFTY/scenario-matrix",
        params={"expiry_date": EXPIRY},
        headers={"X-Session-Id": session_id},
    )
    assert resp.status_code == 403
    assert "No broker token" in resp.json()["detail"]


def test_matrix_returns_service_payload(client, logged_in, monkeypatch):
    mock = AsyncMock(return_value=fake_payload())
    monkeypatch.setattr(chains._scenario_matrix_service, "get_matrix", mock)

    resp = client.get(
        "/chains/nifty/scenario-matrix",
        params={"expiry_date": EXPIRY},
    )

    assert resp.status_code == 200
    assert resp.json() == fake_payload()
    mock.assert_awaited_once_with("tok-xyz", "NIFTY", EXPIRY)


def test_matrix_auth_failure_clears_token_and_returns_401(client, logged_in, monkeypatch):
    mock = AsyncMock(side_effect=UpstoxAuthenticationError("token expired"))
    monkeypatch.setattr(chains._scenario_matrix_service, "get_matrix", mock)

    resp = client.get(
        "/chains/NIFTY/scenario-matrix",
        params={"expiry_date": EXPIRY},
    )

    assert resp.status_code == 401
    assert "session expired" in resp.json()["detail"].lower()
    assert token_store.get_token(logged_in) is None


def test_matrix_rate_limited_after_six_requests_per_minute(client, logged_in, monkeypatch):
    mock = AsyncMock(return_value=fake_payload())
    monkeypatch.setattr(chains._scenario_matrix_service, "get_matrix", mock)

    for _ in range(6):
        resp = client.get("/chains/NIFTY/scenario-matrix", params={"expiry_date": EXPIRY})
        assert resp.status_code == 200

    limited = client.get("/chains/NIFTY/scenario-matrix", params={"expiry_date": EXPIRY})
    assert limited.status_code == 429
    assert limited.json()["detail"]["error"] == "rate_limit_exceeded"
