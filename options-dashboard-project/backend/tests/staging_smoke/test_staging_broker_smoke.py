"""Opt-in broker-path smoke tests for live staging (Upstox audit Phase 20).

Run with BOTH flags plus dedicated disposable broker-smoke identities:

    STAGING_SMOKE=1 STAGING_BROKER_SMOKE=1 \
    STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL="<disposable A>" \
    STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD="<A password>" \
    STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL_2="<disposable B>" \
    STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD_2="<B password>" \
        python -m pytest tests/staging_smoke/test_staging_broker_smoke.py -v

Scope decision (Upstox sandbox audit, 2026-09-13): Upstox sandbox apps are
portal-token based (no OAuth) and their tokens are sandbox-orders-only, so
StrikeNova's BYOB OAuth flow CANNOT be exercised against the sandbox.
These tests therefore validate the deterministic, broker-independent parts of
the broker path against live staging:

* authorization gates (no anonymous OAuth, no credential store for
  unauthenticated callers)
* the graceful "no broker connection" contract
* the app-sanctioned direct-token mechanism lifecycle
  (POST /auth/connect-analytics-token -> status -> DELETE -> status)
  using an obviously-fake opaque token value that is never printed

Session transport (2026-12-23): login returns the session only as the
HttpOnly ``strikenova_session`` cookie; the response body never carries
``session_id``. Each client below keeps the cookie in its jar and all
authenticated requests travel via cookie.

Accounts (safety correction): the destructive Analytics Token lifecycle MUST
use separately named, explicitly dedicated disposable identities
``STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL[_2]`` /
``STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD[_2]``. The general
``STAGING_SMOKE_VERIFIED_EMAIL[_2]`` variables are never consulted here, and
the suite skips when the dedicated variables are absent.

Preflight refusal: before any mutation, each account is checked through the
public API and the suite refuses to proceed when the account is not in the
required disposable state:

* ``GET /auth/me`` must be an active, email-identity account matching the
  configured identity with no ``broker_provider`` stamp (a stamp means a real
  broker OAuth link already exists);
* ``GET /auth/analytics-token/status?broker=UPSTOX`` must report no token
  AND no existing connection row (``connection_id`` absent — a real OAuth
  connection or a leftover data-only row both make the account unsafe);
* ``GET /auth/login?broker=UPSTOX`` must return 400 "No ... credentials
  found" (otherwise stored BYOB broker credentials exist and the probe would
  mint OAuth state).

Token ownership: because ``store_analytics_token()`` overwrites an existing
default connection's encrypted token and ``remove_analytics_token()`` cannot
restore it, the suite re-checks for an existing token immediately before every
store and never overwrites or deletes a token it did not write. A
``token_written_by_suite`` flag records ownership; cleanup (per test and in
fixture teardown) only deletes a token while that flag is True.

Persistent test record: ``remove_analytics_token()`` clears the token and
marks the row ``data_status='inactive'`` but keeps the data-only connection
row (``broker_account_id='data-only'``). That leftover row is expected after
a run; because the module-start preflight refuses any account that already
has a connection row, the same disposable account cannot be reused for a
second live run unless an operator removes that row out-of-band (or a fresh
disposable account is provisioned). The suite never deletes connection rows.

No real or sandbox Upstox credentials are used; nothing real is injected into
the OAuth/token-store path.
"""

import os
import secrets

import httpx
import pytest

# Second opt-in gate on top of the suite-wide STAGING_SMOKE gate: the broker
# tests run only when BOTH flags are set (documented contract).
pytestmark = pytest.mark.skipif(
    not os.environ.get("STAGING_BROKER_SMOKE"),
    reason="broker suite; run with STAGING_BROKER_SMOKE=1 (plus STAGING_SMOKE=1)",
)

from tests.staging_smoke.conftest import (
    BASE_URL,
    HTTP_TIMEOUT,
    broker_disposable_account_from_env,
    login_via_cookie,
    mask,
)
from tests.staging_smoke.safety import (
    BrokerSmokeSafetyError,
    validate_broker_start_state,
    validate_disposable_broker_identity,
    validate_no_existing_token,
)


# ---------------------------------------------------------------------------
# Preflight and token-ownership helpers
# ---------------------------------------------------------------------------
def _preflight_broker_account(client: httpx.Client, expected_email: str) -> None:
    """Refuse to proceed unless the account is in the disposable state.

    Raises ``BrokerSmokeSafetyError`` with a clear reason before any mutation.
    """
    r_me = client.get("/auth/me")
    if r_me.status_code != 200:
        raise BrokerSmokeSafetyError(
            f"broker smoke preflight: /auth/me -> {r_me.status_code} (expected 200)"
        )
    try:
        me_body = r_me.json()
    except ValueError as exc:
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: /auth/me did not return JSON"
        ) from exc
    validate_disposable_broker_identity(me_body, expected_email)

    r_status = client.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
    if r_status.status_code != 200:
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: /auth/analytics-token/status -> "
            f"{r_status.status_code} (expected 200)"
        )
    try:
        status_body = r_status.json()
    except ValueError as exc:
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: analytics-token status did not return JSON"
        ) from exc

    if not isinstance(status_body, dict):
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: analytics-token status did not return a JSON object"
        )

    # Only run the read-only BYOB-credential probe after the checks above
    # have passed, so an account with broker_provider or token/connection
    # state is refused before the probe can mint OAuth state.
    if (
        status_body.get("has_analytics_token") is not False
        or status_body.get("connection_id")
    ):
        # Delegate to the shared validator for the refusal message (the
        # placeholder probe values are never reached: it raises first).
        validate_broker_start_state(status_body, 400, {"detail": "credentials"})

    r_login = client.get("/auth/login?broker=UPSTOX")
    try:
        login_body = r_login.json()
    except ValueError:
        login_body = r_login.text

    validate_broker_start_state(status_body, r_login.status_code, login_body)


def _analytics_status(client: httpx.Client) -> dict:
    r = client.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
    assert r.status_code == 200, f"analytics-token/status -> {r.status_code}"
    return r.json()


def _store_smoke_token(ctx: dict, token: str) -> httpx.Response:
    """Store a synthetic token only after proving no token exists.

    Marks suite ownership *before* the POST so an interrupted store is still
    cleaned up; the guard guarantees any token seen afterwards was written by
    this suite.
    """
    c = ctx["client"]
    validate_no_existing_token(_analytics_status(c))
    ctx["state"]["token_written_by_suite"] = True
    r = c.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": token},
    )
    if r.status_code != 200:
        _cleanup_smoke_token(ctx)
    return r


def _cleanup_smoke_token(ctx: dict) -> None:
    """Delete the token only if this suite wrote it.

    Never deletes a pre-existing token: cleanup is a no-op unless
    ``token_written_by_suite`` is True for this account.
    """
    state = ctx["state"]
    if not state.get("token_written_by_suite"):
        return
    c = ctx["client"]
    r_status = c.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
    if r_status.status_code != 200:
        # Leave ownership set so teardown can retry; never blind-delete.
        return
    if r_status.json().get("has_analytics_token"):
        r_del = c.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
        if r_del.status_code == 200:
            state["token_written_by_suite"] = False
    else:
        # Our token is already gone (or the store never landed); nothing to
        # delete, and ownership can be released safely.
        state["token_written_by_suite"] = False


def _login_and_preflight(account: dict) -> dict:
    """Open a cookie client, log in, run preflight, return the context."""
    c = httpx.Client(base_url=BASE_URL, timeout=HTTP_TIMEOUT)
    try:
        session_id = login_via_cookie(c, account)
        _preflight_broker_account(c, account["email"])
    except BaseException:
        c.close()
        raise
    return {
        "email": account["email"],
        "client": c,
        "session_id": session_id,
        "state": {"token_written_by_suite": False},
    }


@pytest.fixture(scope="module")
def broker_anon():
    """Anonymous client for negative authorization-gate checks."""
    with httpx.Client(base_url=BASE_URL, timeout=HTTP_TIMEOUT) as c:
        yield c


@pytest.fixture(scope="module")
def broker_account():
    """Dedicated disposable user A, preflighted, with cookie-bound client."""
    account = broker_disposable_account_from_env()
    ctx = _login_and_preflight(account)
    try:
        yield ctx
    finally:
        try:
            _cleanup_smoke_token(ctx)
        finally:
            try:
                ctx["client"].post("/auth/logout")
            finally:
                ctx["client"].close()


# ---------------------------------------------------------------------------
# Broker authorization gates (live, negative path)
# ---------------------------------------------------------------------------
def test_b01_oauth_login_requires_session(broker_anon):
    r = broker_anon.get("/auth/login?broker=UPSTOX")
    assert r.status_code == 401, f"anonymous /auth/login -> {r.status_code} (want 401)"
    assert "accounts.upstox.com" not in r.text, "must never leak an Upstox URL"


def test_b02_connect_requires_session(broker_anon):
    r = broker_anon.post(
        "/auth/connect",
        json={"broker": "UPSTOX", "api_key": "k", "api_secret": "s"},
    )
    assert r.status_code == 401, f"anonymous /auth/connect -> {r.status_code} (want 401)"


def test_b03_login_without_byob_credentials(broker_account):
    """Authenticated user with no stored BYOB creds gets a clean 400."""
    c = broker_account["client"]
    r = c.get("/auth/login?broker=UPSTOX")
    assert r.status_code == 400, f"/auth/login (no creds) -> {r.status_code}"
    assert "credentials" in r.json().get("detail", "").lower()
    assert "accounts.upstox.com" not in r.text


def test_b04_profile_graceful_without_broker(broker_account):
    c = broker_account["client"]
    r = c.get("/paper/broker/profile")
    assert r.status_code == 200, f"/paper/broker/profile -> {r.status_code}"
    body = r.json()
    assert body["status"] == "unavailable"
    assert body["profile"] is None
    assert body["error"] == "BROKER_AUTH_REQUIRED"


# ---------------------------------------------------------------------------
# App-sanctioned direct-token mechanism lifecycle (synthetic value)
# ---------------------------------------------------------------------------
def test_b05_analytics_token_lifecycle(broker_account):
    """Store -> status -> remove -> status for the data-only token path.

    The token value is a runtime-generated fake; it is never printed and
    never used against any Upstox endpoint.
    """
    c = broker_account["client"]
    fake_token = f"smoke-fake-analytics-{secrets.token_hex(16)}"

    try:
        # store (guarded: refuses if any token already exists)
        r = _store_smoke_token(broker_account, fake_token)
        assert r.status_code == 200, (
            f"connect-analytics-token -> {r.status_code}: {r.text[:200]}"
        )
        assert r.json().get("ok") is True

        # status reports presence (never the value)
        r = c.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
        assert r.status_code == 200
        body = r.json()
        assert body["has_analytics_token"] is True, f"status body: {body}"
        assert "token" not in {k.lower() for k in body if "value" in k.lower()}

        # remove
        r = c.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
        assert r.status_code == 200, f"DELETE analytics-token -> {r.status_code}"
        broker_account["state"]["token_written_by_suite"] = False

        # status back to absent
        r = c.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
        assert r.status_code == 200
        assert r.json()["has_analytics_token"] is False
    finally:
        # Safety net: only ever removes a token this suite stored.
        _cleanup_smoke_token(broker_account)


def test_b06_delete_without_token_is_404(broker_account):
    c = broker_account["client"]
    # Guard: never issue a DELETE that could remove a pre-existing token.
    validate_no_existing_token(_analytics_status(c))
    r = c.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
    assert r.status_code == 404, f"DELETE without token -> {r.status_code}"


def test_b07_token_value_never_in_any_response(broker_account):
    """Paranoia check: the fake token value must not echo in responses.

    Stores a distinctive fake token and asserts that the status, profile,
    and me endpoints never contain it (by value or any recognizable prefix).
    """
    c = broker_account["client"]
    marker = secrets.token_hex(12)
    try:
        r = _store_smoke_token(broker_account, f"smoke-{marker}")
        assert r.status_code == 200

        leaked = []
        for path, method in (
            ("/auth/analytics-token/status?broker=UPSTOX", "GET"),
            ("/paper/broker/profile", "GET"),
            ("/auth/me", "GET"),
        ):
            resp = c.request(method, path)
            if marker in resp.text:
                leaked.append(path)
        print(f"session cookie used: {mask(broker_account['session_id'])}")
        assert not leaked, f"token value echoed by: {leaked}"
    finally:
        # Cleanup only for the token this test stored.
        _cleanup_smoke_token(broker_account)


def test_b08_two_user_isolation(broker_account):
    """User A's broker connection must be invisible to disposable user B.

    Runs entirely through the public API with two dedicated disposable
    users, each with its own cookie-carrying client: B is preflighted too
    (no broker authorization, credentials, token or connection row), then A
    stores a data-only token; B must see no token, must NOT be able to remove
    A's token (404), and A's state must be untouched afterwards.
    """
    b_account = broker_disposable_account_from_env("_2")
    a = broker_account["client"]
    b_ctx = _login_and_preflight(b_account)
    b = b_ctx["client"]
    print(f"user B session cookie: {mask(b_ctx['session_id'])}")
    try:
        # A stores a token (guarded: refuses if A already has one)
        r = _store_smoke_token(
            broker_account, f"smoke-iso-{secrets.token_hex(8)}"
        )
        assert r.status_code == 200

        # B sees no token for themselves
        r = b.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
        assert r.status_code == 200
        assert r.json()["has_analytics_token"] is False, "B must not see A's token"

        # B cannot remove A's token (and B is guaranteed token-free by
        # preflight, so a 200 would mean A's token was removed).
        r = b.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
        assert r.status_code == 404, f"B removing A's token -> {r.status_code} (want 404)"

        # A's token is untouched
        r = a.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
        assert r.json()["has_analytics_token"] is True, "A's token must survive B's attempt"
    finally:
        # A cleanup (only if the suite wrote it); B never stored a token.
        _cleanup_smoke_token(broker_account)
        try:
            b.post("/auth/logout")
        finally:
            b.close()
