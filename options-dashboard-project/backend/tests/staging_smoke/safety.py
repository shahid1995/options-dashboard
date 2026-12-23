"""Pure safety guards for the live staging smoke suite.

These helpers contain no network I/O and no pytest imports so they can be
unit-tested locally (``tests/test_staging_smoke_safety.py``) without the
``STAGING_SMOKE`` opt-in gate.

Guards implemented here
-----------------------
* Broker smoke: an account may only be used for the destructive Analytics
  Token lifecycle when it is an active email-identity account with no stamped
  broker OAuth ownership, no stored BYOB broker credentials and no
  pre-existing broker connection / Analytics Token row. The backend's
  ``store_analytics_token()`` overwrites an existing default connection's
  encrypted token and ``remove_analytics_token()`` cannot restore it, so a
  pre-existing token must never be touched.
* Registration smoke: live registration emails are sent only to an
  explicitly authorised recipient or controlled capture-sink address. The
  reserved/fabricated documentation domains (``example.com`` and friends)
  are always refused.
"""

from __future__ import annotations

import re


class SmokeSafetyError(RuntimeError):
    """Base class for live smoke preconditions that refuse to proceed."""


class BrokerSmokeSafetyError(SmokeSafetyError):
    """The broker-smoke account is not in the required disposable state."""


class RegistrationRecipientError(SmokeSafetyError):
    """The configured registration recipient is missing or not authorised."""


# ---------------------------------------------------------------------------
# Broker smoke guards
# ---------------------------------------------------------------------------

def validate_disposable_broker_identity(me_body, expected_email: str) -> None:
    """Refuse an account that is not a plain, active, email-identity account.

    ``GET /auth/me`` exposes ``broker_provider``, which is stamped when a
    real broker OAuth link completes (``ensure_broker_stamp``). A non-empty
    value means the account already owns a real broker authorization.
    """
    if not isinstance(me_body, dict):
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: /auth/me did not return a JSON object"
        )
    expected = (expected_email or "").strip().lower()
    actual = str(me_body.get("email") or "").strip().lower()
    if not expected or actual != expected:
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: logged-in account does not match the "
            "configured disposable broker-smoke identity"
        )
    if me_body.get("status") != "active":
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: account status is not 'active' "
            f"(got {me_body.get('status')!r})"
        )
    if me_body.get("identity_source") != "email":
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: account identity_source must be 'email' "
            f"(got {me_body.get('identity_source')!r})"
        )
    if me_body.get("broker_provider"):
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: account already has real broker "
            f"authorization (broker_provider={me_body.get('broker_provider')!r}); "
            "refusing to mutate it"
        )


def validate_broker_login_probe(status_code: int, body) -> None:
    """Refuse when the account has stored BYOB broker credentials.

    ``GET /auth/login?broker=UPSTOX`` returns 400 "No UPSTOX credentials
    found..." when the account has no stored BYOB credentials; otherwise it
    mints OAuth state and 302-redirects to the broker. Only the 400 form is
    safe.
    """
    detail = ""
    if isinstance(body, dict):
        detail = str(body.get("detail") or "")
    elif body is not None:
        detail = str(body)
    if status_code == 400 and "credentials" in detail.lower():
        return
    raise BrokerSmokeSafetyError(
        "broker smoke preflight: /auth/login?broker=UPSTOX did not report "
        f"missing BYOB credentials (status={status_code}); the account may "
        "already have stored broker credentials — refusing to mutate it"
    )


def validate_broker_start_state(
    status_body, login_probe_status: int, login_probe_body
) -> None:
    """Refuse an account with any pre-existing connection/token state.

    At module start there must be no Analytics Token and no connection row
    at all: ``/auth/analytics-token/status`` returns ``connection_id`` when a
    connected default row exists, whether it is a real OAuth connection or a
    leftover data-only row. Either is unsafe to reuse for destructive smoke.
    """
    if not isinstance(status_body, dict):
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: analytics-token status did not return a JSON object"
        )
    if status_body.get("has_analytics_token") is not False:
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: account already has an Analytics Token; "
            "refusing to overwrite or remove it"
        )
    if status_body.get("connection_id"):
        raise BrokerSmokeSafetyError(
            "broker smoke preflight: account already has a connected broker "
            "connection row; refusing to mutate it (use a fresh disposable account)"
        )
    validate_broker_login_probe(login_probe_status, login_probe_body)


def validate_no_existing_token(status_body) -> None:
    """Per-store guard: refuse if a token exists at the moment of storing.

    A leftover data-only row from an earlier suite test has no token and is
    expected (``remove_analytics_token`` keeps the row with data_status
    inactive). Any token present is not ours and must never be overwritten.
    """
    if not isinstance(status_body, dict):
        raise BrokerSmokeSafetyError(
            "broker smoke guard: analytics-token status did not return a JSON object"
        )
    if status_body.get("has_analytics_token") is not False:
        raise BrokerSmokeSafetyError(
            "broker smoke guard: account already has an Analytics Token; "
            "refusing to overwrite or remove it"
        )


# ---------------------------------------------------------------------------
# Registration-email recipient guard
# ---------------------------------------------------------------------------

# RFC 2606 / RFC 6761 reserved documentation and special-use names. Addresses
# here are fabricated or non-deliverable; live registration email must never
# be sent to them.
_RESERVED_DOMAIN_SUFFIXES = (
    "example.com",
    "example.org",
    "example.net",
    "example.edu",
    "example",
    "invalid",
    "test",
    "localhost",
)

_LOCAL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _is_reserved_domain(domain: str) -> bool:
    lowered = domain.lower().rstrip(".")
    for suffix in _RESERVED_DOMAIN_SUFFIXES:
        if lowered == suffix or lowered.endswith("." + suffix):
            return True
    return False


def validate_registration_recipient(recipient: str | None) -> str:
    """Validate an explicitly authorised registration-test recipient.

    Accepts a real, operator-authorised mailbox or a controlled email-capture
    sink address. Refuses empty values, malformed addresses and every
    reserved documentation / special-use domain (including subdomains such as
    ``smoke.example.com``). Returns the stripped address.
    """
    if not isinstance(recipient, str) or not recipient.strip():
        raise RegistrationRecipientError(
            "no authorised staging registration recipient configured"
        )
    addr = recipient.strip()
    if any(ch.isspace() for ch in addr) or addr.count("@") != 1:
        raise RegistrationRecipientError(
            "registration recipient is not a valid email address"
        )
    local, domain = addr.split("@", 1)
    if not local or not domain or "." not in domain:
        raise RegistrationRecipientError(
            "registration recipient is not a valid email address"
        )
    if len(addr) > 254 or len(local) > 64 or not _LOCAL_RE.match(local):
        raise RegistrationRecipientError(
            "registration recipient is not a valid email address"
        )
    labels = domain.split(".")
    if any(not _LABEL_RE.match(label) for label in labels):
        raise RegistrationRecipientError(
            "registration recipient domain is not a valid hostname"
        )
    if _is_reserved_domain(domain):
        raise RegistrationRecipientError(
            "registration recipient uses a reserved/fabricated documentation "
            "domain; live registration email is never sent there"
        )
    return addr
