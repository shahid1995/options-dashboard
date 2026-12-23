"""Environment and safety constants for the live staging smoke suite.

Secret-handling rules (enforced here, verified by review):
* Nothing derived from the CRDB DSN is ever printed, logged, or embedded
  in assertions. The DSN is read from the environment or a local,
  user-only file and used only to open a connection.
* Synthetic credentials are generated at runtime with `secrets` and live
  only in test memory.
* Session IDs are masked before any pytest output may contain them.
"""

import os
import secrets
import string
from pathlib import Path

import pytest

from tests.staging_smoke.safety import (
    RegistrationRecipientError,
    validate_registration_recipient,
)

# ---------------------------------------------------------------------------
# Guard: this suite must be opted in explicitly so a plain `pytest` run of
# the backend test suite never contacts the live staging service.
# ---------------------------------------------------------------------------
def pytest_collection_modifyitems(config, items):
    if os.environ.get("STAGING_SMOKE"):
        return
    skip = pytest.mark.skip(reason="live staging suite; run with STAGING_SMOKE=1")
    for item in items:
        if "staging_smoke" in str(item.fspath):
            item.add_marker(skip)


# ---------------------------------------------------------------------------
# Targets (overridable via environment; defaults are the public staging URLs)
# ---------------------------------------------------------------------------
BASE_URL = os.environ.get(
    "STAGING_API_URL", "https://strikenova-api-staging.onrender.com"
).rstrip("/")
FRONTEND_URL = os.environ.get(
    "STAGING_FRONTEND_URL", "https://strikenova-frontend-staging.vercel.app"
).rstrip("/")
UNRELATED_ORIGIN = "https://unrelated-origin.example.com"

# Render free tier can sleep; allow a generous per-request timeout.
HTTP_TIMEOUT = 45.0

# Local-only CRDB DSN file written by earlier staging deployment sessions
# (documented in docs/architecture/RENDER_STAGING_DEPLOYMENT.md).
CRDB_DSN_FILE = Path(
    os.environ.get("STAGING_CRDB_DSN_FILE", "~/.strikenova_staging_crdb.txt")
).expanduser()


# ---------------------------------------------------------------------------
# Runtime synthetic credentials (never persisted, never printed)
# ---------------------------------------------------------------------------
_PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#$%^&*-_"


def generate_test_password() -> str:
    """Runtime-generated synthetic password (lives only in test memory)."""
    rng = secrets.SystemRandom()
    return "".join(rng.choice(_PASSWORD_ALPHABET) for _ in range(20))


def mask(value: str | None) -> str:
    """Mask a session id for safe output: prefix + length, never the value."""
    if not value:
        return "<none>"
    return f"{value[:6]}... (len={len(value)})"


# ---------------------------------------------------------------------------
# Session transport contract (Issue #61): the ONLY browser session transport
# is the HttpOnly ``strikenova_session`` cookie. Login response bodies never
# carry ``session_id``.
# ---------------------------------------------------------------------------
SESSION_COOKIE_NAME = "strikenova_session"


def assert_secure_session_cookie(resp) -> str:
    """Assert the login response sets the secure session cookie; return its value.

    Diagnostic messages never include the cookie value.
    """
    headers = [
        h
        for h in resp.headers.get_list("set-cookie")
        if h.startswith(f"{SESSION_COOKIE_NAME}=")
    ]
    assert headers, "response did not set the strikenova_session cookie"
    raw = headers[0].lower()
    assert "httponly" in raw, "strikenova_session cookie missing HttpOnly"
    assert "secure" in raw, "strikenova_session cookie missing Secure"
    assert "samesite=none" in raw, "strikenova_session cookie missing SameSite=None"
    assert "path=/" in raw, "strikenova_session cookie missing Path=/"
    value = resp.cookies.get(SESSION_COOKIE_NAME)
    assert value, "strikenova_session cookie has no value"
    return value


def login_via_cookie(client, account: dict) -> str:
    """Log in through the cookie transport and assert the full contract.

    Returns the session cookie value (kept in memory only; use ``mask()`` if
    anything is printed).
    """
    r = client.post(
        "/auth/login-email",
        json={"email": account["email"], "password": account["password"]},
    )
    assert r.status_code == 200, f"login-email -> {r.status_code}: {r.text[:200]}"
    body = r.json()
    assert "session_id" not in body, (
        "login response body must not contain session_id; the session is "
        "transported only by the HttpOnly strikenova_session cookie"
    )
    return assert_secure_session_cookie(r)


def broker_disposable_account_from_env(suffix: str = "") -> dict:
    """Dedicated disposable broker-smoke identity, or skip.

    The broker-smoke suite stores and deletes Analytics Tokens, so it must
    use accounts that exist only for that purpose and have no broker
    authorization or token state. The general
    ``STAGING_SMOKE_VERIFIED_EMAIL[_2]`` variables are intentionally NOT a
    fallback here: those accounts may carry real broker links or tokens.
    """
    email_var = f"STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL{suffix}"
    password_var = f"STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD{suffix}"
    email = os.environ.get(email_var, "").strip()
    password = os.environ.get(password_var, "")
    if not email or not password:
        pytest.skip(
            f"no disposable broker-smoke account configured (set {email_var} "
            f"and {password_var}); dedicated accounts only — general verified "
            "accounts are never used for destructive broker smoke"
        )
    return {"email": email, "password": password}


def registration_account_from_env() -> dict:
    """Explicitly authorised registration-test recipient + runtime password.

    ``STAGING_SMOKE_REGISTRATION_RECIPIENT`` must name a real mailbox or
    controlled email-capture sink authorised for live staging smoke. When it
    is absent the live registration-email tests skip; when it is set to a
    malformed or reserved/fabricated address (for example ``example.com``)
    the suite fails loudly instead of sending mail. No synthetic address is
    ever generated.
    """
    raw = os.environ.get("STAGING_SMOKE_REGISTRATION_RECIPIENT", "")
    if not raw.strip():
        pytest.skip(
            "no authorised registration recipient configured (set "
            "STAGING_SMOKE_REGISTRATION_RECIPIENT to an operator-authorised "
            "staging mailbox or controlled email-capture sink); live "
            "registration-email tests skipped — local in-memory-sender tests "
            "remain the primary registration/verification evidence"
        )
    try:
        recipient = validate_registration_recipient(raw)
    except RegistrationRecipientError as exc:
        pytest.fail(
            "refusing live registration smoke: "
            f"STAGING_SMOKE_REGISTRATION_RECIPIENT is not a safe recipient ({exc})"
        )
    return {"email": recipient, "password": generate_test_password()}


def verified_account_from_env(suffix: str = "") -> dict:
    """Operator-provided verified staging account, or skip.

    Registration now creates ``pending_verification`` accounts, so smoke tests
    that need a working session cannot self-register a synthetic user. The
    operator supplies an account whose email verification was completed
    through the real flow (mailbox link). The suite never auto-activates or
    bypasses verification.
    """
    email_var = f"STAGING_SMOKE_VERIFIED_EMAIL{suffix}"
    password_var = f"STAGING_SMOKE_VERIFIED_PASSWORD{suffix}"
    email = os.environ.get(email_var, "").strip()
    password = os.environ.get(password_var, "")
    if not email or not password:
        pytest.skip(
            f"no verified staging account configured (set {email_var} and "
            f"{password_var}); registration alone leaves accounts "
            "pending_verification by design"
        )
    return {"email": email, "password": password}


@pytest.fixture(scope="session")
def crdb_dsn() -> str:
    """Return a full staging CRDB DSN, or skip.

    Accepted sources, in order:
    1. ``STAGING_CRDB_DSN`` environment variable (a full ``postgres://`` DSN)
    2. the local-only credential file, IF it contains a full URL-style DSN

    The legacy local file stores ``<dbname>:<password>`` (not a DSN); that
    format cannot be turned into a connection here because host and user
    are not known, and nothing from the file is ever printed. When no
    usable DSN is available the direct-CRDB checks skip — the DB-backed
    path is still proven live by the authenticated ``/paper/capital`` HTTP
    test.
    """
    env_dsn = os.environ.get("STAGING_CRDB_DSN", "").strip()
    if env_dsn:
        return env_dsn
    if CRDB_DSN_FILE.exists():
        content = CRDB_DSN_FILE.read_text(encoding="utf-8").strip()
        if content.startswith(("postgres://", "postgresql://")):
            return content
    pytest.skip(
        "no usable staging CRDB DSN (set STAGING_CRDB_DSN or put a full "
        "postgres:// DSN in the local credential file); the DB-backed path "
        "remains covered by the /paper/capital HTTP test"
    )
