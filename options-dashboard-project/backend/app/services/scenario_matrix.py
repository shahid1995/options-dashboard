"""Pure top scenario-matrix computation (ADR-023).

No I/O, no persistence, no hardcoded workbook snapshot values. All inputs
arrive as candle series and contract metadata from the service layer.
Missing/invalid values are excluded, never zero-filled or interpolated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from app.utils.market_time import IST

MATRIX_UNIT = "minutes"
MATRIX_INTERVAL = 3
MATRIX_INTERVAL_LABEL = "3min"
MATRIX_LOOKBACK_DAYS = 7

INDIA_VIX_KEY = "NSE_INDEX|India VIX"
NIFTY_SPOT_KEY = "NSE_INDEX|Nifty 50"

# Matrix is enabled only where an India VIX mapping is approved.
SUPPORTED_SYMBOLS: dict[str, dict[str, str]] = {
    "NIFTY": {"spot_key": NIFTY_SPOT_KEY, "vix_key": INDIA_VIX_KEY},
}

SCENARIO_COLUMNS: tuple[dict[str, str], ...] = (
    {"key": "vix_down_ce_down", "label": "VIX down / CE down"},
    {"key": "vix_up_ce_up", "label": "VIX up / CE up"},
    {"key": "vix_down_pe_up", "label": "VIX down / PE up"},
    {"key": "vix_up_pe_down", "label": "VIX up / PE down"},
    {"key": "pe_down_minus_ce_down", "label": "PE down \u2212 CE down"},
    {"key": "ce_up_minus_pe_up", "label": "CE up \u2212 PE up"},
)

ROW_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("previous", "Previous 3-min bar"),
    ("reference", "Latest 3-min bar"),
)

UNAVAILABLE_MESSAGES: dict[str, str] = {
    "unsupported_symbol": "The top scenario matrix is currently available for NIFTY only.",
    "no_data": "No 3-minute market data was returned for this expiry.",
    "insufficient_strikes": "The current expiry does not list five CE and five PE strikes around ATM.",
    "insufficient_history": "Not enough aligned 3-minute history for India VIX, spot and the selected option strikes.",
    "entitlement_required": "The connected Upstox plan does not include the required historical option candles.",
    "upstream_error": "Market data is temporarily unavailable. Try again shortly.",
    "invalid_data": "Market data could not be interpreted for the scenario matrix.",
    "upstream_budget_exhausted": "Market-data request budget reached for the connected broker account. Try again later.",
}


@dataclass(frozen=True)
class Universe:
    atm_strike: Decimal
    ce_strikes: tuple[Decimal, ...]
    pe_strikes: tuple[Decimal, ...]
    ce_keys: tuple[str, ...]
    pe_keys: tuple[str, ...]
    reference_spot: Decimal


@dataclass(frozen=True)
class AlignedBar:
    ts: datetime
    vix: Decimal
    spot: Decimal
    ce: Decimal
    pe: Decimal


def _positive_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return amount


def _json_number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO timestamp and normalize to IST. Naive values are IST."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def candle_to_point(candle: Any) -> tuple[datetime, Decimal] | None:
    """Convert ``[timestamp, open, high, low, close, ...]`` to a valid point."""
    if not isinstance(candle, (list, tuple)) or len(candle) < 5:
        return None
    stamp = parse_timestamp(candle[0])
    close = _positive_decimal(candle[4])
    if stamp is None or close is None:
        return None
    return stamp, close


def build_series(candles: Iterable[Any] | None) -> dict[datetime, Decimal]:
    """Valid timestamp -> positive close; later valid duplicates overwrite."""
    series: dict[datetime, Decimal] = {}
    if not isinstance(candles, Iterable) or isinstance(candles, (str, bytes, dict)):
        return series
    for candle in candles:
        point = candle_to_point(candle)
        if point is not None:
            series[point[0]] = point[1]
    return series


def merge_series(
    historical: Iterable[Any] | None,
    intraday: Iterable[Any] | None,
) -> dict[datetime, Decimal]:
    """Deduplicate historical + intraday by timestamp; intraday wins."""
    merged = build_series(historical)
    merged.update(build_series(intraday))
    return merged


def parse_contracts(
    contracts: Any,
    expiry_date: str,
) -> tuple[dict[Decimal, str], dict[Decimal, str]]:
    """Return CE/PE strike -> instrument_key maps for one expiry."""
    ce: dict[Decimal, str] = {}
    pe: dict[Decimal, str] = {}
    items = contracts if isinstance(contracts, list) else ()
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("expiry") != expiry_date:
            continue
        side = str(item.get("instrument_type") or "").upper()
        key = item.get("instrument_key")
        strike = _positive_decimal(item.get("strike_price"))
        if side not in ("CE", "PE") or strike is None or not isinstance(key, str) or not key:
            continue
        target = ce if side == "CE" else pe
        target.setdefault(strike, key)
    return ce, pe


def select_universe(
    ce: dict[Decimal, str],
    pe: dict[Decimal, str],
    spot: Decimal,
) -> Universe | None:
    """ATM nearest spot (tie -> lower); CE ATM + 4 higher, PE ATM + 4 lower."""
    if spot is None or spot <= 0 or not ce or not pe:
        return None
    all_strikes = sorted(set(ce) | set(pe))
    if not all_strikes:
        return None
    atm = min(all_strikes, key=lambda strike: (abs(strike - spot), strike))

    ce_candidates = [strike for strike in sorted(ce) if strike >= atm]
    if len(ce_candidates) < 5 or ce_candidates[0] != atm:
        return None
    ce_strikes = tuple(ce_candidates[:5])

    pe_candidates = sorted((strike for strike in pe if strike <= atm), reverse=True)
    if len(pe_candidates) < 5 or pe_candidates[0] != atm:
        return None
    pe_strikes = tuple(pe_candidates[:5])

    return Universe(
        atm_strike=atm,
        ce_strikes=ce_strikes,
        pe_strikes=pe_strikes,
        ce_keys=tuple(ce[strike] for strike in ce_strikes),
        pe_keys=tuple(pe[strike] for strike in pe_strikes),
        reference_spot=spot,
    )


def latest_common_timestamp(
    first: dict[datetime, Decimal],
    second: dict[datetime, Decimal],
) -> datetime | None:
    common = set(first) & set(second)
    return max(common) if common else None


def build_aligned_bars(
    series_by_key: dict[str, dict[datetime, Decimal]],
    universe: Universe,
) -> list[AlignedBar]:
    """Aligned bars require valid VIX, spot, and all 5+5 option closes."""
    vix_series = series_by_key.get(INDIA_VIX_KEY) or {}
    spot_series = series_by_key.get(NIFTY_SPOT_KEY) or {}
    option_keys = list(universe.ce_keys) + list(universe.pe_keys)
    option_series = {key: (series_by_key.get(key) or {}) for key in option_keys}

    common = set(vix_series) & set(spot_series)
    for series in option_series.values():
        common &= set(series)

    bars: list[AlignedBar] = []
    for stamp in sorted(common):
        # Defense in depth: build_series already rejects invalid closes, but
        # compute_matrix is pure/public and may receive series assembled
        # directly by a caller. Validate every input before comparisons or
        # aggregation so NaN/Infinity never reach Decimal ordering/sums.
        raw_values = [
            vix_series[stamp],
            spot_series[stamp],
            *(option_series[key][stamp] for key in universe.ce_keys),
            *(option_series[key][stamp] for key in universe.pe_keys),
        ]
        parsed = [_positive_decimal(value) for value in raw_values]
        if any(value is None for value in parsed):
            continue
        values = [value for value in parsed if value is not None]
        split = 2 + len(universe.ce_keys)
        ce_values = values[2:split]
        pe_values = values[split:]
        bars.append(
            AlignedBar(
                ts=stamp,
                vix=values[0],
                spot=values[1],
                ce=sum(ce_values, Decimal("0")),
                pe=sum(pe_values, Decimal("0")),
            )
        )
    return bars


def window_bars(bars: list[AlignedBar], target: AlignedBar) -> list[AlignedBar]:
    """Last prior-session bar (if any) + same-session bars before target."""
    target_date = target.ts.date()
    prior_dates = sorted({item.ts.date() for item in bars if item.ts.date() < target_date})
    window: list[AlignedBar] = []
    if prior_dates:
        last_prior_date = prior_dates[-1]
        prior_session = [item for item in bars if item.ts.date() == last_prior_date]
        window.append(prior_session[-1])
    window.extend(
        item for item in bars
        if item.ts.date() == target_date and item.ts < target.ts
    )
    return window


def count_scenarios(target: AlignedBar, window: list[AlignedBar]) -> dict[str, int]:
    """Workbook COUNTIFS semantics over the approved window (ADR-023)."""
    vix_down_ce_down = sum(
        1 for item in window if item.vix >= target.vix and item.ce > target.ce
    )
    vix_up_ce_up = sum(
        1 for item in window if item.vix <= target.vix and item.ce < target.ce
    )
    vix_down_pe_up = sum(
        1 for item in window if item.pe < target.pe and item.vix >= target.vix
    )
    vix_up_pe_down = sum(
        1 for item in window if item.pe > target.pe and item.vix <= target.vix
    )
    return {
        "vix_down_ce_down": vix_down_ce_down,
        "vix_up_ce_up": vix_up_ce_up,
        "vix_down_pe_up": vix_down_pe_up,
        "vix_up_pe_down": vix_up_pe_down,
        "pe_down_minus_ce_down": vix_up_pe_down - vix_down_ce_down,
        "ce_up_minus_pe_up": vix_up_ce_up - vix_down_pe_up,
    }


def _universe_payload(universe: Universe) -> dict[str, Any]:
    return {
        "atm_strike": _json_number(universe.atm_strike),
        "ce_strikes": [_json_number(strike) for strike in universe.ce_strikes],
        "pe_strikes": [_json_number(strike) for strike in universe.pe_strikes],
        "reference_spot": _json_number(universe.reference_spot),
    }


def _columns() -> list[dict[str, str]]:
    return [dict(column) for column in SCENARIO_COLUMNS]


def unavailable_payload(
    symbol: str,
    expiry_date: str,
    reason: str,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": reason,
        "message": message or UNAVAILABLE_MESSAGES.get(reason, "Scenario matrix unavailable."),
        "symbol": symbol,
        "expiry_date": expiry_date,
        "interval": MATRIX_INTERVAL_LABEL,
        "as_of": None,
        "universe": None,
        "columns": _columns(),
        "rows": [],
    }


def compute_matrix(
    symbol: str,
    expiry_date: str,
    series_by_key: dict[str, dict[datetime, Decimal]],
    universe: Universe,
) -> dict[str, Any]:
    """Compute the two-row matrix or return an explicit unavailable payload."""
    bars = build_aligned_bars(series_by_key, universe)
    if len(bars) < 2:
        return unavailable_payload(symbol, expiry_date, "insufficient_history")

    row_bars = [bars[-2], bars[-1]]
    rows_out: list[dict[str, Any]] = []
    for (row_key, row_label), target in zip(ROW_DEFINITIONS, row_bars):
        window = window_bars(bars, target)
        if not window:
            return unavailable_payload(symbol, expiry_date, "insufficient_history")
        rows_out.append(
            {
                "key": row_key,
                "label": row_label,
                "as_of": target.ts.isoformat(),
                "values": count_scenarios(target, window),
            }
        )

    return {
        "status": "ok",
        "reason": None,
        "message": None,
        "symbol": symbol,
        "expiry_date": expiry_date,
        "interval": MATRIX_INTERVAL_LABEL,
        "as_of": row_bars[-1].ts.isoformat(),
        "universe": _universe_payload(universe),
        "columns": _columns(),
        "rows": rows_out,
    }
