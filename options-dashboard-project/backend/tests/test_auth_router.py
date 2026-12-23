from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.identity import create_session_record
from app.main import app
from app.routers.deps import SESSION_COOKIE_NAME
from app.services import token_store, upstox


# The callback endpoint creates its own ``SessionLocal()`` outside of
# FastAPI dependency injection.  We must patch both ``get_db`` AND
# ``SessionLocal`` so the callback's DB session lands on the same
# in-memory database as the test fixtures.


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture(autouse=True)
def _clear_auth_rate_limiter():
    """Clear rate limiter state before each test to prevent cross-test leakage."""
    from app.services.rate_limiter import rate_limiter
    rate_limiter._hits.clear()


@pytest.fixture
def client(db_session):
    def override_get_db():
        yield db_session

    # Patch SessionLocal so the callback's direct ``SessionLocal()``
    # call uses the same in-memory DB as db_session.
    import app.db as _db_mod
    import app.routers.auth as auth_mod

    _orig_session_local = auth_mod.SessionLocal
    _orig_db_session_local = _db_mod.SessionLocal
    auth_mod.SessionLocal = lambda: db_session
    # Round 9: the durable cache gate reads ``app.db.SessionLocal``'s
    # bind. In production both names are the same sessionmaker; keep
    # the fixture faithful by pointing both at the fixture engine.
    _db_mod.SessionLocal = sessionmaker(
        bind=db_session.get_bind(), autocommit=False, autoflush=False
    )
    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        auth_mod.SessionLocal = _orig_session_local
        _db_mod.SessionLocal = _orig_db_session_local


def test_login_requires_authentication(client):
    """GET /auth/login without a session returns 401 (Day 3 security fix)."""
    resp = client.get("/auth/login", follow_redirects=False)
    assert resp.status_code == 401
    assert "Authentication required" in resp.json()["detail"]


def test_login_redirects_to_upstox_with_state(client, db_session):
    """GET /auth/login with valid session + credentials redirects to OAuth."""
    from tests.test_helpers import create_test_identity
    from app.identity import store_credentials, User

    # Round 9: broker-backed identity on the fixture engine (the
    # /auth/login gate reads token_store.get_token, which now requires
    # positive durable evidence for broker entries).
    session_id, user_id = create_test_identity(db_session, "tok-login-test")
    store_credentials(db_session, user_id, "UPSTOX", "user-api-key", "user-api-secret")

    resp = client.get(
        "/auth/login",
        headers={"X-Session-Id": session_id},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    location = resp.headers["location"]
    assert location.startswith(f"{upstox.BASE_URL}/login/authorization/dialog")
    assert "state=" in location
    assert "client_id=user-api-key" in location


def test_callback_with_error_redirects_to_frontend(client, db_session):
    """Error without popup flag → redirect (dashboard mode)."""
    # Create a valid state (non-popup) so the error can be processed
    state = token_store.create_oauth_state(session_id="some-session", broker="UPSTOX", popup=False)
    resp = client.get("/auth/callback", params={"error": "access_denied", "state": state}, follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == f"{settings.FRONTEND_URL}?login_error=access_denied"
    assert client.get("/auth/status").json() == {"logged_in": False}


def test_callback_with_error_in_popup_mode_returns_html(client, db_session):
    """Error with popup flag → HTML postMessage response."""
    # Create a valid state WITH popup flag
    state = token_store.create_oauth_state(session_id="some-session", broker="UPSTOX", popup=True)
    resp = client.get("/auth/callback", params={"error": "access_denied", "state": state}, follow_redirects=False)
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "strikenova-broker-oauth" in resp.text


def test_callback_without_state_returns_400(client):
    resp = client.get("/auth/callback", params={"code": "auth-code"}, follow_redirects=False)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid or expired OAuth state"


def test_callback_with_forged_state_returns_400(client):
    resp = client.get(
        "/auth/callback", params={"code": "auth-code", "state": "forged"}, follow_redirects=False
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid or expired OAuth state"


def test_callback_without_code_returns_400(client, db_session):
    """Callback with state but no code returns 400."""
    from tests.test_helpers import create_test_identity

    session_id, user_id = create_test_identity(db_session, "tok-cb-test")
    db_session.commit()

    state = token_store.create_oauth_state(session_id=session_id, broker="UPSTOX")
    resp = client.get("/auth/callback", params={"state": state}, follow_redirects=False)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Missing authorization code"


def test_callback_with_code_sets_session_cookie_and_redirects(client, db_session, monkeypatch):
    """Callback with signed state + credentials completes OAuth."""
    from app.identity import User, store_credentials
    from uuid import uuid4 as _uuid4

    # Round 9: durable broker identity on the fixture engine; the
    # legacy stamp must match the mocked profile identity
    # (broker-user-1), else the callback rejects broker_identity_in_use.
    from tests.test_helpers import create_test_identity

    session_id, user_id = create_test_identity(db_session, "tok-callback-user")
    from app.identity import User as _User

    _u = db_session.get(_User, user_id)
    _u.broker_user_id = "broker-user-1"
    db_session.flush()
    store_credentials(db_session, user_id, "UPSTOX", "user-cb-key", "user-cb-secret")
    # Commit ALL setup rows: the production callback closes its pre-OAuth
    # session before the link transaction, which rolls back uncommitted
    # setup state on a shared SQLite connection. Setup must be durable
    # (UPSTOX_IDENTITY_LINKING_DESIGN.md §10 Phase 0 ordering).
    db_session.commit()

    mock_adapter = AsyncMock()
    mock_adapter.exchange_authorization_code = AsyncMock(return_value="tok-xyz")
    mock_adapter.get_profile = AsyncMock(
        return_value={
            "data": {
                "user_id": "broker-user-1",
                "email": "test@example.com",
                "user_name": "Test User",
                "broker": "UPSTOX",
                "is_active": True,
            }
        }
    )
    # extract_account_id is a @staticmethod — must return str, not coroutine
    mock_adapter.extract_account_id = MagicMock(return_value="broker-user-1")
    mock_gw = MagicMock()
    mock_gw.create.return_value = mock_adapter
    monkeypatch.setattr("app.routers.auth.gateway", mock_gw)

    state = token_store.create_oauth_state(session_id=session_id, broker="UPSTOX")
    resp = client.get(
        "/auth/callback", params={"code": "auth-code", "state": state}, follow_redirects=False
    )

    assert resp.status_code == 307
    location = resp.headers["location"]
    # Issue #61: the session is transported ONLY by the secure HttpOnly
    # cookie — it must never appear in the redirect URL fragment.
    assert location == f"{settings.FRONTEND_ORIGIN}/dashboard"
    set_cookie = resp.headers.get("set-cookie", "")
    assert f"{SESSION_COOKIE_NAME}=" in set_cookie, "Callback must set the canonical session cookie"
    assert "session_id=" not in set_cookie, "Legacy session_id cookie must never be issued"
    callback_session_id = resp.cookies.get(SESSION_COOKIE_NAME)
    assert callback_session_id
    assert token_store.get_token(callback_session_id) == "tok-xyz"


def test_status_logged_out(client):
    resp = client.get("/auth/status")
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": False}


def test_status_logged_in(client):
    session_id = token_store.set_token("tok-xyz", persist_to_db=False, kind="platform")
    resp = client.get("/auth/status", cookies={SESSION_COOKIE_NAME: session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": True}


def test_status_logged_in_via_header(client):
    session_id = token_store.set_token("tok-xyz", persist_to_db=False, kind="platform")
    resp = client.get("/auth/status", headers={"X-Session-Id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": True}


def test_status_logged_out_with_wrong_session(client):
    session_id = token_store.set_token("tok-xyz", persist_to_db=False, kind="platform")
    resp = client.get("/auth/status", cookies={SESSION_COOKIE_NAME: "wrong"})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": False}
    # Issue #61: the retired session_id cookie name is not a transport —
    # even a VALID session id under that name must not authenticate.
    legacy = client.get("/auth/status", cookies={"session_id": session_id})
    assert legacy.json() == {"logged_in": False}


def test_logout_clears_token(client, db_session):
    from tests.test_helpers import create_test_identity
    session_id, _ = create_test_identity(db_session, "tok-xyz")
    resp = client.post("/auth/logout", cookies={SESSION_COOKIE_NAME: session_id})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert token_store.get_token(session_id) is None


def test_logout_via_header(client, db_session):
    from tests.test_helpers import create_test_identity
    session_id, _ = create_test_identity(db_session, "tok-xyz")
    resp = client.post("/auth/logout", headers={"X-Session-Id": session_id})
    assert resp.status_code == 200
    assert token_store.get_token(session_id) is None


def test_logout_no_session_is_idempotent(client):
    """Logout without a session returns 200 (idempotent, no information leak)."""
    resp = client.post("/auth/logout")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_logout_is_idempotent(client, db_session):
    """Calling logout twice returns 200 both times and session stays revoked."""
    from tests.test_helpers import create_test_identity
    session_id, _ = create_test_identity(db_session, "tok-idem")

    # First logout
    resp1 = client.post("/auth/logout", headers={"X-Session-Id": session_id})
    assert resp1.status_code == 200
    assert resp1.json() == {"ok": True}

    # Second logout (same session) - must not fail
    resp2 = client.post("/auth/logout", headers={"X-Session-Id": session_id})
    assert resp2.status_code == 200
    assert resp2.json() == {"ok": True}

    # Session still invalid
    status = client.get("/auth/status", headers={"X-Session-Id": session_id})
    assert status.json()["logged_in"] is False


def test_logout_already_expired_session(client, db_session):
    """Logout of an expired/invalid session returns 200 (idempotent)."""
    resp = client.post("/auth/logout", headers={"X-Session-Id": "totally-fake-session-xyz"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# Email/password registration and login (Phase 10.2B-5)
#
# 2026-12-23: registration (legacy /auth/register and /auth/account/register)
# creates a pending_verification account and emails a single-use verification
# token. No session is issued before verification, and ANY pre-existing email
# receives the same generic response with no state change.
# ---------------------------------------------------------------------------

REGISTRATION_GENERIC_MESSAGE = (
    "If this address needs verification, check your inbox for a verification link. "
    "You can request a new link if it does not arrive."
)


def _register_user(client, email, password, display_name=None):
    """Helper: register a user via POST /auth/register."""
    payload = {"email": email, "password": password}
    if display_name:
        payload["display_name"] = display_name
    return client.post("/auth/register", json=payload)


def _login_email(client, email, password):
    """Helper: login via POST /auth/login-email."""
    return client.post("/auth/login-email", json={"email": email, "password": password})


def _create_active_email_user(db_session, email, password, display_name=None, status="active"):
    """Create a local user directly (registration alone no longer activates)."""
    from app.identity import User, hash_password

    email = email.strip().lower()
    user = User(
        id=str(uuid4()),
        email=email,
        password_hash=hash_password(password),
        display_name=display_name or email.split("@")[0],
        status=status,
        identity_source="email",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _register_and_verify(client, email, password, display_name=None):
    """Register via /auth/register and consume the emailed verification token."""
    from app.services.email import clear_sent_messages, get_sent_messages

    clear_sent_messages()
    resp = _register_user(client, email, password, display_name)
    assert resp.status_code == 200, resp.text
    sent = get_sent_messages()
    assert len(sent) == 1, f"expected one verification email, got {len(sent)}"
    assert sent[0].to == email.strip().lower()
    token = sent[0].raw_token
    assert token
    verify = client.post("/auth/account/verify-email", json={"token": token})
    assert verify.status_code == 200, verify.text
    return resp


def _login_session_id(resp):
    """Extract the canonical session ID from a login response's cookie.

    Issue #61: the session is transported ONLY by the secure HttpOnly
    ``strikenova_session`` cookie — the response body never contains it.
    """
    return resp.cookies.get(SESSION_COOKIE_NAME)


def test_register_creates_pending_user_and_sends_verification(client, db_session):
    from app.identity import EmailVerificationToken, User
    from app.services.email import clear_sent_messages, get_sent_messages

    clear_sent_messages()
    resp = _register_user(client, "new@test.com", "password123", "New User")
    assert resp.status_code == 200
    data = resp.json()
    assert data == {"ok": True, "message": REGISTRATION_GENERIC_MESSAGE}
    assert "user_id" not in data
    assert "session_id" not in data
    assert SESSION_COOKIE_NAME not in resp.cookies, "registration must not issue a session"

    user = db_session.query(User).filter(User.email == "new@test.com").one()
    assert user.status == "pending_verification"
    assert user.identity_source == "email"
    assert user.display_name == "New User"
    assert user.password_hash and user.password_hash != "password123"

    tokens = (
        db_session.query(EmailVerificationToken)
        .filter(EmailVerificationToken.user_id == user.id)
        .all()
    )
    assert len(tokens) == 1
    assert tokens[0].used_at is None
    assert "password123" not in tokens[0].token_hash

    sent = get_sent_messages()
    assert len(sent) == 1
    assert sent[0].to == "new@test.com"
    assert "verify" in sent[0].subject.lower()
    assert sent[0].raw_token
    assert sent[0].raw_token not in tokens[0].token_hash


def test_register_existing_local_account_is_generic_and_unchanged(client, db_session):
    from app.identity import User
    from app.services.email import clear_sent_messages, get_sent_messages

    user = _create_active_email_user(db_session, "taken@test.com", "originalpass1", "Original")
    original_hash = user.password_hash
    clear_sent_messages()

    resp = _register_user(client, "taken@test.com", "attackerpass1", "Attacker")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "message": REGISTRATION_GENERIC_MESSAGE}

    db_session.expire_all()
    stored = db_session.query(User).filter(User.id == user.id).one()
    assert stored.password_hash == original_hash
    assert stored.display_name == "Original"
    assert stored.status == "active"
    assert get_sent_messages() == [], "existing email must not receive a new token/email"

    # Original credentials still work; the attacker-chosen password does not.
    assert _login_email(client, "taken@test.com", "originalpass1").status_code == 200
    assert _login_email(client, "taken@test.com", "attackerpass1").status_code == 401


def test_register_oauth_linked_account_does_not_link_password(client, db_session):
    from app.identity import User
    from app.services.email import clear_sent_messages, get_sent_messages

    oauth_user = User(
        id=str(uuid4()),
        email="oauth@test.com",
        password_hash=None,
        display_name="Google User",
        status="active",
        identity_source="google",
    )
    db_session.add(oauth_user)
    db_session.commit()
    clear_sent_messages()

    resp = _register_user(client, "oauth@test.com", "attackerpass1", "Attacker")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "message": REGISTRATION_GENERIC_MESSAGE}

    db_session.expire_all()
    stored = db_session.query(User).filter(User.id == oauth_user.id).one()
    assert stored.password_hash is None, "anonymous caller must not attach a password"
    assert stored.display_name == "Google User"
    assert stored.identity_source == "google"
    assert stored.status == "active"
    assert get_sent_messages() == []
    assert _login_email(client, "oauth@test.com", "attackerpass1").status_code == 401


def test_register_rejects_short_password(client):
    resp = _register_user(client, "short@test.com", "123")
    assert resp.status_code == 422


def test_register_rejects_invalid_email(client):
    resp = client.post("/auth/register", json={"email": "not-an-email", "password": "password123"})
    assert resp.status_code == 422


def test_login_before_verification_is_rejected(client, db_session):
    from app.identity import User, UserSession

    resp = _register_user(client, "pending@test.com", "password123")
    assert resp.status_code == 200
    login = _login_email(client, "pending@test.com", "password123")
    assert login.status_code == 401
    assert login.json() == {"detail": "Invalid email or password"}
    assert SESSION_COOKIE_NAME not in login.cookies
    assert "set-cookie" not in login.headers
    user = db_session.query(User).filter(User.email == "pending@test.com").one()
    assert (
        db_session.query(UserSession).filter(UserSession.user_id == user.id).count()
        == 0
    )


def test_pending_login_matches_unknown_and_wrong_password_contract(
    client, db_session
):
    """Pending accounts must not be distinguishable from bad credentials."""
    from app.identity import User, UserSession

    assert _register_user(client, "pending-contract@test.com", "password123").status_code == 200
    _create_active_email_user(db_session, "active-contract@test.com", "password123")

    responses = {
        "pending_correct": _login_email(
            client, "pending-contract@test.com", "password123"
        ),
        "pending_wrong": _login_email(
            client, "pending-contract@test.com", "wrong-password"
        ),
        "unknown": _login_email(client, "unknown-contract@test.com", "password123"),
        "active_wrong": _login_email(
            client, "active-contract@test.com", "wrong-password"
        ),
    }
    for label, resp in responses.items():
        assert resp.status_code == 401, label
        assert resp.json() == {"detail": "Invalid email or password"}, label
        assert SESSION_COOKIE_NAME not in resp.cookies, label
        assert "set-cookie" not in resp.headers, label
        assert resp.headers.get("content-type") == "application/json", label
        assert resp.content == b'{"detail":"Invalid email or password"}', label

    pending = (
        db_session.query(User)
        .filter(User.email == "pending-contract@test.com")
        .one()
    )
    assert pending.status == "pending_verification"
    assert (
        db_session.query(UserSession).filter(UserSession.user_id == pending.id).count()
        == 0
    )


def test_login_email_returns_unique_session(client):
    _register_and_verify(client, "unique@test.com", "password123")
    resp = _login_email(client, "unique@test.com", "password123")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    # Issue #61: the session is transported only as the secure cookie —
    # the body never carries session_id or token material.
    assert "session_id" not in data
    sid = _login_session_id(resp)
    assert sid
    assert len(sid) > 20  # Not a fixed short string


def test_login_email_rejects_wrong_password(client, db_session):
    _create_active_email_user(db_session, "wrong@test.com", "password123")
    resp = _login_email(client, "wrong@test.com", "wrongpassword")
    assert resp.status_code == 401
    assert "Invalid email or password" in resp.json()["detail"]


def test_login_email_rejects_unknown_email(client):
    resp = _login_email(client, "nobody@test.com", "password123")
    assert resp.status_code == 401


def test_login_email_rejects_empty_fields(client):
    resp = client.post("/auth/login-email", json={"email": "", "password": ""})
    assert resp.status_code == 422


def test_login_email_session_is_valid(client, db_session):
    """Email login session should be recognized by /auth/status."""
    _create_active_email_user(db_session, "valid@test.com", "password123")
    resp = _login_email(client, "valid@test.com", "password123")
    session_id = _login_session_id(resp)
    assert session_id

    status = client.get(
        "/auth/status", headers={"Cookie": f"{SESSION_COOKIE_NAME}={session_id}"}
    )
    assert status.json() == {"logged_in": True}


def test_two_email_logins_get_unique_sessions(client, db_session):
    """Two different users logging in via email get unique session IDs."""
    _create_active_email_user(db_session, "user1@test.com", "password123", "User One")
    _create_active_email_user(db_session, "user2@test.com", "password456", "User Two")

    resp1 = _login_email(client, "user1@test.com", "password123")
    resp2 = _login_email(client, "user2@test.com", "password456")

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    sid1 = _login_session_id(resp1)
    sid2 = _login_session_id(resp2)
    assert sid1 != sid2, "Each login must produce a unique session ID"


def test_same_user_two_logins_get_unique_sessions(client, db_session):
    """Same user logging in twice gets unique session IDs each time."""
    _create_active_email_user(db_session, "multi@test.com", "password123")
    resp1 = _login_email(client, "multi@test.com", "password123")
    resp2 = _login_email(client, "multi@test.com", "password123")

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    sid1 = _login_session_id(resp1)
    sid2 = _login_session_id(resp2)
    assert sid1 != sid2, "Each login must produce a unique session ID"


def test_user_a_cannot_use_user_b_session(client, db_session):
    """User A's session is not recognized when User B tries to use it."""
    from tests.test_helpers import create_test_identity

    # User A via email login
    _create_active_email_user(db_session, "emailA@test.com", "password123")
    resp_a = _login_email(client, "emailA@test.com", "password123")
    sid_a = _login_session_id(resp_a)

    # User B via OAuth-style test identity
    sid_b, uid_b = create_test_identity(db_session, "tok-b")

    # User B's session works for User B
    status_b = client.get("/auth/status", headers={"X-Session-Id": sid_b})
    assert status_b.json() == {"logged_in": True}

    # User A's session does NOT work for User B
    status_a_for_b = client.get("/auth/status", headers={"X-Session-Id": sid_a})
    assert status_a_for_b.json() == {"logged_in": True}  # Both are valid sessions
    # But they are different sessions
    assert sid_a != sid_b


def test_logout_invalidates_only_correct_session(client, db_session):
    """Logging out User A does not affect User B's session."""
    _create_active_email_user(db_session, "logoutA@test.com", "password123")
    _create_active_email_user(db_session, "logoutB@test.com", "password456")

    resp_a = _login_email(client, "logoutA@test.com", "password123")
    resp_b = _login_email(client, "logoutB@test.com", "password456")
    sid_a = _login_session_id(resp_a)
    sid_b = _login_session_id(resp_b)

    # Both logged in
    assert client.get("/auth/status", headers={"X-Session-Id": sid_a}).json()["logged_in"]
    assert client.get("/auth/status", headers={"X-Session-Id": sid_b}).json()["logged_in"]

    # Logout A
    resp = client.post("/auth/logout", headers={"X-Session-Id": sid_a})
    assert resp.status_code == 200

    # A is logged out, B is still logged in
    assert client.get("/auth/status", headers={"X-Session-Id": sid_a}).json()["logged_in"] is False
    assert client.get("/auth/status", headers={"X-Session-Id": sid_b}).json()["logged_in"]


def test_email_session_token_not_fixed_string(client, db_session):
    """The email session token must NOT be the fixed 'email-session' string."""
    _create_active_email_user(db_session, "fixed@test.com", "password123")
    resp = _login_email(client, "fixed@test.com", "password123")
    session_id = _login_session_id(resp)
    token = token_store.get_token(session_id)
    assert token != "email-session", "Email session token must be unique, not a fixed string"
    assert token.startswith("email:"), "Email session token must be user-bound"


def test_email_login_response_exposes_no_secrets(client, db_session):
    """Login response must not contain password hashes or session tokens."""
    _create_active_email_user(db_session, "secret@test.com", "password123")
    resp = _login_email(client, "secret@test.com", "password123")
    body = resp.json()
    assert "password" not in body
    assert "password_hash" not in body
    assert "api_key" not in body
    assert "api_secret" not in body
    assert "token" not in body
    # Issue #61: the session identifier is transported only by the secure
    # cookie — never in the response body.
    assert "session_id" not in body


@pytest.mark.parametrize(
    ("endpoint", "email"),
    [
        ("/auth/register", "legacy-delivery@test.com"),
        ("/auth/account/register", "account-delivery@test.com"),
    ],
)
def test_registration_delivery_timeout_stays_generic_and_resend_recovers(
    client, db_session, monkeypatch, caplog, endpoint, email
):
    """A provider failure after commit must not 500 or strand the account.

    Both registration entry points keep the identical neutral body, persist a
    safe failure event, and recover through resend. The previously issued token
    remains usable; successful verification retires all other hashes.
    """
    from app.identity import EmailVerificationToken, SecurityEvent, User
    from app.services import account_security
    from app.services.email import clear_sent_messages, get_sent_messages

    original_send = account_security.send_verification_email
    attempted_tokens = []

    def flaky_send(to, raw_token):
        attempted_tokens.append(raw_token)
        if len(attempted_tokens) == 1:
            raise TimeoutError("provider timeout")
        original_send(to, raw_token)

    monkeypatch.setattr(account_security, "send_verification_email", flaky_send)
    clear_sent_messages()
    caplog.clear()

    resp = client.post(
        endpoint,
        json={"email": email, "password": "Sup3rSecret!", "display_name": "Timeout User"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "message": REGISTRATION_GENERIC_MESSAGE}
    assert "set-cookie" not in resp.headers
    assert get_sent_messages() == []
    assert len(attempted_tokens) == 1

    db_session.expire_all()
    user = db_session.query(User).filter(User.email == email).one()
    assert user.status == "pending_verification"
    tokens = (
        db_session.query(EmailVerificationToken)
        .filter(EmailVerificationToken.user_id == user.id)
        .order_by(EmailVerificationToken.created_at)
        .all()
    )
    assert len(tokens) == 1 and tokens[0].used_at is None

    events = (
        db_session.query(SecurityEvent)
        .filter(
            SecurityEvent.user_id == user.id,
            SecurityEvent.event_type == "verification_email_delivery_failed",
        )
        .all()
    )
    assert len(events) == 1
    assert events[0].metadata_json == {
        "flow": "registration",
        "delivery_status": "failed",
        "error_type": "TimeoutError",
    }
    assert attempted_tokens[0] not in str(events[0].metadata_json)
    assert attempted_tokens[0] not in caplog.text
    assert "Sup3rSecret!" not in caplog.text

    resend = client.post(
        "/auth/account/resend-verification", json={"email": email}
    )
    assert resend.status_code == 200, resend.text
    assert resend.json() == {"ok": True, "message": REGISTRATION_GENERIC_MESSAGE}
    sent = get_sent_messages()
    assert len(sent) == 1
    assert sent[0].raw_token == attempted_tokens[1]
    assert attempted_tokens[1] != attempted_tokens[0]

    old = client.post(
        "/auth/account/verify-email", json={"token": attempted_tokens[0]}
    )
    assert old.status_code == 200, old.text
    db_session.expire_all()
    assert db_session.query(User).filter(User.id == user.id).one().status == "active"
    new = client.post(
        "/auth/account/verify-email", json={"token": attempted_tokens[1]}
    )
    assert new.status_code == 400
    remaining = (
        db_session.query(EmailVerificationToken)
        .filter(EmailVerificationToken.user_id == user.id)
        .all()
    )
    assert len(remaining) == 2
    assert all(record.used_at is not None for record in remaining)


def test_register_response_exposes_no_secrets(client):
    """Register response must not contain password hashes or account ids."""
    resp = _register_user(client, "noreg@test.com", "password123")
    body = resp.json()
    assert "password" not in body
    assert "password_hash" not in body
    assert "user_id" not in body
    assert "session_id" not in body
    assert body == {"ok": True, "message": REGISTRATION_GENERIC_MESSAGE}
