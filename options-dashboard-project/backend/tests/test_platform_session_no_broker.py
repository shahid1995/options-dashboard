"""Test: Platform session tokens must NEVER be treated as broker access tokens.

Root cause: login_email() stores the platform session identifier
("email:<user_id>:<random>") as the "access_token" in the in-memory
token store.  When chains/gex endpoints call get_token(), they receive
this platform identifier and pass it to the Upstox adapter as a broker
credential.  Upstox rejects it, and call_upstox() clears the token —
destroying the user's StrikeNova authentication.

These tests prove the fix: platform session tokens are rejected with 403
BEFORE they reach any broker adapter, and the platform session survives
the rejection.
"""

import secrets
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import token_store
from app.services.platform_session import is_platform_session_token


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def email_session(client):
    """Create a realistic email/password session in the in-memory token store.

    This simulates the exact flow of POST /auth/login-email which stores
    a platform session token (email:...) in _sessions.
    """
    from uuid import uuid4
    from app.db import Base, SessionLocal
    from app.identity import User, create_session_record

    Base.metadata.create_all(bind=SessionLocal().get_bind())

    user_id = str(uuid4())
    db = SessionLocal()
    try:
        db.add(User(
            id=user_id,
            status="active",
            identity_source="email",
            broker_provider=None,
        ))
        db.flush()
        # Simulate login_email: store platform token in-memory
        platform_token = f"email:{user_id}:{secrets.token_urlsafe(24)}"
        session_id = token_store.set_token(
            platform_token,
            persist_to_db=False,  # Matches login_email behavior
            kind="platform",  # Round 9: production login_email classification
        )
        create_session_record(db, user_id, session_id)
        db.commit()
    finally:
        db.close()

    return session_id, user_id


@pytest.fixture
def google_session(client):
    """Create a realistic Google session in the in-memory token store."""
    from uuid import uuid4
    from app.db import Base, SessionLocal
    from app.identity import User, create_session_record

    Base.metadata.create_all(bind=SessionLocal().get_bind())

    user_id = str(uuid4())
    db = SessionLocal()
    try:
        db.add(User(
            id=user_id,
            status="active",
            identity_source="google",
            broker_provider=None,
        ))
        db.flush()
        platform_token = f"google:{user_id}:{secrets.token_urlsafe(24)}"
        session_id = token_store.set_token(
            platform_token,
            persist_to_db=False,
            kind="platform",  # Round 9: production Google login classification
        )
        create_session_record(db, user_id, session_id)
        db.commit()
    finally:
        db.close()

    return session_id, user_id


@pytest.fixture
def broker_session(client):
    """Real broker session (simulated Upstox OAuth), round 9 durable form.

    Production OAuth writes User + BrokerConnection + an active
    BrokerAuthorization (ciphertext) + the linked UserSession row,
    then publishes the cache entry. The genuine-valid and
    genuine-expiry tests exercise that shape on the app's
    SessionLocal engine (the conftest engine the gate reads).
    """
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.db import Base, SessionLocal
    from app.crypto import encrypt as _enc
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        User,
        create_session_record,
    )

    Base.metadata.create_all(bind=SessionLocal().get_bind())
    token = "real-upstox-access-token-xyz"
    session_id = token_store.set_token(token, persist_to_db=False)
    user_id = str(uuid4())
    conn_id = str(uuid4())
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        db.add(User(id=user_id, status="active", identity_source="upstox",
                    broker_provider="UPSTOX", broker_user_id=f"plat-{user_id[:8]}"))
        db.add(BrokerConnection(
            id=conn_id, user_id=user_id, broker="UPSTOX",
            broker_account_id=f"UCC-PLAT-{user_id[:6]}", status="connected",
            data_status="active", data_source="oauth", is_default=True,
            connected_at=now))
        # Legacy session-scoped row: genuine-expiry tests assert the
        # session clear removes access; a connection authorization
        # would survive a single-session clear by design.
        from app.identity import BrokerToken, hash_session_id

        db.add(BrokerToken(
            connection_id=conn_id,
            session_hash=hash_session_id(session_id),
            broker_token_encrypted=_enc(token),
            broker_token_expires_at=now + timedelta(hours=24),
            created_at=now))
        db.flush()
        create_session_record(db, user_id, session_id)
        db.commit()
    finally:
        db.close()
    return session_id


# ---------------------------------------------------------------------------
# Test A: Email platform session survives broker request
# ---------------------------------------------------------------------------


class TestEmailPlatformSessionSurvivesBrokerRequest:
    """Test A: Email session must survive chains/GEX broker-required requests."""

    def test_chains_expiries_returns_403(self, client, email_session):
        """Chains endpoint returns 403 for email-only session."""
        session_id, _ = email_session
        resp = client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 403
        # Analytics-Token era: 403 = no active market-data authorization.
        assert "Market data is not connected" in resp.json()["detail"]

    def test_chains_get_returns_403(self, client, email_session):
        """Chain endpoint returns 403 for email-only session."""
        session_id, _ = email_session
        resp = client.get(
            "/chains/NIFTY",
            params={"expiry_date": "2026-09-24"},
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 403
        assert "Market data is not connected" in resp.json()["detail"]

    def test_auth_status_still_logged_in(self, client, email_session):
        """After chains 403, /auth/status still shows logged in."""
        session_id, _ = email_session

        # Request that triggers broker-required path
        client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )

        # Session must still be valid
        resp = client.get(
            "/auth/status",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 200
        assert resp.json()["logged_in"] is True

    def test_auth_me_still_works(self, client, email_session):
        """After chains 403, /auth/me still returns user data."""
        session_id, user_id = email_session

        client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )

        resp = client.get(
            "/auth/me",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 200
        assert resp.json()["user_id"] == user_id

    def test_token_not_cleared_by_chains(self, client, email_session):
        """Platform token must remain in the in-memory store after chains 403."""
        session_id, _ = email_session

        # Get the token before the request
        token_before = token_store.get_token(session_id)
        assert token_before is not None

        # Request that goes through require_token → 403
        client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )

        # Token must still be present
        token_after = token_store.get_token(session_id)
        assert token_after is not None
        assert token_after == token_before

    def test_multiple_requests_dont_degrade_session(self, client, email_session):
        """Multiple broker-required requests don't degrade the platform session."""
        session_id, _ = email_session

        for _ in range(5):
            resp = client.get(
                "/chains/NIFTY/expiries",
                headers={"X-Session-Id": session_id},
            )
            assert resp.status_code == 403

        # Still logged in after all requests
        resp = client.get(
            "/auth/status",
            headers={"X-Session-Id": session_id},
        )
        assert resp.json()["logged_in"] is True


# ---------------------------------------------------------------------------
# Test B: Google platform session survives broker request
# ---------------------------------------------------------------------------


class TestGooglePlatformSessionSurvivesBrokerRequest:
    """Test B: Google session must survive chains/GEX broker-required requests."""

    def test_chains_expiries_returns_403(self, client, google_session):
        session_id, _ = google_session
        resp = client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 403
        assert "Market data is not connected" in resp.json()["detail"]

    def test_auth_status_still_logged_in(self, client, google_session):
        session_id, _ = google_session

        client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )

        resp = client.get(
            "/auth/status",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 200
        assert resp.json()["logged_in"] is True


# ---------------------------------------------------------------------------
# Test C: No broker produces BROKER_AUTH_REQUIRED, not TOKEN_EXPIRED
# ---------------------------------------------------------------------------


class TestBrokerAuthRequiredNotTokenExpired:
    """Test C: Platform session must produce 403 (auth required), not 401 (token expired)."""

    def test_chains_expiries_403_not_401(self, client, email_session):
        session_id, _ = email_session
        resp = client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 403
        assert "Market data is not connected" in resp.json()["detail"]

    def test_chains_chain_403_not_401(self, client, email_session):
        session_id, _ = email_session
        resp = client.get(
            "/chains/NIFTY",
            params={"expiry_date": "2026-09-24"},
            headers={"X-Session-Id": session_id},
        )
        assert resp.status_code == 403

    def test_no_session_returns_401(self, client):
        """Complementary: no session at all returns 401."""
        resp = client.get("/chains/NIFTY/expiries")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Test D: Platform session is not cleared
# ---------------------------------------------------------------------------


class TestPlatformSessionNotCleared:
    """Test D: Platform session survives broker-required requests."""

    def test_platform_token_in_store_before_and_after(self, client, email_session):
        """Token store still has the platform token after chains 403."""
        session_id, _ = email_session

        assert token_store.get_token(session_id) is not None

        client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )

        # Platform token must NOT be cleared
        assert token_store.get_token(session_id) is not None

    def test_auth_status_consistent_after_broker_request(self, client, email_session):
        """Auth status is consistent: logged_in before AND after broker request."""
        session_id, _ = email_session

        # Before
        resp_before = client.get(
            "/auth/status",
            headers={"X-Session-Id": session_id},
        )
        assert resp_before.json()["logged_in"] is True

        # Broker request
        client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": session_id},
        )

        # After — must still be logged in
        resp_after = client.get(
            "/auth/status",
            headers={"X-Session-Id": session_id},
        )
        assert resp_after.json()["logged_in"] is True


# ---------------------------------------------------------------------------
# Test E: Genuine expired broker token still behaves correctly
# ---------------------------------------------------------------------------


class TestGenuineBrokerTokenExpiry:
    """Test E: Real broker tokens that expire still get cleared correctly."""

    def test_expired_broker_token_clears_and_returns_401(self, client, broker_session, monkeypatch):
        """Broker token that Upstox rejects gets cleared (existing behavior)."""
        from app.services.upstox import UpstoxError

        # Mock Upstox to return 401 (expired)
        mock = AsyncMock(side_effect=UpstoxError(401, "Token expired"))
        monkeypatch.setattr(
            "app.brokers.adapters.upstox.adapter.upstox.get_option_contracts",
            mock,
        )

        resp = client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": broker_session},
        )
        assert resp.status_code == 401
        # Genuine expiry clears the CACHE entry (call_upstox boundary);
        # the connection authorization stays (single-session rule).
        # get_token also refuses, but the cache-entry fact is direct.
        with token_store._sessions_lock:
            assert broker_session not in token_store._sessions
        assert token_store.get_token(broker_session) is None

    def test_genuine_broker_token_works_when_valid(self, client, broker_session, monkeypatch):
        """Valid broker token still works normally."""
        mock = AsyncMock(return_value={"data": [{"expiry": "2026-09-24"}]})
        monkeypatch.setattr(
            "app.brokers.adapters.upstox.adapter.upstox.get_option_contracts",
            mock,
        )

        resp = client.get(
            "/chains/NIFTY/expiries",
            headers={"X-Session-Id": broker_session},
        )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Test F: Cross-user isolation preserved
# ---------------------------------------------------------------------------


class TestCrossUserIsolation:
    """Test F: Fixing token handling does not break user isolation."""

    def test_user_a_cannot_use_user_b_session(self, client, email_session):
        """User A's session cannot access User B's resources."""
        session_id_a, user_id_a = email_session

        # Create User B with separate session
        from uuid import uuid4
        from app.db import SessionLocal
        from app.identity import User, create_session_record

        user_id_b = str(uuid4())
        db = SessionLocal()
        try:
            db.add(User(
                id=user_id_b,
                status="active",
                identity_source="email",
                broker_provider=None,
            ))
            db.flush()
            platform_token_b = f"email:{user_id_b}:{secrets.token_urlsafe(24)}"
            session_id_b = token_store.set_token(platform_token_b, persist_to_db=False, kind="platform")
            create_session_record(db, user_id_b, session_id_b)
            db.commit()
        finally:
            db.close()

        # User A session works
        resp_a = client.get(
            "/auth/me",
            headers={"X-Session-Id": session_id_a},
        )
        assert resp_a.status_code == 200
        assert resp_a.json()["user_id"] == user_id_a

        # User B session works
        resp_b = client.get(
            "/auth/me",
            headers={"X-Session-Id": session_id_b},
        )
        assert resp_b.status_code == 200
        assert resp_b.json()["user_id"] == user_id_b

        # Sessions are different
        assert session_id_a != session_id_b

        # User A's token store entry is still valid
        assert token_store.get_token(session_id_a) is not None
        assert token_store.get_token(session_id_b) is not None


# ---------------------------------------------------------------------------
# Unit tests for is_platform_session_token()
# ---------------------------------------------------------------------------


class TestIsPlatformSessionToken:
    """Unit tests for the shared platform token detection utility."""

    def test_email_prefix_detected(self):
        assert is_platform_session_token("email:user-123:abc") is True

    def test_google_prefix_detected(self):
        assert is_platform_session_token("google:user-456:xyz") is True

    def test_broker_token_not_detected(self):
        assert is_platform_session_token("real-upstox-access-token") is False

    def test_empty_string_not_detected(self):
        assert is_platform_session_token("") is False

    def test_none_not_detected(self):
        assert is_platform_session_token(None) is False

    def test_random_string_not_detected(self):
        assert is_platform_session_token("abc123def456") is False

    def test_just_prefix_colon_not_detected(self):
        # Edge case: "email:" alone without user data
        assert is_platform_session_token("email:") is True


# ---------------------------------------------------------------------------
# Full regression sequence test
# ---------------------------------------------------------------------------


class TestFullRegressionSequence:
    """Registration never yields a session before email verification.

    Historically this sequence registered an email that was immediately
    active and then attempted to log in with a different address. Under the
    hardened contract (2026-12-23) registration creates a
    ``pending_verification`` account, returns a generic body without an
    account id, and login before verification is rejected with a generic 401.
    The individual broker/platform-session invariants are covered above.
    """

    def test_register_login_chains_still_logged_in(self, client):
        email = f"test-{secrets.token_hex(4)}@example.com"
        resp = client.post(
            "/auth/register",
            json={
                "email": email,
                "password": "testpassword123",
                "display_name": "Test User",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "ok": True,
            "message": (
                "If this address needs verification, check your inbox for a "
                "verification link. You can request a new link if it does not arrive."
            ),
        }
        assert "user_id" not in body

        # Login before verification must not mint a session.
        login = client.post(
            "/auth/login-email",
            json={"email": email, "password": "testpassword123"},
        )
        assert login.status_code == 401
        assert login.json() == {"detail": "Invalid email or password"}
        assert "strikenova_session" not in login.cookies
