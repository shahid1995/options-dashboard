"""Pure helpers for the opening-to-live Greek block.

The opening side is a StrikeNova Black-Scholes reconstruction from the
09:15 IST first 3-minute candle *open*.  Nothing here reads a database or a
broker.  The service layer supplies broker data and owns user-scoped caching.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from app.services.historical_greeks import (
    DEFAULT_RISK_FREE_RATE,
    CalcStatus,
    calculate_greeks_for_candle,
    compute_time_to_expiry,
)

IST = ZoneInfo("Asia/Kolkata")
SUPPORTED_SYMBOL = "NIFTY"
SPOT_KEY = "NSE_INDEX|Nifty 50"
STRIKE_STEP = 50
OPENING_OFFSET = Decimal("0.001")
OPENING_TIME = time(9, 15)
FIRST_CANDLE_READY_TIME = time(9, 18)
DYNAMIC_BAND = 150
STATIC_BAND = 300
MAX_UNIVERSE_CONTRACTS = 300

# Same documented model-to-live factors as
# frontend/lib/calculations/greekAnalytics.js.  These are conversion factors,
# not a second pricing implementation.  No lot-size multiplier is applied.
MODEL_THETA_PER_DAY_FACTOR = 1.0 / 365.0
MODEL_VEGA_PER_VOL_POINT_FACTOR = 0.01


class ContractDataError(ValueError):
    """The broker contract metadata cannot identify a unique contract."""


@dataclass(frozen=True)
class OptionContract:
    expiry: date
    strike: float
    side: str
    instrument_key: str

    @property
    def identity(self) -> tuple[date, float, str]:
        return (self.expiry, self.strike, self.side)

    @property
    def key(self) -> str:
        return f"{self.expiry.isoformat()}:{self.strike:g}:{self.side}"


@dataclass(frozen=True)
class ExpiryPair:
    current: date
    next: date


def _finite_positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if isinstance(value, bool) or not math.isfinite(number) or number <= 0:
        return None
    return number


def round_half_up_to_step(value: float, *, offset: Decimal = Decimal("0")) -> float:
    """Workbook ROUND(value/50,0)*50 for a positive value, half away from zero."""
    d = Decimal(str(value)) + offset
    steps = (d / Decimal(STRIKE_STEP)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return float(steps * Decimal(STRIKE_STEP))


def live_atm(spot: float) -> float:
    return round_half_up_to_step(spot)


def opening_atm(spot: float) -> float:
    # Underline!B11 + 0.001, then ROUND(...,0)*50 in the workbook.
    return round_half_up_to_step(spot, offset=OPENING_OFFSET)


def first_candle_ready(now: datetime, trade_date: date) -> bool:
    local = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    ready_at = datetime.combine(trade_date, FIRST_CANDLE_READY_TIME, tzinfo=IST)
    return local >= ready_at


def _parse_candle_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def extract_first_candle_open(
    candles: Any,
    trade_date: date,
) -> tuple[float | None, str | None]:
    """Return the exact 09:15 IST candle's open, never a close or later bar."""
    if not isinstance(candles, list):
        return None, "invalid_candles"
    opens: list[float] = []
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        stamp = _parse_candle_time(row[0])
        if stamp is None:
            continue
        if stamp.date() != trade_date or stamp.time() != OPENING_TIME:
            continue
        price = _finite_positive(row[1])
        if price is None:
            return None, "invalid_opening_price"
        opens.append(price)
    if not opens:
        return None, "opening_candle_missing"
    if any(value != opens[0] for value in opens[1:]):
        return None, "contradictory_opening_candles"
    return opens[0], None


def parse_option_contracts(
    items: Any,
    trade_date: date,
) -> tuple[dict[date, list[OptionContract]], ExpiryPair | None, str | None]:
    """Build a unique identity map and the current/next expiry pair."""
    if not isinstance(items, list):
        return {}, None, "invalid_contracts"
    by_identity: dict[tuple[date, float, str], OptionContract] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_expiry = item.get("expiry")
        try:
            expiry = date.fromisoformat(str(raw_expiry))
        except (TypeError, ValueError):
            continue
        side = str(item.get("instrument_type") or "").upper()
        key = item.get("instrument_key")
        strike = _finite_positive(item.get("strike_price"))
        if side not in ("CE", "PE") or strike is None or not isinstance(key, str) or not key:
            continue
        identity = (expiry, strike, side)
        existing = by_identity.get(identity)
        if existing is not None and existing.instrument_key != key:
            # Two broker keys for the same expiry/strike/side are ambiguous.
            return {}, None, "duplicate_contract_identity"
        by_identity[identity] = OptionContract(expiry, strike, side, key)

    grouped: dict[date, list[OptionContract]] = {}
    for contract in by_identity.values():
        grouped.setdefault(contract.expiry, []).append(contract)
    expiries = sorted(expiry for expiry in grouped if expiry >= trade_date)
    if len(expiries) < 2:
        return grouped, None, "expiry_pair_unavailable"
    for expiry in grouped:
        grouped[expiry].sort(key=lambda c: (c.strike, c.side))
    return grouped, ExpiryPair(expiries[0], expiries[1]), None


def select_opening_universe(
    grouped: dict[date, list[OptionContract]],
    pair: ExpiryPair,
    opening_atm_value: float,
    live_atm_value: float | None = None,
) -> list[OptionContract]:
    """Select only contracts that can contribute to the requested block.

    Dynamic bounds use the live ATM and static bounds use the opening ATM.
    These are unions, so the returned data is sufficient for every metric.
    """
    call_min = opening_atm_value - STATIC_BAND
    put_max = opening_atm_value + STATIC_BAND
    if live_atm_value is not None:
        call_min = min(call_min, live_atm_value - DYNAMIC_BAND)
        put_max = max(put_max, live_atm_value + DYNAMIC_BAND)

    selected: list[OptionContract] = []
    for expiry in (pair.current, pair.next):
        for contract in grouped.get(expiry, ()):  # fixed pair only
            if contract.side == "CE" and contract.strike >= call_min:
                selected.append(contract)
            elif contract.side == "PE" and contract.strike <= put_max:
                selected.append(contract)
    return selected


def static_opening_universe(
    grouped: dict[date, list[OptionContract]],
    pair: ExpiryPair,
    opening_atm_value: float,
) -> list[OptionContract]:
    return select_opening_universe(grouped, pair, opening_atm_value, None)


def opening_valuation_time(trade_date: date) -> datetime:
    """09:15 IST as an aware UTC datetime for the existing expiry helper."""
    return datetime.combine(trade_date, OPENING_TIME, tzinfo=IST).astimezone(timezone.utc)


def opening_contract_greek(
    contract: OptionContract,
    *,
    spot_open: float,
    trade_date: date,
    option_open: float,
) -> tuple[dict[str, float] | None, str | None]:
    """Reuse the existing pricing function and normalise to live Greek units."""
    t = compute_time_to_expiry(opening_valuation_time(trade_date), contract.expiry.isoformat())
    if not math.isfinite(t) or t <= 0:
        return None, "expired_at_open"
    result = calculate_greeks_for_candle(
        contract.side,
        spot_open,
        contract.strike,
        t,
        option_open,
        r=DEFAULT_RISK_FREE_RATE,
    )
    if result.status != CalcStatus.SUCCESS.value:
        return None, f"opening_greeks_{str(result.status).lower()}"
    delta, theta, vega = result.delta, result.theta, result.vega
    if any(value is None or not math.isfinite(value) for value in (delta, theta, vega)):
        return None, "opening_greeks_invalid"
    return {
        "delta": float(delta),
        "theta": float(theta) * MODEL_THETA_PER_DAY_FACTOR,
        "vega": float(vega) * MODEL_VEGA_PER_VOL_POINT_FACTOR,
    }, None
