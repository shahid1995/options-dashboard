"""Account security primitives shared by auth/session endpoints.

Implements the F-05..F-15 hardening controls without introducing third-party
dependencies:

- password policy validation;
- RFC 6238 TOTP (SHA-1, 30s step, 6 digits) and single-use recovery codes;
- session-bound CSRF synchronizer tokens;
- privacy-preserving client metadata hashing.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

# Local denylist of extremely common / predictable passwords (normalized to
# lowercase).  The primary control remains length + account-context checks.
_COMMON_PASSWORDS = frozenset(
    {
        "123456789012",
        "123456789012345",
        "1234567890123456",
        "12345678901234567890",
        "password1234",
        "passwordpassword",
        "passwordpassword1",
        "password123456",
        "password12345678",
        "qwerty123456",
        "qwertyuiopasdfgh",
        "qwertyuiop123456",
        "letmein123456",
        "letmein123456789",
        "welcome123456",
        "welcome123456789",
        "admin1234567",
        "admin123456789",
        "administrator123",
        "iloveyou1234",
        "iloveyou123456",
        "changeme1234",
        "changeme1234567",
        "strikenova12",
        "strikenova123",
        "strikenova1234",
        "strikenova12345",
        "strikenovapassword",
        "strikenovapass123",
        "aa1234567890123",
        "abc123456789012",
        "trustno1trustno",
        "monkey123456789",
        "dragon123456789",
        "baseball1234567",
        "football1234567",
        "superman1234567",
        "sunshine1234567",
        "princess1234567",
        "123qweasdzxc123",
        "zxcvbnmasdfghjkl",
        "asdfghjkl1234567",
    }
)


def validate_password(password: str, *, email: str | None = None) -> None:
    """Raise ValueError when *password* does not satisfy the policy.

    NIST-style policy: enforce a minimum length (15 by default), a generous
    maximum, reject trivial/common values and reject passwords tied to the
    account's email local part.  No arbitrary composition rules.  The input is
    never trimmed, transformed, or logged.
    """
    from app.config import settings

    min_len = int(getattr(settings, "PASSWORD_MIN_LENGTH", 15))
    max_len = int(getattr(settings, "PASSWORD_MAX_LENGTH", 128))
    if not isinstance(password, str) or not password:
        raise ValueError("Password must not be empty")
    if len(password) < min_len:
        raise ValueError(f"Password must be at least {min_len} characters")
    if len(password) > max_len:
        raise ValueError(f"Password must be {max_len} characters or fewer")
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS:
        raise ValueError("Password is too common; choose a less predictable password")
    if email and "@" in email:
        local = email.strip().lower().split("@", 1)[0]
        if len(local) >= 4 and local in lowered:
            raise ValueError("Password must not contain your email address")
    # Reject single-character repetition (e.g. "aaaaaaaaaaaa").
    if len(set(password)) < 4:
        raise ValueError("Password is too repetitive; choose a stronger password")


# ---------------------------------------------------------------------------
# TOTP (RFC 6238)
# ---------------------------------------------------------------------------

TOTP_PERIOD_SECONDS = 30
TOTP_DIGITS = 6
TOTP_ISSUER = "StrikeNova"


def generate_totp_secret() -> str:
    """Return a new random base32 TOTP secret (no padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    cleaned = (secret or "").strip().replace(" ", "").upper()
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    return base64.b32decode(cleaned + padding, casefold=True)


def totp_code(
    secret: str,
    *,
    timestamp: float | None = None,
    period: int = TOTP_PERIOD_SECONDS,
    digits: int = TOTP_DIGITS,
) -> str:
    """Compute the TOTP code for *secret* at *timestamp*."""
    if timestamp is None:
        timestamp = time.time()
    counter = int(timestamp // period)
    key = _decode_secret(secret)
    # RFC 6238 uses HMAC-SHA1 for TOTP; this is not a password hash.
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()  # NOSONAR
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**digits)).zfill(digits)


def match_totp_counter(
    secret: str,
    code: str,
    *,
    timestamp: float | None = None,
    window: int = 1,
    period: int = TOTP_PERIOD_SECONDS,
    digits: int = TOTP_DIGITS,
) -> int | None:
    """Return the matched RFC 6238 time-step counter, or None.

    The counter lets callers persist the highest accepted step per user so a
    code can never be replayed within its validity window.
    """
    if not secret or not isinstance(code, str):
        return None
    cleaned = code.strip().replace(" ", "")
    if len(cleaned) != digits or not cleaned.isdigit():
        return None
    if timestamp is None:
        timestamp = time.time()
    try:
        base_counter = int(timestamp // period)
        for offset in range(-window, window + 1):
            counter = base_counter + offset
            candidate = totp_code(
                secret,
                timestamp=counter * period,
                period=period,
                digits=digits,
            )
            if hmac.compare_digest(candidate, cleaned):
                return counter
    except (ValueError, TypeError, binascii.Error):
        return None
    return None


def verify_totp(
    secret: str,
    code: str,
    *,
    timestamp: float | None = None,
    window: int = 1,
    period: int = TOTP_PERIOD_SECONDS,
    digits: int = TOTP_DIGITS,
) -> bool:
    """Verify a TOTP code allowing +/- *window* periods for clock skew."""
    return (
        match_totp_counter(
            secret,
            code,
            timestamp=timestamp,
            window=window,
            period=period,
            digits=digits,
        )
        is not None
    )


def build_otpauth_uri(secret: str, account_label: str) -> str:
    """Build an otpauth:// URI for authenticator-app enrollment."""
    label = quote(f"{TOTP_ISSUER}:{account_label or 'account'}")
    return (
        f"otpauth://totp/{label}?secret={secret}"
        f"&issuer={quote(TOTP_ISSUER)}&algorithm=SHA1&digits={TOTP_DIGITS}"
        f"&period={TOTP_PERIOD_SECONDS}"
    )


# ---------------------------------------------------------------------------
# Recovery codes
# ---------------------------------------------------------------------------


def generate_recovery_codes(count: int = 8) -> list[str]:
    """Return *count* human-readable single-use recovery codes.

    Each code carries 128 bits of CSPRNG entropy (32 hex chars, formatted as
    eight dash-separated groups).  Hashing/normalization is unchanged so legacy
    8-hex-char recovery codes remain verifiable while stored.
    """
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(16)  # 128 bits
        groups = [raw[i : i + 4] for i in range(0, len(raw), 4)]
        codes.append("-".join(groups))
    return codes


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


def hash_recovery_code(code: str) -> str:
    return hashlib.sha256(normalize_recovery_code(code).encode("utf-8")).hexdigest()


def verify_and_remove_recovery_code(stored_hashes: list[str], code: str) -> tuple[bool, list[str]]:
    """Check *code* against hashed recovery codes and return (ok, remaining)."""
    candidate = hash_recovery_code(code)
    for idx, stored in enumerate(stored_hashes):
        if hmac.compare_digest(candidate, stored):
            remaining = list(stored_hashes)
            remaining.pop(idx)
            return True, remaining
    return False, list(stored_hashes)


# ---------------------------------------------------------------------------
# CSRF synchronizer tokens
# ---------------------------------------------------------------------------

_csrf_key_cache: bytes | None = None


def _csrf_key() -> bytes:
    global _csrf_key_cache  # pylint: disable=global-statement
    if _csrf_key_cache is not None:
        return _csrf_key_cache
    from app.services.token_store import get_signing_subkey

    _csrf_key_cache = get_signing_subkey(b"csrf-token-v1")
    return _csrf_key_cache


def create_csrf_token(session_id: str | None) -> str:
    """Derive the session-bound CSRF token (never stored server-side)."""
    if not session_id:
        return ""
    return hmac.new(_csrf_key(), f"csrf:{session_id}".encode("utf-8"), hashlib.sha256).hexdigest()


def verify_csrf_token(session_id: str | None, token: str | None) -> bool:
    if not session_id or not token or not isinstance(token, str):
        return False
    expected = create_csrf_token(session_id)
    return hmac.compare_digest(expected, token.strip())


# ---------------------------------------------------------------------------
# Client metadata
# ---------------------------------------------------------------------------


def hash_client_ip(ip: str | None) -> str | None:
    if not ip:
        return None
    try:
        from app.services.token_store import get_signing_subkey
    except (ImportError, ValueError):
        return None
    digest = get_signing_subkey(f"ip:{ip}".encode("utf-8"))
    return digest.hex()[:32]


def sanitize_user_agent(user_agent: str | None, max_len: int = 256) -> str | None:
    if not user_agent:
        return None
    cleaned = "".join(ch for ch in user_agent if ch.isprintable()).strip()
    return cleaned[:max_len] or None
