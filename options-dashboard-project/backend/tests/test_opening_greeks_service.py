import asyncio
from datetime import date, datetime

import pytest

from app.services.opening_greeks import IST, SPOT_KEY
from app.services.opening_greeks_service import OpeningGreeksService

TRADE = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 9, 30, tzinfo=IST)
SPOT_OPEN = 25000.0


def candle(open_price, close_price=999):
    return [["2026-12-28T09:15:00+05:30", open_price, 130, 90, close_price, 1, 0]]


class FakeClient:
    def __init__(self, token, calls, *, missing=()):
        self.token = token
        self.calls = calls
        self.missing = set(missing)

    async def get_option_contracts(self, key):
        self.calls.append(("contracts", self.token, key))
        rows = []
        for expiry in ("2026-12-28", "2026-12-31"):
            for strike in (25000, 25100):
                for side in ("CE", "PE"):
                    rows.append({
                        "expiry": expiry,
                        "strike_price": strike,
                        "instrument_type": side,
                        "instrument_key": f"{expiry}:{strike}:{side}",
                    })
        return rows

    async def get_intraday_candles(self, key, unit="minutes", interval=3):
        self.calls.append(("candles", self.token, key))
        if key == SPOT_KEY:
            return candle(SPOT_OPEN)
        if key in self.missing:
            return []
        price = 300 if key.endswith(":25100:PE") else 200
        return candle(price, 999)


def make_service(calls, tokens, *, missing=()):
    def factory(token):
        tokens.append(token)
        return FakeClient(token, calls, missing=missing)

    return OpeningGreeksService(client_factory=factory, now=lambda: NOW)


def test_before_first_candle_complete_no_broker_calls():
    calls, tokens = [], []
    early = datetime(2026, 12, 28, 9, 17, tzinfo=IST)
    service = OpeningGreeksService(
        client_factory=lambda token: pytest.fail("must not call broker"),
        now=lambda: early,
    )
    result = asyncio.run(service.get_opening(user_id="u1", token="t", symbol="NIFTY"))
    assert result["status"] == "unavailable"
    assert result["reason"] == "opening_not_ready"


def test_first_fetch_returns_per_contract_inputs_and_second_view_is_cached():
    calls, tokens = [], []
    service = make_service(calls, tokens)
    first = asyncio.run(service.get_opening(user_id="u1", token="tok-a", symbol="NIFTY"))
    assert first["status"] == "complete"
    assert first["pair"] == {"current_expiry": "2026-12-28", "next_expiry": "2026-12-31"}
    assert len(first["contracts"]) == 8
    assert all(c["status"] == "available" for c in first["contracts"])
    assert all(c["theta"] < 0 and c["vega"] > 0 for c in first["contracts"])
    assert tokens == ["tok-a"]
    count = len(calls)

    second = asyncio.run(service.get_opening(user_id="u1", token="tok-a", symbol="NIFTY"))
    assert second["status"] == "complete" and len(calls) == count


def test_cache_does_not_cross_user_boundary():
    calls, tokens = [], []
    service = make_service(calls, tokens)
    asyncio.run(service.get_opening(user_id="u1", token="tok-a", symbol="NIFTY"))
    count = len(calls)
    asyncio.run(service.get_opening(user_id="u2", token="tok-b", symbol="NIFTY"))
    assert len(calls) > count
    assert {call[1] for call in calls[count:]} == {"tok-b"}
    assert tokens == ["tok-a", "tok-b"]


def test_missing_opening_candle_is_unavailable_not_zero_and_not_cached_as_complete():
    key = "2026-12-28:25000:CE"
    calls, tokens = [], []
    service = make_service(calls, tokens, missing={key})
    first = asyncio.run(service.get_opening(user_id="u1", token="t", symbol="NIFTY"))
    assert first["status"] == "incomplete"
    failed = [c for c in first["contracts"] if c["status"] == "unavailable"]
    assert len(failed) == 1 and failed[0]["reason"] == "opening_candle_missing"
    assert failed[0]["delta"] is None
    assert first["failures"][0]["strike"] == 25000

    before = len(calls)
    second = asyncio.run(service.get_opening(user_id="u1", token="t", symbol="NIFTY"))
    assert second["status"] == "incomplete"
    assert not any(c[2] == key for c in calls[before:])


def test_live_spot_expands_cached_selection_without_refetching_known_contracts():
    calls, tokens = [], []
    service = make_service(calls, tokens)
    asyncio.run(service.get_opening(user_id="u1", token="t", symbol="NIFTY"))
    before = len(calls)
    # A large downward move lowers the dynamic call floor below the static
    # floor.  These fixtures do not list those extra strikes, so the request
    # must still work and must not refetch the already-known contracts.
    result = asyncio.run(
        service.get_opening(user_id="u1", token="t", symbol="NIFTY", live_spot=24600)
    )
    assert result["status"] == "complete"
    assert len(calls) == before

def test_single_flight_concurrent_requests_share_one_broker_load():
    calls, tokens = [], []
    gate = asyncio.Event()

    class SlowClient(FakeClient):
        async def get_option_contracts(self, key):
            await gate.wait()
            return await super().get_option_contracts(key)

    async def run():
        def factory(token):
            tokens.append(token)
            return SlowClient(token, calls)
        service = OpeningGreeksService(client_factory=factory, now=lambda: NOW)
        first = asyncio.create_task(
            service.get_opening(user_id="u1", token="same", symbol="NIFTY")
        )
        second = asyncio.create_task(
            service.get_opening(user_id="u1", token="same", symbol="NIFTY")
        )
        await asyncio.sleep(0)
        gate.set()
        return await asyncio.gather(first, second)

    one, two = asyncio.run(run())
    assert one == two
    assert tokens == ["same"]
    assert sum(1 for call in calls if call[0] == "contracts") == 1


def test_authentication_error_propagates_and_entitlement_maps_to_unavailable():
    from app.services.upstox_client import (
        UpstoxAuthenticationError,
        UpstoxEntitlementError,
    )

    class AuthFail(FakeClient):
        async def get_option_contracts(self, key):
            raise UpstoxAuthenticationError("expired")

    service = OpeningGreeksService(
        client_factory=lambda token: AuthFail(token, []), now=lambda: NOW
    )
    with pytest.raises(UpstoxAuthenticationError):
        asyncio.run(service.get_opening(user_id="u1", token="t", symbol="NIFTY"))

    class EntitlementFail(FakeClient):
        async def get_option_contracts(self, key):
            raise UpstoxEntitlementError("plan")

    service = OpeningGreeksService(
        client_factory=lambda token: EntitlementFail(token, []), now=lambda: NOW
    )
    result = asyncio.run(service.get_opening(user_id="u1", token="t", symbol="NIFTY"))
    assert result["status"] == "unavailable"
    assert result["reason"] == "entitlement_required"
    assert result["contracts"] == []


def test_unsupported_symbol_is_unavailable_without_broker_calls():
    service = OpeningGreeksService(
        client_factory=lambda token: pytest.fail("must not call broker"),
        now=lambda: NOW,
    )
    result = asyncio.run(service.get_opening(user_id="u1", token="t", symbol="BANKNIFTY"))
    assert result["status"] == "unavailable"
    assert result["reason"] == "unsupported_symbol"
