from datetime import date, datetime, timezone

from app.services.opening_greeks import (
    OptionContract,
    ExpiryPair,
    extract_first_candle_open,
    opening_atm,
    opening_contract_greek,
    parse_option_contracts,
    round_half_up_to_step,
    select_opening_universe,
)
from app.services.historical_greeks import calculate_greeks_for_candle, compute_time_to_expiry


TRADE = date(2026, 12, 28)
NEXT = date(2026, 12, 31)


def test_half_up_rounding_and_opening_anchor():
    assert round_half_up_to_step(25225) == 25250
    assert round_half_up_to_step(25175) == 25200
    assert opening_atm(25225) == 25250  # +0.001 removes the exact tie
    assert opening_atm(25224.99) == 25200


def test_exact_opening_candle_uses_open_not_close_or_later_bar():
    candles = [
        ["2026-12-28T09:18:00+05:30", 999, 999, 999, 999],
        ["2026-12-28T09:15:00+05:30", 100, 110, 90, 125],
    ]
    assert extract_first_candle_open(candles, TRADE) == (100.0, None)
    assert extract_first_candle_open(candles[0:1], TRADE)[1] == "opening_candle_missing"
    bad = [["2026-12-28T09:15:00+05:30", 0, 1, 1, 1]]
    assert extract_first_candle_open(bad, TRADE)[1] == "invalid_opening_price"


def test_contracts_pair_requires_unique_identity_and_joins_by_side_strike_expiry():
    items = [
        {"expiry": "2026-12-31", "strike_price": 25100, "instrument_type": "CE", "instrument_key": "ce"},
        {"expiry": "2026-12-31", "strike_price": 25100, "instrument_type": "PE", "instrument_key": "pe"},
        {"expiry": "2026-12-28", "strike_price": 25000, "instrument_type": "CE", "instrument_key": "cur"},
    ]
    grouped, pair, error = parse_option_contracts(items, TRADE)
    assert error is None and pair.current == TRADE and pair.next == NEXT
    universe = select_opening_universe(grouped, pair, 25200, 25200)
    assert {(c.expiry, c.side, c.strike) for c in universe} == {
        (TRADE, "CE", 25000),
        (NEXT, "CE", 25100),
        (NEXT, "PE", 25100),
    }
    items.append(dict(items[0], instrument_key="other"))
    assert parse_option_contracts(items, TRADE)[2] == "duplicate_contract_identity"


def test_selection_uses_live_dynamic_and_opening_static_bounds_inclusively():
    grouped = {
        date(2026, 12, 28): [
            OptionContract(TRADE, strike, "CE", f"c{strike}") for strike in (24700, 24900, 25000)
        ]
        + [OptionContract(TRADE, strike, "PE", f"p{strike}") for strike in (25300, 25400, 25600)],
        NEXT: [],
    }
    pair = ExpiryPair(TRADE, NEXT)
    # Static: CE >= 24900, PE <= 25500. Dynamic at 25050 is narrower, so the
    # static opening-ATM bounds still control the union.
    universe = select_opening_universe(grouped, pair, 25200, 25050)
    assert {c.key for c in universe} == {
        "2026-12-28:24900:CE", "2026-12-28:25000:CE",
        "2026-12-28:25300:PE", "2026-12-28:25400:PE",
    }


def test_opening_greek_uses_open_and_normalises_theta_and_vega():
    contract = OptionContract(NEXT, 25000, "CE", "k")
    raw = calculate_greeks_for_candle(
        "CE", 25200, 25000,
        compute_time_to_expiry(datetime(2026, 12, 28, 3, 45, tzinfo=timezone.utc), NEXT.isoformat()),
        300,
    )
    value, error = opening_contract_greek(
        contract, spot_open=25200, trade_date=TRADE, option_open=300
    )
    assert error is None
    assert value["delta"] == raw.delta
    assert value["theta"] == raw.theta / 365
    assert value["vega"] == raw.vega * 0.01


def test_opening_greek_marks_invalid_price_unavailable_not_zero():
    contract = OptionContract(NEXT, 25000, "CE", "k")
    value, error = opening_contract_greek(
        contract, spot_open=25200, trade_date=TRADE, option_open=0
    )
    assert value is None and error
