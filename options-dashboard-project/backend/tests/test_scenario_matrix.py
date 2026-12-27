"""Pure scenario-matrix tests (ADR-023).

Independent fixtures; no workbook snapshot values are used as ground truth.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.services import scenario_matrix as sm

IST = timezone(timedelta(hours=5, minutes=30))
EXPIRY = "2026-12-29"


def make_contract(strike, side, key=None, expiry=EXPIRY):
    return {
        "instrument_key": key or f"NSE_FO|{strike}{side}",
        "strike_price": strike,
        "instrument_type": side,
        "expiry": expiry,
    }


def contracts_grid(expiry=EXPIRY):
    items = []
    for strike in range(24900, 25401, 50):
        items.append(make_contract(strike, "CE", expiry=expiry))
        items.append(make_contract(strike, "PE", expiry=expiry))
    return items


def ts(iso):
    return sm.parse_timestamp(iso)


def test_parse_contracts_filters_expiry_and_invalid_rows():
    contracts = [
        make_contract(25000, "CE", key="ce-25000"),
        make_contract(25000, "PE", key="pe-25000"),
        make_contract(25050, "CE", expiry="2026-12-24"),
        {"instrument_key": "bad", "strike_price": 0, "instrument_type": "CE", "expiry": EXPIRY},
        {"instrument_key": "bad2", "strike_price": 25100, "instrument_type": "XX", "expiry": EXPIRY},
        {"instrument_key": "", "strike_price": 25100, "instrument_type": "CE", "expiry": EXPIRY},
        "not-a-contract",
    ]

    ce, pe = sm.parse_contracts(contracts, EXPIRY)

    assert ce == {Decimal("25000"): "ce-25000"}
    assert pe == {Decimal("25000"): "pe-25000"}


def test_parse_contracts_returns_empty_maps_for_non_list_input():
    for value in (None, {}, "not-a-list", ({"expiry": EXPIRY},)):
        ce, pe = sm.parse_contracts(value, EXPIRY)
        assert ce == {}
        assert pe == {}


@pytest.mark.parametrize(
    "invalid_value",
    [
        Decimal("0"),
        Decimal("-0.01"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
    ],
)
def test_aligned_bars_reject_invalid_values_in_every_series(invalid_value):
    rows = [
        ("2026-12-24T09:15:00+05:30", "13.0", "101", [104] * 5, [64] * 5),
        ("2026-12-24T09:18:00+05:30", "13.1", "101", [105] * 5, [63] * 5),
    ]
    good_ts = ts("2026-12-24T09:15:00+05:30")
    bad_ts = ts("2026-12-24T09:18:00+05:30")
    # compute_matrix is pure/public and accepts caller-assembled series, so
    # validate every VIX, spot, CE and PE value before comparison/aggregation.
    for key in [sm.INDIA_VIX_KEY, sm.NIFTY_SPOT_KEY, *CE_KEYS, *PE_KEYS]:
        series = make_bars_input(rows)
        series[key][bad_ts] = invalid_value
        bars = sm.build_aligned_bars(series, make_universe())
        assert [b.ts for b in bars] == [good_ts], key


@pytest.mark.parametrize(
    "invalid_value",
    [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")],
)
def test_compute_matrix_unavailable_without_invalid_operation_for_non_finite_values(invalid_value):
    rows = [
        ("2026-12-24T09:15:00+05:30", "13.0", "101", [104] * 5, [64] * 5),
        ("2026-12-24T09:18:00+05:30", "13.1", "101", [105] * 5, [63] * 5),
    ]
    series = make_bars_input(rows)
    for stamp in series[sm.INDIA_VIX_KEY]:
        series[sm.INDIA_VIX_KEY][stamp] = invalid_value

    payload = sm.compute_matrix("NIFTY", EXPIRY, series, make_universe())

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "insufficient_history"
    assert payload["rows"] == []


def test_select_universe_includes_atm_and_four_each_side():
    ce, pe = sm.parse_contracts(contracts_grid(), EXPIRY)

    universe = sm.select_universe(ce, pe, Decimal("25120"))

    assert universe is not None
    assert universe.atm_strike == Decimal("25100")
    assert list(universe.ce_strikes) == [
        Decimal("25100"),
        Decimal("25150"),
        Decimal("25200"),
        Decimal("25250"),
        Decimal("25300"),
    ]
    assert list(universe.pe_strikes) == [
        Decimal("25100"),
        Decimal("25050"),
        Decimal("25000"),
        Decimal("24950"),
        Decimal("24900"),
    ]
    assert universe.ce_keys == tuple(f"NSE_FO|{int(s)}CE" for s in universe.ce_strikes)
    assert universe.pe_keys == tuple(f"NSE_FO|{int(s)}PE" for s in universe.pe_strikes)
    assert universe.reference_spot == Decimal("25120")


def test_select_universe_breaks_spot_tie_toward_lower_strike():
    ce, pe = sm.parse_contracts(contracts_grid(), EXPIRY)

    universe = sm.select_universe(ce, pe, Decimal("25125"))

    assert universe is not None
    assert universe.atm_strike == Decimal("25100")
    assert universe.ce_strikes[0] == Decimal("25100")
    assert universe.pe_strikes[0] == Decimal("25100")


def test_select_universe_requires_five_strikes_each_side():
    ce, _ = sm.parse_contracts(contracts_grid(), EXPIRY)
    _, pe = sm.parse_contracts(contracts_grid(), EXPIRY)
    # No PE strikes at or below 25000 once filtered to four.
    pe_short = {k: v for k, v in pe.items() if k <= Decimal("25100") and k >= Decimal("25000")}

    assert sm.select_universe(ce, pe_short, Decimal("25120")) is None


def test_merge_series_prefers_intraday_and_discards_invalid_candles():
    historical = [
        ["2026-12-24T09:15:00+05:30", 0, 0, 0, "10.5", 0, 0],
        ["2026-12-24T09:18:00+05:30", 0, 0, 0, "11.0", 0, 0],
        ["2026-12-24T09:21:00+05:30", 0, 0, 0, "0", 0, 0],
    ]
    intraday = [
        ["2026-12-24T09:15:00+05:30", 0, 0, 0, "10.8", 0, 0],
        ["2026-12-24T09:24:00+05:30", 0, 0, 0, "-2", 0, 0],
        ["not-a-timestamp", 0, 0, 0, "12", 0, 0],
        ["2026-12-24T09:27:00+05:30", 0, 0, 0, "nan", 0, 0],
        ["2026-12-24T09:30:00+05:30", 0, 0, 0, "12.25", 0, 0],
        ["short"],
    ]

    merged = sm.merge_series(historical, intraday)

    assert list(merged.keys()) == [
        ts("2026-12-24T09:15:00+05:30"),
        ts("2026-12-24T09:18:00+05:30"),
        ts("2026-12-24T09:30:00+05:30"),
    ]
    assert merged[ts("2026-12-24T09:15:00+05:30")] == Decimal("10.8")
    assert merged[ts("2026-12-24T09:18:00+05:30")] == Decimal("11.0")


# ---------------------------------------------------------------------------
# Aligned bars + matrix computation fixture
# ---------------------------------------------------------------------------

CE_KEYS = [f"CE-{i}" for i in range(5)]
PE_KEYS = [f"PE-{i}" for i in range(5)]


def make_universe():
    ce_strikes = [Decimal("100"), Decimal("105"), Decimal("110"), Decimal("115"), Decimal("120")]
    pe_strikes = [Decimal("100"), Decimal("95"), Decimal("90"), Decimal("85"), Decimal("80")]
    return sm.Universe(
        atm_strike=Decimal("100"),
        ce_strikes=ce_strikes,
        pe_strikes=pe_strikes,
        ce_keys=tuple(CE_KEYS),
        pe_keys=tuple(PE_KEYS),
        reference_spot=Decimal("101"),
    )


def make_bars_input(rows):
    """rows: list of (iso, vix, spot, [5 ce closes], [5 pe closes])."""
    series = {sm.INDIA_VIX_KEY: {}, sm.NIFTY_SPOT_KEY: {}}
    for key in CE_KEYS + PE_KEYS:
        series[key] = {}
    for iso, vix, spot, ce, pe in rows:
        stamp = ts(iso)
        series[sm.INDIA_VIX_KEY][stamp] = Decimal(str(vix))
        series[sm.NIFTY_SPOT_KEY][stamp] = Decimal(str(spot))
        for key, close in zip(CE_KEYS, ce):
            series[key][stamp] = Decimal(str(close))
        for key, close in zip(PE_KEYS, pe):
            series[key][stamp] = Decimal(str(close))
    return series


def bar(iso, vix, ce_sum, pe_sum):
    return sm.AlignedBar(
        ts=ts(iso),
        vix=Decimal(str(vix)),
        spot=Decimal("100"),
        ce=Decimal(str(ce_sum)),
        pe=Decimal(str(pe_sum)),
    )


def test_count_scenarios_exact_conditions_and_subtraction():
    target = bar("2026-12-24T11:00:00+05:30", "13.00", "520", "320")
    window = [
        # VIX >, CE >, PE <
        bar("2026-12-23T15:36:00+05:30", "13.10", "530", "310"),
        # equal VIX allowed both ways; equal CE/PE excluded by strict operators
        bar("2026-12-24T10:45:00+05:30", "13.00", "520", "320"),
        # VIX <, CE <, PE >
        bar("2026-12-24T10:48:00+05:30", "12.90", "510", "330"),
        # VIX >, CE >, PE < again
        bar("2026-12-24T10:51:00+05:30", "13.20", "540", "300"),
        # VIX <, CE <, PE > with equality on PE (must not count in AY)
        bar("2026-12-24T10:54:00+05:30", "12.95", "519", "320"),
        # VIX equality and CE/PE unchanged must not count anywhere
        bar("2026-12-24T10:57:00+05:30", "13.00", "520", "320"),
    ]

    values = sm.count_scenarios(target, window)

    assert values == {
        "vix_down_ce_down": 2,
        "vix_up_ce_up": 2,
        "vix_down_pe_up": 2,
        "vix_up_pe_down": 1,
        "pe_down_minus_ce_down": -1,
        "ce_up_minus_pe_up": 0,
    }

    # Tighter fixture where differences are negative.
    target2 = bar("2026-12-24T11:00:00+05:30", "13.00", "520", "320")
    window2 = [
        bar("2026-12-23T15:36:00+05:30", "13.10", "530", "310"),
        bar("2026-12-24T10:45:00+05:30", "13.00", "520", "320"),
        bar("2026-12-24T10:48:00+05:30", "12.90", "510", "330"),
        bar("2026-12-24T10:51:00+05:30", "13.20", "540", "300"),
    ]
    values2 = sm.count_scenarios(target2, window2)
    assert values2["vix_down_ce_down"] == 2
    assert values2["vix_up_ce_up"] == 1
    assert values2["vix_down_pe_up"] == 2
    assert values2["vix_up_pe_down"] == 1
    assert values2["pe_down_minus_ce_down"] == values2["vix_up_pe_down"] - values2["vix_down_ce_down"] == -1
    assert values2["ce_up_minus_pe_up"] == values2["vix_up_ce_up"] - values2["vix_down_pe_up"] == -1


def test_window_uses_last_prior_session_bar_and_same_session_prior_bars():
    bars = [
        bar("2026-12-22T15:36:00+05:30", "20", "999", "1"),
        bar("2026-12-23T15:30:00+05:30", "19", "998", "2"),
        bar("2026-12-23T15:33:00+05:30", "18", "997", "3"),
        bar("2026-12-23T15:36:00+05:30", "13.10", "530", "310"),
        bar("2026-12-24T09:12:00+05:30", "13.20", "540", "300"),
        bar("2026-12-24T09:15:00+05:30", "13.00", "520", "320"),
        bar("2026-12-24T09:18:00+05:30", "12.90", "510", "330"),
        bar("2026-12-24T09:21:00+05:30", "13.00", "520", "320"),
    ]

    ref_window = sm.window_bars(bars, bars[-1])
    assert [b.ts for b in ref_window] == [
        ts("2026-12-23T15:36:00+05:30"),
        ts("2026-12-24T09:12:00+05:30"),
        ts("2026-12-24T09:15:00+05:30"),
        ts("2026-12-24T09:18:00+05:30"),
    ]
    prev_window = sm.window_bars(bars, bars[-2])
    assert [b.ts for b in prev_window] == [
        ts("2026-12-23T15:36:00+05:30"),
        ts("2026-12-24T09:12:00+05:30"),
        ts("2026-12-24T09:15:00+05:30"),
    ]


def test_compute_matrix_two_rows_and_exact_values():
    rows = [
        # Earlier session rows must not enter the window.
        ("2026-12-22T15:36:00+05:30", "20.0", "101", [200] * 5, [10] * 5),
        ("2026-12-23T15:30:00+05:30", "19.0", "101", [199] * 5, [11] * 5),
        ("2026-12-23T15:33:00+05:30", "18.0", "101", [198] * 5, [12] * 5),
        # Last prior-session bar (included in both windows).
        ("2026-12-23T15:36:00+05:30", "13.10", "101", [106] * 5, [62] * 5),
        # Session bars.
        ("2026-12-24T09:12:00+05:30", "13.20", "101", [108] * 5, [60] * 5),
        ("2026-12-24T09:15:00+05:30", "13.00", "101", [104] * 5, [64] * 5),
        ("2026-12-24T09:18:00+05:30", "12.90", "101", [102] * 5, [66] * 5),
        ("2026-12-24T09:21:00+05:30", "13.00", "101", [104] * 5, [64] * 5),
    ]
    series = make_bars_input(rows)

    payload = sm.compute_matrix("NIFTY", EXPIRY, series, make_universe())

    assert payload["status"] == "ok"
    assert payload["reason"] is None
    assert payload["symbol"] == "NIFTY"
    assert payload["expiry_date"] == EXPIRY
    assert payload["interval"] == "3min"
    assert payload["as_of"] == "2026-12-24T09:21:00+05:30"
    assert [c["label"] for c in payload["columns"]] == [
        "VIX down / CE down",
        "VIX up / CE up",
        "VIX down / PE up",
        "VIX up / PE down",
        "PE down \u2212 CE down",
        "CE up \u2212 PE up",
    ]

    assert [r["key"] for r in payload["rows"]] == ["previous", "reference"]
    assert [r["label"] for r in payload["rows"]] == ["Previous 3-min bar", "Latest 3-min bar"]
    assert payload["rows"][0]["as_of"] == "2026-12-24T09:18:00+05:30"
    assert payload["rows"][1]["as_of"] == "2026-12-24T09:21:00+05:30"

    # Derived by hand from the fixture above:
    # previous (09:18, vix 12.90, CE 510, PE 330) over A-last, 09:12, 09:15
    assert payload["rows"][0]["values"] == {
        "vix_down_ce_down": 3,
        "vix_up_ce_up": 0,
        "vix_down_pe_up": 3,
        "vix_up_pe_down": 0,
        "pe_down_minus_ce_down": -3,
        "ce_up_minus_pe_up": -3,
    }
    # reference (09:21, vix 13.00, CE 520, PE 320) over A-last, 09:12, 09:15, 09:18
    assert payload["rows"][1]["values"] == {
        "vix_down_ce_down": 2,
        "vix_up_ce_up": 1,
        "vix_down_pe_up": 2,
        "vix_up_pe_down": 1,
        "pe_down_minus_ce_down": -1,
        "ce_up_minus_pe_up": -1,
    }
    assert payload["universe"]["atm_strike"] == 100
    assert payload["universe"]["ce_strikes"] == [100, 105, 110, 115, 120]
    assert payload["universe"]["pe_strikes"] == [100, 95, 90, 85, 80]


def test_aligned_bars_drop_timestamps_missing_any_series():
    rows = [
        ("2026-12-24T09:15:00+05:30", "13.0", "101", [104] * 5, [64] * 5),
        ("2026-12-24T09:18:00+05:30", "13.1", "101", [105] * 5, [63] * 5),
        ("2026-12-24T09:21:00+05:30", "13.2", "101", [106] * 5, [62] * 5),
    ]
    series = make_bars_input(rows)
    drop_ts = ts("2026-12-24T09:18:00+05:30")
    del series[PE_KEYS[4]][drop_ts]
    zero_ts = ts("2026-12-24T09:21:00+05:30")
    series[CE_KEYS[0]][zero_ts] = Decimal("0")

    bars = sm.build_aligned_bars(series, make_universe())

    assert [b.ts for b in bars] == [ts("2026-12-24T09:15:00+05:30")]


def test_compute_matrix_unavailable_when_fewer_than_two_aligned_bars():
    rows = [
        ("2026-12-24T09:15:00+05:30", "13.0", "101", [104] * 5, [64] * 5),
    ]

    payload = sm.compute_matrix("NIFTY", EXPIRY, make_bars_input(rows), make_universe())

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "insufficient_history"
    assert payload["rows"] == []
    assert payload["as_of"] is None


def test_compute_matrix_window_spans_session_boundary_for_both_rows():
    rows = [
        ("2026-12-22T15:36:00+05:30", "13.20", "101", [108] * 5, [60] * 5),
        ("2026-12-23T15:36:00+05:30", "13.10", "101", [106] * 5, [62] * 5),
        ("2026-12-24T09:15:00+05:30", "13.00", "101", [104] * 5, [64] * 5),
    ]

    payload = sm.compute_matrix("NIFTY", EXPIRY, make_bars_input(rows), make_universe())

    assert payload["status"] == "ok"
    assert [r["as_of"] for r in payload["rows"]] == [
        "2026-12-23T15:36:00+05:30",
        "2026-12-24T09:15:00+05:30",
    ]
    # Row 1: target 23rd 15:36 (vix 13.10, CE 530, PE 310), window = 22nd
    # 15:36 (vix 13.20 >, CE 540 >, PE 300 <): AV=1, AX=1, AW=0, AY=0.
    assert payload["rows"][0]["values"] == {
        "vix_down_ce_down": 1,
        "vix_up_ce_up": 0,
        "vix_down_pe_up": 1,
        "vix_up_pe_down": 0,
        "pe_down_minus_ce_down": -1,
        "ce_up_minus_pe_up": -1,
    }
    # Row 2: target 24th 09:15 (13.00, 520, 320), window = 23rd 15:36
    # (13.10 >, 530 >, 310 <): AV=1, AX=1, AW=0, AY=0.
    assert payload["rows"][1]["values"] == {
        "vix_down_ce_down": 1,
        "vix_up_ce_up": 0,
        "vix_down_pe_up": 1,
        "vix_up_pe_down": 0,
        "pe_down_minus_ce_down": -1,
        "ce_up_minus_pe_up": -1,
    }


def test_compute_matrix_unavailable_when_previous_bar_window_is_empty():
    rows = [
        ("2026-12-24T09:15:00+05:30", "13.0", "101", [104] * 5, [64] * 5),
        ("2026-12-24T09:18:00+05:30", "13.1", "101", [105] * 5, [63] * 5),
    ]

    payload = sm.compute_matrix("NIFTY", EXPIRY, make_bars_input(rows), make_universe())

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "insufficient_history"
    assert payload["rows"] == []


def test_unavailable_payload_is_explicit_and_shape_stable():
    payload = sm.unavailable_payload(
        "BANKNIFTY", EXPIRY, "unsupported_symbol",
    )

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "unsupported_symbol"
    assert payload["symbol"] == "BANKNIFTY"
    assert payload["expiry_date"] == EXPIRY
    assert payload["interval"] == "3min"
    assert payload["rows"] == []
    assert payload["as_of"] is None
    assert payload["universe"] is None
    assert len(payload["columns"]) == 6
    assert isinstance(payload["message"], str) and payload["message"]
