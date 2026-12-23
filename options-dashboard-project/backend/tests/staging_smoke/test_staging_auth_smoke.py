"""Live staging auth/session/CRDB-path smoke tests (Staging Tasks 1-10, 12).

Every request goes to the deployed Render staging service.

Contract notes (2026-12-23):
* Registration (``POST /auth/register``) creates a ``pending_verification``
  account and returns a generic body with no ``user_id`` and no session.
  Login before verification is rejected with the same generic 401 as bad credentials. Tests 03/03b call the live
  registration endpoint, which invokes the configured email provider and
  creates a persistent pending account, so they run ONLY against an
  explicitly authorised operator mailbox or controlled capture sink from
  ``STAGING_SMOKE_REGISTRATION_RECIPIENT``. Never use fabricated addresses
  (``example.com`` and friends are refused by the guard); when the variable
  is absent these tests skip. Local integration tests using the deterministic
  in-memory sender remain the primary registration/verification evidence.
* Tests 03/03b use the same authorised recipient: register, duplicate
  register, and login-before-verification. The recipient must be a dedicated
  staging-only address that is not verified to an active account (a pending
  account gets the same generic 401 as bad credentials and no session).
* The ONLY browser session transport is the HttpOnly ``strikenova_session``
  cookie (Issue #61). Login response bodies never contain ``session_id``;
  this suite asserts that and carries the session via the client cookie jar.
* Session-lifecycle tests (04-09) need a verified account. They use the
  operator-provided ``STAGING_SMOKE_VERIFIED_EMAIL`` /
  ``STAGING_SMOKE_VERIFIED_PASSWORD`` pair (verification completed through
  the real emailed link) and skip when it is absent. No mailbox automation
  or auto-activation loophole exists.
* Session IDs are masked in all output.
"""

import secrets

import httpx
import pytest

from tests.staging_smoke.conftest import (
    BASE_URL,
    FRONTEND_URL,
    HTTP_TIMEOUT,
    SESSION_COOKIE_NAME,
    UNRELATED_ORIGIN,
    login_via_cookie,
    mask,
    registration_account_from_env,
    verified_account_from_env,
)

GENERIC_REGISTRATION_BODY = {
    "ok": True,
    "message": (
        "If this address needs verification, check your inbox for a "
        "verification link. You can request a new link if it does not arrive."
    ),
}


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=HTTP_TIMEOUT)


# ---------------------------------------------------------------------------
# Tests 1-2: health / readiness
# ---------------------------------------------------------------------------
def test_01_health():
    with _client() as c:
        r = c.get("/health")
    assert r.status_code == 200, f"/health -> {r.status_code}: {r.text[:200]}"
    body = r.json()
    assert body.get("status") == "ok", f"/health body: {body}"


def test_02_readiness():
    with _client() as c:
        r = c.get("/readiness")
    assert r.status_code == 200, f"/readiness -> {r.status_code}: {r.text[:200]}"
    body = r.json()
    checks = body.get("checks") or {}
    assert checks.get("database") == "ok", f"readiness checks: {checks}"
    assert checks.get("token_store") == "ok", f"readiness checks: {checks}"


# ---------------------------------------------------------------------------
# Tests 3-9: registration contract + full auth lifecycle against the live stack
# ---------------------------------------------------------------------------
@pytest.fixture()
def registration_account():
    """Explicitly authorised registration recipient, or skip.

    The recipient (``STAGING_SMOKE_REGISTRATION_RECIPIENT``) is a real
    mailbox or controlled capture sink; the password is generated at runtime
    and lives only in test memory. Fabricated addresses are refused.
    """
    return registration_account_from_env()


@pytest.fixture()
def verified_account():
    """Operator-provided verified account, or skip (see conftest)."""
    return verified_account_from_env()


def _register(c: httpx.Client, account: dict) -> httpx.Response:
    return c.post(
        "/auth/register",
        json={
            "email": account["email"],
            "password": account["password"],
            "display_name": "Staging Smoke",
        },
    )


def _login(c: httpx.Client, account: dict) -> httpx.Response:
    return c.post(
        "/auth/login-email",
        json={"email": account["email"], "password": account["password"]},
    )


def test_03_register_returns_generic_pending_response(registration_account):
    account = registration_account
    with _client() as c:
        r = _register(c, account)
        assert r.status_code == 200, f"register -> {r.status_code}: {r.text[:200]}"
        body = r.json()
        assert body == GENERIC_REGISTRATION_BODY, f"register body: {body}"
        assert "user_id" not in body
        assert "session_id" not in body
        assert SESSION_COOKIE_NAME not in r.cookies, (
            "registration must not issue a session before email verification"
        )

        # Registering the same address again is indistinguishable: identical
        # generic body, no session, no identifier.
        dup = _register(c, account)
        assert dup.status_code == 200, f"duplicate register -> {dup.status_code}"
        assert dup.json() == body, "new vs existing registration must be indistinguishable"
        assert SESSION_COOKIE_NAME not in dup.cookies


def test_03b_login_before_verification_is_rejected(registration_account):
    account = registration_account
    with _client() as c:
        assert _register(c, account).status_code == 200
        r = _login(c, account)
        assert r.status_code == 401, (
            f"unverified login -> {r.status_code} (want 401): {r.text[:200]}"
        )
        assert r.json() == {"detail": "Invalid email or password"}
        assert "session_id" not in r.json()
        assert SESSION_COOKIE_NAME not in r.cookies, (
            "a rejected unverified login must not set a session cookie"
        )


def test_04_login_sets_secure_cookie(verified_account):
    with _client() as c:
        session_id = login_via_cookie(c, verified_account)
        # Session id stays in memory only; output is masked.
        print(f"login session cookie: {mask(session_id)}")
        # Session is immediately usable (sanity for Test 5's precondition).
        assert c.get("/auth/me").status_code == 200
        c.post("/auth/logout")


def test_05_me_identity_matches(verified_account):
    with _client() as c:
        login_via_cookie(c, verified_account)
        r = c.get("/auth/me")
        assert r.status_code == 200, f"/auth/me -> {r.status_code}: {r.text[:200]}"
        body = r.json()
        assert body.get("email") == verified_account["email"].strip().lower(), (
            "identity email mismatch"
        )
        assert body.get("status") == "active", f"identity status: {body}"
        assert body.get("identity_source") == "email", f"identity source: {body}"
        c.post("/auth/logout")


def test_06_status_logged_in(verified_account):
    with _client() as c:
        login_via_cookie(c, verified_account)
        r = c.get("/auth/status")
        assert r.status_code == 200, f"/auth/status -> {r.status_code}"
        body = r.json()
        assert body.get("logged_in") is True, f"status body: {body}"
        c.post("/auth/logout")


def test_07_paper_capital_crdb_path(verified_account):
    """Authenticated request that must reach CockroachDB to answer."""
    with _client() as c:
        login_via_cookie(c, verified_account)
        r = c.get("/paper/capital")
        assert r.status_code == 200, f"/paper/capital -> {r.status_code}: {r.text[:200]}"
        c.post("/auth/logout")


def test_08_logout(verified_account):
    with _client() as c:
        login_via_cookie(c, verified_account)
        r = c.post("/auth/logout")
        assert r.status_code == 200, f"logout -> {r.status_code}: {r.text[:200]}"


def test_09_post_logout_me_401(verified_account):
    with _client() as c:
        session_id = login_via_cookie(c, verified_account)
        assert c.post("/auth/logout").status_code == 200
        # Replay the logged-out cookie from a fresh client (the original
        # client's cookie jar has already dropped it). Header-only so no
        # other cookie state can influence the result.
        with httpx.Client(
            base_url=BASE_URL,
            timeout=HTTP_TIMEOUT,
            headers={"Cookie": f"{SESSION_COOKIE_NAME}={session_id}"},
        ) as stale:
            r = stale.get("/auth/me")
        assert r.status_code == 401, f"post-logout /auth/me -> {r.status_code} (want 401)"


# ---------------------------------------------------------------------------
# Test 10: Google OAuth state endpoint
# ---------------------------------------------------------------------------
def test_10_google_state_present():
    origin = FRONTEND_URL
    with _client() as c:
        r = c.post("/auth/google/state", headers={"Origin": origin})
    assert r.status_code == 200, f"/auth/google/state -> {r.status_code}: {r.text[:200]}"
    body = r.json()
    state, nonce = body.get("state"), body.get("nonce")
    assert state, "state missing from /auth/google/state response"
    assert nonce, "nonce missing from /auth/google/state response"
    # Values are never printed; only shape and lengths.
    print(f"google state shape ok (state len={len(state)}, nonce len={len(nonce)})")


# ---------------------------------------------------------------------------
# Test 12: CORS behavior from the staging frontend origin + an unrelated origin
# ---------------------------------------------------------------------------
def test_12_cors_preflight_and_rejection():
    # (a) Unauthenticated preflight from the staging origin must be allowed.
    with _client() as c:
        pre = c.options(
            "/auth/login-email",
            headers={
                "Origin": FRONTEND_URL,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
    assert pre.status_code == 200, f"preflight -> {pre.status_code}"
    acao = pre.headers.get("access-control-allow-origin", "")
    assert acao == FRONTEND_URL, f"allow-origin = {acao!r} (want exact staging origin)"
    assert pre.headers.get("access-control-allow-credentials") == "true", (
        "credentials must remain allowed for the staging origin"
    )
    wild = pre.headers.get("access-control-allow-origin") == "*"
    assert not wild, "wildcard origin must never be returned"

    # (b) The same preflight from an unrelated origin must NOT be allowed.
    with _client() as c:
        rej = c.options(
            "/auth/login-email",
            headers={
                "Origin": UNRELATED_ORIGIN,
                "Access-Control-Request-Method": "POST",
            },
        )
    acao_rej = rej.headers.get("access-control-allow-origin", "")
    assert acao_rej == "", (
        f"unrelated origin must get no allow-origin header (got {acao_rej!r})"
    )


# ---------------------------------------------------------------------------
# Shared-hygiene guard: every request in this module targets staging only.
# ---------------------------------------------------------------------------
def test_00_targets_are_staging():
    assert BASE_URL.startswith("https://strikenova-api-staging.onrender.com")
    assert FRONTEND_URL.startswith("https://strikenova-frontend-staging.vercel.app")
    assert "localhost" not in BASE_URL and "localhost" not in FRONTEND_URL
    assert secrets.token_hex(1)  # import sanity; no behavioral meaning
