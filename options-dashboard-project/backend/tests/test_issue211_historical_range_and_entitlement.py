"""Issue #211 — historical option-candle range planning + entitlement gating.

Covers the two concrete defects identified in the Issue #211 investigation:

1. Both ingestion paths requested the Upstox expired-candle endpoint with the
   contract expiry for *both* ``to_date`` and ``from_date``, which can only
   ever return the expiry-day window.  The contract's bounded lifetime must be
   requested in provider-sized chunks instead.

2. A missing Upstox Plus entitlement (``UDAPI1149``) was surfaced as a
   generic client error and retried per instrument.  It must be classified
   distinctly and fail closed: no further requests, no partial writes.

All tests use mocked HTTP / mocked clients.  No live API calls are made.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import ContractSpec, IngestionCheckpoint, OptionCandle
from app.services.backfill_orchestrator import (
    PIPELINE_OPTIONS,
    BackfillOrchestrator,
)
from app.services.candle_range import (
    DEFAULT_CONTRACT_LOOKBACK_DAYS,
    CandleRangeChunk,
    build_contract_candle_plan,
    max_window_days_for,
)
from app.services.rate_limiter import GlobalRateLimiter, RateLimiterConfig
from app.services.upstox_client import (
    ErrorCategory,
    RetryPolicy,
    UpstoxClient,
    UpstoxEntitlementError,
    UpstoxRateLimitError,
    UpstoxResponseError,
    UpstoxValidationError,
    _validate_upstox_envelope,
)


# ---------------------------------------------------------------------------
# Range / chunk planner
# ---------------------------------------------------------------------------

class TestCandleRangePlan:
    def test_plan_covers_bounded_contract_lifetime(self):
        expiry = date(2024, 10, 31)
        plan = build_contract_candle_plan(expiry, "3minute")
        assert plan, "plan must not be empty"
        # Starts exactly at the bounded lookback and ends at expiry.
        assert plan[0].from_date == expiry - timedelta(days=DEFAULT_CONTRACT_LOOKBACK_DAYS)
        assert plan[-1].to_date == expiry

    def test_plan_is_contiguous_with_no_gaps_or_overlaps(self):
        plan = build_contract_candle_plan("2024-10-31", "3minute")
        for earlier, later in zip(plan, plan[1:]):
            assert later.from_date == earlier.to_date + timedelta(days=1)

    def test_every_chunk_respects_provider_window(self):
        window = max_window_days_for("3minute")
        plan = build_contract_candle_plan("2024-10-31", "3minute")
        assert all(chunk.days <= window for chunk in plan)
        # Default 90-day lookback with 28-day windows => 4 chunks.
        assert len(plan) == 4

    def test_no_chunk_extends_past_expiry(self):
        expiry = date(2024, 10, 31)
        plan = build_contract_candle_plan(expiry, "3minute")
        assert all(chunk.to_date <= expiry for chunk in plan)
        assert all(chunk.from_date <= chunk.to_date for chunk in plan)

    def test_interval_windows_differ(self):
        hourly = build_contract_candle_plan("2024-10-31", "1hour")
        daily = build_contract_candle_plan("2024-10-31", "1day")
        assert all(c.days <= max_window_days_for("1hour") for c in hourly)
        assert len(daily) == 1  # 91 inclusive days fits in the 365-day window

    def test_accepts_datetime_and_string(self):
        as_str = build_contract_candle_plan("2024-10-31", "3minute")
        as_dt = build_contract_candle_plan(datetime(2024, 10, 31, 15, 30), "3minute")
        assert as_str == as_dt

    def test_custom_lookback_bounds_range(self):
        plan = build_contract_candle_plan("2024-10-31", "3minute", lookback_days=5)
        assert plan[0].from_date == date(2024, 10, 26)
        assert len(plan) == 1

    def test_lookback_must_be_positive(self):
        with pytest.raises(ValueError):
            build_contract_candle_plan("2024-10-31", lookback_days=0)

    def test_iso_helpers_are_inclusive_dates(self):
        chunk = CandleRangeChunk(date(2024, 10, 1), date(2024, 10, 28))
        assert chunk.from_iso == "2024-10-01"
        assert chunk.to_iso == "2024-10-28"
        assert chunk.days == 28


# ---------------------------------------------------------------------------
# Upstox entitlement classification
# ---------------------------------------------------------------------------

class _TokenProvider:
    def __init__(self, token: str | None = "test-token"):
        self._token = token

    def get_token(self) -> str | None:
        return self._token


def _client() -> UpstoxClient:
    policy = RetryPolicy(
        max_attempts=3, base_delay=0.01, max_delay=0.05,
        jitter=0.0, retry_on_network_error=False,
    )
    return UpstoxClient(token_provider=_TokenProvider(), retry_policy=policy)


def _response(status_code: int, body: dict) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        content=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        request=httpx.Request("GET", "https://api.upstox.com/v2/expired"),
    )


def _entitlement_error_body() -> dict:
    return {
        "status": "error",
        "errors": [
            {
                "errorCode": "UDAPI1149",
                "message": "The account does not have a valid Upstox Plus subscription",
            }
        ],
    }


class TestEntitlementClassification:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [400, 403])
    async def test_udapi1149_raises_entitlement_error(self, status_code):
        resp = _response(status_code, _entitlement_error_body())
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock, return_value=resp):
            client = _client()
            with pytest.raises(UpstoxEntitlementError) as exc_info:
                await client.get_expired_historical_candles(
                    "NSE_FO|1|31-10-2024", "3minute", "2024-10-31", "2024-10-01",
                )
        err = exc_info.value
        assert err.category == ErrorCategory.ENTITLEMENT_REQUIRED
        assert err.error_code == "UDAPI1149"
        # Entitlement failures are permanent: exactly one request, no retry.
        assert client.metrics.total_requests == 1

    @pytest.mark.asyncio
    async def test_entitlement_error_in_success_envelope(self):
        body = _entitlement_error_body()
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock,
                          return_value=_response(200, body)):
            with pytest.raises(UpstoxEntitlementError) as exc_info:
                await _client().get_expired_historical_candles(
                    "NSE_FO|1|31-10-2024", "3minute", "2024-10-31", "2024-10-01",
                )
        assert exc_info.value.error_code == "UDAPI1149"

    @pytest.mark.asyncio
    async def test_message_only_entitlement_is_classified(self):
        resp = _response(403, {
            "status": "error",
            "errors": [{"message": "Upstox Plus subscription is required for this data"}],
        })
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock, return_value=resp):
            with pytest.raises(UpstoxEntitlementError):
                await _client().get_expired_historical_candles(
                    "NSE_FO|1|31-10-2024", "3minute", "2024-10-31", "2024-10-01",
                )

    @pytest.mark.asyncio
    async def test_generic_400_remains_validation_error(self):
        resp = _response(400, {
            "status": "error",
            "errors": [{"errorCode": "UDAPI1005", "message": "Invalid instrument key"}],
        })
        with patch.object(httpx.AsyncClient, "request", new_callable=AsyncMock, return_value=resp):
            with pytest.raises(UpstoxValidationError) as exc_info:
                await _client().get_expired_historical_candles(
                    "NSE_FO|bad|31-10-2024", "3minute", "2024-10-31", "2024-10-01",
                )
        assert not isinstance(exc_info.value, UpstoxEntitlementError)

    def test_envelope_validator_raises_entitlement_error(self):
        with pytest.raises(UpstoxEntitlementError):
            _validate_upstox_envelope(_entitlement_error_body(), "GET", "/expired")

    def test_envelope_validator_still_raises_response_error(self):
        with pytest.raises(UpstoxResponseError):
            _validate_upstox_envelope(
                {"status": "error", "errors": [{"errorCode": "UDAPI1005", "message": "bad"}]},
                "GET", "/expired",
            )


# ---------------------------------------------------------------------------
# Orchestrator: chunked request coverage + entitlement fail-closed
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    from app.services.historical_data_governance import (
        approve_catalog_for_private_tests, seed_governance_catalog,
    )
    from tests.test_helpers import authorized_pipeline_gate
    seed_governance_catalog(session)
    approve_catalog_for_private_tests(session)
    with authorized_pipeline_gate():
        yield session
    session.close()
    engine.dispose()


def _add_spec(db, instrument_key, expiry, strike, option_type):
    spec = ContractSpec(
        instrument_key=instrument_key,
        underlying="NIFTY",
        underlying_key="NSE_INDEX|Nifty 50",
        expiry=expiry,
        strike_price=strike,
        instrument_type=option_type,
        lot_size=75,
        minimum_lot=75,
        trading_symbol=f"NIFTY{strike}{option_type}",
        segment="NSE_FO",
        exchange="NSE",
        source="TEST",
        source_reference="test",
        fetched_at=datetime.now(timezone.utc),
    )
    db.add(spec)
    db.commit()
    return spec


def _mock_client():
    client = AsyncMock(spec=UpstoxClient)
    client.get_expired_historical_candles = AsyncMock(return_value=[
        ["2024-10-03T09:15:00+05:30", 150.0, 155.0, 148.0, 152.0, 5000, 325000],
    ])
    client.metrics = MagicMock()
    client.metrics.snapshot.return_value = {"total_requests": 0}
    return client


class TestOrchestratorRangeCoverage:
    def test_requests_full_bounded_range_in_chunks(self, db):
        _add_spec(db, "NSE_FO|1|03-10-2024", "2024-10-03", 25000, "CE")
        client = _mock_client()
        orch = BackfillOrchestrator(db, client)

        result = asyncio.run(orch.run_options(concurrency=1))
        assert result.status == "SUCCESS"

        calls = client.get_expired_historical_candles.call_args_list
        plan = build_contract_candle_plan("2024-10-03", "3minute")
        assert len(calls) == len(plan)
        for call, chunk in zip(calls, plan):
            ik, interval, to_date, from_date = call.args
            assert ik == "NSE_FO|1|03-10-2024"
            assert interval == "3minute"
            # Upstox path order: .../{to_date}/{from_date}
            assert to_date == chunk.to_iso
            assert from_date == chunk.from_iso
            assert from_date <= to_date
        # Regression: the old behaviour requested expiry for both ends.
        assert not all(c.args[2] == c.args[3] for c in calls)

    def test_expiry_day_window_is_not_the_whole_request(self, db):
        _add_spec(db, "NSE_FO|1|03-10-2024", "2024-10-03", 25000, "CE")
        client = _mock_client()
        orch = BackfillOrchestrator(db, client)
        asyncio.run(orch.run_options(concurrency=1))

        calls = client.get_expired_historical_candles.call_args_list
        from_dates = {c.args[3] for c in calls}
        assert len(from_dates) > 1  # more than just the expiry date


class TestOrchestratorEntitlementFailClosed:
    def test_entitlement_error_blocks_run_and_writes_nothing(self, db):
        _add_spec(db, "NSE_FO|1|03-10-2024", "2024-10-03", 25000, "CE")
        _add_spec(db, "NSE_FO|2|03-10-2024", "2024-10-03", 25000, "PE")

        calls = []

        async def raise_entitlement(*args, **kwargs):
            calls.append(args)
            raise UpstoxEntitlementError("Upstox Plus entitlement required", error_code="UDAPI1149")

        client = _mock_client()
        client.get_expired_historical_candles = raise_entitlement
        orch = BackfillOrchestrator(db, client)

        result = asyncio.run(orch.run_options(concurrency=1))

        assert result.status == "BLOCKED"
        assert result.metadata["entitlement_required"] is True
        assert result.metadata["entitlement_error_code"] == "UDAPI1149"
        # Only one instrument attempted before the run stops issuing requests.
        assert len(calls) == 1
        # No options were persisted.
        assert db.execute(select(OptionCandle)).scalars().all() == []
        checkpoints = db.execute(
            select(IngestionCheckpoint).where(IngestionCheckpoint.pipeline == PIPELINE_OPTIONS)
        ).scalars().all()
        assert any(cp.status == "ENTITLEMENT_REQUIRED" for cp in checkpoints)


# ---------------------------------------------------------------------------
# Orchestrator: per-chunk limiter gating, stop propagation, cooldown
# ---------------------------------------------------------------------------

def _zero_wait_limiter(
    *,
    initial_concurrency: int = 2,
    max_concurrency: int = 4,
    recovery_success_threshold: int = 10,
    clock=None,
    sleep_fn=None,
) -> GlobalRateLimiter:
    return GlobalRateLimiter(
        config=RateLimiterConfig(
            initial_concurrency=initial_concurrency,
            min_concurrency=1,
            max_concurrency=max_concurrency,
            initial_interval=0.0,
            min_interval=0.0,
            max_interval=0.0,
            cooldown_base=0.0,
            cooldown_max=0.0,
            cooldown_multiplier=1.0,
            recovery_step=0.0,
            reduce_concurrency_threshold=3,
            recovery_success_threshold=recovery_success_threshold,
        ),
        clock=clock,
        sleep_fn=sleep_fn,
    )


class _FakeClock:
    """Deterministic monotonic clock whose async sleep advances time."""

    def __init__(self, start: float = 100.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class TestOrchestratorChunkStopAndLimiter:
    @pytest.mark.asyncio
    async def test_entitlement_stop_prevents_other_worker_second_chunk_and_write(self, db):
        """A mid-run entitlement error halts other workers without partial writes."""
        entitlement_ik = "NSE_FO|1|03-10-2024"
        healthy_ik = "NSE_FO|2|03-10-2024"
        _add_spec(db, entitlement_ik, "2024-10-03", 25000, "CE")
        _add_spec(db, healthy_ik, "2024-10-03", 25000, "PE")

        healthy_started = asyncio.Event()
        release_healthy = asyncio.Event()
        calls = {entitlement_ik: 0, healthy_ik: 0}

        async def fetch(ik, interval, to_date, from_date):
            calls[ik] += 1
            if ik == entitlement_ik:
                # Ensure the healthy worker is inside its first chunk when
                # the run is halted, so its loop must check the stop flag.
                await asyncio.wait_for(healthy_started.wait(), timeout=2.0)
                raise UpstoxEntitlementError(
                    "Upstox Plus entitlement required", error_code="UDAPI1149",
                )
            if calls[ik] == 1:
                healthy_started.set()
            await asyncio.wait_for(release_healthy.wait(), timeout=2.0)
            return [["2024-10-03T09:15:00+05:30", 150.0, 155.0, 148.0, 152.0, 5000, 325000]]

        client = _mock_client()
        client.get_expired_historical_candles = fetch
        limiter = _zero_wait_limiter(initial_concurrency=2, max_concurrency=2)
        orch = BackfillOrchestrator(db, client, rate_limiter=limiter)

        run_task = asyncio.create_task(orch.run_options(concurrency=2))

        entitlement_checkpoint = None
        for _ in range(200):
            db.expire_all()
            entitlement_checkpoint = db.execute(
                select(IngestionCheckpoint).where(
                    IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
                    IngestionCheckpoint.instrument_key == entitlement_ik,
                )
            ).scalars().first()
            if (
                entitlement_checkpoint is not None
                and entitlement_checkpoint.status == "ENTITLEMENT_REQUIRED"
            ):
                break
            await asyncio.sleep(0.005)
        assert entitlement_checkpoint is not None
        assert entitlement_checkpoint.status == "ENTITLEMENT_REQUIRED"

        # The stop flag is already set; release the mid-flight healthy chunk.
        release_healthy.set()
        result = await asyncio.wait_for(run_task, timeout=2.0)

        assert result.status == "BLOCKED"
        assert result.metadata["entitlement_required"] is True
        assert calls[entitlement_ik] == 1
        assert calls[healthy_ik] == 1  # no second chunk after the stop
        assert db.execute(select(OptionCandle)).scalars().all() == []

        db.expire_all()
        healthy_checkpoint = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
                IngestionCheckpoint.instrument_key == healthy_ik,
            )
        ).scalars().first()
        assert healthy_checkpoint is not None
        assert healthy_checkpoint.status == "PENDING"
        assert "entitlement" in (healthy_checkpoint.error_message or "").lower()

    @pytest.mark.asyncio
    async def test_orchestrator_gates_every_chunk_and_separates_client_retries(self, db):
        """Limiter counts per chunk request, not per instrument."""
        _add_spec(db, "NSE_FO|1|03-10-2024", "2024-10-03", 25000, "CE")
        plan = build_contract_candle_plan("2024-10-03", "3minute")
        assert len(plan) == 4

        client = _mock_client()
        retry_counts = [0, 2, 2, 3]
        client.metrics.snapshot.side_effect = [
            {"total_requests": idx + 1, "retry_count": count}
            for idx, count in enumerate(retry_counts)
        ]
        limiter = _zero_wait_limiter(initial_concurrency=1, max_concurrency=1)
        orch = BackfillOrchestrator(db, client, rate_limiter=limiter)

        result = await orch.run_options(concurrency=1)

        assert result.status == "SUCCESS"
        assert result.api_calls == len(plan)
        assert client.get_expired_historical_candles.call_count == len(plan)

        metrics = limiter.snapshot()
        assert metrics.total_requests == len(plan)
        assert metrics.successful_requests == len(plan)
        assert metrics.errors == 0
        assert metrics.retries_from_client == 3  # 0 -> 2 -> 2 -> 3

    @pytest.mark.asyncio
    async def test_429_cooldown_gates_next_worker_request(self, db):
        """A 429 on one worker holds the next worker's request for cooldown."""
        _add_spec(db, "NSE_FO|1|03-10-2024", "2024-10-03", 25000, "CE")
        _add_spec(db, "NSE_FO|2|03-10-2024", "2024-10-03", 25000, "PE")

        clock = _FakeClock()
        call_times: list[float] = []

        async def fetch(ik, interval, to_date, from_date):
            call_times.append(clock.now)
            if len(call_times) == 1:
                raise UpstoxRateLimitError("Rate limit exceeded", retry_after=5.0)
            return [["2024-10-03T09:15:00+05:30", 150.0, 155.0, 148.0, 152.0, 5000, 325000]]

        client = _mock_client()
        client.get_expired_historical_candles = fetch
        limiter = GlobalRateLimiter(
            config=RateLimiterConfig(
                initial_concurrency=1,
                min_concurrency=1,
                max_concurrency=2,
                initial_interval=0.0,
                min_interval=0.0,
                max_interval=10.0,
                cooldown_base=5.0,
                cooldown_max=60.0,
                cooldown_multiplier=2.0,
                recovery_step=0.0,
                reduce_concurrency_threshold=3,
            ),
            clock=clock,
            sleep_fn=clock.sleep,
        )
        orch = BackfillOrchestrator(db, client, rate_limiter=limiter)

        result = await orch.run_options(concurrency=1)

        assert result.status == "PARTIAL"
        assert len(call_times) > 1
        assert call_times[1] - call_times[0] >= 5.0 - 1e-9
        assert any(abs(delay - 5.0) < 1e-9 for delay in clock.sleeps)

        checkpoints = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
            )
        ).scalars().all()
        statuses = {cp.instrument_key: cp.status for cp in checkpoints}
        assert "PENDING" in statuses.values()
        assert "COMPLETED" in statuses.values()
