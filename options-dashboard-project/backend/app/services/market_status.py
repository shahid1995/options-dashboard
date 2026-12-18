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
  NSE for equity cash, CDS for currency, MCX for commodity). Only
  ``NORMAL_OPEN`` plus a consistent local schedule authorizes orders.
* The local NSE calendar is the fallback for non-authentication network or
  availability failures. It models the segment window, the contract expiry
  cutoff, weekends and the NSE trading holiday list. A malformed/unknown
  contract expiry or an invalid exchange request fails closed instead of
  falling back to an optimistic calendar result.
* Unknown is returned only if neither source can determine a safe status.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal

from app.brokers.domain.enums import BROKER_ID_UPSTOX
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
            if suffix.isdigit() or suffix.isalpha():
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
INDEX_EXPIRY_DAY_CLOSE_MINUTES = 15 * 60 + 30

# The only Upstox market status that authorizes order execution. Pre-open,
# closing phases, halts and any unrecognized value are never treated as open.
UPSTOX_OPEN_STATUSES = frozenset({"NORMAL_OPEN"})

# Upstox statuses that unambiguously mean the exchange is closed.
UPSTOX_CLOSED_STATUSES = frozenset({"NORMAL_CLOSE", "CLOSED", "CLOSE"})

# Documented transitional / non-open states (pre-open and closing phases).
UPSTOX_TRANSITION_STATUSES = frozenset({
    "PRE_OPEN_START", "PRE_OPEN_END", "PRE_OPEN_M_END", "PRE_OPEN", "PRE_CLOSE",
    "CLOSING_START", "CLOSING_END", "CLOSING",
    "HALT", "HALTED", "SUSPENDED",
})


def session_state_for(upstream: str, segment: str = INDEX_DERIVATIVES) -> str:
    """Map an upstream (broker/exchange) status to an explicit session state.

    OPEN is the only state that authorizes orders. CLOSING_AUCTION is only
    ever derived for the cash segment (SEBI's Closing Auction Session) — an
    F&O feed's closing phase is a TRANSITION, never a cash-style auction.
    """
    upstream = (upstream or "").strip().upper()
    if upstream in UPSTOX_OPEN_STATUSES:
        return "OPEN"
    if upstream in UPSTOX_TRANSITION_STATUSES:
        if upstream in {"CLOSING", "CLOSING_START", "CLOSING_END"} and segment == EQUITY_CASH:
            return "CLOSING_AUCTION"
        return "TRANSITION"
    if upstream in {"CLOSING_AUCTION", "CAS"}:
        return "CLOSING_AUCTION" if segment == EQUITY_CASH else "TRANSITION"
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

    if expiring_index_today and definition.expiry_day_close:
        cutoff_h, cutoff_m = definition.expiry_day_close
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


def _parse_market_status_response(
    body,
    exchange: str,
    local_trade_date: str,
    now_ist: datetime,
) -> tuple[str | None, str | None, str | None]:
    """Validate Upstox's market-status envelope.

    Returns ``(upstream_status, trade_date, error)``. ``error`` describes a
    malformed or stale payload; callers fail closed in that case.
    """
    if not isinstance(body, dict):
        return None, None, "Upstox returned a non-object market-status response."
    if body.get("status") != "success":
        return None, None, "Upstox market-status envelope did not report success."
    data = body.get("data")
    if not isinstance(data, dict):
        return None, None, "Upstox market-status response has no data object."

    response_exchange = data.get("exchange")
    if not isinstance(response_exchange, str) or not response_exchange.strip():
        return None, None, "Upstox market-status response omitted the exchange identifier."
    if response_exchange.strip().upper() != exchange.upper():
        return None, None, (
            f"Upstox market-status response exchange '{response_exchange}' does not match "
            f"the requested exchange '{exchange}'."
        )

    raw_status = data.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return None, None, "Upstox market-status response omitted the status value."
    upstream = raw_status.strip().upper()

    trade_date = local_trade_date
    raw_trade_date = data.get("trade_date")
    if raw_trade_date is not None:
        parsed_trade_date = _parse_iso_date(raw_trade_date)
        if parsed_trade_date is None:
            return None, None, "Upstox market-status response contained a malformed trade_date."
        trade_date = parsed_trade_date.isoformat()
        if trade_date != local_trade_date:
            return None, trade_date, (
                f"Upstox market-status trade_date {trade_date} does not match the local "
                f"trade date {local_trade_date}."
            )

    last_updated = data.get("last_updated")
    if last_updated is not None:
        if isinstance(last_updated, bool) or not isinstance(last_updated, (int, float)):
            return None, None, "Upstox market-status response contained a malformed last_updated."
        try:
            updated_at = datetime.fromtimestamp(float(last_updated) / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None, None, "Upstox market-status response contained an invalid last_updated."
        updated_date = updated_at.astimezone(IST).date().isoformat()
        if updated_date != trade_date:
            return None, trade_date, (
                f"Upstox market-status last_updated date {updated_date} does not match "
                f"trade date {trade_date}."
            )
        if upstream in UPSTOX_OPEN_STATUSES and updated_date != now_ist.date().isoformat():
            return None, trade_date, (
                f"Upstox market-status last_updated date {updated_date} is stale for "
                f"local trade date {now_ist.date().isoformat()}."
            )

    return upstream, trade_date, None


async def get_market_status(
    access_token: str | None,
    now: datetime | None = None,
    segment: str = INDEX_DERIVATIVES,
    *,
    expiries=None,
    contracts=None,
    surface_auth_rejection: bool = False,
) -> MarketStatus:
    """Resolve the current market status for one segment and contract set.

    Upstox is authoritative (called with the documented market-status
    exchange identifier); only an explicit NORMAL_OPEN response that agrees
    with the local time/expiry/holiday schedule authorizes orders. Non-auth
    network/availability failures fall back to the local calendar. An HTTP
    400 invalid-exchange rejection, malformed/stale response, or malformed
    contract expiry fails closed instead of being hidden by a fallback.

    ``surface_auth_rejection`` keeps the explicit-Analytics-Token policy:
    a 401/403 rejection is re-raised so the caller reports the rejected token
    instead of a misleading "market closed".
    """
    when = now or ist_now()
    checked_at = when.isoformat()
    definition = session_definition(segment)
    exchange = SEGMENT_MARKET_STATUS_EXCHANGE.get(
        segment, SEGMENT_MARKET_STATUS_EXCHANGE[INDEX_DERIVATIVES]
    )
    local = calendar_status(
        when, segment=segment, expiries=expiries, contracts=contracts
    )
    default_trade_date = local.trade_date

    if access_token:
        try:
            adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access_token)
            body = await adapter.get_market_status(exchange=exchange)
            upstream, trade_date, parse_error = _parse_market_status_response(
                body, exchange, default_trade_date, when.astimezone(IST)
            )
            if parse_error:
                logger.warning(
                    "Upstox market status rejected for exchange=%s: %s",
                    exchange, parse_error,
                )
                return MarketStatus(
                    "closed", "upstox", trade_date or default_trade_date, checked_at,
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
                if local.status == "unknown":
                    return MarketStatus(
                        "unknown", "none", trade_date, checked_at,
                        "Upstox reports the exchange open, but local contract "
                        f"eligibility could not be verified: {local.message}",
                        error=local.error or local.message,
                        segment=segment, session_state="UNKNOWN",
                    )
                if local.status != "open":
                    return MarketStatus(
                        "closed", "upstox", trade_date, checked_at,
                        f"Upstox reports {exchange} NORMAL_OPEN, but the local "
                        f"schedule blocks execution: {local.message}",
                        segment=segment, session_state="CLOSED",
                    )
                return MarketStatus(
                    "open", "upstox", trade_date, checked_at,
                    f"Upstox reports {exchange} market status OPEN "
                    f"({definition.segment}).",
                    segment=segment, session_state="OPEN", trading_allowed=True,
                )

            if upstream in UPSTOX_CLOSED_STATUSES:
                return MarketStatus(
                    "closed", "upstox", trade_date, checked_at,
                    f"Upstox reports {exchange} market status CLOSED.",
                    segment=segment, session_state="CLOSED",
                )

            session_state = session_state_for(upstream, segment)
            return MarketStatus(
                "closed", "upstox", trade_date, checked_at,
                f"Upstox reports {exchange} market status '{upstream}' — "
                "orders are blocked.",
                error=(
                    f"Unrecognized Upstox market status '{upstream}'"
                    if session_state == "UNKNOWN" else None
                ),
                segment=segment, session_state=session_state,
            )
        except Exception as exc:  # canonical BrokerError, network timeouts, ...
            if surface_auth_rejection and _is_auth_rejection(exc):
                raise
            if _is_invalid_exchange_error(exc):
                logger.error(
                    "Upstox market-status exchange identifier rejected for exchange=%s "
                    "(HTTP 400); failing closed",
                    exchange,
                )
                return MarketStatus(
                    "closed", "none", default_trade_date, checked_at,
                    "Upstox rejected the market-status exchange identifier — "
                    "orders are blocked.",
                    error=f"Upstox market status HTTP 400 for exchange '{exchange}'",
                    segment=segment, session_state="UNKNOWN",
                )
            logger.warning(
                "Upstox market status unavailable for exchange=%s (%s); "
                "falling back to local calendar",
                exchange, type(exc).__name__,
            )

    if local.status == "unknown":
        return MarketStatus(
            "unknown", "none", local.trade_date, checked_at,
            local.message or "Unable to verify market status.",
            local.error or "No market-status source could be reached",
            segment=segment, session_state="UNKNOWN",
        )
    return local
