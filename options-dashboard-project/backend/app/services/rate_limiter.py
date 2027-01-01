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
import logging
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
    # On-demand scenario matrix fans out to Upstox candle endpoints; keep a
    # tighter per-session ceiling than the regular chain routes (ADR-023).
    "/chains/scenario-matrix": RateLimitRule(max_requests=6, window_seconds=60),
    # Opening baseline fans out per required contract, but successful results
    # are cached.  The client requests only on pair discovery and ATM changes.
    "/chains/opening-greeks": RateLimitRule(max_requests=12, window_seconds=60),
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
