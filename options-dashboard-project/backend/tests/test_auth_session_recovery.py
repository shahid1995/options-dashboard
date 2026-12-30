"""Route-level regression tests for stale HttpOnly session-cookie recovery.

Finding B (PR #233): an invalid session cookie used to be rejected forever
without being expired, and logout returned 401 before deleting the cookie when
the token lookup returned None. Clearing localStorage could not remove the
HttpOnly cookie, so clicking Connect again resent the same rejected cookie.

These tests drive the real /auth/login and /auth/logout routes and assert:

* invalid sessions are still rejected (fail-closed, no adapter created);
* a stale cookie-supplied identifier is expired with the exact attributes the
  cookie was set with, breaking the OAuth retry loop;
* a header-supplied invalid identifier never clears the cookie;
* failures on a *valid* session (credential resolution, state creation,
  undecryptable-but-present broker token) never clear the cookie;
* logout works even when the token is already gone and only revokes the
  supplied session.
"""

from __future__ import annotations

from app.config import settings
from app.identity import get_active_session
from app.services import token_store

from tests._auth_login_harness import (  # noqa: F401  (fixtures)
    API_KEY_SECRET,
    API_SECRET_VALUE,
    INVALID_CIPHERTEXT,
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
    token_events,
)


# ---------------------------------------------------------------------------
# Stale cookie is rejected AND expired
# ---------------------------------------------------------------------------


def test_expired_session_cookie_is_rejected_and_cleared(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid, _ = make_session(db, user, expired=True)

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert_cookie_cleared(resp)


def test_revoked_session_cookie_is_rejected_and_cleared(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid, _ = make_session(db, user, revoked=True)

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert_cookie_cleared(resp)


def test_unknown_session_cookie_is_rejected_and_cleared(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock

    resp = client.get(
        "/auth/login", cookies={"session_id": "no-such-session"}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert_cookie_cleared(resp)


def test_no_session_cookie_is_anonymous_flow_and_sets_no_cookie(
    client, gateway_mock, db
):
    mock_gw, adapter = gateway_mock

    resp = client.get("/auth/login", follow_redirects=False)

    assert resp.status_code == 307
    state = extract_state(resp)
    mock_gw.create.assert_called_once_with("UPSTOX")
    adapter.get_authorization_url.assert_called_once_with(state)
    assert token_store.consume_oauth_state(state) == {
        "session_id": "",
        "broker": "UPSTOX",
    }
    assert_cookie_not_cleared(resp)


def test_broker_error_cleared_token_then_cookie_retry_recovery(
    client, gateway_mock, db, auth_logs
):
    """The reported loop: broker session error clears the token (chains
    call_upstox -> token_store.clear_token) but the durable session and cookie
    remain. Retrying /auth/login with that cookie is rejected AND expires the
    stale cookie, so a subsequent Connect reaches OAuth without manual cookie
    deletion."""
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    store_user_credentials(db, user)
    sid, _ = make_session(db, user, broker_bound=True)

    # Simulate the broker session error: token cleared in memory and DB, the
    # durable UserSession stays active, browser still holds the cookie.
    token_store.clear_token(sid)
    assert token_store.get_token(sid) is None
    assert get_active_session(db, sid) is not None

    rejected = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )
    assert_rejected(
        rejected, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert "auth.login.broker_token_missing" in auth_events(auth_logs)
    assert_cookie_cleared(rejected)
    assert TOKEN_SECRET not in rejected.headers["location"]
    assert INVALID_CIPHERTEXT not in auth_logs.text

    # Browser has applied the deletion: the next Connect request carries no
    # session cookie and reaches OAuth with an unbound (anonymous) state.
    follow_up = client.get("/auth/login", follow_redirects=False)
    assert follow_up.status_code == 307
    state = extract_state(follow_up)
    mock_gw.create.assert_called_once_with("UPSTOX")
    adapter.get_authorization_url.assert_called_once_with(state)
    assert token_store.consume_oauth_state(state)["session_id"] == ""


def test_cookie_jar_recovers_without_manual_cookie_deletion(
    client, gateway_mock, db
):
    """End-to-end cookie-jar recovery: after the rejected response expires the
    stale cookie, the next request from the same client no longer sends it."""
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    stale_sid, _ = make_session(db, user, revoked=True)
    # http.cookiejar keys host-only cookies for a dotless host ("testserver")
    # under "testserver.local".
    client.cookies.set("session_id", stale_sid, domain="testserver.local", path="/")

    first = client.get("/auth/login", follow_redirects=False)
    assert first.status_code == 307
    assert first.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error=session_invalid"
    )
    assert_cookie_cleared(first)

    second = client.get("/auth/login", follow_redirects=False)
    assert second.status_code == 307
    state = extract_state(second)
    mock_gw.create.assert_called_once_with("UPSTOX")
    adapter.get_authorization_url.assert_called_once_with(state)
    assert token_store.consume_oauth_state(state) == {
        "session_id": "",
        "broker": "UPSTOX",
    }


def test_recovery_then_login_with_fresh_session_is_bound_to_new_session(
    client, gateway_mock, db
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    stale_sid, _ = make_session(db, user, expired=True)

    stale = client.get(
        "/auth/login", cookies={"session_id": stale_sid}, follow_redirects=False
    )
    assert stale.headers["location"] == (
        f"{settings.FRONTEND_ORIGIN}?login_error=session_invalid"
    )
    assert_cookie_cleared(stale)

    fresh_sid, _ = make_session(db, user)
    ok = client.get(
        "/auth/login", headers={"X-Session-Id": fresh_sid}, follow_redirects=False
    )
    assert ok.status_code == 307
    state = extract_state(ok)
    assert token_store.consume_oauth_state(state) == {
        "session_id": fresh_sid,
        "broker": "UPSTOX",
    }
    assert_cookie_not_cleared(ok)


# ---------------------------------------------------------------------------
# Cookie safety: never clear on unrelated / operational failures
# ---------------------------------------------------------------------------


def test_invalid_header_with_valid_cookie_does_not_clear_cookie(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid, _ = make_session(db, user)

    resp = client.get(
        "/auth/login",
        headers={"X-Session-Id": "bogus-header-session"},
        cookies={"session_id": sid},
        follow_redirects=False,
    )

    # Header takes precedence: the request is rejected, but the valid cookie is
    # untouched.
    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert_cookie_not_cleared(resp)

    # The same cookie alone still authenticates and binds OAuth state.
    ok = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )
    assert ok.status_code == 307
    state = extract_state(ok)
    assert token_store.consume_oauth_state(state) == {
        "session_id": sid,
        "broker": "UPSTOX",
    }
    assert INVALID_CIPHERTEXT not in auth_logs.text


def test_valid_session_credential_resolution_failure_does_not_clear_cookie(
    client, gateway_mock, db, auth_logs
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    make_connection(db, user, api_key_ciphertext=INVALID_CIPHERTEXT)
    sid, _ = make_session(db, user)

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp,
        mock_gw,
        adapter,
        expected_code="credential_resolution_failed",
        caplog=auth_logs,
    )
    assert "auth.login.credential_resolution_failed" in auth_events(auth_logs)
    assert_cookie_not_cleared(resp)
    assert INVALID_CIPHERTEXT not in auth_logs.text

    # The durable session is still valid and the platform session still works.
    assert get_active_session(db, sid) is not None
    assert client.get(
        "/auth/status", headers={"X-Session-Id": sid}
    ).json() == {"logged_in": True}


def test_valid_session_state_creation_failure_does_not_clear_cookie(
    client, gateway_mock, db, auth_logs, monkeypatch
):
    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid, _ = make_session(db, user)

    def exploding_state(*_args, **_kwargs):
        raise RuntimeError("state secret " + TOKEN_SECRET)

    monkeypatch.setattr(token_store, "create_oauth_state", exploding_state)

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="login_unavailable", caplog=auth_logs
    )
    assert_cookie_not_cleared(resp)
    assert TOKEN_SECRET not in auth_logs.text
    # Session remains usable after the transient failure.
    assert get_active_session(db, sid) is not None


def test_valid_broker_session_with_undecryptable_token_keeps_cookie(
    client, gateway_mock, db, auth_logs
):
    from app.identity import BrokerToken, hash_session_id as _hash

    mock_gw, adapter = gateway_mock
    user = make_user(db)
    sid, _ = make_session(db, user, broker_bound=True)
    row = (
        db.query(BrokerToken)
        .filter(BrokerToken.session_hash == _hash(sid))
        .one()
    )
    valid_ciphertext = row.broker_token_encrypted
    # Well-formed but tampered ciphertext -> InvalidToken on decrypt.
    tampered = valid_ciphertext[:-2] + ("AA" if valid_ciphertext[-2:] != "AA" else "BB")
    row.broker_token_encrypted = tampered
    db.commit()
    token_store._sessions.clear()  # cold cache: DB fallback must try to decrypt

    resp = client.get(
        "/auth/login", cookies={"session_id": sid}, follow_redirects=False
    )

    assert_rejected(
        resp, mock_gw, adapter, expected_code="session_invalid", caplog=auth_logs
    )
    assert "auth.login.broker_credentials_unreadable" in auth_events(auth_logs)
    assert "auth.token.decrypt_invalid" in token_events(auth_logs)
    # Present-but-unusable credentials are an operational failure on a valid
    # durable session: the cookie is not cleared, and no ciphertext leaks.
    assert_cookie_not_cleared(resp)
    assert valid_ciphertext not in auth_logs.text
    assert tampered not in auth_logs.text


# ---------------------------------------------------------------------------
# Logout recovery
# ---------------------------------------------------------------------------


def test_logout_with_expired_in_memory_token_clears_cookie_and_revokes(
    client, db, TestSession
):
    user = make_user(db)
    sid, _ = make_session(db, user)
    token_store._sessions[sid]["created_at"] -= token_store._SESSION_TTL_SECONDS + 60
    assert token_store.get_token(sid) is None

    resp = client.post("/auth/logout", cookies={"session_id": sid})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert_cookie_cleared(resp)
    db.expire_all()
    with TestSession() as verify:
        assert get_active_session(verify, sid) is None


def test_logout_with_missing_in_memory_token_clears_cookie_and_revokes(
    client, db, TestSession
):
    user = make_user(db)
    sid, _ = make_session(db, user)
    token_store._sessions.pop(sid, None)  # token lost (restart/clear); no DB token
    assert token_store.get_token(sid) is None

    resp = client.post("/auth/logout", cookies={"session_id": sid})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert_cookie_cleared(resp)
    db.expire_all()
    with TestSession() as verify:
        assert get_active_session(verify, sid) is None


def test_logout_with_unknown_session_returns_200_and_clears_cookie(client):
    resp = client.post("/auth/logout", cookies={"session_id": "unknown-session"})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert_cookie_cleared(resp)


def test_logout_only_revokes_the_supplied_cookie_session(client, db, TestSession):
    user_a = make_user(db, "logout-a")
    user_b = make_user(db, "logout-b")
    sid_a, _ = make_session(db, user_a, token="tok-user-a")
    sid_b, _ = make_session(db, user_b, token="tok-user-b")

    resp = client.post("/auth/logout", cookies={"session_id": sid_a})
    assert resp.status_code == 200
    assert_cookie_cleared(resp)

    db.expire_all()
    with TestSession() as verify:
        assert get_active_session(verify, sid_a) is None
        assert get_active_session(verify, sid_b) is not None
    assert token_store.get_token(sid_b) == "tok-user-b"


def test_logout_without_any_session_id_still_401(client):
    resp = client.post("/auth/logout")

    assert resp.status_code == 401
    assert_cookie_not_cleared(resp)
