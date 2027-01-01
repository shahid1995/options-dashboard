"""Validity check for a user's Upstox read-only Analytics Token.

Storage presence is not proof that Upstox accepts a token.  This service
makes one read-only market-data request using the existing raw Upstox client
(an Analytics Token is allowed to call option-contract endpoints) and
classifies the result without ever logging or returning the token.

Classification:
  - ``valid``       — Upstox accepted the token for market data.
  - ``invalid``     — Upstox rejected the token credentials (HTTP 401).
  - ``entitlement`` — Upstox accepted the token but refused access for the
                      account's plan or permissions (HTTP 403 / entitlement).
  - ``unavailable`` — the check could not be completed (network/upstream).

Results are cached per token hash for a short time, and concurrent checks for
the same token share one upstream request.  A status page load therefore
cannot trigger repeated Upstox calls.  The request also has a hard timeout so
page loads cannot wait indefinitely on the provider.

Callers must fail closed on ``invalid``/``entitlement`` and must not present an
unverified token as connected.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from dataclasses import dataclass

from app.brokers.adapters.upstox.mapper import UPSTOX_INSTRUMENT_KEYS
from app.services import upstox

VALID = "valid"
INVALID = "invalid"
ENTITLEMENT = "entitlement"
UNAVAILABLE = "unavailable"

INVALID_CREDENTIALS_MESSAGE = (
    "Upstox rejected this Analytics Token as invalid or expired."
)
ENTITLEMENT_MESSAGE = (
    "Upstox accepted this token but refused market-data access (HTTP 403). "
    "Check the token's read-only permissions or Upstox plan."
)
UNAVAILABLE_MESSAGE = "Could not verify the Analytics Token with Upstox. Try again."

_VALID_TTL_SECONDS = 300.0
_INVALID_TTL_SECONDS = 60.0
_ENTITLEMENT_TTL_SECONDS = 60.0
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


def _is_entitlement_error(status_code: int | None, message: str | None) -> bool:
    """True when Upstox refused access because of plan/permission entitlement."""
    if status_code == 403:
        return True
    lowered = (message or "").lower()
    if "udapi1149" in lowered or "entitlement" in lowered:
        return True
    return "plan" in lowered and ("plus" in lowered or "subscription" in lowered)


def analytics_token_rejection_detail(
    status_code: int | None, message: str | None = None
) -> str:
    """Build a provider-rejection detail that separates auth from entitlement."""
    if _is_entitlement_error(status_code, message):
        return (
            f"{ENTITLEMENT_MESSAGE} Replace the Analytics Token in Connections "
            "if it is the wrong token."
        )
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
        if exc.status_code == 401:
            return AnalyticsTokenValidation(INVALID, INVALID_CREDENTIALS_MESSAGE)
        if _is_entitlement_error(exc.status_code, exc.message):
            return AnalyticsTokenValidation(ENTITLEMENT, ENTITLEMENT_MESSAGE)
        return AnalyticsTokenValidation(UNAVAILABLE, UNAVAILABLE_MESSAGE)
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
