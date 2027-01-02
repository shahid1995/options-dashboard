"""Validity check for a user's Upstox read-only Analytics Token.

Storage presence is not proof that Upstox accepts a token.  This service
makes one read-only market-data request using the existing raw Upstox client
(an Analytics Token is allowed to call option-contract endpoints) and
classifies the result without ever logging or returning the token.

Classification:
  - ``valid``       — Upstox accepted the token for market data.
  - ``invalid``     — Upstox rejected the token as invalid or expired.
  - ``entitlement`` — the provider returned an explicit documented plan or
                      entitlement restriction signal (for example UDAPI1149).
  - ``forbidden``   — a generic HTTP 403 / forbidden / access-denied response
                      without an explicit entitlement signal.
  - ``unavailable`` — provider outage, timeout, rate limit, or another
                      temporary or unexpected failure.

Results are cached per token hash for a short time, and concurrent checks for
the same token share one upstream request.  A status page load therefore
cannot trigger repeated Upstox calls.  The request also has a hard timeout so
page loads cannot wait indefinitely on the provider.

Callers must fail closed on ``invalid``/``entitlement``/``forbidden`` and must
not present an unverified token as connected.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from dataclasses import dataclass

from app.brokers.adapters.upstox.mapper import UPSTOX_INSTRUMENT_KEYS
from app.services import upstox
from app.services.upstox import (
    INVALID_TOKEN_ERROR_CODES,
    has_entitlement_signal,
    has_invalid_token_signal,
)

VALID = "valid"
INVALID = "invalid"
ENTITLEMENT = "entitlement"
FORBIDDEN = "forbidden"
UNAVAILABLE = "unavailable"

INVALID_CREDENTIALS_MESSAGE = (
    "Upstox rejected this Analytics Token as invalid or expired."
)
ENTITLEMENT_MESSAGE = (
    "Upstox refused market-data access because the account does not have the "
    "required Upstox Plus plan entitlement."
)
FORBIDDEN_MESSAGE = (
    "Upstox refused market-data access for this token (HTTP 403 forbidden). "
    "Check the token and app permissions."
)
BROKER_FORBIDDEN_MESSAGE = (
    "Upstox refused market-data access for this broker session (HTTP 403 "
    "forbidden). Check the Upstox app permissions."
)
UNAVAILABLE_MESSAGE = (
    "Could not verify the Analytics Token with Upstox because the provider is "
    "temporarily unavailable. Try again."
)

_VALID_TTL_SECONDS = 300.0
_INVALID_TTL_SECONDS = 60.0
_ENTITLEMENT_TTL_SECONDS = 60.0
_FORBIDDEN_TTL_SECONDS = 60.0
_UNAVAILABLE_TTL_SECONDS = 10.0
_VALIDATION_TIMEOUT_SECONDS = 3.0
_MAX_CACHE_ENTRIES = 1024

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple["AnalyticsTokenValidation", float]] = {}
_INFLIGHT: dict[tuple[int, str], asyncio.Task] = {}


@dataclass(frozen=True)
class AnalyticsTokenValidation:
    status: str
    message: str | None = None


def _token_key(token: str) -> str:
    """Hash a token for cache keys; never retain the plaintext token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> AnalyticsTokenValidation | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        result, expires_at = entry
        if expires_at <= now:
            _CACHE.pop(key, None)
            return None
        return result


def _cache_set(key: str, result: AnalyticsTokenValidation) -> None:
    if result.status == VALID:
        ttl = _VALID_TTL_SECONDS
    elif result.status == INVALID:
        ttl = _INVALID_TTL_SECONDS
    elif result.status == ENTITLEMENT:
        ttl = _ENTITLEMENT_TTL_SECONDS
    elif result.status == FORBIDDEN:
        ttl = _FORBIDDEN_TTL_SECONDS
    else:
        ttl = _UNAVAILABLE_TTL_SECONDS
    expires_at = time.monotonic() + ttl
    with _CACHE_LOCK:
        if len(_CACHE) >= _MAX_CACHE_ENTRIES:
            now = time.monotonic()
            expired = [k for k, (_, exp) in _CACHE.items() if exp <= now]
            for expired_key in expired:
                _CACHE.pop(expired_key, None)
            if len(_CACHE) >= _MAX_CACHE_ENTRIES:
                _CACHE.pop(next(iter(_CACHE)), None)
        _CACHE[key] = (result, expires_at)


def clear_validation_cache() -> None:
    """Clear cached provider validation results (used by tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def classify_provider_failure(
    status_code: int | None,
    message: str | None = None,
    error_code: str | None = None,
) -> AnalyticsTokenValidation:
    """Classify a failed Upstox response using explicit provider signals."""
    code = (error_code or "").strip().upper()
    if status_code == 401 or code in INVALID_TOKEN_ERROR_CODES:
        return AnalyticsTokenValidation(INVALID, INVALID_CREDENTIALS_MESSAGE)
    if has_entitlement_signal(error_code, message):
        return AnalyticsTokenValidation(ENTITLEMENT, ENTITLEMENT_MESSAGE)
    if has_invalid_token_signal(status_code, error_code, message):
        return AnalyticsTokenValidation(INVALID, INVALID_CREDENTIALS_MESSAGE)
    if status_code == 403:
        return AnalyticsTokenValidation(FORBIDDEN, FORBIDDEN_MESSAGE)
    return AnalyticsTokenValidation(UNAVAILABLE, UNAVAILABLE_MESSAGE)


def _is_entitlement_error(
    status_code: int | None = None,
    message: str | None = None,
    error_code: str | None = None,
) -> bool:
    """True only when the provider gives an explicit entitlement signal."""
    del status_code  # A generic HTTP status is never proof of entitlement.
    return has_entitlement_signal(error_code, message)


def broker_restriction_detail(
    status_code: int | None,
    message: str | None = None,
    error_code: str | None = None,
) -> str:
    """Build a restriction detail for an OAuth broker session."""
    classification = classify_provider_failure(status_code, message, error_code)
    if classification.status == ENTITLEMENT:
        return ENTITLEMENT_MESSAGE
    if classification.status == FORBIDDEN:
        return BROKER_FORBIDDEN_MESSAGE
    if classification.status == INVALID:
        return "Upstox session expired. Please log in again."
    return UNAVAILABLE_MESSAGE


def provider_restriction_detail(
    status_code: int | None,
    message: str | None = None,
    error_code: str | None = None,
    *,
    analytics_token: bool,
) -> str:
    """Build a provider-restriction detail for the token source."""
    if analytics_token:
        return analytics_token_rejection_detail(status_code, message, error_code)
    return broker_restriction_detail(status_code, message, error_code)


def analytics_token_rejection_detail(
    status_code: int | None,
    message: str | None = None,
    error_code: str | None = None,
) -> str:
    """Build a provider-rejection detail that reflects its real cause."""
    classification = classify_provider_failure(status_code, message, error_code)
    if classification.status == ENTITLEMENT:
        return (
            f"{ENTITLEMENT_MESSAGE} Replace the Analytics Token in Connections "
            "if it is the wrong token."
        )
    if classification.status == FORBIDDEN:
        return (
            f"{FORBIDDEN_MESSAGE} Replace the Analytics Token in Connections "
            "if it is the wrong token or the app lacks access."
        )
    if classification.status == UNAVAILABLE:
        # Temporary provider failures (outage, timeout, rate limit) must not
        # prompt the user to replace a potentially valid token.
        return UNAVAILABLE_MESSAGE
    return f"{INVALID_CREDENTIALS_MESSAGE} Replace the Analytics Token in Connections."


async def _validate_remote(token: str) -> AnalyticsTokenValidation:
    try:
        await asyncio.wait_for(
            upstox.get_option_contracts(token, UPSTOX_INSTRUMENT_KEYS["NIFTY"]),
            timeout=_VALIDATION_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return AnalyticsTokenValidation(UNAVAILABLE, UNAVAILABLE_MESSAGE)
    except upstox.UpstoxError as exc:
        return classify_provider_failure(
            exc.status_code, exc.message, exc.error_code
        )
    except Exception:  # pylint: disable=broad-exception-caught  # validation boundary: any transport failure is unavailable, never valid
        return AnalyticsTokenValidation(UNAVAILABLE, UNAVAILABLE_MESSAGE)
    return AnalyticsTokenValidation(VALID)


async def _validate_and_cache(
    token: str, key: str, inflight_key: tuple[int, str]
) -> AnalyticsTokenValidation:
    try:
        result = await _validate_remote(token)
        _cache_set(key, result)
        return result
    finally:
        if _INFLIGHT.get(inflight_key) is asyncio.current_task():
            _INFLIGHT.pop(inflight_key, None)


async def validate_upstox_analytics_token(token: str) -> AnalyticsTokenValidation:
    """Validate an Upstox Analytics Token with one cached provider request."""
    if not token:
        return AnalyticsTokenValidation(INVALID, "Analytics Token is empty.")

    key = _token_key(token)
    cached = _cache_get(key)
    if cached is not None:
        return cached

    loop = asyncio.get_running_loop()
    inflight_key = (id(loop), key)
    task = _INFLIGHT.get(inflight_key)
    if task is None or task.done():
        task = loop.create_task(_validate_and_cache(token, key, inflight_key))
        _INFLIGHT[inflight_key] = task
    return await asyncio.shield(task)
