"""NSE market status engine for the paper-trading platform.

This is the single source of truth for the market-hours execution gate.
Every paper order — manual BUY/SELL, strategy-generated, or automated — must
pass ``require_market_open`` in ``app/routers/paper.py`` before anything is
executed, and the check happens at the exact moment of execution, never from
a stale UI state.

The engine is SEGMENT-AWARE and CONTRACT-AWARE:

* Session definitions are explicit per segment (EQUITY_CASH,
  EQUITY_DERIVATIVES, INDEX_DERIVATIVES, STOCK_DERIVATIVES, CURRENCY,
  COMMODITY). NSE F&O follows the December 7, 2026 schedule: index and stock
  derivatives trade 09:15–15:45 IST, except an expiring index derivative
  contract on its own expiry day, which trades 09:15–15:30 IST. Cash and
  other segments keep their own windows.
* Upstox is authoritative. ``GET /market/status/{exchange}`` is called with
  the exchange identifier documented for that endpoint (NFO for NSE F&O,
  NSE for equity cash, CDS for currency, MCX for commodities, NSCOM for NSE
  commodities). A validated, current ``NORMAL_OPEN`` response is authoritative
  for the actual exchange session, including announced special sessions on a
  weekend or holiday. Only ``NORMAL_OPEN`` authorizes orders, and contract
  specific restrictions (expired or expiring index contracts after their
  expiry-day cutoff) still apply.
* Execution-critical gates fail closed. An authentication rejection is always
  surfaced. Network, timeout, HTTP 5xx, and missing-credential conditions never
  produce an executable ``open`` result from the local calendar; they return an
  explicit unknown state (or a calendar ``closed`` state when it independently
  rejects the session). The local calendar remains available for informational
  display callers that explicitly opt in via ``allow_calendar_fallback=True``.
  It models the segment window, the contract expiry cutoff, weekends and the
  NSE trading holiday list. A malformed/unknown contract expiry or an invalid
  exchange request fails closed instead of falling back to an optimistic
  calendar result.
* Unknown is returned only if neither source can determine a safe status.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from app.brokers.domain.enums import BROKER_ID_UPSTOX
from app.brokers.domain.errors import BrokerErrorCode
from app.brokers.gateway import gateway

logger = logging.getLogger(__name__)

from app.utils.market_time import IST

# ---- Segments & configurable session definitions ----------------------------

INDEX_DERIVATIVES = "INDEX_DERIVATIVES"
EQUITY_CASH = "EQUITY_CASH"
EQUITY_DERIVATIVES = "EQUITY_DERIVATIVES"
STOCK_DERIVATIVES = "STOCK_DERIVATIVES"
CURRENCY = "CURRENCY"
COMMODITY = "COMMODITY"

SEGMENTS = (
    EQUITY_CASH,
    EQUITY_DERIVATIVES,
    INDEX_DERIVATIVES,
    STOCK_DERIVATIVES,
    CURRENCY,
    COMMODITY,
)

# Segment → Upstox MARKET-STATUS exchange identifier. These are the values
# documented for GET /market/status/{exchange}; they are NOT instrument-key
# segments (NSE_FO remains valid for instrument keys, option-chain identities,
# etc. and must not be globally replaced).
SEGMENT_MARKET_STATUS_EXCHANGE = {
    EQUITY_CASH: "NSE",
    EQUITY_DERIVATIVES: "NFO",
    INDEX_DERIVATIVES: "NFO",
    STOCK_DERIVATIVES: "NFO",
    CURRENCY: "CDS",
    COMMODITY: "MCX",
}

# Segment → Upstox INSTRUMENT-KEY segment. Kept separate so an endpoint's
# identifier can never be reused for another API by mistake.
SEGMENT_INSTRUMENT_SEGMENT = {
    EQUITY_CASH: "NSE_EQ",
    EQUITY_DERIVATIVES: "NSE_FO",
    INDEX_DERIVATIVES: "NSE_FO",
    STOCK_DERIVATIVES: "NSE_FO",
    CURRENCY: "NSE_CD",
    COMMODITY: "MCX_COMM",
}

# Backwards-compatible alias: historical callers/tests import SEGMENT_EXCHANGE.
# It now points at the documented market-status exchange identifiers.
SEGMENT_EXCHANGE = SEGMENT_MARKET_STATUS_EXCHANGE

# Index underlyings supported by the platform (index vs stock derivative
# classification for the expiry-day cutoff).
INDEX_UNDERLYINGS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"})
INDEX_SYMBOL_PREFIXES = tuple(sorted(INDEX_UNDERLYINGS))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_index_symbol(symbol: str | None) -> bool:
    """Whether *symbol* is a supported index underlying (default: index).

    Derivatives in this product default to index contracts; only an explicit
    non-index symbol is classified as a stock derivative. This keeps legacy
    callers that omit a symbol on the conservative index expiry-day rule.
    """
    normalized = (symbol or "").strip().upper()
    if not normalized:
        return True
    if normalized in INDEX_UNDERLYINGS:
        return True
    for prefix in INDEX_SYMBOL_PREFIXES:
        if normalized.startswith(prefix) and len(normalized) > len(prefix):
            suffix = normalized[len(prefix):]
            if any(ch.isdigit() for ch in suffix):
                # e.g. NIFTY26DECFUT; plain stock tickers are not prefixes.
                return True
    return False


def segment_for_symbol(symbol: str | None) -> str:
    """Return the derivatives segment for a symbol (unknown → index)."""
    return INDEX_DERIVATIVES if is_index_symbol(symbol) else STOCK_DERIVATIVES


@dataclass(frozen=True)
class SessionDefinition:
    """One segment's explicit session definition (configurable, not hard-coded)."""

    segment: str
    timezone: str
    continuous_open: tuple[int, int]  # (hour, minute) IST
    continuous_close: tuple[int, int]  # (hour, minute) IST
    trading_allowed: bool = True
    session: str = "CONTINUOUS"  # NORMAL continuous-trading session kind
    expiry_day_close: tuple[int, int] | None = None  # expiring index contract cutoff


SESSION_DEFINITIONS: dict[str, SessionDefinition] = {
    # NSE circular NSE/FAOP/77356 (effective 2026-12-07): index derivatives
    # 09:15–15:45, expiring index contracts 09:15–15:30 on their expiry day;
    # stock derivatives 09:15–15:45 including expiry day; cash unchanged.
    INDEX_DERIVATIVES: SessionDefinition(
        INDEX_DERIVATIVES, "Asia/Kolkata", (9, 15), (15, 45),
        expiry_day_close=(15, 30),
    ),
    EQUITY_DERIVATIVES: SessionDefinition(EQUITY_DERIVATIVES, "Asia/Kolkata", (9, 15), (15, 45)),
    STOCK_DERIVATIVES: SessionDefinition(STOCK_DERIVATIVES, "Asia/Kolkata", (9, 15), (15, 45)),
    EQUITY_CASH: SessionDefinition(EQUITY_CASH, "Asia/Kolkata", (9, 15), (15, 30)),
    CURRENCY: SessionDefinition(CURRENCY, "Asia/Kolkata", (9, 0), (17, 0)),
    COMMODITY: SessionDefinition(COMMODITY, "Asia/Kolkata", (9, 0), (23, 30)),
}


def session_definition(segment: str) -> SessionDefinition:
    """Explicit session definition for a segment (unknown → INDEX_DERIVATIVES)."""
    return SESSION_DEFINITIONS.get(segment, SESSION_DEFINITIONS[INDEX_DERIVATIVES])


# NSE (Equity Derivatives / F&O segment) trading holidays. Used only by the
# local-calendar fallback when Upstox is unreachable, so the engine still
# knows holidays are closed. Weekends are handled by the weekday rule.
NSE_TRADING_HOLIDAYS: frozenset[date] = frozenset(
    {
        # ---- 2025 ----
        date(2025, 2, 26),  # Maha Shivratri
        date(2025, 3, 14),  # Holi
        date(2025, 3, 31),  # Id-Ul-Fitr
        date(2025, 4, 10),  # Shri Mahavir Jayanti
        date(2025, 4, 14),  # Dr. Ambedkar Jayanti
        date(2025, 4, 18),  # Good Friday
        date(2025, 5, 1),   # Maharashtra Day
        date(2025, 5, 12),  # Buddha Purnima
        date(2025, 8, 15),  # Independence Day
        date(2025, 8, 27),  # Muharram
        date(2025, 10, 2),  # Gandhi Jayanti
        date(2025, 10, 21),  # Diwali Laxmi Puja
        date(2025, 10, 22),  # Diwali Balipratipada
        date(2025, 11, 5),  # Guru Nanak Jayanti
        date(2025, 12, 25),  # Christmas
        # ---- 2026 ----
        date(2026, 1, 26),  # Republic Day
        date(2026, 3, 3),   # Holi
        date(2026, 3, 26),  # Ram Navami
        date(2026, 3, 31),  # Mahavir Jayanti
        date(2026, 4, 3),   # Good Friday
        date(2026, 4, 14),  # Dr. Baba Saheb Ambedkar Jayanti
        date(2026, 5, 1),   # Maharashtra Day
        date(2026, 5, 28),  # Bakri Id / Eid ul-Adha
        date(2026, 6, 26),  # Muharram
        date(2026, 9, 14),  # Ganesh Chaturthi
        date(2026, 10, 2),  # Mahatma Gandhi Jayanti
        date(2026, 10, 20), # Dasara
        date(2026, 11, 8),  # Diwali Laxmi Pujan (Sunday — Muhurat trading only)
        date(2026, 11, 10), # Diwali Balipratipada
        date(2026, 11, 24), # Guru Nanak Jayanti
        date(2026, 12, 25), # Christmas
    }
)

# NSE F&O close (IST) from December 7, 2026. Kept as module constants for
# compatibility; per-segment times come from ``SESSION_DEFINITIONS``.
MARKET_OPEN_MINUTES = 9 * 60 + 15
MARKET_CLOSE_MINUTES = 15 * 60 + 45

MARKET_STATUS_DATE_TOLERANCE_MINUTES = 15
INDEX_EXPIRY_DAY_CLOSE_MINUTES = 15 * 60 + 30

# The only Upstox market status that authorizes order execution.
UPSTOX_OPEN_STATUSES = frozenset({"NORMAL_OPEN"})

# Documented ordinary statuses from the Upstox Market Status Appendix.
UPSTOX_CLOSED_STATUSES = frozenset({"NORMAL_CLOSE"})
UPSTOX_TRANSITION_STATUSES = frozenset({
    "PRE_OPEN_START", "PRE_OPEN_END", "PRE_OPEN_M_END",
    "CLOSING_START", "CLOSING_END",
})

# Documented Closing Auction Session (CAS) statuses. These belong to the
# optional ``cas_eligible_status`` object and never authorize ordinary trading.
UPSTOX_CAS_STATUSES = frozenset({
    "CTS_CLOSE", "CAS_LM_START", "CAS_M_STOP", "CAS_STOP",
})

# Recognized values are limited to the current official appendix. Any other
# value is unverifiable and fails closed.
UPSTOX_DOCUMENTED_STATUSES = (
    UPSTOX_OPEN_STATUSES | UPSTOX_CLOSED_STATUSES
    | UPSTOX_TRANSITION_STATUSES | UPSTOX_CAS_STATUSES
)


def session_state_for(upstream: str, segment: str = INDEX_DERIVATIVES) -> str:
    """Map a documented upstream status to an explicit session state.

    OPEN is the only state that authorizes orders. CLOSING_AUCTION is only
    ever derived for the cash segment (SEBI's Closing Auction Session) — an
    F&O feed's closing phase is a TRANSITION, never a cash-style auction.
    """
    upstream = (upstream or "").strip().upper()
    if upstream in UPSTOX_OPEN_STATUSES:
        return "OPEN"
    if upstream in UPSTOX_CAS_STATUSES:
        return "CLOSING_AUCTION" if segment == EQUITY_CASH else "TRANSITION"
    if upstream in UPSTOX_TRANSITION_STATUSES:
        if upstream in {"CLOSING_START", "CLOSING_END"} and segment == EQUITY_CASH:
            return "CLOSING_AUCTION"
        return "TRANSITION"
    if upstream in UPSTOX_CLOSED_STATUSES:
        return "CLOSED"
    return "UNKNOWN"


@dataclass(frozen=True)
class MarketStatus:
    """Resolved market status for the paper-trading execution gate."""

    status: Literal["open", "closed", "unknown"]
    source: Literal["upstox", "calendar", "none"]
    trade_date: str | None
    checked_at: str
    message: str
    error: str | None = None
    segment: str = INDEX_DERIVATIVES
    session_state: str = "UNKNOWN"  # OPEN | CLOSING_AUCTION | TRANSITION | CLOSED | UNKNOWN
    timezone: str = "Asia/Kolkata"
    trading_allowed: bool = False
    cas_status: str | None = None

    @property
    def open(self) -> bool:
        return self.status == "open"


def ist_now() -> datetime:
    """Current wall-clock time in India Standard Time."""
    return datetime.now(IST)


def _parse_iso_date(value) -> date | None:
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _contract_eligibility(
    day: date,
    minutes: float,
    definition: SessionDefinition,
    segment: str,
    expiries=None,
    contracts=None,
) -> tuple[str, str] | None:
    """Evaluate contract-specific eligibility (expired / expiry-day cutoff).

    Returns ``(status, message)`` when a contract blocks the request, else
    ``None``. For a multi-leg group every supplied contract is evaluated; if
    any leg is ineligible the whole group is rejected.
    """
    items: list[tuple[object, bool]] = []  # (raw_expiry, is_index_contract)
    if expiries is not None:
        if not isinstance(expiries, (list, tuple)):
            return ("unknown", "Contract expiry metadata is malformed; eligibility cannot be verified.")
        for raw in expiries:
            items.append((raw, segment == INDEX_DERIVATIVES))
    if contracts is not None:
        if not isinstance(contracts, (list, tuple)):
            return ("unknown", "Contract metadata is malformed; eligibility cannot be verified.")
        for contract in contracts:
            if not isinstance(contract, dict):
                return ("unknown", "Contract metadata is malformed; eligibility cannot be verified.")
            symbol = contract.get("symbol")
            raw_expiry = contract.get("expiry", contract.get("expiration_date"))
            contract_segment = (
                segment_for_symbol(symbol) if symbol else segment
            )
            items.append((raw_expiry, contract_segment == INDEX_DERIVATIVES))
    if not items:
        return None

    expiring_index_today = False
    for raw, is_index_contract in items:
        expiry = _parse_iso_date(raw)
        if expiry is None:
            return (
                "unknown",
                "Contract expiry is missing or malformed; execution eligibility cannot be verified.",
            )
        if expiry < day:
            return (
                "closed",
                f"Contract expiry {expiry.isoformat()} is before the trade date "
                f"{day.isoformat()} — contract is no longer eligible.",
            )
        if is_index_contract and expiry == day:
            expiring_index_today = True

    expiry_close = definition.expiry_day_close or session_definition(INDEX_DERIVATIVES).expiry_day_close
    if expiring_index_today and expiry_close:
        cutoff_h, cutoff_m = expiry_close
        cutoff_minutes = cutoff_h * 60 + cutoff_m
        if minutes >= cutoff_minutes:
            return (
                "closed",
                f"Expiring index derivative contract ceased trading at "
                f"{cutoff_h:02d}:{cutoff_m:02d} IST on its expiry day.",
            )
    return None


def calendar_status(
    when: datetime | None = None,
    segment: str = INDEX_DERIVATIVES,
    *,
    expiries=None,
    contracts=None,
) -> MarketStatus:
    """Deterministic NSE calendar status (weekday + holidays + hours + expiry).

    Uses the segment's explicit session definition, the contract expiry
    cutoff, and the NSE holiday list. Half-open window: open at 09:15:00,
    closed at 15:45:00 (or 15:30:00 for an expiring index contract).
    """
    when = when or ist_now()
    local = when.astimezone(IST)
    definition = session_definition(segment)
    open_h, open_m = definition.continuous_open
    close_h, close_m = definition.continuous_close
    day = local.date()
    minutes = local.hour * 60 + local.minute + local.second / 60
    open_minutes = open_h * 60 + open_m
    close_minutes = close_h * 60 + close_m
    checked_at = when.isoformat()

    if local.weekday() >= 5:
        return MarketStatus(
            "closed", "calendar", day.isoformat(), checked_at,
            "Weekend — NSE is closed (Saturday/Sunday).",
            segment=segment, session_state="CLOSED",
        )
    if day in NSE_TRADING_HOLIDAYS:
        return MarketStatus(
            "closed", "calendar", day.isoformat(), checked_at,
            f"NSE trading holiday ({day.strftime('%d %b %Y')}).",
            segment=segment, session_state="CLOSED",
        )
    if minutes < open_minutes:
        return MarketStatus(
            "closed", "calendar", day.isoformat(), checked_at,
            f"Before the {open_h:02d}:{open_m:02d} IST market open.",
            segment=segment, session_state="CLOSED",
        )

    contract_issue = _contract_eligibility(
        day, minutes, definition, segment, expiries=expiries, contracts=contracts
    )
    if contract_issue is not None:
        issue_status, issue_message = contract_issue
        return MarketStatus(
            issue_status, "calendar", day.isoformat(), checked_at, issue_message,
            error=issue_message if issue_status == "unknown" else None,
            segment=segment,
            session_state="UNKNOWN" if issue_status == "unknown" else "CLOSED",
        )

    if minutes >= close_minutes:
        return MarketStatus(
            "closed", "calendar", day.isoformat(), checked_at,
            f"After the {close_h:02d}:{close_m:02d} IST market close.",
            segment=segment, session_state="CLOSED",
        )
    return MarketStatus(
        "open", "calendar", day.isoformat(), checked_at,
        f"Within {definition.segment} market hours (Mon–Fri "
        f"{open_h:02d}:{open_m:02d}–{close_h:02d}:{close_m:02d} IST).",
        segment=segment, session_state="OPEN", trading_allowed=definition.trading_allowed,
    )


def _is_auth_rejection(exc: BaseException) -> bool:
    """Whether *exc* is Upstox explicitly rejecting the credential (401/403)."""
    from app.brokers.domain.errors import BrokerError, BrokerErrorCode

    if not isinstance(exc, BrokerError):
        return False
    if exc.status_code in (401, 403):
        return True
    return exc.code in BrokerErrorCode.SESSION_CODES


def _is_invalid_exchange_error(exc: BaseException) -> bool:
    """Whether *exc* is an HTTP 400 rejected market-status exchange request."""
    status_code = getattr(exc, "status_code", None)
    return status_code == 400


def _exchange_date_is_current(updated_ist: datetime, now_ist: datetime) -> bool:
    """Whether an Upstox timestamp date is acceptable for the current exchange date.

    The normal case is an identical IST date. Around the IST midnight rollover a
    response may still carry the previous exchange date; accept it only when both
    the current time and the timestamp are within
    ``MARKET_STATUS_DATE_TOLERANCE_MINUTES`` of midnight, so genuinely stale
    responses still fail closed.
    """
    if updated_ist.date() == now_ist.date():
        # Future timestamps on the same day are rejected.
        if (now_ist - updated_ist).total_seconds() < 0:
            return False
        return True
    if updated_ist.date() != now_ist.date() - timedelta(days=1):
        return False
    # Reject future timestamps.
    delta = (now_ist - updated_ist).total_seconds()
    if delta < 0:
        return False
    # Current time must be within the first 900 seconds after midnight (inclusive).
    now_seconds_after_midnight = (
        now_ist.hour * 3600 + now_ist.minute * 60 + now_ist.second
    )
    if now_seconds_after_midnight > MARKET_STATUS_DATE_TOLERANCE_MINUTES * 60:
        return False
    # Maximum permitted age is 900 seconds, inclusive.
    if delta > MARKET_STATUS_DATE_TOLERANCE_MINUTES * 60:
        return False
    return True


def _parse_epoch_ms(value):
    """Parse an Upstox millisecond epoch timestamp into an aware UTC datetime."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_market_status_response(
    body,
    exchange: str,
    now_ist: datetime,
    segment: str = "INDEX_DERIVATIVES",
) -> tuple[str | None, str | None, str | None, str | None]:
    """Validate the documented Upstox market-status response contract.

    Returns ``(upstream_status, exchange_date, cas_status, error)``. The
    documented fields are ``status``, ``data.exchange``, ``data.status``,
    ``data.last_updated`` (milliseconds), and optional ``data.cas_eligible_status``.
    ``trade_date`` is not part of the documented contract and is neither required
    nor used. A missing, malformed, stale, mismatched, or unrecognized value is
    unverifiable and returns an error so callers fail closed.
    """
    if not isinstance(body, dict):
        return None, None, None, "Upstox returned a non-object market-status response."
    if body.get("status") != "success":
        return None, None, None, "Upstox market-status envelope did not report success."
    data = body.get("data")
    if not isinstance(data, dict):
        return None, None, None, "Upstox market-status response has no data object."

    response_exchange = data.get("exchange")
    if not isinstance(response_exchange, str) or not response_exchange.strip():
        return None, None, None, "Upstox market-status response omitted the exchange identifier."
    if response_exchange.strip().upper() != exchange.upper():
        return None, None, None, (
            f"Upstox market-status response exchange '{response_exchange}' does not match "
            f"the requested exchange '{exchange}'."
        )

    raw_status = data.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return None, None, None, "Upstox market-status response omitted the status value."
    upstream = raw_status.strip().upper()
    if upstream not in UPSTOX_DOCUMENTED_STATUSES:
        return None, None, None, f"Unrecognized Upstox market status '{upstream}'."

    # last_updated is a documented required field. Its epoch-millisecond value
    # must resolve to the current exchange date in IST. The docs do not promise
    # an update frequency, so no arbitrary age threshold is invented here.
    if "last_updated" not in data or data.get("last_updated") is None:
        return None, None, None, "Upstox market-status response omitted the required last_updated timestamp."
    updated_at = _parse_epoch_ms(data.get("last_updated"))
    if updated_at is None:
        return None, None, None, "Upstox market-status response contained a malformed last_updated."
    updated_ist = updated_at.astimezone(IST)
    exchange_date = updated_ist.date()
    if not _exchange_date_is_current(updated_ist, now_ist):
        return None, exchange_date.isoformat(), None, (
            f"Upstox market-status last_updated date {exchange_date.isoformat()} is stale "
            f"for the current exchange date {now_ist.date().isoformat()}."
        )

    cas_status = None
    cas = data.get("cas_eligible_status")
    cash_segment = segment == EQUITY_CASH
    if cas is not None:
        # Optional CAS data. For non-cash segments any malformed/stale/
        # unrecognized CAS value is ignored (cas_status=None) so it cannot
        # block an otherwise valid main market-status response. For cash
        # segments the same failures fail closed, because CAS governs the
        # closing auction there.
        def _cas_fail(message: str):
            if cash_segment:
                return ("FAIL", message)
            return ("IGNORE", None)

        if not isinstance(cas, dict):
            verdict, msg = _cas_fail(
                "Upstox market-status cas_eligible_status must be an object."
            )
            if verdict == "FAIL":
                return None, exchange_date.isoformat(), None, msg
            cas_status = None
        else:
            raw_cas = cas.get("status")
            if not isinstance(raw_cas, str) or not raw_cas.strip():
                verdict, msg = _cas_fail(
                    "Upstox market-status cas_eligible_status omitted its status value."
                )
                if verdict == "FAIL":
                    return None, exchange_date.isoformat(), None, msg
                cas_status = None
            else:
                candidate = raw_cas.strip().upper()
                if candidate not in UPSTOX_DOCUMENTED_STATUSES:
                    verdict, msg = _cas_fail(
                        f"Unrecognized Upstox CAS market status '{candidate}'."
                    )
                    if verdict == "FAIL":
                        return None, exchange_date.isoformat(), None, msg
                    cas_status = None
                elif "last_updated" not in cas or cas.get("last_updated") is None:
                    verdict, msg = _cas_fail(
                        "Upstox market-status cas_eligible_status omitted its last_updated timestamp."
                    )
                    if verdict == "FAIL":
                        return None, exchange_date.isoformat(), None, msg
                    cas_status = None
                else:
                    cas_updated = _parse_epoch_ms(cas.get("last_updated"))
                    if cas_updated is None:
                        verdict, msg = _cas_fail(
                            "Upstox market-status cas_eligible_status contained a malformed last_updated."
                        )
                        if verdict == "FAIL":
                            return None, exchange_date.isoformat(), None, msg
                        cas_status = None
                    elif not _exchange_date_is_current(cas_updated.astimezone(IST), now_ist):
                        verdict, msg = _cas_fail(
                            "Upstox market-status cas_eligible_status last_updated is stale for the "
                            "current exchange date."
                        )
                        if verdict == "FAIL":
                            return None, exchange_date.isoformat(), None, msg
                        cas_status = None
                    else:
                        cas_status = candidate

    return upstream, exchange_date.isoformat(), cas_status, None


async def get_market_status(
    access_token: str | None,
    now: datetime | None = None,
    segment: str = INDEX_DERIVATIVES,
    *,
    expiries=None,
    contracts=None,
    surface_auth_rejection: bool = False,
    allow_calendar_fallback: bool = False,
) -> MarketStatus:
    """Resolve the current market status for one segment and contract set.

    Upstox is authoritative (called with the documented market-status
    exchange identifier). A validated, current ``NORMAL_OPEN`` response
    authorizes the actual exchange session, including announced special
    sessions on a weekend or holiday. Contract-specific restrictions (expired
    contracts and the expiring-index 15:30 cutoff on its expiry day) still
    apply to upstream opens. Non-open, malformed, stale, mismatched, invalid-
    exchange, and unrecognized responses fail closed.

    Fail-closed is the default for execution-critical callers:

    * Authentication rejections (401/403) are always surfaced as
      :class:`BrokerError` for Analytics Token, OAuth, and legacy credentials.
    * Network, timeout, HTTP 5xx, or other upstream availability failures return
      ``unknown`` (never calendar ``open``). The calendar may still return
      ``closed`` when it independently proves the session is closed.
    * No credential returns ``unknown`` unless the caller explicitly opts into
      informational display fallback.

    ``allow_calendar_fallback=True`` is ONLY for read-only informational
    surfaces such as the market-status badge. Execution gates never set it.
    ``surface_auth_rejection`` is retained for compatibility; authentication
    rejections are surfaced regardless of its value.
    """
    _ = surface_auth_rejection
    when = now or ist_now()
    now_ist = when.astimezone(IST)
    checked_at = when.isoformat()
    definition = session_definition(segment)
    exchange = SEGMENT_MARKET_STATUS_EXCHANGE.get(
        segment, SEGMENT_MARKET_STATUS_EXCHANGE[INDEX_DERIVATIVES]
    )
    local = calendar_status(
        when, segment=segment, expiries=expiries, contracts=contracts
    )

    if access_token:
        try:
            adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access_token)
            body = await adapter.get_market_status(exchange=exchange)
            upstream, trade_date, cas_status, parse_error = _parse_market_status_response(
                body, exchange, now_ist, segment=segment
            )
            if parse_error:
                logger.warning(
                    "Upstox market status rejected for exchange=%s: %s",
                    exchange, parse_error,
                )
                return MarketStatus(
                    "closed", "upstox", trade_date, checked_at,
                    f"Upstox {exchange} market-status response could not be verified — "
                    "orders are blocked.",
                    error=parse_error,
                    segment=segment, session_state="UNKNOWN",
                )

            if upstream in UPSTOX_OPEN_STATUSES:
                if not definition.trading_allowed:
                    return MarketStatus(
                        "closed", "upstox", trade_date, checked_at,
                        f"{definition.segment} trading is not enabled.",
                        segment=segment, session_state="CLOSED",
                    )
                # Upstox is authoritative for the session itself (weekend,
                # holiday, special session, or revised hours). Only contract
                # specific restrictions are checked locally.
                day = now_ist.date()
                minutes = now_ist.hour * 60 + now_ist.minute + now_ist.second / 60
                contract_issue = _contract_eligibility(
                    day, minutes, definition, segment,
                    expiries=expiries, contracts=contracts,
                )
                if contract_issue is not None:
                    issue_status, issue_message = contract_issue
                    if issue_status == "unknown":
                        return MarketStatus(
                            "unknown", "none", trade_date, checked_at,
                            "Upstox reports the exchange open, but contract "
                            f"eligibility could not be verified: {issue_message}",
                            error=issue_message,
                            segment=segment, session_state="UNKNOWN",
                        )
                    return MarketStatus(
                        "closed", "upstox", trade_date, checked_at,
                        f"Upstox reports {exchange} NORMAL_OPEN, but contract "
                        f"eligibility blocks execution: {issue_message}",
                        segment=segment, session_state="CLOSED",
                    )
                # CAS is reported separately and applies only to cash-eligible
                # securities. It never authorizes F&O or overrides NFO.
                if segment == EQUITY_CASH and cas_status in UPSTOX_CAS_STATUSES:
                    return MarketStatus(
                        "closed", "upstox", trade_date, checked_at,
                        f"Upstox reports {exchange} CAS status '{cas_status}' — "
                        "cash closing-auction orders are blocked.",
                        segment=segment, session_state="CLOSING_AUCTION",
                        cas_status=cas_status,
                    )
                return MarketStatus(
                    "open", "upstox", trade_date, checked_at,
                    f"Upstox reports {exchange} market status OPEN "
                    f"({definition.segment}).",
                    segment=segment, session_state="OPEN", trading_allowed=True,
                    cas_status=cas_status,
                )

            if upstream in UPSTOX_CLOSED_STATUSES:
                return MarketStatus(
                    "closed", "upstox", trade_date, checked_at,
                    f"Upstox reports {exchange} market status CLOSED.",
                    segment=segment, session_state="CLOSED",
                    cas_status=cas_status,
                )

            session_state = session_state_for(upstream, segment)
            return MarketStatus(
                "closed", "upstox", trade_date, checked_at,
                f"Upstox reports {exchange} market status '{upstream}' — "
                "orders are blocked.",
                segment=segment, session_state=session_state,
                cas_status=cas_status,
            )
        except Exception as exc:  # canonical BrokerError, network timeouts, ...
            # Authentication failures are ALWAYS surfaced for strict callers,
            # regardless of credential source or the legacy flag. Only an
            # explicit informational/display caller may use the calendar.
            if _is_auth_rejection(exc):
                if allow_calendar_fallback:
                    logger.warning(
                        "Upstox market status rejected the credential for exchange=%s; "
                        "using informational calendar fallback",
                        exchange,
                    )
                else:
                    raise
            elif getattr(exc, "code", None) == BrokerErrorCode.INVALID_MARKET_DATA:
                logger.warning(
                    "Upstox market status response malformed/unreadable for "
                    "exchange=%s; failing closed",
                    exchange,
                )
                return MarketStatus(
                    "closed", "upstox", None, checked_at,
                    f"Upstox {exchange} market-status response could not be parsed — "
                    "orders are blocked.",
                    error="Upstox market-status response was malformed or unreadable",
                    segment=segment, session_state="UNKNOWN",
                )
            elif _is_invalid_exchange_error(exc):
                logger.error(
                    "Upstox market-status exchange identifier rejected for exchange=%s "
                    "(HTTP 400); failing closed",
                    exchange,
                )
                return MarketStatus(
                    "closed", "none", None, checked_at,
                    "Upstox rejected the market-status exchange identifier — "
                    "orders are blocked.",
                    error=f"Upstox market status HTTP 400 for exchange '{exchange}'",
                    segment=segment, session_state="UNKNOWN",
                )
            elif allow_calendar_fallback:
                logger.warning(
                    "Upstox market status unavailable for exchange=%s (%s); "
                    "using informational calendar fallback",
                    exchange, type(exc).__name__,
                )
            else:
                # Upstox is unavailable (5xx, network, timeout, maintenance,
                # ...). Fail closed: the local calendar may independently
                # prove the session closed, but it must never authorize open.
                logger.warning(
                    "Upstox market status unavailable for exchange=%s (%s); "
                    "failing closed (calendar used only if it reports closed)",
                    exchange, type(exc).__name__,
                )
                if local.status == "closed":
                    return local
                return MarketStatus(
                    "unknown", "none", local.trade_date, checked_at,
                    "Upstox market status is unavailable — orders are blocked.",
                    error=(
                        f"Upstox market status unavailable for exchange '{exchange}' "
                        f"({type(exc).__name__})"
                    ),
                    segment=segment, session_state="UNKNOWN",
                )
    elif not allow_calendar_fallback:
        # Defense in depth: execution-critical callers should already resolve a
        # credential and fail with MARKET_DATA_NOT_CONNECTED. Direct service
        # callers without a credential get an explicit unknown status, never a
        # calendar-derived open authorization.
        return MarketStatus(
            "unknown", "none", local.trade_date, checked_at,
            "Market data is not connected — orders are blocked.",
            error="No market-data credential is available for authoritative market status.",
            segment=segment, session_state="UNKNOWN",
        )

    if local.status == "unknown":
        return MarketStatus(
            "unknown", "none", local.trade_date, checked_at,
            local.message or "Unable to verify market status.",
            local.error or "No market-status source could be reached",
            segment=segment, session_state="UNKNOWN",
        )
    return local
