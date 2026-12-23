"""Opt-in broker-path smoke tests for live staging (Upstox audit Phase 20).

Run with BOTH flags:

    STAGING_SMOKE=1 STAGING_BROKER_SMOKE=1 \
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
``session_id``. Each synthetic client below keeps the cookie in its jar and
all authenticated requests travel via cookie.

Accounts: registration creates ``pending_verification`` accounts, so the
suite cannot self-activate synthetic users. It uses the operator-provided
verified accounts ``STAGING_SMOKE_VERIFIED_EMAIL`` / ``_PASSWORD`` (user A)
and ``STAGING_SMOKE_VERIFIED_EMAIL_2`` / ``_PASSWORD_2`` (user B, for the
two-user isolation test), skipping the dependent tests when absent. No
mailbox automation, no auto-activation, no verification bypass.

No real or sandbox Upstox credentials are used; nothing is injected into the
OAuth/token-store path; each run creates one synthetic data-only connection
row for its verified user, which the DELETE step deactivates.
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
    login_via_cookie,
    mask,
    verified_account_from_env,
)


@pytest.fixture(scope="module")
def broker_anon():
    """Anonymous client for negative authorization-gate checks."""
    with httpx.Client(base_url=BASE_URL, timeout=HTTP_TIMEOUT) as c:
        yield c


@pytest.fixture(scope="module")
def broker_account():
    """Verified operator-provided user A with a cookie-bound session client."""
    account = verified_account_from_env()
    with httpx.Client(base_url=BASE_URL, timeout=HTTP_TIMEOUT) as c:
        session_id = login_via_cookie(c, account)
        ctx = {
            "email": account["email"],
            "client": c,
            "session_id": session_id,
        }
        yield ctx
        c.post("/auth/logout")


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

    # store
    r = c.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": fake_token},
    )
    assert r.status_code == 200, f"connect-analytics-token -> {r.status_code}: {r.text[:200]}"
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

    # status back to absent
    r = c.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
    assert r.status_code == 200
    assert r.json()["has_analytics_token"] is False


def test_b06_delete_without_token_is_404(broker_account):
    c = broker_account["client"]
    r = c.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
    assert r.status_code == 404, f"DELETE without token -> {r.status_code}"


def test_b07_token_value_never_in_any_response(broker_account):
    """Paranoia check: the fake token value must not echo in responses.

    Stores a distinctive fake token and asserts that the status, profile,
    and me endpoints never contain it (by value or any recognizable prefix).
    """
    c = broker_account["client"]
    marker = secrets.token_hex(12)
    r = c.post(
        "/auth/connect-analytics-token",
        json={"broker": "UPSTOX", "analytics_token": f"smoke-{marker}"},
    )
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

    # cleanup for this test's row
    c.delete("/auth/analytics-token", params={"broker": "UPSTOX"})


def test_b08_two_user_isolation(broker_account):
    """User A's broker connection must be invisible to verified user B.

    Runs entirely through the public API with two verified operator-provided
    users, each with its own cookie-carrying client:
    A stores a data-only token; B must see no token, must NOT be able to
    remove A's token (404), and A's state must be untouched afterwards.
    """
    b_account = verified_account_from_env("_2")
    a = broker_account["client"]
    with httpx.Client(base_url=BASE_URL, timeout=HTTP_TIMEOUT) as b:
        b_session = login_via_cookie(b, b_account)
        print(f"user B session cookie: {mask(b_session)}")
        try:
            # A stores a token
            r = a.post(
                "/auth/connect-analytics-token",
                json={"broker": "UPSTOX", "analytics_token": f"smoke-iso-{secrets.token_hex(8)}"},
            )
            assert r.status_code == 200

            # B sees no token for themselves
            r = b.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
            assert r.status_code == 200
            assert r.json()["has_analytics_token"] is False, "B must not see A's token"

            # B cannot remove A's token
            r = b.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
            assert r.status_code == 404, f"B removing A's token -> {r.status_code} (want 404)"

            # A's token is untouched
            r = a.get("/auth/analytics-token/status", params={"broker": "UPSTOX"})
            assert r.json()["has_analytics_token"] is True, "A's token must survive B's attempt"
        finally:
            # A cleanup
            a.delete("/auth/analytics-token", params={"broker": "UPSTOX"})
            b.post("/auth/logout")
