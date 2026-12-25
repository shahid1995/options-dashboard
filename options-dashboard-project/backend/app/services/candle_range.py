"""Bounded historical range + chunk planning for expired option contracts.

The Upstox expired-instrument candle endpoint takes two *inclusive* path
arguments — ``to_date`` and ``from_date`` — and caps the span a single
request may cover.  Setting both arguments to the contract expiry (the
previous behaviour) can only ever return the expiry-day window, never the
contract's lifetime history.

This module is deliberately provider-agnostic in shape and conservative in
its defaults so that any caller can request a bounded, chunked range and
stay inside provider limits.  It never fabricates observations; it only
computes date windows.

Provider notes (Upstox, as of the Issue #211 investigation):

* Expired-instrument contracts and their historical candles require an
  Upstox Plus entitlement; a Standard-plan token receives error
  ``UDAPI1149``.  The API client maps that to ``UpstoxEntitlementError`` so
  callers fail closed instead of retrying or writing partial data.
* The expired candle API accepts ``1minute`` .. ``1day`` intervals.  The
  maximum span per request is smaller for intraday intervals, so chunks
  default to 28 calendar days for minute intervals (a safe "1 month"),
  84 days for hourly, and 365 days for daily.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

# How far before expiry a contract's lifetime history is bounded by default.
# NIFTY/BANKNIFTY options are short-dated (weekly/monthly); 90 days covers
# the longest listed life with margin without requesting an unbounded past.
DEFAULT_CONTRACT_LOOKBACK_DAYS = 90

# Maximum inclusive days a single provider request may cover, per interval.
# Minute intervals: 28 days (safe "1 month").  Hourly: 84 days.  Daily: 365.
DEFAULT_MAX_WINDOW_DAYS: dict[str, int] = {
    "1minute": 28,
    "3minute": 28,
    "5minute": 28,
    "15minute": 28,
    "30minute": 28,
    "1hour": 84,
    "1day": 365,
}


@dataclass(frozen=True)
class CandleRangeChunk:
    """One inclusive ``[from_date, to_date]`` provider request window."""

    from_date: date
    to_date: date

    @property
    def from_iso(self) -> str:
        return self.from_date.isoformat()

    @property
    def to_iso(self) -> str:
        return self.to_date.isoformat()

    @property
    def days(self) -> int:
        return (self.to_date - self.from_date).days + 1


def _as_date(value: date | datetime | str) -> date:
    """Coerce a date, datetime, or ISO-8601 string to a ``date``."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    raise TypeError(f"Unsupported date value: {value!r}")


def max_window_days_for(interval: str, override: int | None = None) -> int:
    """Return the maximum inclusive days per request for ``interval``."""
    if override is not None:
        window = int(override)
    else:
        window = DEFAULT_MAX_WINDOW_DAYS.get(interval, 28)
    if window < 1:
        raise ValueError("max_window_days must be >= 1")
    return window


def build_contract_candle_plan(
    expiry: date | datetime | str,
    interval: str = "3minute",
    lookback_days: int | None = None,
    max_window_days: int | None = None,
) -> list[CandleRangeChunk]:
    """Build the chronological, bounded, chunked request plan for a contract.

    The plan starts at ``expiry - lookback_days`` (never earlier than the
    bounded lookback) and ends at ``expiry`` inclusive.  No chunk ever
    extends past ``expiry`` (a contract cannot have observations after its
    expiry) and none exceeds the provider's per-request window.
    """
    expiry_d = _as_date(expiry)
    lookback = (
        DEFAULT_CONTRACT_LOOKBACK_DAYS
        if lookback_days is None
        else int(lookback_days)
    )
    if lookback < 1:
        raise ValueError("lookback_days must be >= 1")

    window = max_window_days_for(interval, max_window_days)
    start = expiry_d - timedelta(days=lookback)

    chunks: list[CandleRangeChunk] = []
    cursor = start
    while cursor <= expiry_d:
        chunk_end = min(cursor + timedelta(days=window - 1), expiry_d)
        chunks.append(CandleRangeChunk(from_date=cursor, to_date=chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks
