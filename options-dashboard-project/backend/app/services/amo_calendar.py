"""Next-session calendar resolution for paper After Market Orders (Issue #160).

A paper AMO is scheduled for the NEXT verified ``INDEX_DERIVATIVES`` session
open (09:15 IST). "Verified" is the key word: this module refuses to promise a
date the static exchange calendar cannot vouch for.

The only calendar data the app owns is the NSE trading-holiday list in
:mod:`app.services.market_status` (``NSE_TRADING_HOLIDAYS``), plus an explicit
declaration of which years that schedule is verified COMPLETE for
(``NSE_CALENDAR_COVERED_YEARS``). Coverage is taken from the declaration only:
the holiday list records closures, not the full trading calendar, so the mere
presence of a holiday in a year must never be read as "that year is covered".
Extending coverage therefore requires both the year's official holiday list
and an explicit entry in the declaration — never an invented date here.
Outside coverage, scheduling fails closed with ``AMO_CALENDAR_UNAVAILABLE``
instead of assuming every weekday is a trading day.

The session window itself comes from ``SESSION_DEFINITIONS`` (the same source
the execution gate uses), so AMO scheduling can never drift from the market
gate the fill is later validated against.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.services.market_status import (
    INDEX_DERIVATIVES,
    NSE_CALENDAR_COVERED_YEARS,
    NSE_TRADING_HOLIDAYS,
    session_definition,
)
from app.utils.market_time import IST

# Years explicitly declared fully covered in
# ``market_status.NSE_CALENDAR_COVERED_YEARS`` — never derived from the years
# that happen to appear in the holiday list.
CALENDAR_COVERAGE_YEARS: tuple[int, ...] = tuple(sorted(NSE_CALENDAR_COVERED_YEARS))


def _coverage_end(years: tuple[int, ...]) -> date | None:
    """Last fully covered calendar day, or ``None`` when nothing is covered.

    An empty declaration means the app owns NO verified exchange calendar. In
    that case there is no honest end date: returning ``None`` keeps the module
    importable and makes every caller fail closed instead of crashing on an
    import-time ``max(())``.
    """
    if not years:
        return None
    return date(years[-1], 12, 31)


# Last fully covered calendar day (``None`` when the holiday list is empty).
# A target date after this can never be promised: the list has no holidays for
# the following year.
CALENDAR_COVERAGE_END: date | None = _coverage_end(CALENDAR_COVERAGE_YEARS)


def _coverage_span(years: tuple[int, ...]) -> str:
    """Human-readable covered-year span; safe for an empty tuple."""
    if not years:
        return "no verified years"
    if len(years) == 1:
        return str(years[0])
    return f"{years[0]}–{years[-1]}"


# How far ahead to scan for the next session. One year of weekends/holidays
# is far beyond any realistic AMO horizon; exhausting this bound means the
# calendar is unusable and the caller must fail closed.
MAX_LOOKAHEAD_DAYS = 400

CALENDAR_UNAVAILABLE_CODE = "AMO_CALENDAR_UNAVAILABLE"

CALENDAR_UNAVAILABLE_MESSAGE = (
    "AMO scheduling needs an exchange calendar that covers the target session, "
    "but the built-in NSE calendar is verified complete only for "
    f"{_coverage_span(CALENDAR_COVERAGE_YEARS)}. "
    "StrikeNova will not assume a weekday is a trading day. To extend AMO "
    "scheduling past that date, add the next year's official NSE trading "
    "holidays to `NSE_TRADING_HOLIDAYS` and declare the year in "
    "`NSE_CALENDAR_COVERED_YEARS` in app/services/market_status.py "
    "(source: the NSE exchange holiday circular for that year) and redeploy. "
    "No AMO order was scheduled."
)


class AmoCalendarUnavailable(Exception):
    """The exchange calendar cannot authoritatively resolve the target date."""

    code = CALENDAR_UNAVAILABLE_CODE

    def __init__(self, message: str = CALENDAR_UNAVAILABLE_MESSAGE) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class AmoSession:
    """One verified trading session a paper AMO can be scheduled into."""

    trade_date: date
    segment: str
    opens_at: datetime  # IST-aware
    closes_at: datetime  # IST-aware

    @property
    def session_date(self) -> str:
        return self.trade_date.isoformat()


def _session_bounds(day: date, segment: str) -> AmoSession:
    definition = session_definition(segment)
    open_h, open_m = definition.continuous_open
    close_h, close_m = definition.continuous_close
    return AmoSession(
        trade_date=day,
        segment=definition.segment,
        opens_at=datetime.combine(day, time(open_h, open_m), tzinfo=IST),
        closes_at=datetime.combine(day, time(close_h, close_m), tzinfo=IST),
    )


def _is_trading_weekday(day: date) -> bool:
    return day.weekday() < 5 and day not in NSE_TRADING_HOLIDAYS


def _require_coverage(day: date) -> None:
    # No covered years at all means NO date is verified: fail closed for every
    # request rather than letting the weekday test vouch for anything.
    if not CALENDAR_COVERAGE_YEARS or day.year not in CALENDAR_COVERAGE_YEARS:
        raise AmoCalendarUnavailable(
            CALENDAR_UNAVAILABLE_MESSAGE.replace(
                "the target session",
                f"a session on {day.isoformat()}",
            )
        )


def resolve_next_session(
    now: datetime | None = None, segment: str = INDEX_DERIVATIVES
) -> AmoSession:
    """Next verified session open STRICTLY after *now* (IST).

    A request placed before today's open is scheduled for today; a request
    placed during or after today's session (including after the close, which
    is the normal AMO case) is scheduled for the next trading day. Weekends
    and known NSE holidays are skipped. A target date outside the static
    calendar's coverage raises :class:`AmoCalendarUnavailable` — the caller
    must fail closed rather than invent a session.
    """
    local = (now or datetime.now(IST)).astimezone(IST)
    day = local.date()

    today_session = _session_bounds(day, segment)
    if today_session.opens_at <= local:
        day = day + timedelta(days=1)

    for _ in range(MAX_LOOKAHEAD_DAYS):
        _require_coverage(day)
        if _is_trading_weekday(day):
            return _session_bounds(day, segment)
        day = day + timedelta(days=1)

    raise AmoCalendarUnavailable()


def calendar_coverage() -> dict:
    """Machine-readable coverage description for the UI/API."""
    return {
        "covered_years": list(CALENDAR_COVERAGE_YEARS),
        "covers_until": (
            CALENDAR_COVERAGE_END.isoformat() if CALENDAR_COVERAGE_END else None
        ),
        "segment": INDEX_DERIVATIVES,
        "timezone": "Asia/Kolkata",
        "source": (
            "static NSE trading-holiday calendar plus explicit covered-year "
            "declaration (app.services.market_status)"
        ),
    }
