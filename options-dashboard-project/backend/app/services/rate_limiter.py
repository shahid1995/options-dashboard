"""Lightweight per-session rate limiter (Phase 9B).

Provides session-scoped rate limiting for authenticated endpoints.
Designed for the current single-process architecture with a clear
migration path to Redis for multi-process deployment.

Architecture:
    session_id → {endpoint → [timestamps]}
    
Memory: O(active_sessions × endpoints × window_entries)
For 100 users × 5 endpoints × 60 entries = 30,000 floats ≈ 240KB

Limits are configurable per endpoint. Default: 60 requests/minute.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import math
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Awaitable, Callable

from fastapi import HTTPException

logger = logging.getLogger(__name__)


@dataclass
class RateLimitRule:
    """Configuration for a rate-limited endpoint."""
    max_requests: int = 60
    window_seconds: int = 60


# Default rules for GEX/market-data endpoints
DEFAULT_RULES: dict[str, RateLimitRule] = {
    "/gex/live": RateLimitRule(max_requests=30, window_seconds=60),
    "/gex/capture": RateLimitRule(max_requests=10, window_seconds=60),
    "/gex/snapshots": RateLimitRule(max_requests=60, window_seconds=60),
    "/chains": RateLimitRule(max_requests=30, window_seconds=60),
}


class SessionRateLimiter:
    """Per-session rate limiter.

    Each session gets independent limits. One user's rate limit
    never affects another user.

    Usage in a FastAPI dependency::

        limiter = SessionRateLimiter()

        @router.get("/gex/live")
        async def get_live_gex(request: Request, session_id: str = Depends(get_session_id)):
            limiter.check(session_id, "/gex/live")
            ...
    """

    def __init__(self, rules: dict[str, RateLimitRule] | None = None):
        self._rules = rules or DEFAULT_RULES
        # session_id → endpoint → list of timestamps
        self._hits: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))

    def check(self, session_id: str | None, endpoint: str) -> None:
        """Check rate limit. Raises HTTPException 429 if exceeded.

        Args:
            session_id: The authenticated session ID.
            endpoint: The endpoint path (used for rule lookup).

        Raises:
            HTTPException: 429 Too Many Requests if rate limit exceeded.
        """
        if not session_id:
            return  # Unauthenticated requests handled by auth middleware

        rule = self._get_rule(endpoint)
        if rule is None:
            return  # No rate limit configured for this endpoint

        now = time.time()
        window_start = now - rule.window_seconds

        # Get hits for this session+endpoint
        hits = self._hits[session_id][endpoint]

        # Remove expired entries
        self._hits[session_id][endpoint] = [t for t in hits if t > window_start]

        # Check limit
        if len(self._hits[session_id][endpoint]) >= rule.max_requests:
            retry_after = int(rule.window_seconds - (now - self._hits[session_id][endpoint][0]))
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "rate_limit_exceeded",
                    "endpoint": endpoint,
                    "limit": rule.max_requests,
                    "window_seconds": rule.window_seconds,
                    "retry_after_seconds": max(1, retry_after),
                },
                headers={"Retry-After": str(max(1, retry_after))},
            )

        # Record this hit
        self._hits[session_id][endpoint].append(now)

    def cleanup(self, max_age_seconds: int = 600) -> int:
        """Remove stale entries for sessions inactive beyond max_age.

        Returns the number of session entries cleaned up.
        """
        now = time.time()
        cleaned = 0
        empty_sessions = []

        for session_id, endpoints in self._hits.items():
            session_active = False
            for endpoint, hits in list(endpoints.items()):
                # Remove old hits
                fresh = [t for t in hits if t > now - max_age_seconds]
                if fresh:
                    endpoints[endpoint] = fresh
                    session_active = True
                else:
                    del endpoints[endpoint]
            if not session_active:
                empty_sessions.append(session_id)
                cleaned += 1

        for sid in empty_sessions:
            del self._hits[sid]

        return cleaned

    def _get_rule(self, endpoint: str) -> RateLimitRule | None:
        """Find the matching rate limit rule for an endpoint."""
        # Exact match first
        if endpoint in self._rules:
            return self._rules[endpoint]
        # Prefix match (e.g. "/chains/NIFTY" matches "/chains")
        for prefix, rule in self._rules.items():
            if endpoint.startswith(prefix):
                return rule
        return None


# Global instance — scoped to the process
rate_limiter = SessionRateLimiter()


# ---------------------------------------------------------------------------
# Global adaptive rate limiter for bulk historical backfills (Phase 7.24.8C)
#
# This is NOT the same as ``SessionRateLimiter`` (per-user HTTP throttling).
# ``GlobalRateLimiter`` is shared by every worker task in a backfill run and
# controls: concurrent request ceiling, request pacing, global 429 cooldown,
# and adaptive widening/reduction of throughput.
# ---------------------------------------------------------------------------


@dataclass
class RateLimiterConfig:
    """Tunable parameters for :class:`GlobalRateLimiter`."""

    initial_concurrency: int = 2
    min_concurrency: int = 1
    max_concurrency: int = 6
    initial_interval: float = 0.5
    min_interval: float = 0.05
    max_interval: float = 10.0
    cooldown_base: float = 5.0
    cooldown_max: float = 60.0
    cooldown_multiplier: float = 2.0
    recovery_step: float = 0.05
    reduce_concurrency_threshold: int = 3
    recovery_success_threshold: int = 10


@dataclass
class RateLimiterMetrics:
    """Point-in-time snapshot of the limiter's state (no secrets)."""

    current_concurrency: int = 0
    interval_s: float = 0.0
    cooldown_remaining_s: float = 0.0
    cooldown_total_s: float = 0.0
    total_requests: int = 0
    successful_requests: int = 0
    rate_limit_429s: int = 0
    consecutive_429s: int = 0
    errors: int = 0
    retries_from_client: int = 0
    instruments_total: int = 0
    instruments_completed: int = 0
    instruments_remaining: int = 0

    def to_dict(self) -> dict:
        return {
            "concurrency": self.current_concurrency,
            "interval_s": self.interval_s,
            "cooldown_remaining_s": self.cooldown_remaining_s,
            "cooldown_total_s": self.cooldown_total_s,
            "total_requests": self.total_requests,
            "successful_requests": self.successful_requests,
            "rate_limit_429s": self.rate_limit_429s,
            "consecutive_429s": self.consecutive_429s,
            "errors": self.errors,
            "retries_from_client": self.retries_from_client,
            "instruments_total": self.instruments_total,
            "instruments_completed": self.instruments_completed,
            "instruments_remaining": self.instruments_remaining,
        }


class GlobalRateLimiter:
    """Adaptive concurrency + pacing limiter shared by all backfill workers.

    Responsibilities:
      - cap concurrent in-flight requests (live concurrency gate);
      - pace request starts with an adaptive interval;
      - enforce a global cooldown after HTTP 429;
      - widen pacing and reduce concurrency under repeated 429s;
      - shrink pacing back toward ``min_interval`` after success;
      - recover concurrency one step at a time after sustained successes.
    """

    def __init__(
        self,
        config: RateLimiterConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        **_kwargs: object,
    ):
        self._cfg = config or RateLimiterConfig()
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or asyncio.sleep
        self._concurrency = self._clamp(self._cfg.initial_concurrency)
        # Concurrency is enforced by a waiter queue rather than a fixed
        # Semaphore so the live capacity can change while requests are in
        # flight without leaking permits through a stale semaphore.
        self._waiters: deque[asyncio.Future] = deque()
        self._in_flight = 0
        self._interval = float(self._cfg.initial_interval)
        self._total_instruments = 0
        self._instruments_completed = 0
        self._total_requests = 0
        self._successful_requests = 0
        self._rate_limit_429s = 0
        self._consecutive_429s = 0
        self._successes_since_recovery = 0
        self._errors = 0
        self._retries_from_client = 0
        self._cooldown_until = 0.0
        self._cooldown_total = 0.0
        self._last_request_start = 0.0
        self._pace_lock = asyncio.Lock()

    def _clamp(self, value: int) -> int:
        return max(self._cfg.min_concurrency, min(int(value), self._cfg.max_concurrency))

    # -- properties -------------------------------------------------------

    @property
    def concurrency(self) -> int:
        return self._concurrency

    @property
    def interval(self) -> float:
        return self._interval

    @property
    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - self._clock())

    # -- work accounting --------------------------------------------------

    async def set_total_instruments(self, count: int) -> None:
        self._total_instruments = max(0, int(count))
        self._instruments_completed = 0

    async def mark_instrument_done(self) -> None:
        self._instruments_completed += 1

    async def on_client_retry(self, count: int = 1) -> None:
        """Record retries performed inside the HTTP client's retry policy."""
        self._retries_from_client += max(0, int(count))

    async def on_success(self) -> None:
        self._successful_requests += 1
        if self._consecutive_429s > 0:
            # A clean response ends the 429 streak and opens a fresh recovery
            # window; it does not widen concurrency while 429s are active.
            self._consecutive_429s = 0
            self._successes_since_recovery = 1
        else:
            self._successes_since_recovery += 1
        self._interval = max(
            self._cfg.min_interval, self._interval - self._cfg.recovery_step,
        )
        await self._maybe_increase_concurrency()

    async def on_error(self) -> None:
        self._errors += 1

    async def on_429(self, retry_after: float | None = None) -> None:
        self._rate_limit_429s += 1
        self._consecutive_429s += 1
        self._successes_since_recovery = 0
        if retry_after is not None:
            cooldown = min(float(retry_after), self._cfg.cooldown_max)
        else:
            exponent = max(0, self._consecutive_429s - 1)
            cooldown = min(
                self._cfg.cooldown_base * (self._cfg.cooldown_multiplier ** exponent),
                self._cfg.cooldown_max,
            )
        cooldown = max(0.0, cooldown)
        self._cooldown_until = max(
            self._cooldown_until, self._clock() + cooldown,
        )
        self._cooldown_total += cooldown
        self._interval = min(
            self._cfg.max_interval,
            max(self._interval * 2.0, self._cfg.min_interval),
        )
        if self._consecutive_429s >= self._cfg.reduce_concurrency_threshold:
            self._set_concurrency(self._concurrency - 1)

    def _set_concurrency(self, value: int) -> None:
        value = self._clamp(value)
        if value == self._concurrency:
            return
        self._concurrency = value
        # The gate reads _concurrency directly, so raising the ceiling can
        # admit queued waiters immediately while in-flight work is preserved.
        self._wake_waiters()

    def configure_concurrency(self, concurrency: int) -> None:
        """Set the current concurrency ceiling within min/max bounds."""
        self._successes_since_recovery = 0
        self._set_concurrency(concurrency)

    async def _maybe_increase_concurrency(self) -> None:
        if self._consecutive_429s > 0:
            return
        threshold = max(1, int(self._cfg.recovery_success_threshold))
        if self._successes_since_recovery < threshold:
            return
        if self._concurrency >= self._cfg.max_concurrency:
            return
        self._successes_since_recovery = 0
        self._set_concurrency(self._concurrency + 1)

    def _wake_waiters(self) -> None:
        available = self._concurrency - self._in_flight
        while available > 0 and self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                available -= 1

    async def _acquire_slot(self) -> None:
        loop = asyncio.get_running_loop()
        while self._in_flight >= self._concurrency:
            waiter = loop.create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            except BaseException:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                self._wake_waiters()
                raise
        self._in_flight += 1

    # -- acquire / release ------------------------------------------------

    async def acquire(self) -> None:
        await self._acquire_slot()
        try:
            async with self._pace_lock:
                now = self._clock()
                wait = max(0.0, self._cooldown_until - now)
                if self._last_request_start > 0.0:
                    wait = max(
                        wait, self._last_request_start + self._interval - now,
                    )
                if wait > 0.0:
                    await self._sleep(wait)
                self._last_request_start = self._clock()
            self._total_requests += 1
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self._in_flight <= 0:
            return
        self._in_flight -= 1
        self._wake_waiters()

    async def reset(self) -> None:
        self._concurrency = self._clamp(self._cfg.initial_concurrency)
        self._in_flight = 0
        self._interval = float(self._cfg.initial_interval)
        self._total_instruments = 0
        self._instruments_completed = 0
        self._total_requests = 0
        self._successful_requests = 0
        self._rate_limit_429s = 0
        self._consecutive_429s = 0
        self._successes_since_recovery = 0
        self._errors = 0
        self._retries_from_client = 0
        self._cooldown_until = 0.0
        self._cooldown_total = 0.0
        self._last_request_start = 0.0
        self._wake_waiters()

    def snapshot(self) -> RateLimiterMetrics:
        remaining = max(0, self._total_instruments - self._instruments_completed)
        return RateLimiterMetrics(
            current_concurrency=self._concurrency,
            interval_s=round(self._interval, 4),
            cooldown_remaining_s=round(self.cooldown_remaining, 3),
            cooldown_total_s=round(self._cooldown_total, 3),
            total_requests=self._total_requests,
            successful_requests=self._successful_requests,
            rate_limit_429s=self._rate_limit_429s,
            consecutive_429s=self._consecutive_429s,
            errors=self._errors,
            retries_from_client=self._retries_from_client,
            instruments_total=self._total_instruments,
            instruments_completed=self._instruments_completed,
            instruments_remaining=remaining,
        )

    def log_status(self) -> None:
        m = self.snapshot()
        logger.debug(
            "Rate limiter: concurrency=%d interval=%.3fs cooldown=%.2fs "
            "requests=%d ok=%d 429s=%d instruments=%d/%d",
            m.current_concurrency, m.interval_s, m.cooldown_remaining_s,
            m.total_requests, m.successful_requests, m.rate_limit_429s,
            m.instruments_completed, m.instruments_total,
        )


# ---------------------------------------------------------------------------
# F-02: auth anti-automation rate limiter
#
# Process-local, thread-safe, progressive per-IP and per-account throttling
# with bounded exponential backoff and automatic recovery (never a permanent
# lockout).  State is lost on restart and is NOT shared across processes —
# this is honest single-process behaviour; a shared store is a deployment
# follow-up, not required for this remediation.
# ---------------------------------------------------------------------------


@dataclass
class AuthRateLimitRule:
    """Limits and backoff for an auth endpoint group."""

    ip_max_requests: int = 20
    ip_window_seconds: int = 300
    account_max_requests: int = 5
    account_window_seconds: int = 300
    backoff_base_seconds: int = 2
    backoff_max_seconds: int = 900


class _AuthBucket:
    __slots__ = ("hits", "strikes", "blocked_until", "last_violation", "last_seen")

    def __init__(self) -> None:
        self.hits: deque[float] = deque()
        self.strikes = 0
        self.blocked_until = 0.0
        self.last_violation = 0.0
        self.last_seen = 0.0


class AuthRateLimiter:
    """Progressive per-IP + hashed per-account auth rate limiter."""

    def __init__(
        self,
        rule: AuthRateLimitRule | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._rule = rule
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._ip_buckets: dict[str, _AuthBucket] = {}
        self._account_buckets: dict[str, _AuthBucket] = {}

    def _current_rule(self) -> AuthRateLimitRule:
        if self._rule is not None:
            return self._rule
        from app.config import settings

        return AuthRateLimitRule(
            ip_max_requests=max(1, int(settings.AUTH_RATE_LIMIT_IP_MAX)),
            ip_window_seconds=max(1, int(settings.AUTH_RATE_LIMIT_IP_WINDOW_SECONDS)),
            account_max_requests=max(1, int(settings.AUTH_RATE_LIMIT_ACCOUNT_MAX)),
            account_window_seconds=max(1, int(settings.AUTH_RATE_LIMIT_ACCOUNT_WINDOW_SECONDS)),
            backoff_base_seconds=max(1, int(settings.AUTH_RATE_LIMIT_BACKOFF_BASE_SECONDS)),
            backoff_max_seconds=max(1, int(settings.AUTH_RATE_LIMIT_BACKOFF_MAX_SECONDS)),
        )

    @staticmethod
    def _account_key(endpoint: str, ip: str, identifier: str) -> str:
        """Source-scoped, keyed HMAC account bucket key.

        Raw emails/tokens/user IDs/IPs are never stored as keys.  Binding the
        bucket to the request source prevents a third party on another IP
        from exhausting the account bucket and locking out the real owner
        (email-only global lockout DoS).
        """
        from app.config import settings

        pepper = getattr(settings, "TOKEN_ENCRYPTION_KEY", "") or "striknova-auth-rate-limit"
        message = (
            f"{endpoint}:{identifier.strip().lower()}:{ip or 'unknown'}"
        ).encode("utf-8")
        digest = hmac.new(pepper.encode("utf-8"), message, hashlib.sha256).hexdigest()
        return f"{endpoint}|acct|{digest}"

    def _get_bucket(self, store: dict[str, _AuthBucket], key: str) -> _AuthBucket:
        bucket = store.get(key)
        if bucket is None:
            bucket = _AuthBucket()
            store[key] = bucket
        return bucket

    def _prune(self, bucket: _AuthBucket, now: float, window: int) -> None:
        cutoff = now - window
        while bucket.hits and bucket.hits[0] <= cutoff:
            bucket.hits.popleft()
        # Recover from accumulated strikes after a quiet period so throttling
        # is progressive, never a permanent lockout.
        if bucket.strikes and bucket.blocked_until <= now and (
            now - bucket.last_violation > max(window * 2, 300)
        ):
            bucket.strikes = 0

    @staticmethod
    def _too_many(retry_after: float, endpoint: str) -> HTTPException:
        seconds = max(1, int(math.ceil(retry_after)))
        return HTTPException(
            status_code=429,
            detail={
                "error": "rate_limit_exceeded",
                "endpoint": endpoint,
                "retry_after_seconds": seconds,
            },
            headers={"Retry-After": str(seconds)},
        )

    def check(
        self,
        endpoint: str,
        *,
        ip: str,
        account_identifier: str | None = None,
    ) -> None:
        """Consume one auth attempt or raise 429 with Retry-After."""
        rule = self._current_rule()
        now = self._clock()
        ip_key = f"{endpoint}|ip|{ip or 'unknown'}"
        account_key = (
            self._account_key(endpoint, ip, account_identifier)
            if account_identifier
            else None
        )

        with self._lock:
            buckets: list[tuple[_AuthBucket, int, int]] = []
            ip_bucket = self._get_bucket(self._ip_buckets, ip_key)
            buckets.append((ip_bucket, rule.ip_max_requests, rule.ip_window_seconds))
            account_bucket = None
            if account_key is not None:
                account_bucket = self._get_bucket(self._account_buckets, account_key)
                buckets.append(
                    (account_bucket, rule.account_max_requests, rule.account_window_seconds)
                )

            worst_retry = 0.0
            for bucket, _limit, window in buckets:
                self._prune(bucket, now, window)
                bucket.last_seen = now
                if bucket.blocked_until > now:
                    worst_retry = max(worst_retry, bucket.blocked_until - now)
            if worst_retry > 0:
                raise self._too_many(worst_retry, endpoint)

            violated = [
                (bucket, limit, window)
                for bucket, limit, window in buckets
                if len(bucket.hits) >= limit
            ]
            if violated:
                for bucket, _limit, _window in violated:
                    bucket.strikes += 1
                    bucket.last_violation = now
                    backoff = min(
                        float(rule.backoff_base_seconds) * (2 ** (bucket.strikes - 1)),
                        float(rule.backoff_max_seconds),
                    )
                    bucket.blocked_until = now + backoff
                    bucket.hits.clear()
                    worst_retry = max(worst_retry, backoff)
                self._bound_memory(now)
                raise self._too_many(worst_retry, endpoint)

            for bucket, _limit, _window in buckets:
                bucket.hits.append(now)
            self._bound_memory(now)

    def record_success(
        self,
        endpoint: str,
        *,
        ip: str,
        account_identifier: str | None = None,
    ) -> None:
        """Clear source-scoped account failure state after successful auth.

        IP buckets are deliberately retained so successful logins cannot be
        used to bypass pre-auth IP throttling.
        """
        if not account_identifier:
            return
        key = self._account_key(endpoint, ip, account_identifier)
        with self._lock:
            self._account_buckets.pop(key, None)

    @staticmethod
    def _prune_store(
        store: dict[str, _AuthBucket], now: float, idle_ttl: float
    ) -> None:
        stale = [
            key
            for key, bucket in store.items()
            if bucket.blocked_until <= now and now - bucket.last_seen > idle_ttl
        ]
        for key in stale:
            store.pop(key, None)

    def _bound_memory(self, now: float | None = None) -> None:
        """Prune idle entries and enforce a hard cap on tracked keys.

        Memory is bounded in two ways: entries idle for longer than their
        window/backoff are removed, and any remaining overflow evicts the
        least-recently-seen entries.
        """
        from app.config import settings

        raw_limit = getattr(settings, "AUTH_RATE_LIMIT_MAX_TRACKED_KEYS", 10000)
        try:
            limit = max(32, int(raw_limit))
        except (TypeError, ValueError):
            limit = 10000
        current = now if now is not None else self._clock()
        rule = self._current_rule()
        idle_ttl = max(
            rule.ip_window_seconds,
            rule.account_window_seconds,
            rule.backoff_max_seconds,
        ) * 2
        for store in (self._ip_buckets, self._account_buckets):
            self._prune_store(store, current, idle_ttl)
            if len(store) <= limit:
                continue
            overflow = len(store) - limit
            oldest = sorted(store.items(), key=lambda kv: kv[1].last_seen)[:overflow]
            for key, _bucket in oldest:
                store.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._ip_buckets.clear()
            self._account_buckets.clear()


def _trusted_proxy_networks() -> list:
    from app.config import settings

    raw = (getattr(settings, "TRUSTED_PROXY_IPS", "") or "").strip()
    if not raw:
        return []
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXY_IPS entry")
    return networks


def _is_trusted_proxy(ip_text: str, networks: list) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return any(addr in network for network in networks)


def get_client_ip(request) -> str:
    """Resolve the client IP, honouring X-Forwarded-For only from trusted peers.

    The direct peer is never overridden unless it is in TRUSTED_PROXY_IPS.
    The rightmost untrusted hop in the forwarded chain is returned.
    """
    direct = getattr(getattr(request, "client", None), "host", None) or "unknown"
    networks = _trusted_proxy_networks()
    if not networks or not _is_trusted_proxy(direct, networks):
        return direct
    headers = getattr(request, "headers", None)
    forwarded = headers.get("x-forwarded-for") if headers is not None else None
    if not forwarded:
        return direct
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    for hop in reversed(hops + [direct]):
        if not _is_trusted_proxy(hop, networks):
            return hop
    return hops[0] if hops else direct


# Global process-local instance for auth endpoints.
auth_rate_limiter = AuthRateLimiter()


def enforce_auth_rate_limit(
    endpoint: str,
    request,
    *,
    account_identifier: str | None = None,
) -> None:
    """Apply auth rate limiting, failing closed if the limiter errors.

    Fail-closed is intentional: if the limiter store/check cannot execute, the
    auth request is refused (503 + Retry-After) rather than allowed unlimited.
    """
    from app.config import settings

    if not getattr(settings, "AUTH_RATE_LIMIT_ENABLED", True):
        return
    try:
        auth_rate_limiter.check(
            endpoint,
            ip=get_client_ip(request),
            account_identifier=account_identifier,
        )
    except HTTPException:
        raise
    except Exception as exc:  # pylint: disable=broad-exception-caught  # fail-closed boundary
        logger.error(
            "Auth rate limiter unavailable; failing closed: %s",
            type(exc).__name__,
            extra={"event": "auth.rate_limit.fail_closed", "endpoint": endpoint},
        )
        raise HTTPException(
            status_code=503,
            detail={"error": "rate_limit_unavailable"},
            headers={"Retry-After": "5"},
        ) from exc


def record_auth_success(
    endpoint: str,
    request,
    *,
    account_identifier: str | None = None,
) -> None:
    """Best-effort reset of account failure state after successful auth."""
    if not account_identifier:
        return
    try:
        auth_rate_limiter.record_success(
            endpoint,
            ip=get_client_ip(request),
            account_identifier=account_identifier,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught  # success path must not fail auth
        logger.error(
            "Auth rate limiter success-reset failed: %s",
            type(exc).__name__,
            extra={"event": "auth.rate_limit.reset_failed"},
        )
