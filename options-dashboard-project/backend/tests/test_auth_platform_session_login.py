"""Route-level regression tests for session-type-aware /auth/login.

Finding C (PR #233): email and Google sessions are platform-only (durable
UserSession, active User, no broker_connection_id, no BrokerToken row). After
a restart the in-memory token is gone and the token-store DB fallback returns
None, which used to make /auth/login reject a still-valid platform session.

The policy under test:

* valid platform-only session (warm or cold cache) -> allowed, state stays
  session-bound, existing BYOB credential rules apply;
* valid broker-bound session (broker_connection_id or BrokerToken row) ->
  requires a usable broker token; missing vs present-but-unusable are distinct
  logged rejections;
* revoked / expired / missing durable session, or inactive account -> rejected,
  never downgraded to anonymous or shared credentials.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.identity import (
    BrokerConnection,
    BrokerToken,
    UserSession,
    create_session_record,
    hash_session_id,
    revoke_session,
)
from app.services import token_store

from tests._auth_login_harness import (  # noqa: F401  (fixtures)
    API_KEY_SECRET,
    API_SECRET_VALUE,
    REDIRECT_URI_VALUE,
    TOKEN_SECRET,
    TestSession,
    assert_cookie_cleared,
    assert_cookie_not_cleared,
    assert_rejected,
    auth_events,
    auth_logs,
    client,
    db,
    engine,
    extract_state,
    gateway_mock,
    make_connection,
    make_session,
    make_user,
    set_cookie_headers,
    store_user_credentials,
)


def _go_cold():
    """Simulate a backend restart: in-memory token cache is empty."""
    token_store._sessions.clear()


def _make_platform_login(db, *, identity_source="email"):
    user = make_user(db, identity_source=identity_source)
    marker = (
        f"email:{user.id}:platform-secret-marker"
        if identity_source == "email"
        else f"google:{user.id}:platform-secret-marker"
    )
    sid, _ = make_session(db, user, token=marker, broker_bound=False)
    return user, sid


# ---------------------------------------------------------------------------
# Valid platform-only sessions stay valid after restart
# ---------------------------------------------------------------------------


def test_email_platform_session_cold_cache_can_initiate_oauth(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    _user, sid = _make_platform_login(db, identity_source="email")
    _go_cold()
    assert token_store.get_token(sid) is None  # no in-memory or DB broker token

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert resp.status_code == 307
    state = extract_state(resp)
    mock_gw.create.assert_called_once_with("UPSTOX")
    adapter.get_authorization_url.assert_called_once_with(state)
    assert token_store.consume_oauth_state(state) == {
        "session_id": sid,
        "broker": "UPSTOX",
    }
    assert_cookie_not_cleared(resp)
    assert "platform-secret-marker" not in auth_logs.text
    assert "platform-secret-marker" not in resp.headers["location"]


def test_google_platform_session_cold_cache_can_initiate_oauth(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    _user, sid = _make_platform_login(db, identity_source="google")
    _go_cold()

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert resp.status_code == 307
    state = extract_state(resp)
    mock_gw.create.assert_called_once_with("UPSTOX")
    assert token_store.consume_oauth_state(state) == {
        "session_id": sid,
        "broker": "UPSTOX",
    }
    assert_cookie_not_cleared(resp)
    assert "platform-secret-marker" not in auth_logs.text


def test_platform_session_cold_cache_can_connect_broker_credentials(client, db):
    """CurrentUser-based broker-connect still works for a cold platform session."""
    _user, sid = _make_platform_login(db, identity_source="google")
    _go_cold()

    resp = client.post(
        "/auth/connect",
        headers={"X-Session-Id": sid},
        json={
            "broker": "UPSTOX",
            "api_key": "user-new-api-key",
            "api_secret": "user-new-api-secret",
        },
    )

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["broker"] == "UPSTOX"
    conn = db.query(BrokerConnection).filter(BrokerConnection.id == resp.json()["connection_id"]).one()
    assert conn.broker_api_key_encrypted
    assert "user-new-api-key" not in conn.broker_api_key_encrypted


def test_platform_session_cold_with_stored_byob_credentials_uses_them(
    client, gateway_mock, db
):
    mock_gw, _adapter = gateway_mock
    user, sid = _make_platform_login(db, identity_source="email")
    store_user_credentials(db, user)
    _go_cold()

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert resp.status_code == 307
    state = extract_state(resp)
    mock_gw.create.assert_called_once_with(
        "UPSTOX",
        api_key=API_KEY_SECRET,
        api_secret=API_SECRET_VALUE,
        redirect_uri=REDIRECT_URI_VALUE,
    )
    assert token_store.consume_oauth_state(state) == {
        "session_id": sid,
        "broker": "UPSTOX",
    }


def test_platform_session_rejected_after_revocation_cold(client, gateway_mock, db, auth_logs):
    mock_gw, adapter = gateway_mock
    _user, sid = _make_platform_login(db)
    _go_cold()

    revoke_session(db, sid)
    db.commit()

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert_cookie_cleared(resp)


def test_platform_session_rejected_after_expiry_cold(client, gateway_mock, db, auth_logs):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid = token_store.set_token("email:marker", persist_to_db=False)
    create_session_record(db, user.id, sid)
    record = (
        db.query(UserSession)
        .filter_by(session_hash=hash_session_id(sid))
        .one()
    )
    record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    _go_cold()

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert_cookie_not_cleared(resp)


def test_platform_session_rejected_when_account_suspended(client, gateway_mock, db, auth_logs):
    mock_gw, adapter = gateway_mock
    user, sid = _make_platform_login(db)
    user.status = "suspended"
    db.commit()
    _go_cold()

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert "auth.login.account_inactive" in auth_events(auth_logs)
    assert_cookie_not_cleared(resp)


def test_platform_like_id_without_durable_session_is_rejected_cold(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    _go_cold()

    resp = client.get(
        "/auth/login",
        headers={"X-Session-Id": "platform-looking-but-unknown"},
        follow_redirects=False,
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )


# ---------------------------------------------------------------------------
# Genuine broker sessions still enforce broker-token requirements
# ---------------------------------------------------------------------------


def test_broker_bound_session_cold_valid_token_succeeds(client, gateway_mock, db):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    store_user_credentials(db, user)
    sid, _ = make_session(db, user, broker_bound=True)
    _go_cold()

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert resp.status_code == 307
    state = extract_state(resp)
    mock_gw.create.assert_called_once_with(
        "UPSTOX",
        api_key=API_KEY_SECRET,
        api_secret=API_SECRET_VALUE,
        redirect_uri=REDIRECT_URI_VALUE,
    )
    assert token_store.consume_oauth_state(state) == {
        "session_id": sid,
        "broker": "UPSTOX",
    }


def test_broker_bound_session_missing_token_is_rejected_not_downgraded(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    store_user_credentials(db, user)
    conn = make_connection(db, user, broker_account_id="acct-missing-token", status="connected")
    # Broker-bound durable session (broker_connection_id set) but no BrokerToken.
    sid = token_store.set_token(TOKEN_SECRET, connection_id=conn.id, persist_to_db=False)
    create_session_record(db, user.id, sid, broker_connection_id=conn.id)
    db.commit()
    _go_cold()

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert "auth.login.broker_token_missing" in auth_events(auth_logs)
    assert "auth.login.broker_credentials_unreadable" not in auth_events(auth_logs)
    assert_cookie_not_cleared(resp)
    # No shared/platform credential fallback happened.
    mock_gw.create.assert_not_called()


def test_broker_token_row_without_connection_id_is_still_broker_bound(
    client, gateway_mock, db, auth_logs
):
    """A session record without broker_connection_id but with a BrokerToken
    row must not be downgraded to platform-only."""
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid, _ = make_session(db, user, broker_bound=True)  # session row has connection_id
    # Force the platform-looking session record (no connection_id) while the
    # BrokerToken row for this session remains in the DB.
    record = (
        db.query(UserSession)
        .filter(UserSession.session_hash == hash_session_id(sid))
        .one()
    )
    record.broker_connection_id = None
    db.commit()
    # Make the durable token unusable so a platform-only classification would
    # wrongly let the request through.
    row = db.query(BrokerToken).filter(BrokerToken.session_hash == hash_session_id(sid)).one()
    row.broker_token_encrypted = "not-a-fernet-token"
    db.commit()
    _go_cold()

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert "auth.login.broker_credentials_unreadable" in auth_events(auth_logs)
    assert "auth.login.broker_token_missing" not in auth_events(auth_logs)
    assert_cookie_not_cleared(resp)


def test_broker_bound_expired_in_memory_token_keeps_cookie_and_rejects(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    store_user_credentials(db, user)
    sid, _ = make_session(db, user, broker_bound=True)
    # Age the in-memory cache entry only. Do NOT call get_token() first: that
    # would evict the expired entry and the next lookup would legitimately
    # recover the still-valid durable token from the DB.
    token_store._sessions[sid]["created_at"] -= token_store._SESSION_TTL_SECONDS + 60

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert "auth.login.broker_credentials_unreadable" in auth_events(auth_logs)
    assert_cookie_not_cleared(resp)


def test_platform_session_without_any_credentials_is_not_given_shared_creds(
    client, gateway_mock, db
):
    """BYOB: genuinely absent per-user credentials fall back to the adapter
    WITHOUT platform API key/secret, and state stays session-bound."""
    mock_gw, adapter = gateway_mock
    _user, sid = _make_platform_login(db)
    _go_cold()

    resp = client.get(
        "/auth/login", headers={"X-Session-Id": sid}, follow_redirects=False
    )

    assert resp.status_code == 307
    mock_gw.create.assert_called_once_with("UPSTOX")
    state = extract_state(resp)
    assert token_store.consume_oauth_state(state) == {
        "session_id": sid,
        "broker": "UPSTOX",
    }
