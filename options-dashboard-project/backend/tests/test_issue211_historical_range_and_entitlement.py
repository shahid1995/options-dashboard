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
from app.services.upstox_client import (
    ErrorCategory,
    RetryPolicy,
    UpstoxClient,
    UpstoxEntitlementError,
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
