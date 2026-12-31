"""Shared fixtures/helpers for route-level auth login/cookie tests (PR #233).

Mirrors the pattern used by ``_auth_callback_harness.py``: the real FastAPI
routes run against a per-test in-memory SQLite database, with only the broker
gateway controlled.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.identity import (
    BrokerConnection,
    User,
    UserSession,
    create_session_record,
    hash_session_id,
    store_credentials,
)
from app.main import app
from app.services import token_store

TOKEN_SECRET = "broker-token-SECRET-value-123456"
API_KEY_SECRET = "user-api-key-SECRET-value"
API_SECRET_VALUE = "user-api-secret-SECRET-value"
REDIRECT_URI_VALUE = "https://app.example.test/auth/callback"
INVALID_CIPHERTEXT = "snenc:v2:not-a-valid-ciphertext-envelope"


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    try:
        yield eng
    finally:
        Base.metadata.drop_all(eng)
        eng.dispose()


@pytest.fixture
def TestSession(engine):
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


@pytest.fixture
def db(TestSession):
    session = TestSession()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def gateway_mock(monkeypatch):
    mock_gw = MagicMock()
    adapter = MagicMock()
    adapter.get_authorization_url.side_effect = (
        lambda state: f"https://broker.example.test/oauth?state={state}&client_id=browser"
    )
    mock_gw.create.return_value = adapter
    monkeypatch.setattr("app.routers.auth.gateway", mock_gw)
    return mock_gw, adapter


@pytest.fixture
def client(db, TestSession, gateway_mock, monkeypatch):
    import app.db as db_module
    import app.routers.auth as auth_mod

    def override_get_db():
        yield db

    monkeypatch.setattr(auth_mod, "SessionLocal", TestSession)
    monkeypatch.setattr(db_module, "SessionLocal", TestSession)
    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def auth_logs(caplog):
    # Root-level DEBUG capture also includes token-store decrypt events
    # (auth.token.*) alongside auth router events (auth.login.*).
    with caplog.at_level(logging.DEBUG):
        yield caplog


def make_user(db, suffix=None, *, status="active", identity_source="upstox"):
    suffix = suffix or uuid4().hex[:8]
    if identity_source == "email":
        user = User(
            id=str(uuid4()),
            email=f"user-{suffix}@example.test",
            password_hash="x$y$z",
            status=status,
            identity_source="email",
        )
    else:
        user = User(
            id=str(uuid4()),
            status=status,
            identity_source=identity_source,
            broker_provider="UPSTOX",
            broker_user_id=f"broker-user-{suffix}",
        )
    db.add(user)
    db.flush()
    return user


def make_connection(
    db,
    user,
    *,
    api_key_ciphertext=None,
    api_secret_ciphertext=None,
    broker_account_id=None,
    status="pending",
):
    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user.id,
        broker="UPSTOX",
        broker_account_id=broker_account_id or f"acct-{uuid4().hex[:8]}",
        status=status,
        broker_api_key_encrypted=api_key_ciphertext,
        broker_api_secret_encrypted=api_secret_ciphertext,
    )
    db.add(conn)
    db.commit()
    return conn


def store_user_credentials(
    db,
    user,
    *,
    api_key=API_KEY_SECRET,
    api_secret=API_SECRET_VALUE,
    redirect_uri=REDIRECT_URI_VALUE,
):
    conn = store_credentials(
        db,
        user_id=user.id,
        broker="UPSTOX",
        api_key=api_key,
        api_secret=api_secret,
        redirect_uri=redirect_uri,
    )
    db.commit()
    return conn


def make_session(
    db,
    user,
    *,
    revoked=False,
    expired=False,
    session_id=None,
    broker_bound=False,
    connection=None,
    token=None,
):
    """Create a durable session and return (session_id, record).

    ``broker_bound=False``: platform-only shape (email/Google): no
    ``broker_connection_id``, no durable ``BrokerToken``, in-memory token only.
    ``broker_bound=True``: creates (or uses) a broker connection and persists
    an encrypted BrokerToken row.
    """
    conn = connection
    if broker_bound and conn is None:
        conn = make_connection(db, user, broker_account_id=f"acct-{uuid4().hex[:8]}", status="connected")
    connection_id = conn.id if conn is not None else None
    if session_id is None:
        session_id = token_store.set_token(
            token or TOKEN_SECRET,
            connection_id=connection_id,
            persist_to_db=broker_bound,
        )
    create_session_record(db, user.id, session_id, broker_connection_id=connection_id)
    record = (
        db.query(UserSession)
        .filter(UserSession.session_hash == hash_session_id(session_id))
        .one()
    )
    if revoked:
        record.revoked_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    if expired:
        record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()
    return session_id, record


def set_cookie_headers(resp):
    return [v for k, v in resp.headers.multi_items() if k.lower() == "set-cookie"]


def assert_cookie_cleared(resp):
    headers = set_cookie_headers(resp)
    assert len(headers) == 1, f"expected one cookie deletion, got {headers!r}"
    raw = headers[0]
    lower = raw.lower()
    assert lower.startswith("session_id=")
    assert "max-age=0" in lower
    assert "expires=" in lower
    assert "path=/" in lower
    assert "httponly" in lower
    assert "secure" in lower
    assert "samesite=none" in lower
    assert "domain=" not in lower


def assert_cookie_not_cleared(resp):
    headers = set_cookie_headers(resp)
    assert headers == [], f"unexpected Set-Cookie header(s): {headers!r}"


def assert_rejected(resp, gateway_mock, adapter, *, expected_code, caplog=None):
    assert resp.status_code == 307
    assert resp.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error={expected_code}"
    )
    gateway_mock.create.assert_not_called()
    adapter.get_authorization_url.assert_not_called()
    for secret in (TOKEN_SECRET, API_KEY_SECRET, API_SECRET_VALUE):
        assert secret not in resp.headers.get("location", "")
        assert secret not in resp.text
    if caplog is not None:
        for secret in (TOKEN_SECRET, API_KEY_SECRET, API_SECRET_VALUE):
            assert secret not in caplog.text


def extract_state(resp):
    location = resp.headers["location"]
    assert location.startswith("https://broker.example.test/oauth?state=")
    return location.split("state=")[1].split("&")[0]


def auth_events(caplog):
    return [
        getattr(r, "event", None)
        for r in caplog.records
        if r.name == "app.routers.auth"
    ]


def token_events(caplog):
    return [
        getattr(r, "event", None)
        for r in caplog.records
        if r.name == "app.services.token_store"
    ]
