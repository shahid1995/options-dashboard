"""Scenario-matrix service tests with a mocked Upstox client (ADR-023).

No live Upstox calls. Fixtures are independent of workbook snapshot values.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app.services.scenario_matrix import (
    INDIA_VIX_KEY,
    NIFTY_SPOT_KEY,
    IST,
)
from app.services.scenario_matrix_service import ScenarioMatrixService
from app.services.upstox_client import (
    UpstoxAuthenticationError,
    UpstoxEntitlementError,
    UpstoxNetworkError,
    UpstoxResponseError,
)

EXPIRY = "2026-12-29"
CE_STRIKES = [100, 105, 110, 115, 120]
PE_STRIKES = [100, 95, 90, 85, 80]
CE_KEYS = [f"NSE_FO|CE{strike}" for strike in CE_STRIKES]
PE_KEYS = [f"NSE_FO|PE{strike}" for strike in PE_STRIKES]
ALL_KEYS = [INDIA_VIX_KEY, NIFTY_SPOT_KEY, *CE_KEYS, *PE_KEYS]

FIXED_NOW = datetime(2026, 12, 24, 12, 0, tzinfo=IST)


def make_contract(strike, side, expiry=EXPIRY):
    return {
        "instrument_key": f"NSE_FO|{side}{strike}",
        "strike_price": strike,
        "instrument_type": side,
        "expiry": expiry,
    }


def make_contracts():
    items = []
    for strike in [80, 85, 90, 95, 100, 105, 110, 115, 120, 125]:
        items.append(make_contract(strike, "CE"))
        items.append(make_contract(strike, "PE"))
    # Other expiry must be ignored.
    for strike in [200, 205, 210, 215, 220]:
        items.append(make_contract(strike, "CE", expiry="2026-12-24"))
        items.append(make_contract(strike, "PE", expiry="2026-12-24"))
    return items


def candle(iso, close):
    return [iso, 0, 0, 0, close, 0, 0]


def make_candles():
    """Key -> {historical: [...], intraday: [...]}."""
    base_rows = [
        ("2026-12-23T15:33:00+05:30", 18, 101, [198] * 5, [12] * 5),
        ("2026-12-23T15:36:00+05:30", 13.10, 101, [106] * 5, [62] * 5),
    ]
    intraday_rows = [
        ("2026-12-24T09:12:00+05:30", 13.20, 101, [108] * 5, [60] * 5),
        ("2026-12-24T09:15:00+05:30", 13.00, 101, [104] * 5, [64] * 5),
        ("2026-12-24T09:18:00+05:30", 12.90, 101, [102] * 5, [66] * 5),
        ("2026-12-24T09:21:00+05:30", 13.00, 101, [104] * 5, [64] * 5),
    ]

    def build_rows(rows):
        per_key = {key: [] for key in ALL_KEYS}
        for iso, vix, spot, ce, pe in rows:
            per_key[INDIA_VIX_KEY].append(candle(iso, vix))
            per_key[NIFTY_SPOT_KEY].append(candle(iso, spot))
            for key, close in zip(CE_KEYS, ce):
                per_key[key].append(candle(iso, close))
            for key, close in zip(PE_KEYS, pe):
                per_key[key].append(candle(iso, close))
        return per_key

    historical = build_rows(base_rows)
    intraday = build_rows(intraday_rows)

    # Duplicate timestamp in historical with wrong values: intraday must win.
    for key in ALL_KEYS:
        historical[key].append(candle("2026-12-24T09:15:00+05:30", 999))

    return {
        key: {"historical": historical[key], "intraday": intraday[key]}
        for key in ALL_KEYS
    }


class FakeClient:
    def __init__(self, contracts=None, candles=None, errors=None):
        self._contracts = make_contracts() if contracts is None else contracts
        self._candles = make_candles() if candles is None else candles
        self._errors = errors or {}
        self.calls = []

    def _maybe_raise(self, key):
        error = self._errors.get(key)
        if error is not None:
            raise error

    async def get_option_contracts(self, instrument_key):
        self.calls.append(("contracts", instrument_key))
        self._maybe_raise("contracts")
        return self._contracts

    async def get_historical_candles(
        self, instrument_key, to_date, from_date=None, unit="minutes", interval=3
    ):
        self.calls.append(("historical", instrument_key, to_date, from_date, unit, interval))
        self._maybe_raise(("historical", instrument_key))
        self._maybe_raise("historical")
        return self._candles.get(instrument_key, {}).get("historical", [])

    async def get_intraday_candles(self, instrument_key, unit="minutes", interval=3):
        self.calls.append(("intraday", instrument_key, unit, interval))
        self._maybe_raise(("intraday", instrument_key))
        self._maybe_raise("intraday")
        return self._candles.get(instrument_key, {}).get("intraday", [])


def make_service(fake):
    created = []

    def factory(token):
        created.append(token)
        return fake

    service = ScenarioMatrixService(client_factory=factory, now=lambda: FIXED_NOW)
    return service, created


async def test_service_fetches_history_and_intraday_with_caller_token():
    fake = FakeClient()
    service, created = make_service(fake)

    payload = await service.get_matrix("caller-token", "NIFTY", EXPIRY)

    assert created == ["caller-token"]
    assert payload["status"] == "ok"
    assert payload["symbol"] == "NIFTY"
    assert payload["expiry_date"] == EXPIRY
    assert payload["as_of"] == "2026-12-24T09:21:00+05:30"
    assert [row["as_of"] for row in payload["rows"]] == [
        "2026-12-24T09:18:00+05:30",
        "2026-12-24T09:21:00+05:30",
    ]
    assert payload["rows"][0]["values"] == {
        "vix_down_ce_down": 3,
        "vix_up_ce_up": 0,
        "vix_down_pe_up": 3,
        "vix_up_pe_down": 0,
        "pe_down_minus_ce_down": -3,
        "ce_up_minus_pe_up": -3,
    }
    assert payload["rows"][1]["values"] == {
        "vix_down_ce_down": 2,
        "vix_up_ce_up": 1,
        "vix_down_pe_up": 2,
        "vix_up_pe_down": 1,
        "pe_down_minus_ce_down": -1,
        "ce_up_minus_pe_up": -1,
    }
    assert payload["universe"] == {
        "atm_strike": 100,
        "ce_strikes": [100, 105, 110, 115, 120],
        "pe_strikes": [100, 95, 90, 85, 80],
        "reference_spot": 101,
    }

    contracts_calls = [call for call in fake.calls if call[0] == "contracts"]
    assert contracts_calls == [("contracts", NIFTY_SPOT_KEY)]

    historical_calls = [call for call in fake.calls if call[0] == "historical"]
    intraday_calls = [call for call in fake.calls if call[0] == "intraday"]
    assert {call[1] for call in historical_calls} == set(ALL_KEYS)
    assert {call[1] for call in intraday_calls} == set(ALL_KEYS)
    for call in historical_calls:
        _, _, to_date, from_date, unit, interval = call
        assert to_date == "2026-12-23"
        assert from_date == "2026-12-17"
        assert unit == "minutes"
        assert interval == 3
    for call in intraday_calls:
        assert call[2:] == ("minutes", 3)


async def test_service_returns_entitlement_unavailable_on_udapi1149():
    error = UpstoxEntitlementError("UDAPI1149 expired data needs Upstox Plus", error_code="UDAPI1149")
    fake = FakeClient(errors={("historical", CE_KEYS[0]): error})
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "entitlement_required"
    assert payload["rows"] == []
    assert "UDAPI1149" not in payload["message"]
    assert "Plus" not in payload["message"]


async def test_service_returns_upstream_error_for_network_failure():
    fake = FakeClient(errors={"contracts": UpstoxNetworkError("connection reset")})
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "upstream_error"
    assert "connection reset" not in payload["message"]


async def test_service_returns_invalid_data_for_malformed_response():
    fake = FakeClient(errors={"historical": UpstoxResponseError("bad envelope")})
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "invalid_data"


async def test_service_propagates_authentication_error():
    fake = FakeClient(errors={"contracts": UpstoxAuthenticationError("token expired")})
    service, _ = make_service(fake)

    with pytest.raises(UpstoxAuthenticationError):
        await service.get_matrix("token", "NIFTY", EXPIRY)


async def test_service_rejects_other_symbols_without_calling_upstox():
    fake = FakeClient()
    service, created = make_service(fake)

    payload = await service.get_matrix("token", "BANKNIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "unsupported_symbol"
    assert payload["symbol"] == "BANKNIFTY"
    assert created == []
    assert fake.calls == []


async def test_service_returns_insufficient_strikes_without_fetching_options():
    fake = FakeClient(contracts=[make_contract(100, "CE"), make_contract(105, "CE")])
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "insufficient_strikes"
    fetched_keys = {call[1] for call in fake.calls if call[0] != "contracts"}
    assert fetched_keys == {INDIA_VIX_KEY, NIFTY_SPOT_KEY}


async def test_service_returns_no_data_for_missing_expiry_contracts():
    fake = FakeClient(contracts=[make_contract(100, "CE", expiry="2026-12-24")])
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "no_data"


async def test_service_returns_no_data_when_vix_or_spot_missing():
    fake = FakeClient(candles={})
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "no_data"
