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

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import HTTPException, Request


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
        self._rules = rules or dict(DEFAULT_RULES)
        # client_key → endpoint → list of timestamps
        self._hits: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))

    def add_rule(self, endpoint: str, rule: RateLimitRule) -> None:
        """Add or update a rate limit rule for an endpoint.

        Parameters
        ----------
        endpoint : str
            The endpoint path (e.g. ``"/auth/login-email"``).
        rule : RateLimitRule
            The rate limit configuration.
        """
        self._rules[endpoint] = rule

    def check(self, session_id: str | None, endpoint: str, client_id: str | None = None) -> None:
        """Check rate limit. Raises HTTPException 429 if exceeded.

        For authenticated endpoints, pass ``session_id``.  For unauthenticated
        endpoints (login, register) where no session exists yet, pass
        ``client_id`` (typically the request IP or a fingerprint).

        Parameters
        ----------
        session_id : str, optional
            The authenticated session ID.
        endpoint : str
            The endpoint path (used for rule lookup).
        client_id : str, optional
            A client identifier for unauthenticated requests
            (e.g. ``"unauth:192.168.1.1"``).  Used as the rate-limit
            key when ``session_id`` is None.

        Raises
        ------
        HTTPException
            429 Too Many Requests if rate limit exceeded.
        """
        key = session_id or client_id
        if not key:
            return  # Cannot rate limit without any identifier

        rule = self._get_rule(endpoint)
        if rule is None:
            return  # No rate limit configured for this endpoint

        now = time.time()
        window_start = now - rule.window_seconds

        # Get hits for this client+endpoint
        hits = self._hits[key][endpoint]

        # Remove expired entries
        self._hits[key][endpoint] = [t for t in hits if t > window_start]

        # Check limit
        if len(self._hits[key][endpoint]) >= rule.max_requests:
            retry_after = int(rule.window_seconds - (now - self._hits[key][endpoint][0]))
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
        self._hits[key][endpoint].append(now)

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
# Phase 7.24.8C — Global adaptive rate limiter for bulk backfills
# ---------------------------------------------------------------------------
import asyncio as _asyncio

_backfill_logger = logging.getLogger(__name__)


@dataclass
class RateLimiterConfig:
    """Tuning knobs for :class:`GlobalRateLimiter`.

    All durations are seconds.  The limiter paces acquisitions by a
    dynamic ``interval``; 429 responses trigger a global cooldown and
    widen the interval, sustained success narrows it again (down to
    ``min_interval * recovery_floor_pct``).  After
    ``reduce_concurrency_threshold`` consecutive 429s the concurrency
    ceiling is stepped down toward ``min_concurrency``.
    """

    initial_concurrency: int = 5
    min_concurrency: int = 1
    max_concurrency: int = 6

    initial_interval: float = 0.25
    min_interval: float = 0.05
    max_interval: float = 5.0

    cooldown_base: float = 1.0
    cooldown_max: float = 60.0
    cooldown_multiplier: float = 2.0

    recovery_step: float = 0.01
    recovery_floor_pct: float = 0.7

    reduce_concurrency_threshold: int = 3
    reduce_cooldown: float = 0.5


@dataclass
class RateLimiterMetrics:
    """Point-in-time snapshot of the adaptive limiter state.

    Contains only operational counters — never credentials or tokens.
    """

    current_concurrency: int = 0
    interval_s: float = 0.0
    cooldown_remaining_s: float = 0.0
    total_requests: int = 0
    successful_requests: int = 0
    rate_limit_429s: int = 0
    consecutive_429s: int = 0
    retries_from_client: int = 0
    total_cooldown_time_s: float = 0.0
    total_instruments: int = 0
    instruments_completed: int = 0
    instruments_remaining: int = 0
    instruments_failed: int = 0

    def to_dict(self) -> dict:
        return {
            "concurrency": self.current_concurrency,
            "interval_s": self.interval_s,
            "cooldown_remaining_s": self.cooldown_remaining_s,
            "total_requests": self.total_requests,
            "successful_requests": self.successful_requests,
            "rate_limit_429s": self.rate_limit_429s,
            "consecutive_429s": self.consecutive_429s,
            "retries_from_client": self.retries_from_client,
            "total_cooldown_time_s": self.total_cooldown_time_s,
            "total_instruments": self.total_instruments,
            "instruments_completed": self.instruments_completed,
            "instruments_remaining": self.instruments_remaining,
            "instruments_failed": self.instruments_failed,
        }


class _CapacityGate:
    """Resizable concurrency gate that never strands a waiter.

    A plain ``asyncio.Semaphore`` cannot be resized: replacing it while
    tasks hold the old instance leaves new waiters blocked on an object
    nobody will ever release into. This gate keeps ONE synchronisation
    object for the limiter's lifetime. Resizing only changes the limit;
    in-flight holders keep their slot, and a release either hands the
    slot to the next waiter or returns capacity to the pool.

    Semantics: ``active`` counts granted slots (including a slot already
    transferred to a waiter). Shrinking below ``active`` lets the current
    holders finish without admitting anyone new until the count falls
    back under the limit.
    """

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._active = 0
        self._waiters: list[Any] = []
        # The event loop that owns ``_active``/``_waiters``; see
        # ``_rebind_if_loop_closed``.
        self._loop: Any | None = None

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def active(self) -> int:
        return self._active

    def _rebind_if_loop_closed(self, loop: Any) -> None:
        """Discard capacity state left behind by an already-closed loop.

        ``run_worker`` executes each job inside its own ``asyncio.run()``, so a
        gate outlives the loop that used it. If that run is cancelled or
        aborted, a holder's ``finally: release()`` may never execute and a
        queued waiter's future dies with its loop — the next job would then
        queue forever behind a slot nobody can release, or behind a future no
        loop will ever complete.

        A closed loop cannot own a live holder, so its slots and queue are
        discarded. A previous loop that is still running is left untouched:
        that is genuine concurrent use of one limiter, not a teardown.
        """
        previous = self._loop
        if previous is loop:
            return
        if previous is not None and not previous.is_closed():
            return
        self._loop = loop
        self._active = 0
        self._waiters.clear()

    async def acquire(self) -> None:
        loop = _asyncio.get_running_loop()
        self._rebind_if_loop_closed(loop)
        if self._active < self._limit:
            self._active += 1
            return
        waiter = loop.create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except _asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # The slot was transferred to us before cancellation; give
                # it back so capacity is not lost.
                self.release()
            else:
                try:
                    self._waiters.remove(waiter)
                except ValueError:  # pragma: no cover - already handed off
                    pass
            raise

    def release(self) -> None:
        if self._active > self._limit:
            # Still over the (shrunken) limit: shrink back to it without
            # admitting a waiter yet.
            self._active -= 1
            return
        while self._waiters:
            waiter = self._waiters.pop(0)
            if waiter.done():
                continue
            # Transfer this slot: active is unchanged.
            waiter.set_result(None)
            return
        if self._active > 0:
            self._active -= 1

    def resize(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        # Grant any capacity the new limit makes available, oldest waiter
        # first. A resize never increases ``active`` beyond the number of
        # slots already granted plus the waiters we admit here.
        while self._waiters and self._active < self._limit:
            waiter = self._waiters.pop(0)
            if waiter.done():
                continue
            self._active += 1
            waiter.set_result(None)


class GlobalRateLimiter:
    """Global adaptive rate limiter shared by all backfill workers.

    This is NOT the same as ``SessionRateLimiter`` (per-user HTTP
    throttling for authenticated endpoints).  ``GlobalRateLimiter``
    gates bulk Upstox backfill traffic: it caps concurrency with a
    semaphore, spaces acquisitions by a dynamic interval, enters a
    global cooldown on 429 responses (honouring ``Retry-After`` when
    supplied, exponential backoff otherwise), and gradually recovers
    throughput after sustained success.

    Deliberately in-process and dependency-free (no Redis) so the
    implementation can be swapped later without changing callers.
    """

    def __init__(
        self,
        config: RateLimiterConfig | None = None,
        max_concurrency: int | None = None,
        **_kwargs: object,
    ):
        self._config = config or RateLimiterConfig()
        cfg = self._config
        if max_concurrency is not None:
            # Legacy positional-style construction
            cfg.initial_concurrency = int(max_concurrency)
        self._concurrency: int = max(
            cfg.min_concurrency, min(cfg.initial_concurrency, cfg.max_concurrency)
        )
        # ONE gate for the limiter's lifetime. Concurrency changes resize
        # it; they never replace it, so waiters and in-flight holders always
        # share the same synchronisation object.
        self._gate = _CapacityGate(self._concurrency)

        self._interval: float = float(cfg.initial_interval)
        self._last_request: float | None = None
        self._cooldown_until: float = 0.0
        self._cooldown_total: float = 0.0
        self._consecutive_429s: int = 0
        # Adaptive state is worker-lifetime, but asyncio synchronization
        # primitives are event-loop-local. The worker currently executes
        # each job through asyncio.run(), so the lock is rebound lazily
        # when the next job enters a different event loop.
        self._lock = _asyncio.Lock()
        self._lock_loop = None

        self._total_requests: int = 0
        self._successful: int = 0
        self._rate_429s: int = 0
        self._retries_from_client: int = 0

        self._total_instruments: int = 0
        self._instruments_done: int = 0
        self._instruments_failed: int = 0

    # -- state ------------------------------------------------------------------

    @property
    def config(self) -> RateLimiterConfig:
        return self._config

    @property
    def concurrency(self) -> int:
        return self._concurrency

    @property
    def interval(self) -> float:
        """Current pacing interval in seconds between acquisitions."""
        return self._interval

    @property
    def cooldown_remaining(self) -> float:
        """Seconds left in the global cooldown (0 when clear)."""
        return max(0.0, self._cooldown_until - time.monotonic())

    # -- worker lifecycle ---------------------------------------------------------

    async def acquire(self) -> None:
        """Acquire capacity AND admission to start one upstream request.

        Admission contract (both conditions must hold at the SAME moment):

        1. **Capacity** — a slot from the one shared :class:`_CapacityGate`.
        2. **Pacing/cooldown** — the current global cooldown has elapsed AND
           the configured minimum interval since the last ADMITTED request
           has elapsed.

        The order matters. Capacity is taken FIRST and the pacing/cooldown
        decision is made afterwards, under the pacing lock, and re-decided on
        every wake-up. A task therefore never reserves a request-start time
        while it is still queued behind an occupied slot: a 429 (or a widened
        interval) recorded while it waits is seen by the decision that
        actually admits it. Deciding pacing first and waiting for capacity
        afterwards let tasks pass the pacing check at different times, queue
        up, and then start their requests together — and let a cooldown
        established during that queueing pass them by.

        Waiting is bounded by the pacing interval (or the remaining cooldown)
        on each iteration, so this is a sleep loop, never a busy loop. The
        pacing lock is held only to decide a deadline, never while sleeping.

        Cancellation never leaks a slot: a coroutine cancelled inside
        :meth:`_CapacityGate.acquire` is handled by the gate (it returns a
        slot already transferred to it), and a coroutine cancelled while
        waiting for pacing releases the slot it already holds.

        ``run_worker`` preserves this limiter across jobs, while each
        historical-ingestion job currently runs inside a fresh
        ``asyncio.run()`` event loop. The adaptive/cooldown state remains
        shared across those loops; only this async mutex is rebound when
        the loop changes.
        """
        await self.acquire_slot()
        try:
            await self.pace_before_fetch()
        except BaseException:
            # Cancelled or interrupted after capacity was granted but before
            # a request was admitted: give the slot back.
            self.release()
            raise

    def _bind_loop(self) -> None:
        """Rebind the pacing mutex when execution moved to a new event loop."""
        loop = _asyncio.get_running_loop()
        if self._lock_loop is not loop:
            self._lock = _asyncio.Lock()
            self._lock_loop = loop

    async def acquire_slot(self) -> None:
        """Take a concurrency slot only, without reserving a request time.

        For callers that do work between reservation and the actual request
        (the option stage writes its RUNNING checkpoint first): pacing must be
        decided at the request, so it is taken separately by
        :meth:`pace_before_fetch`.
        """
        self._bind_loop()
        await self._gate.acquire()

    async def pace_before_fetch(self) -> None:
        """Admit ONE upstream request now, honouring pacing and cooldown.

        Review 4841889169: pacing used to be decided when the concurrency slot
        was granted, so a slow step (a checkpoint commit) before the fetch let
        successive instruments start their requests closer together than the
        interval. Calling this immediately before the request closes that gap;
        the cooldown and interval read here are the current ones, and a 429
        recorded while this coroutine waited is honoured.
        """
        self._bind_loop()
        await self._await_admission()

    async def _await_admission(self) -> None:
        """Wait until pacing and cooldown both permit a request, then admit.

        Must be called while holding a capacity slot. Each pass reads the
        CURRENT interval and cooldown deadline under the pacing lock; when the
        earliest permitted instant has arrived the request is admitted (and
        the admitted-at time recorded), otherwise the coroutine sleeps until
        that instant and re-validates — so a cooldown set during the sleep is
        honoured rather than bypassed.
        """
        while True:
            async with self._lock:
                now = time.monotonic()
                ready_at = now
                if self._last_request is not None:
                    ready_at = max(ready_at, self._last_request + self._interval)
                ready_at = max(ready_at, self._cooldown_until)
                if ready_at <= now:
                    self._last_request = now
                    self._total_requests += 1
                    return
                delay = ready_at - now
            await _asyncio.sleep(delay)

    def release(self) -> None:
        # Never raises: releasing without a matching acquire must not turn a
        # successful run into a failure.
        try:
            self._gate.release()
        except Exception:  # pragma: no cover - defensive
            pass

    @property
    def gate_limit(self) -> int:
        """The concurrency the gate currently admits (observability/tests)."""
        return self._gate.limit

    def _set_concurrency(self, value: int) -> None:
        """Apply a concurrency level to the one shared gate."""
        cfg = self._config
        ceiling = min(cfg.initial_concurrency, cfg.max_concurrency)
        self._concurrency = max(cfg.min_concurrency, min(int(value), ceiling))
        self._gate.resize(self._concurrency)

    def apply_run_ceiling(self, concurrency: int) -> None:
        """Apply one job's requested concurrency ceiling to the shared limiter.

        Adaptive state is worker-lifetime: a reduction earned by a 429 in an
        earlier job must not be undone by the next job's request. The job
        ceiling can therefore only LOWER the current concurrency, never raise
        it back above the adaptively-reduced value. The recovery ceiling
        (``config.initial_concurrency``) is still the job's request, so
        successes may step concurrency back up toward it, never beyond.

        The request also raises ``config.max_concurrency`` when it exceeds it.
        That ceiling defaults to 6 and is the ceiling ``_maybe_increase_
        concurrency`` may recover to, so leaving it in place silently capped a
        larger ``--concurrency`` request at 6 for the whole worker lifetime.

        This mutates the shared config, so jobs sharing one limiter must be
        serialized (``run_worker`` executes one job at a time).
        """
        requested = max(1, int(concurrency))
        if requested > self._config.max_concurrency:
            _backfill_logger.info(
                "GlobalRateLimiter: run ceiling %d exceeds max_concurrency %d; "
                "raising the worker's ceiling to %d",
                requested,
                self._config.max_concurrency,
                requested,
            )
            self._config.max_concurrency = requested
        self._config.initial_concurrency = requested
        target = min(self._concurrency, min(requested, self._config.max_concurrency))
        self._concurrency = max(self._config.min_concurrency, target)
        self._gate.resize(self._concurrency)

    async def on_success(self) -> None:
        """Record a successful request and gradually recover throughput."""
        cfg = self._config
        self._successful += 1
        self._consecutive_429s = 0
        floor = cfg.min_interval * cfg.recovery_floor_pct
        if self._interval > floor:
            self._interval = max(floor, self._interval - cfg.recovery_step)
        await self._maybe_increase_concurrency()

    async def on_429(self, retry_after: float | None = None) -> None:
        """Record a 429: global cooldown, wider interval, adaptive concurrency.

        ``retry_after`` (from the ``Retry-After`` response header) is
        honoured when supplied and positive; otherwise an exponential
        backoff based on consecutive 429s is used.  Either way the
        cooldown is capped at ``cooldown_max``.
        """
        cfg = self._config
        self._rate_429s += 1
        self._consecutive_429s += 1

        if retry_after is not None and retry_after > 0:
            cooldown = float(retry_after)
        else:
            cooldown = cfg.cooldown_base * (
                cfg.cooldown_multiplier ** max(0, self._consecutive_429s - 1)
            )
        cooldown = min(cooldown, cfg.cooldown_max)

        self._cooldown_until = max(self._cooldown_until, time.monotonic() + cooldown)
        self._cooldown_total = cooldown

        # Widen the pacing interval in proportion to the cooldown severity
        self._interval = min(cfg.max_interval, max(self._interval, cooldown))

        # Step concurrency down after sustained 429 storms
        if (
            self._consecutive_429s >= cfg.reduce_concurrency_threshold
            and self._concurrency > cfg.min_concurrency
        ):
            self._set_concurrency(self._concurrency - 1)

    async def on_error(self) -> None:
        """Record a non-429 instrument failure (never throttles)."""
        self._instruments_failed += 1

    async def on_client_retry(self) -> None:
        """Record a retry issued by the HTTP client layer."""
        self._retries_from_client += 1

    async def set_total_instruments(self, count: int) -> None:
        self._total_instruments = count

    async def mark_instrument_done(self) -> None:
        self._instruments_done += 1

    async def reset(self) -> None:
        """Clear all adaptive state, counters, and concurrency ceilings."""
        cfg = self._config
        self._interval = float(cfg.initial_interval)
        self._last_request = None
        self._cooldown_until = 0.0
        self._cooldown_total = 0.0
        self._consecutive_429s = 0
        self._total_requests = 0
        self._successful = 0
        self._rate_429s = 0
        self._retries_from_client = 0
        self._concurrency = max(
            cfg.min_concurrency, min(cfg.initial_concurrency, cfg.max_concurrency)
        )
        self._gate.resize(self._concurrency)

    async def _maybe_increase_concurrency(self) -> None:
        """Step concurrency back toward its configured ceiling after success."""
        cfg = self._config
        ceiling = min(cfg.initial_concurrency, cfg.max_concurrency)
        if self._concurrency < ceiling:
            self._set_concurrency(self._concurrency + 1)

    # -- observability -------------------------------------------------------------

    def snapshot(self) -> RateLimiterMetrics:
        return RateLimiterMetrics(
            current_concurrency=self._concurrency,
            interval_s=self._interval,
            cooldown_remaining_s=self.cooldown_remaining,
            total_requests=self._total_requests,
            successful_requests=self._successful,
            rate_limit_429s=self._rate_429s,
            consecutive_429s=self._consecutive_429s,
            retries_from_client=self._retries_from_client,
            total_cooldown_time_s=self._cooldown_total,
            total_instruments=self._total_instruments,
            instruments_completed=self._instruments_done,
            instruments_remaining=max(0, self._total_instruments - self._instruments_done),
            instruments_failed=self._instruments_failed,
        )

    def log_status(self) -> None:
        """Log the current adaptive state at INFO level (operational data only)."""
        m = self.snapshot()
        _backfill_logger.info(
            "GlobalRateLimiter: concurrency=%d interval=%.3fs cooldown=%.1fs "
            "requests=%d success=%d 429s=%d consecutive_429s=%d instruments=%d/%d",
            m.current_concurrency, m.interval_s, m.cooldown_remaining_s,
            m.total_requests, m.successful_requests, m.rate_limit_429s,
            m.consecutive_429s, m.instruments_completed, m.total_instruments,
        )
