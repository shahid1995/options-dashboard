"""Process-local outbound request budget for scenario-matrix Upstox calls.

Upstox documents per-API, per-user limits of 50 requests/sec, 500/min and
2,000/30min; breaching them returns HTTP 429 (``UDAPI10005``) and repeated
breaches can suspend API access.  The limits below deliberately stay well
under those ceilings so a matrix load (including retries) leaves headroom for
the rest of the connected account's traffic.

This is an in-process safety guard only: separate backend processes do not
share windows, and no state is persisted.  Raw broker tokens are never used
as keys, logged, or returned; buckets are keyed by a SHA-256 fingerprint.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable, Mapping


@dataclass(frozen=True)
class BudgetRule:
    """Maximum outbound attempts allowed in each rolling window."""

    per_second: int
    per_minute: int
    per_half_hour: int

    def windows(self) -> tuple[tuple[float, int], ...]:
        return (
            (1.0, self.per_second),
            (60.0, self.per_minute),
            (1800.0, self.per_half_hour),
        )


# Per token, per category.  Even if every category is saturated at once the
# combined ceiling (29/sec, 150/min, 750/30min) stays below Upstox's
# 50/sec, 500/min, 2,000/30min per-user limits.
MATRIX_BUDGET_RULES: dict[str, BudgetRule] = {
    "option_contracts": BudgetRule(per_second=5, per_minute=30, per_half_hour=150),
    "historical_candles": BudgetRule(per_second=12, per_minute=60, per_half_hour=300),
    "intraday_candles": BudgetRule(per_second=12, per_minute=60, per_half_hour=300),
}

_MAX_WINDOW_SECONDS = 1800.0
_DEFAULT_MAX_TRACKED_KEYS = 1024


def token_fingerprint(token: str) -> str:
    """Return a stable, non-reversible identifier for a broker token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class UpstreamRequestBudget:
    """Thread-safe rolling-window outbound attempt budget.

    Attempts are reserved before the HTTP request is made, so retries consume
    budget exactly like first attempts.  A denied reservation does not emit an
    outbound request and does not record an attempt.

    State memory is bounded by ``max_tracked_keys`` token/category pairs.  On
    capacity pressure, stale buckets are pruned first.  If the tracker is still
    full, new token/category buckets are denied (fail closed) so live windows
    are never discarded and a token cannot regain budget by eviction.
    """

    def __init__(
        self,
        rules: Mapping[str, BudgetRule] | None = None,
        clock: Callable[[], float] | None = None,
        max_tracked_keys: int = _DEFAULT_MAX_TRACKED_KEYS,
    ):
        if max_tracked_keys < 1:
            raise ValueError("max_tracked_keys must be positive")
        self._rules = dict(MATRIX_BUDGET_RULES if rules is None else rules)
        self._clock = clock or time.monotonic
        self._max_tracked_keys = max_tracked_keys
        self._lock = threading.Lock()
        self._attempts: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    @property
    def tracked_key_count(self) -> int:
        """Number of in-memory token/category buckets (never exposes tokens)."""
        with self._lock:
            return len(self._attempts)

    def try_acquire(self, token: str | None, category: str) -> bool:
        """Reserve one outbound attempt for ``token``/``category``.

        Returns ``True`` when the attempt fits within every window, otherwise
        ``False``.  Unknown categories and empty tokens are denied.
        """
        if not isinstance(token, str) or not token:
            return False
        rule = self._rules.get(category)
        if rule is None:
            return False
        if any(limit <= 0 for _, limit in rule.windows()):
            return False

        key = (token_fingerprint(token), category)
        with self._lock:
            now = self._clock()
            timestamps = self._attempts.get(key)
            if timestamps is None:
                if not self._ensure_capacity(now):
                    return False
                timestamps = deque()
                self._attempts[key] = timestamps
            else:
                self._attempts.move_to_end(key)

            self._prune_bucket(timestamps, now)
            for window, limit in rule.windows():
                cutoff = now - window
                used = sum(1 for stamp in timestamps if stamp > cutoff)
                if used >= limit:
                    return False

            timestamps.append(now)
            return True

    def _prune_bucket(self, timestamps: deque[float], now: float) -> None:
        oldest_allowed = now - _MAX_WINDOW_SECONDS
        while timestamps and timestamps[0] <= oldest_allowed:
            timestamps.popleft()

    def _ensure_capacity(self, now: float) -> bool:
        if len(self._attempts) < self._max_tracked_keys:
            return True
        for key in list(self._attempts):
            timestamps = self._attempts[key]
            self._prune_bucket(timestamps, now)
            if not timestamps:
                del self._attempts[key]
                if len(self._attempts) < self._max_tracked_keys:
                    return True
        return len(self._attempts) < self._max_tracked_keys

    def prune_expired(self, now: float | None = None) -> int:
        """Drop buckets with no attempts inside the 30-minute window.

        Returns the number of removed buckets.  ``now`` defaults to the
        configured clock and is mostly useful for deterministic tests.
        """
        current = self._clock() if now is None else now
        removed = 0
        with self._lock:
            for key in list(self._attempts):
                timestamps = self._attempts[key]
                self._prune_bucket(timestamps, current)
                if not timestamps:
                    del self._attempts[key]
                    removed += 1
        return removed


# Shared across matrix services in this backend process.
matrix_upstream_budget = UpstreamRequestBudget()
