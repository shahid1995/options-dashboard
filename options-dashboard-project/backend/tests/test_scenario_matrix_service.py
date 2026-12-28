"""Scenario-matrix service tests with a mocked Upstox client (ADR-023).

No live Upstox calls. Fixtures are independent of workbook snapshot values.
"""

import asyncio
import hashlib
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.services.scenario_matrix import (
    INDIA_VIX_KEY,
    NIFTY_SPOT_KEY,
    IST,
)
from app.services.scenario_matrix_service import (
    CONTRACT_FETCH_CONCURRENCY,
    ScenarioMatrixService,
)
from app.services.upstox_client import (
    UpstoxAuthenticationError,
    UpstoxBudgetExhaustedError,
    UpstoxEntitlementError,
    UpstoxNetworkError,
    UpstoxResponseError,
)
from app.services.upstream_budget import (
    BudgetRule,
    UpstreamRequestBudget,
    token_fingerprint,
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

# ---------------------------------------------------------------------------
# Task cleanup and bounded concurrency (ADR-023 fix D)
# ---------------------------------------------------------------------------

class _BlockingFetchClient:
    """Coordinated client for deterministic cancellation tests (no sleeps)."""

    def __init__(self, keys, fail_key=None, error=None):
        self.keys = list(keys)
        self.fail_key = fail_key
        self.error = error or RuntimeError("boom")
        self.started = set()
        self.cancelled = set()
        self.finished = set()
        self.all_started = asyncio.Event()
        self._never = asyncio.Event()

    def _record_start(self, key):
        self.started.add(key)
        if len(self.started) >= len(self.keys):
            self.all_started.set()

    async def get_historical_candles(
        self, instrument_key, to_date, from_date=None, unit="minutes", interval=3
    ):
        key = instrument_key
        self._record_start(key)
        try:
            await self.all_started.wait()
            if key == self.fail_key:
                raise self.error
            await self._never.wait()
            return []
        except asyncio.CancelledError:
            self.cancelled.add(key)
            raise
        finally:
            self.finished.add(key)

    async def get_intraday_candles(self, instrument_key, unit="minutes", interval=3):
        return []


class _ConcurrencyProbeClient:
    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.started = []
        self.four_started = asyncio.Event()
        self.release = asyncio.Event()

    async def get_historical_candles(
        self, instrument_key, to_date, from_date=None, unit="minutes", interval=3
    ):
        self.started.append(instrument_key)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.active >= CONTRACT_FETCH_CONCURRENCY:
            self.four_started.set()
        try:
            await self.release.wait()
            return []
        finally:
            self.active -= 1

    async def get_intraday_candles(self, instrument_key, unit="minutes", interval=3):
        return []


async def test_fetch_many_cancels_siblings_and_raises_original_error():
    keys = ["k1", "k2", "k3"]
    original = UpstoxNetworkError("sibling failed")
    client = _BlockingFetchClient(keys, fail_key="k1", error=original)
    service = ScenarioMatrixService(client_factory=lambda token: client)

    with pytest.raises(UpstoxNetworkError) as exc_info:
        await service._fetch_many(
            client, keys, date(2026, 12, 17), date(2026, 12, 23)
        )

    assert exc_info.value is original
    assert client.finished == set(keys)
    assert client.cancelled == {"k2", "k3"}


async def test_fetch_many_propagates_parent_cancellation_and_cancels_children():
    keys = ["k1", "k2", "k3"]
    client = _BlockingFetchClient(keys)
    service = ScenarioMatrixService(client_factory=lambda token: client)

    task = asyncio.create_task(
        service._fetch_many(client, keys, date(2026, 12, 17), date(2026, 12, 23))
    )
    await asyncio.wait_for(client.all_started.wait(), timeout=1.0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert client.cancelled == set(keys)
    assert client.finished == set(keys)


async def test_fetch_many_bounds_concurrency_and_returns_all_keys():
    keys = [f"key-{index}" for index in range(8)]
    client = _ConcurrencyProbeClient()
    service = ScenarioMatrixService(client_factory=lambda token: client)

    task = asyncio.create_task(
        service._fetch_many(client, keys, date(2026, 12, 17), date(2026, 12, 23))
    )
    await asyncio.wait_for(client.four_started.wait(), timeout=1.0)
    assert client.max_active == CONTRACT_FETCH_CONCURRENCY
    assert len(client.started) == CONTRACT_FETCH_CONCURRENCY

    client.release.set()
    result = await asyncio.wait_for(task, timeout=1.0)

    assert set(result) == set(keys)
    assert client.max_active == CONTRACT_FETCH_CONCURRENCY


# ---------------------------------------------------------------------------
# Service-level budget behaviour
# ---------------------------------------------------------------------------

async def test_service_maps_budget_exhaustion_to_unavailable_without_partial_rows():
    error = UpstoxBudgetExhaustedError("budget reached")
    fake = FakeClient(errors={("historical", CE_KEYS[0]): error})
    service, _ = make_service(fake)

    payload = await service.get_matrix("token", "NIFTY", EXPIRY)

    assert payload["status"] == "unavailable"
    assert payload["reason"] == "upstream_budget_exhausted"
    assert payload["rows"] == []
    assert payload["universe"] is None
    assert payload["as_of"] is None
    assert payload["message"] == (
        "Market-data request budget reached for the connected broker account. "
        "Try again later."
    )


async def test_default_matrix_client_uses_async_retry_sleep():
    from app.services.scenario_matrix_service import _default_client_factory

    client = _default_client_factory("caller-token", UpstreamRequestBudget())

    assert client._async_sleep is asyncio.sleep


async def test_service_attaches_budget_to_default_client_before_http():
    budget = UpstreamRequestBudget(rules={"option_contracts": BudgetRule(0, 0, 0)})
    service = ScenarioMatrixService(now=lambda: FIXED_NOW, request_budget=budget)

    with patch("httpx.AsyncClient.request", new_callable=AsyncMock) as mock_request:
        payload = await service.get_matrix("caller-token", "NIFTY", EXPIRY)

    mock_request.assert_not_awaited()
    assert payload["status"] == "unavailable"
    assert payload["reason"] == "upstream_budget_exhausted"
    assert payload["rows"] == []
    assert budget.tracked_key_count == 0


# ---------------------------------------------------------------------------
# UpstreamRequestBudget unit behaviour
# ---------------------------------------------------------------------------

class _FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_budget_exhausts_per_second_window_and_recovers():
    clock = _FakeClock(1000.0)
    budget = UpstreamRequestBudget(
        rules={"historical_candles": BudgetRule(2, 10, 100)}, clock=clock
    )

    assert budget.try_acquire("token-a", "historical_candles") is True
    assert budget.try_acquire("token-a", "historical_candles") is True
    assert budget.try_acquire("token-a", "historical_candles") is False

    clock.now += 1.0
    assert budget.try_acquire("token-a", "historical_candles") is True
    assert budget.try_acquire("token-a", "historical_candles") is True
    assert budget.try_acquire("token-a", "historical_candles") is False


def test_budget_enforces_minute_and_half_hour_windows():
    clock = _FakeClock(1000.0)
    budget = UpstreamRequestBudget(
        rules={"option_contracts": BudgetRule(10, 2, 3)}, clock=clock
    )

    assert budget.try_acquire("token-a", "option_contracts") is True
    assert budget.try_acquire("token-a", "option_contracts") is True
    assert budget.try_acquire("token-a", "option_contracts") is False

    clock.now = 1030.0  # minute window still saturated
    assert budget.try_acquire("token-a", "option_contracts") is False

    clock.now = 1061.0  # minute window expired; half-hour has room (2 < 3)
    assert budget.try_acquire("token-a", "option_contracts") is True

    clock.now = 1062.0  # half-hour cap reached (3)
    assert budget.try_acquire("token-a", "option_contracts") is False

    clock.now = 2900.0  # all earlier attempts are outside the half-hour window
    assert budget.try_acquire("token-a", "option_contracts") is True


def test_budget_separates_tokens_and_categories():
    clock = _FakeClock(1000.0)
    rules = {
        "option_contracts": BudgetRule(1, 10, 100),
        "historical_candles": BudgetRule(1, 10, 100),
    }
    budget = UpstreamRequestBudget(rules=rules, clock=clock)

    assert budget.try_acquire("token-a", "option_contracts") is True
    assert budget.try_acquire("token-a", "option_contracts") is False
    # Same category, different token.
    assert budget.try_acquire("token-b", "option_contracts") is True
    # Same token, different category.
    assert budget.try_acquire("token-a", "historical_candles") is True
    # Unknown category and missing token never consume or allow budget.
    assert budget.try_acquire("token-a", "unknown") is False
    assert budget.try_acquire(None, "option_contracts") is False
    assert budget.try_acquire("", "option_contracts") is False


def test_budget_uses_sha256_token_fingerprint_and_never_stores_raw_token():
    raw_token = "secret-broker-token-xyz"
    budget = UpstreamRequestBudget(
        rules={"historical_candles": BudgetRule(5, 5, 5)}
    )

    assert budget.try_acquire(raw_token, "historical_candles") is True
    assert budget.tracked_key_count == 1

    keys = list(budget._attempts.keys())
    assert keys == [
        (hashlib.sha256(raw_token.encode("utf-8")).hexdigest(), "historical_candles")
    ]
    assert raw_token not in repr(keys)
    assert token_fingerprint(raw_token) == keys[0][0]
    assert token_fingerprint("another-token") != keys[0][0]
    assert len(keys[0][0]) == 64


def test_budget_full_tracker_denies_new_buckets_and_preserves_live_windows():
    clock = _FakeClock(1000.0)
    budget = UpstreamRequestBudget(
        rules={"historical_candles": BudgetRule(1, 1, 1)},
        clock=clock,
        max_tracked_keys=2,
    )

    assert budget.try_acquire("token-a", "historical_candles") is True
    assert budget.try_acquire("token-b", "historical_candles") is True
    assert budget.tracked_key_count == 2

    # A third live bucket is denied rather than evicting token-a/token-b.
    assert budget.try_acquire("token-c", "historical_candles") is False
    assert budget.tracked_key_count == 2
    tracked = {fingerprint for fingerprint, _ in budget._attempts}
    assert token_fingerprint("token-a") in tracked
    assert token_fingerprint("token-b") in tracked
    assert token_fingerprint("token-c") not in tracked

    # token-a's live window was not reset by capacity pressure.
    assert budget.try_acquire("token-a", "historical_candles") is False

    # Once old buckets expire, capacity is reclaimed for new buckets without
    # discarding live state.
    clock.now += 1800.0
    assert budget.try_acquire("token-c", "historical_candles") is True
    tracked = {fingerprint for fingerprint, _ in budget._attempts}
    assert token_fingerprint("token-c") in tracked
    assert len(tracked) < 3  # an expired bucket was pruned to make room
    # The new bucket's own window is enforced normally.
    assert budget.try_acquire("token-c", "historical_candles") is False
    # Remaining expired buckets are pruned; the live token-c bucket survives.
    assert budget.prune_expired() >= 1
    assert budget.tracked_key_count == 1
    assert {fingerprint for fingerprint, _ in budget._attempts} == {
        token_fingerprint("token-c")
    }


def test_budget_prunes_expired_buckets():
    clock = _FakeClock(1000.0)
    budget = UpstreamRequestBudget(
        rules={"historical_candles": BudgetRule(5, 5, 5)}, clock=clock
    )
    assert budget.try_acquire("token-a", "historical_candles") is True
    assert budget.tracked_key_count == 1

    assert budget.prune_expired(now=1000.0 + 1800.0) == 1
    assert budget.tracked_key_count == 0


def test_budget_samples_clock_under_lock_at_admission_time():
    class _Clock:
        now = 1000.0

        def __call__(self):
            clock_called.set()
            return self.now

    clock_called = threading.Event()
    clock = _Clock()
    budget = UpstreamRequestBudget(
        rules={"option_contracts": BudgetRule(5, 5, 5)},
        clock=clock,
    )
    started = threading.Event()

    def worker():
        started.set()
        budget.try_acquire("shared-token", "option_contracts")

    budget._lock.acquire()
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(timeout=2.0)
        # A pre-lock clock sample would fire here while the lock is held.
        assert not clock_called.wait(timeout=0.1)
        clock.now = 2000.0
    finally:
        budget._lock.release()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    timestamps = next(iter(budget._attempts.values()))
    assert list(timestamps) == [2000.0]


def test_budget_thread_safety_never_allows_more_than_the_limit():
    class _BarrierClock:
        def __call__(self):
            return 1000.0

    class _SlowAppendDeque(deque):
        def append(self, value):
            # Pause after the limit check and before recording the attempt. If
            # check and record are not held under the same lock, all workers
            # can observe the pre-append count and over-admit.
            time.sleep(0.01)
            super().append(value)

    budget = UpstreamRequestBudget(
        rules={"option_contracts": BudgetRule(5, 5, 5)},
        clock=_BarrierClock(),
    )
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait()
        allowed = budget.try_acquire("shared-token", "option_contracts")
        with lock:
            results.append(allowed)

    with patch("app.services.upstream_budget.deque", _SlowAppendDeque):
        threads = [threading.Thread(target=worker) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert results.count(True) == 5
    assert results.count(False) == 7
    assert budget.tracked_key_count == 1
