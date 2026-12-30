"""Route-level regression tests for GET /auth/login session policy.

PR #233 P0: a supplied session identifier must never silently downgrade to a
platform-credential / unbound OAuth flow. These tests exercise the real
/auth/login route through FastAPI with a real (in-memory SQLite) database and
only the broker gateway and crypto configuration controlled where needed.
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
PLATFORM_KEY_SENTINEL = "platform-cred-placeholder"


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
    """Patch the broker gateway used by the auth router."""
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
    """Real /auth/login route wired to the per-test database."""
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


def _make_user(db, suffix=None):
    suffix = suffix or uuid4().hex[:8]
    user = User(
        id=str(uuid4()),
        status="active",
        identity_source="upstox",
        broker_provider="UPSTOX",
        broker_user_id=f"broker-user-{suffix}",
    )
    db.add(user)
    db.flush()
    return user


def _make_session(
    db, user, *, revoked=False, expired=False, session_id=None, broker_bound=False
):
    """Create a durable session.

    ``broker_bound=False`` (default) matches platform-only sessions created by
    email/Google login: no ``broker_connection_id``, no ``BrokerToken`` row.
    ``broker_bound=True`` creates a broker connection + durable BrokerToken so
    the session is genuinely broker-bound (broker-token rules apply).
    """
    connection_id = None
    if broker_bound:
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user.id,
            broker="UPSTOX",
            broker_account_id=f"broker-acct-{uuid4().hex[:8]}",
            status="connected",
        )
        db.add(conn)
        db.flush()
        connection_id = conn.id
    if session_id is None:
        session_id = token_store.set_token(
            TOKEN_SECRET,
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


def _store_user_credentials(db, user, *, api_key=API_KEY_SECRET, api_secret=API_SECRET_VALUE,
                            redirect_uri=REDIRECT_URI_VALUE):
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


def _create_connection(db, user, *, api_key_ciphertext, api_secret_ciphertext=None):
    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user.id,
        broker="UPSTOX",
        broker_account_id="pending",
        status="pending",
        broker_api_key_encrypted=api_key_ciphertext,
        broker_api_secret_encrypted=api_secret_ciphertext,
    )
    db.add(conn)
    db.commit()
    return conn


def _assert_no_sensitive_values(text: str, extra_secrets=()):
    for secret in (TOKEN_SECRET, API_KEY_SECRET, API_SECRET_VALUE, *extra_secrets):
        assert secret not in text


def _assert_rejected(resp, gateway_mock, adapter, *, expected_code, caplog, extra_secrets=()):
    """Common assertions for every rejected login."""
    assert resp.status_code == 307
    assert resp.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error={expected_code}"
    )
    # The adapter must never be created when a supplied session is invalid.
    gateway_mock.create.assert_not_called()
    adapter.get_authorization_url.assert_not_called()
    # No sensitive value leaks into the HTTP response.
    _assert_no_sensitive_values(resp.headers.get("location", ""), extra_secrets)
    _assert_no_sensitive_values(resp.text, extra_secrets)
    # ... nor into the logs emitted by the route.
    _assert_no_sensitive_values(caplog.text, extra_secrets)


@pytest.fixture
def auth_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
        yield caplog


# ---------------------------------------------------------------------------
# Allowed flows
# ---------------------------------------------------------------------------


def test_no_session_uses_anonymous_platform_flow(client, gateway_mock, db):
    """No session supplied: the documented backward-compatible anonymous flow."""
    mock_gw, adapter = gateway_mock
    resp = client.get("/auth/login", follow_redirects=False)

    assert resp.status_code == 307
    location = resp.headers["location"]
    assert location.startswith("https://broker.example.test/oauth?state=")
    state = location.split("state=")[1].split("&")[0]

    # Platform fallback: adapter created without any per-user credentials.
    mock_gw.create.assert_called_once_with("UPSTOX")
    adapter.get_authorization_url.assert_called_once_with(state)

    # State is unbound (legacy CSRF-only format).
    state_data = token_store.consume_oauth_state(state)
    assert state_data == {"session_id": "", "broker": "UPSTOX"}


def test_valid_session_with_valid_credentials_passes_user_credentials(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = _make_user(db)
    _store_user_credentials(db, user)
    session_id, _ = _make_session(db, user)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    assert resp.status_code == 307
    location = resp.headers["location"]
    assert location.startswith("https://broker.example.test/oauth?state=")
    state = location.split("state=")[1].split("&")[0]

    assert mock_gw.create.call_count == 1
    args, kwargs = mock_gw.create.call_args
    assert args == ("UPSTOX",)
    assert kwargs == {
        "api_key": API_KEY_SECRET,
        "api_secret": API_SECRET_VALUE,
        "redirect_uri": REDIRECT_URI_VALUE,
    }
    # The state is bound to the initiating session.
    state_data = token_store.consume_oauth_state(state)
    assert state_data == {"session_id": session_id, "broker": "UPSTOX"}
    _assert_no_sensitive_values(location)


def test_valid_session_with_genuinely_absent_credentials_uses_platform_fallback(
    client, gateway_mock, db
):
    """Documented policy: an active session with NO stored credentials may use
    the platform fallback, while keeping the OAuth state session-bound."""
    mock_gw, adapter = gateway_mock
    user = _make_user(db)
    session_id, _ = _make_session(db, user)

    resp = client.get(
        "/auth/login", cookies={"session_id": session_id}, follow_redirects=False
    )

    assert resp.status_code == 307
    state = resp.headers["location"].split("state=")[1].split("&")[0]
    mock_gw.create.assert_called_once_with("UPSTOX")
    assert token_store.consume_oauth_state(state) == {
        "session_id": session_id,
        "broker": "UPSTOX",
    }


# ---------------------------------------------------------------------------
# Rejected flows: a supplied session must never downgrade to platform creds
# ---------------------------------------------------------------------------


def test_in_memory_token_without_database_session_is_rejected(
    client, gateway_mock, db, auth_logs
):
    """In-memory token exists but there is no UserSession row at all."""
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    # Token only in memory (persist_to_db=False) and no session record.
    session_id = token_store.set_token(TOKEN_SECRET, persist_to_db=False)
    assert token_store.get_token(session_id) == TOKEN_SECRET

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="session_invalid", caplog=auth_logs,
    )


def test_revoked_session_is_rejected(client, gateway_mock, db, auth_logs):
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    _store_user_credentials(db, user)
    session_id, _ = _make_session(db, user, revoked=True)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="session_invalid", caplog=auth_logs,
    )


def test_expired_session_is_rejected(client, gateway_mock, db, auth_logs):
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    _store_user_credentials(db, user)
    session_id, _ = _make_session(db, user, expired=True)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="session_invalid", caplog=auth_logs,
    )


def test_supplied_session_without_any_token_is_rejected(
    client, gateway_mock, db, auth_logs
):
    """A session identifier with no in-memory token (and no DB token) must be
    rejected, never treated as anonymous."""
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    _store_user_credentials(db, user)
    unknown_session_id = "supplied-session-with-no-token"

    resp = client.get(
        "/auth/login",
        headers={"X-Session-Id": unknown_session_id},
        follow_redirects=False,
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="session_invalid", caplog=auth_logs,
    )


def test_expired_in_memory_token_with_active_db_session_is_rejected(
    client, gateway_mock, db, auth_logs, monkeypatch
):
    """A broker-bound session whose in-memory token expired must not downgrade.

    The session has a broker connection and a durable BrokerToken, so it is
    genuinely broker-bound (not a platform-only session); once the in-memory
    entry expires the token lookup returns None and login is rejected."""
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    _store_user_credentials(db, user)
    session_id, _ = _make_session(db, user, broker_bound=True)

    # Force the in-memory entry to look expired.
    import app.services.token_store as ts

    ts._sessions[session_id]["created_at"] -= ts._SESSION_TTL_SECONDS + 60

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="session_invalid", caplog=auth_logs,
    )


def test_database_lookup_failure_is_rejected(client, gateway_mock, auth_logs, monkeypatch):
    _mock_gw, adapter = gateway_mock
    session_id = token_store.set_token(TOKEN_SECRET, persist_to_db=False)

    from sqlalchemy.exc import OperationalError

    def broken_session_lookup(db, sid):
        raise OperationalError("SELECT", {}, Exception("db down: " + API_KEY_SECRET))

    monkeypatch.setattr("app.routers.auth.get_active_session", broken_session_lookup)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    # Fail closed BEFORE gateway.create(); the exception text (even if it
    # carried a secret) must not leak.
    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="session_invalid", caplog=auth_logs,
    )


def test_stored_credentials_decryption_failure_is_rejected(
    client, gateway_mock, db, auth_logs
):
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    ciphertext = "snenc:v2:not-a-valid-ciphertext-envelope"
    _create_connection(db, user, api_key_ciphertext=ciphertext)
    session_id, _ = _make_session(db, user)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="credential_resolution_failed", caplog=auth_logs,
        extra_secrets=(ciphertext,),
    )


def test_malformed_encryption_configuration_is_rejected(
    client, gateway_mock, db, auth_logs, monkeypatch
):
    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    _store_user_credentials(db, user)
    session_id, _ = _make_session(db, user)

    malformed = 'json:["unterminated'
    monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", malformed)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="credential_resolution_failed", caplog=auth_logs,
        extra_secrets=(malformed, settings.TOKEN_ENCRYPTION_KEY),
    )


def test_empty_decrypted_api_key_is_rejected(client, gateway_mock, db, auth_logs):
    from app.crypto import encrypt

    _mock_gw, adapter = gateway_mock
    user = _make_user(db)
    empty_key_ciphertext = encrypt("")
    _create_connection(
        db, user,
        api_key_ciphertext=empty_key_ciphertext,
        api_secret_ciphertext=encrypt(API_SECRET_VALUE),
    )
    session_id, _ = _make_session(db, user)

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": session_id}, follow_redirects=False
    )

    _assert_rejected(
        resp, _mock_gw, adapter,
        expected_code="credential_resolution_failed", caplog=auth_logs,
        extra_secrets=(empty_key_ciphertext,),
    )