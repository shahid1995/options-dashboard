"""Regression coverage for malformed provider candle-row observability.

These tests pin the distinction between a genuinely empty provider response,
a fully valid response, a mixed-validity batch, and an all-invalid batch.
Rejected rows must be counted and reported without exposing provider values.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.models import (
    ContractSpec,
    IngestionCheckpoint,
    IngestionLog,
    NiftyCandle,
    OptionCandle,
)
from app.services.backfill_diagnostics import malformed_candle_data_diagnostic
from app.services.candle_validation import prepare_candle_batch
from app.services.upstox_client import UpstoxClient


MALFORMED_TS = "MALFORMED_TS_SENTINEL_42"
MALFORMED_NUM = "MALFORMED_NUM_SENTINEL_99"
NIFTY_DIAGNOSTIC = malformed_candle_data_diagnostic("NIFTY candles").text
OPTION_DIAGNOSTIC = malformed_candle_data_diagnostic("option candles").text


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _assert_sentinels_absent(text: str) -> None:
    for marker in (MALFORMED_TS, MALFORMED_NUM):
        assert marker not in text, f"{marker} leaked"


def _assert_logs_clean(caplog) -> None:
    _assert_sentinels_absent(caplog.text)
    for record in caplog.records:
        _assert_sentinels_absent(repr(record.__dict__))
        _assert_sentinels_absent(record.getMessage())
        assert record.exc_info is None
        assert record.exc_text is None


def _nifty_row(ts: str, *, open_: float = 100.0, high: float = 105.0,
               low: float = 95.0, close: float = 102.0):
    return [ts, open_, high, low, close, 1000.0]


def _option_row(ts: str, *, open_: float = 150.0, high: float = 155.0,
                low: float = 148.0, close: float = 152.0):
    return [ts, open_, high, low, close, 5000.0, 325000.0]


def _mock_client(*, nifty_rows=None, option_rows=None):
    client = AsyncMock(spec=UpstoxClient)
    client._token_provider = MagicMock()
    client._token_provider.get_token.return_value = "TEST_TOKEN"
    client.get_historical_candles = AsyncMock(return_value=list(nifty_rows or []))
    client.get_expired_historical_candles = AsyncMock(
        return_value=list(option_rows or [])
    )
    return client


def _add_spec(db, ik: str = "NSE_FO|1|03-10-2024",
              expiry: str = "2024-10-03") -> str:
    db.add(
        ContractSpec(
            instrument_key=ik,
            underlying="NIFTY",
            underlying_key="NSE_INDEX|Nifty 50",
            expiry=expiry,
            strike_price=25000,
            instrument_type="CE",
            lot_size=75,
            minimum_lot=75,
            trading_symbol="NIFTY25000CE",
            segment="NSE_FO",
            exchange="NSE",
            source="TEST",
            source_reference="test",
            fetched_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    return ik


def _option_limiter():
    from app.services.rate_limiter import GlobalRateLimiter, RateLimiterConfig

    return GlobalRateLimiter(
        config=RateLimiterConfig(
            initial_concurrency=1,
            min_concurrency=1,
            max_concurrency=1,
            initial_interval=0.0,
            min_interval=0.0,
            max_interval=0.0,
            cooldown_base=0.0,
            cooldown_max=0.0,
            cooldown_multiplier=1.0,
            recovery_step=0.0,
            recovery_success_threshold=10,
        )
    )


async def _no_sleep(_delay):
    return None


def _one_chunk_plan():
    return [SimpleNamespace(to_iso="2026-07-28", from_iso="2026-07-28")]


# ---------------------------------------------------------------------------
# Shared batch preparation
# ---------------------------------------------------------------------------

def test_prepare_candle_batch_distinguishes_each_provider_row():
    valid = _nifty_row("2025-01-01T09:15:00+05:30")
    invalid_numeric = _nifty_row("2025-01-01T09:18:00+05:30", open_=MALFORMED_NUM)
    invalid_timestamp = _nifty_row(MALFORMED_TS)
    invalid_integrity = _nifty_row(
        "2025-01-01T09:21:00+05:30", high=90.0,
    )

    calls: list[object] = []

    def normalize(raw):
        calls.append(raw)
        from app.services.candle_ingestion import normalize_candle
        return normalize_candle(raw, symbol="NIFTY")

    batch = prepare_candle_batch(
        [valid, invalid_numeric, invalid_timestamp, invalid_integrity],
        normalize,
    )

    assert batch.rows_fetched == 4
    assert len(batch.candles) == 1
    assert batch.rows_rejected == 3
    assert len(calls) == 4


def test_prepare_candle_batch_empty_input_has_no_rejections():
    batch = prepare_candle_batch(
        [], lambda _raw: pytest.fail("normalizer must not run for empty input")
    )
    assert batch.candles == []
    assert batch.rows_fetched == 0
    assert batch.rows_rejected == 0


# ---------------------------------------------------------------------------
# Backfill orchestrator: NIFTY
# ---------------------------------------------------------------------------

class TestOrchestratorNiftyMalformedRows:
    @pytest.mark.asyncio
    async def test_genuine_empty_is_success_without_rejection_diagnostic(self, db):
        from app.services.backfill_orchestrator import BackfillOrchestrator

        client = _mock_client()
        orch = BackfillOrchestrator(db, client)
        orch.force = True
        result = await orch.run_nifty(
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 2)
        )

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_fetched == 0
        assert result.rows_inserted == 0
        assert result.rows_rejected == 0
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "SUCCESS"
        assert logs[0].error_message is None
        assert "rows_rejected" not in (logs[0].metadata_json or "")
        assert NIFTY_DIAGNOSTIC not in (logs[0].error_message or "")

    @pytest.mark.asyncio
    async def test_fully_valid_response_is_success(self, db):
        from app.services.backfill_orchestrator import BackfillOrchestrator

        client = _mock_client(nifty_rows=[
            _nifty_row("2025-01-01T09:15:00+05:30"),
            _nifty_row("2025-01-01T09:18:00+05:30"),
        ])
        orch = BackfillOrchestrator(db, client)
        orch.force = True
        result = await orch.run_nifty(
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 2)
        )

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_fetched == 2
        assert result.rows_inserted == 2
        assert result.rows_rejected == 0
        assert db.query(NiftyCandle).count() == 2
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert logs[0].status == "SUCCESS"
        assert "rows_rejected" not in (logs[0].metadata_json or "")

    @pytest.mark.asyncio
    async def test_mixed_batch_persists_valid_rows_and_reports_partial(
        self, db, caplog,
    ):
        from app.services.backfill_orchestrator import BackfillOrchestrator

        client = _mock_client(nifty_rows=[
            _nifty_row("2025-01-01T09:15:00+05:30"),
            _nifty_row(MALFORMED_TS),
            _nifty_row("2025-01-01T09:21:00+05:30", open_=MALFORMED_NUM),
            _nifty_row("2025-01-01T09:24:00+05:30", high=90.0),
        ])
        orch = BackfillOrchestrator(db, client)
        orch.force = True
        with caplog.at_level(logging.DEBUG):
            result = await orch.run_nifty(
                start_date=date(2025, 1, 1), end_date=date(2025, 1, 2)
            )

        assert result.status == "PARTIAL"
        assert result.errors == [NIFTY_DIAGNOSTIC]
        assert result.rows_fetched == 4
        assert result.rows_inserted == 1
        assert result.rows_rejected == 3
        assert db.query(NiftyCandle).count() == 1
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "PROVIDER_DATA_INVALID"
        assert logs[0].error_message == NIFTY_DIAGNOSTIC
        assert '"rows_rejected": 3' in (logs[0].metadata_json or "")
        assert NIFTY_DIAGNOSTIC not in (logs[0].metadata_json or "")
        _assert_sentinels_absent(
            repr(result) + " ".join(result.errors)
            + repr(logs[0].__dict__)
        )
        _assert_logs_clean(caplog)

    @pytest.mark.asyncio
    async def test_all_invalid_batch_is_not_success(self, db):
        from app.services.backfill_orchestrator import BackfillOrchestrator

        client = _mock_client(nifty_rows=[
            _nifty_row(MALFORMED_TS),
            _nifty_row("2025-01-01T09:18:00+05:30", open_=MALFORMED_NUM),
        ])
        orch = BackfillOrchestrator(db, client)
        orch.force = True
        result = await orch.run_nifty(
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 2)
        )

        assert result.status == "PARTIAL"
        assert result.errors == [NIFTY_DIAGNOSTIC]
        assert result.rows_fetched == 2
        assert result.rows_inserted == 0
        assert result.rows_rejected == 2
        assert db.query(NiftyCandle).count() == 0
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_message == NIFTY_DIAGNOSTIC
        assert '"rows_rejected": 2' in (logs[0].metadata_json or "")


# ---------------------------------------------------------------------------
# Backfill orchestrator: option candles
# ---------------------------------------------------------------------------

class TestOrchestratorOptionMalformedRows:
    @pytest.mark.asyncio
    async def test_genuine_empty_is_success_and_checkpoint_completed(self, db):
        from app.services.backfill_orchestrator import (
            PIPELINE_OPTIONS,
            BackfillOrchestrator,
        )

        ik = _add_spec(db)
        client = _mock_client()
        with patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ), patch(
            "app.services.backfill_orchestrator.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            result = await BackfillOrchestrator(
                db, client, rate_limiter=_option_limiter()
            ).run_options(expiry="2024-10-03", concurrency=1)

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_fetched == 0
        assert result.rows_inserted == 0
        assert result.rows_rejected == 0
        checkpoint = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalar_one()
        assert checkpoint.instrument_key == ik
        assert checkpoint.status == "COMPLETED"
        assert checkpoint.items_processed == 0
        assert checkpoint.error_message is None
        assert db.query(OptionCandle).count() == 0
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert logs[0].status == "SUCCESS"
        assert "rows_rejected" not in (logs[0].metadata_json or "")

    @pytest.mark.asyncio
    async def test_fully_valid_response_is_success_and_checkpoint_completed(self, db):
        from app.services.backfill_orchestrator import (
            PIPELINE_OPTIONS,
            BackfillOrchestrator,
        )

        _add_spec(db)
        client = _mock_client(option_rows=[
            _option_row("2024-10-03T09:15:00+05:30"),
            _option_row("2024-10-03T09:18:00+05:30"),
        ])
        with patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ), patch(
            "app.services.backfill_orchestrator.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            result = await BackfillOrchestrator(
                db, client, rate_limiter=_option_limiter()
            ).run_options(expiry="2024-10-03", concurrency=1)

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_fetched == 2
        assert result.rows_inserted == 2
        assert result.rows_rejected == 0
        checkpoint = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalar_one()
        assert checkpoint.status == "COMPLETED"
        assert db.query(OptionCandle).count() == 2

    @pytest.mark.asyncio
    async def test_mixed_batch_persists_valid_rows_checkpoint_not_completed(
        self, db, caplog,
    ):
        from app.services.backfill_orchestrator import (
            PIPELINE_OPTIONS,
            BackfillOrchestrator,
        )

        _add_spec(db)
        client = _mock_client(option_rows=[
            _option_row("2024-10-03T09:15:00+05:30"),
            _option_row(MALFORMED_TS),
            _option_row("2024-10-03T09:21:00+05:30", open_=MALFORMED_NUM),
            _option_row("2024-10-03T09:24:00+05:30", high=140.0),
        ])
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ), patch(
            "app.services.backfill_orchestrator.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            result = await BackfillOrchestrator(
                db, client, rate_limiter=_option_limiter()
            ).run_options(expiry="2024-10-03", concurrency=1)

        assert result.status == "PARTIAL"
        assert result.errors == [OPTION_DIAGNOSTIC]
        assert result.rows_fetched == 4
        assert result.rows_inserted == 1
        assert result.rows_rejected == 3
        assert db.query(OptionCandle).count() == 1
        checkpoint = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalar_one()
        assert checkpoint.status == "FAILED"
        assert checkpoint.error_message == OPTION_DIAGNOSTIC
        assert checkpoint.items_total == 4
        assert checkpoint.items_processed == 1
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "PROVIDER_DATA_INVALID"
        assert logs[0].error_message == OPTION_DIAGNOSTIC
        assert '"rows_rejected": 3' in (logs[0].metadata_json or "")
        _assert_sentinels_absent(
            repr(result) + " ".join(result.errors)
            + repr(checkpoint.__dict__) + repr(logs[0].__dict__)
        )
        _assert_logs_clean(caplog)

    @pytest.mark.asyncio
    async def test_all_invalid_batch_is_not_success(self, db):
        from app.services.backfill_orchestrator import (
            PIPELINE_OPTIONS,
            BackfillOrchestrator,
        )

        _add_spec(db)
        client = _mock_client(option_rows=[
            _option_row(MALFORMED_TS),
            _option_row("2024-10-03T09:18:00+05:30", open_=MALFORMED_NUM),
        ])
        with patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ), patch(
            "app.services.backfill_orchestrator.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            result = await BackfillOrchestrator(
                db, client, rate_limiter=_option_limiter()
            ).run_options(expiry="2024-10-03", concurrency=1)

        assert result.status == "PARTIAL"
        assert result.errors == [OPTION_DIAGNOSTIC]
        assert result.rows_fetched == 2
        assert result.rows_inserted == 0
        assert result.rows_rejected == 2
        assert db.query(OptionCandle).count() == 0
        checkpoint = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalar_one()
        assert checkpoint.status == "FAILED"
        assert checkpoint.error_message == OPTION_DIAGNOSTIC


# ---------------------------------------------------------------------------
# Daily ingestion helpers and pipeline
# ---------------------------------------------------------------------------

class TestDailyMalformedRows:
    @pytest.mark.asyncio
    async def test_nifty_empty_stays_success_without_rejection(self, db):
        from app.services.daily_ingestion import _ingest_nifty_day

        client = _mock_client()
        stats: dict = {}
        inserted, errors = await _ingest_nifty_day(
            db, client, date(2026, 8, 24), "run1", stats=stats,
        )

        assert inserted == 0
        assert errors == []
        assert stats == {}
        assert db.query(NiftyCandle).count() == 0

    @pytest.mark.asyncio
    async def test_nifty_fully_valid_response(self, db):
        from app.services.daily_ingestion import _ingest_nifty_day

        client = _mock_client(nifty_rows=[
            _nifty_row("2026-08-24T09:15:00+05:30"),
            _nifty_row("2026-08-24T09:18:00+05:30"),
        ])
        stats: dict = {}
        inserted, errors = await _ingest_nifty_day(
            db, client, date(2026, 8, 24), "run1", stats=stats,
        )

        assert inserted == 2
        assert errors == []
        assert stats == {"rows_rejected": 0}
        assert db.query(NiftyCandle).count() == 2

    @pytest.mark.asyncio
    async def test_nifty_mixed_batch(self, db, caplog):
        from app.services.daily_ingestion import _ingest_nifty_day

        client = _mock_client(nifty_rows=[
            _nifty_row("2026-08-24T09:15:00+05:30"),
            _nifty_row(MALFORMED_TS),
            _nifty_row("2026-08-24T09:21:00+05:30", open_=MALFORMED_NUM),
            _nifty_row("2026-08-24T09:24:00+05:30", high=90.0),
        ])
        stats: dict = {}
        with caplog.at_level(logging.DEBUG):
            inserted, errors = await _ingest_nifty_day(
                db, client, date(2026, 8, 24), "run1", stats=stats,
            )

        assert inserted == 1
        assert errors == [NIFTY_DIAGNOSTIC]
        assert stats == {"rows_rejected": 3}
        assert db.query(NiftyCandle).count() == 1
        _assert_sentinels_absent(repr(errors) + repr(stats))
        _assert_logs_clean(caplog)

    @pytest.mark.asyncio
    async def test_nifty_all_invalid_batch(self, db):
        from app.services.daily_ingestion import _ingest_nifty_day

        client = _mock_client(nifty_rows=[
            _nifty_row(MALFORMED_TS),
            _nifty_row("2026-08-24T09:18:00+05:30", open_=MALFORMED_NUM),
        ])
        stats: dict = {}
        inserted, errors = await _ingest_nifty_day(
            db, client, date(2026, 8, 24), "run1", stats=stats,
        )

        assert inserted == 0
        assert errors == [NIFTY_DIAGNOSTIC]
        assert stats == {"rows_rejected": 2}
        assert db.query(NiftyCandle).count() == 0

    @pytest.mark.asyncio
    async def test_option_helpers_mixed_and_all_invalid(self, db, caplog):
        from app.services.daily_ingestion import _ingest_option_candles

        ik = _add_spec(db, expiry="2026-07-28")
        client = _mock_client(option_rows=[
            _option_row("2026-07-28T09:15:00+05:30"),
            _option_row(MALFORMED_TS),
            _option_row("2026-07-28T09:21:00+05:30", open_=MALFORMED_NUM),
            _option_row("2026-07-28T09:24:00+05:30", high=140.0),
        ])
        stats: dict = {}
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.daily_ingestion.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            processed, inserted, errors = await _ingest_option_candles(
                db, client, date(2026, 8, 24), "run1",
                sleep_fn=_no_sleep, stats=stats,
            )

        assert processed == 1
        assert inserted == 1
        assert errors == [OPTION_DIAGNOSTIC]
        assert stats == {"rows_rejected": 3}
        assert db.query(OptionCandle).filter(
            OptionCandle.instrument_key == ik
        ).count() == 1
        _assert_sentinels_absent(repr(errors) + repr(stats))
        _assert_logs_clean(caplog)

    @pytest.mark.asyncio
    async def test_option_helper_genuine_empty(self, db):
        from app.services.daily_ingestion import _ingest_option_candles

        _add_spec(db, ik="NSE_FO|1|03-10-2024", expiry="2026-07-28")
        empty_stats: dict = {}
        with patch(
            "app.services.daily_ingestion.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            processed, inserted, errors = await _ingest_option_candles(
                db, _mock_client(), date(2026, 8, 24), "run1",
                sleep_fn=_no_sleep, stats=empty_stats,
            )
        assert processed == 1
        assert inserted == 0
        assert errors == []
        assert empty_stats == {}

    @pytest.mark.asyncio
    async def test_option_helper_all_invalid(self, db):
        from app.services.daily_ingestion import _ingest_option_candles

        _add_spec(db, ik="NSE_FO|1|03-10-2024", expiry="2026-07-28")
        client = _mock_client(option_rows=[
            _option_row(MALFORMED_TS),
            _option_row("2026-07-28T09:18:00+05:30", open_=MALFORMED_NUM),
        ])
        invalid_stats: dict = {}
        with patch(
            "app.services.daily_ingestion.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            processed, inserted, errors = await _ingest_option_candles(
                db, client, date(2026, 8, 24), "run1",
                sleep_fn=_no_sleep, stats=invalid_stats,
            )
        assert processed == 1
        assert inserted == 0
        assert errors == [OPTION_DIAGNOSTIC]
        assert invalid_stats == {"rows_rejected": 2}
        assert db.query(OptionCandle).count() == 0

    @pytest.mark.asyncio
    async def test_daily_pipeline_mixed_batch_is_partial_with_counts(
        self, db, caplog,
    ):
        from app.services.daily_ingestion import DailyIngestionPipeline

        _add_spec(db, ik="NSE_FO|1|03-10-2024", expiry="2026-07-28")
        client = _mock_client(
            nifty_rows=[
                _nifty_row("2026-08-24T09:15:00+05:30"),
                _nifty_row(MALFORMED_TS),
                _nifty_row("2026-08-24T09:21:00+05:30", open_=MALFORMED_NUM),
            ],
            option_rows=[
                _option_row("2026-08-24T09:15:00+05:30"),
                _option_row(MALFORMED_TS),
                _option_row("2026-08-24T09:21:00+05:30", open_=MALFORMED_NUM),
            ],
        )
        pipeline = DailyIngestionPipeline(
            db, client, target_date=date(2026, 8, 24),
            skip_contracts=True, skip_greeks=True, skip_gex=True,
        )
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.daily_ingestion.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            result = await pipeline.run()

        assert result.status == "PARTIAL"
        assert result.errors == [NIFTY_DIAGNOSTIC, OPTION_DIAGNOSTIC]
        assert result.rows_rejected == 4
        assert result.nifty_candles_inserted == 1
        assert result.option_candles_inserted == 1
        assert result.metadata["rows_rejected"] == 4
        logs = db.execute(
            select(IngestionLog).where(
                IngestionLog.operation == "daily_ingestion"
            )
        ).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "PROVIDER_DATA_INVALID"
        assert logs[0].error_message == NIFTY_DIAGNOSTIC
        assert '"rows_rejected": 4' in (logs[0].metadata_json or "")
        _assert_sentinels_absent(
            repr(result) + " ".join(result.errors)
            + repr(logs[0].__dict__)
        )
        _assert_logs_clean(caplog)

    @pytest.mark.asyncio
    async def test_daily_pipeline_empty_responses_stay_success(self, db):
        from app.services.daily_ingestion import DailyIngestionPipeline

        _add_spec(db, ik="NSE_FO|1|03-10-2024", expiry="2026-07-28")
        pipeline = DailyIngestionPipeline(
            db, _mock_client(), target_date=date(2026, 8, 24),
            skip_contracts=True, skip_greeks=True, skip_gex=True,
        )
        with patch(
            "app.services.daily_ingestion.build_contract_candle_plan",
            return_value=_one_chunk_plan(),
        ):
            result = await pipeline.run()

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_rejected == 0
        assert result.metadata["rows_rejected"] == 0
        logs = db.execute(
            select(IngestionLog).where(
                IngestionLog.operation == "daily_ingestion"
            )
        ).scalars().all()
        assert logs[0].status == "SUCCESS"
        assert logs[0].error_message is None
        assert '"rows_rejected": 0' in (logs[0].metadata_json or "")


# ---------------------------------------------------------------------------
# NIFTY candle CLI backfill
# ---------------------------------------------------------------------------

class TestCandleBackfillCliObservability:
    @pytest.mark.asyncio
    async def test_run_backfill_partial_and_error_statuses(self, db, caplog):
        from app.tools.candle_backfill import run_backfill

        mixed_response = {
            "status": "success",
            "data": {"candles": [
                _nifty_row("2025-01-01T09:15:00+05:30"),
                _nifty_row(MALFORMED_TS),
                _nifty_row("2025-01-01T09:21:00+05:30", open_=MALFORMED_NUM),
            ]},
        }
        with caplog.at_level(logging.DEBUG), \
                patch("app.tools.candle_backfill._make_db_session", return_value=db), \
                patch(
                    "app.tools.candle_backfill.fetch_with_retry",
                    new_callable=AsyncMock, return_value=mixed_response,
                ):
            results = await run_backfill(
                "token", date(2025, 1, 1), date(2025, 1, 2),
                skip_existing_chunks=False,
            )

        assert len(results) == 1
        entry = results[0]
        assert entry["status"] == "partial"
        assert entry["fetched"] == 3
        assert entry["valid"] == 1
        assert entry["persisted"] == 1
        assert entry["rejected"] == 2
        assert entry["errors"] == [NIFTY_DIAGNOSTIC]
        assert "message" not in entry
        assert db.query(NiftyCandle).count() == 1
        _assert_sentinels_absent(repr(entry))
        _assert_logs_clean(caplog)

        # A fresh database session is not needed for the all-invalid case, but
        # the existing chunk must be ignored so the same chunk is fetched.
        db.query(NiftyCandle).delete()
        db.commit()
        invalid_response = {
            "status": "success",
            "data": {"candles": [
                _nifty_row(MALFORMED_TS),
                _nifty_row("2025-01-01T09:18:00+05:30", open_=MALFORMED_NUM),
            ]},
        }
        with patch("app.tools.candle_backfill._make_db_session", return_value=db), \
                patch(
                    "app.tools.candle_backfill.fetch_with_retry",
                    new_callable=AsyncMock, return_value=invalid_response,
                ):
            results = await run_backfill(
                "token", date(2025, 1, 1), date(2025, 1, 2),
                skip_existing_chunks=False,
            )

        entry = results[0]
        assert entry["status"] == "error"
        assert entry["persisted"] == 0
        assert entry["rejected"] == 2
        assert entry["message"] == NIFTY_DIAGNOSTIC
        assert db.query(NiftyCandle).count() == 0
        _assert_sentinels_absent(repr(entry))

        empty_response = {"status": "success", "data": {"candles": []}}
        with patch("app.tools.candle_backfill._make_db_session", return_value=db), \
                patch(
                    "app.tools.candle_backfill.fetch_with_retry",
                    new_callable=AsyncMock, return_value=empty_response,
                ):
            results = await run_backfill(
                "token", date(2025, 1, 1), date(2025, 1, 2),
                skip_existing_chunks=False,
            )

        entry = results[0]
        assert entry["status"] == "ok"
        assert entry["fetched"] == 0
        assert entry["rejected"] == 0
        assert entry["errors"] == []
        assert "message" not in entry

    def test_cli_summary_reports_partial_and_rejected(self, capsys):
        from unittest.mock import AsyncMock as MockAsyncMock

        from app.tools import candle_backfill as module

        results = [
            {
                "chunk": "chunk", "status": "partial", "persisted": 1,
                "rejected": 2, "errors": [NIFTY_DIAGNOSTIC],
            },
            {
                "chunk": "chunk2", "status": "error", "persisted": 0,
                "rejected": 1, "errors": [NIFTY_DIAGNOSTIC],
                "message": NIFTY_DIAGNOSTIC,
            },
        ]
        with patch.object(
            module, "run_backfill", MockAsyncMock(return_value=results)
        ), patch(
            "app.services.token_store.get_token", return_value="token"
        ), patch("sys.argv", [
            "candle_backfill.py", "--from", "2025-01-01",
            "--to", "2025-01-02",
        ]):
            module.main()

        output = capsys.readouterr().out
        assert "1 partial" in output
        assert "1 errors" in output
        assert "3 provider rows rejected" in output
        _assert_sentinels_absent(output)

    @pytest.mark.asyncio
    async def test_empty_extraction_acknowledged_as_scope_limitation(self):
        """A malformed envelope still extracts as empty (documented limitation)."""
        from app.services.candle_ingestion import extract_candles_from_response

        assert extract_candles_from_response(
            {"status": "error", "errors": [{"message": MALFORMED_TS}]}
        ) == []


# ---------------------------------------------------------------------------
# Option candle CLI backfill
# ---------------------------------------------------------------------------

class TestOptionCandleBackfillObservability:
    @pytest.mark.asyncio
    async def test_contract_mixed_all_invalid_and_empty(self, db, caplog):
        from app.tools.option_candle_backfill import backfill_contract

        contract = {
            "instrument_key": "NSE_FO|1|03-10-2024",
            "expiry": "2024-10-03",
        }
        mixed = {
            "status": "success",
            "data": {"candles": [
                _option_row("2024-10-03T09:15:00+05:30"),
                _option_row(MALFORMED_TS),
                _option_row("2024-10-03T09:21:00+05:30", open_=MALFORMED_NUM),
            ]},
        }
        with caplog.at_level(logging.DEBUG), patch(
            "app.tools.option_candle_backfill.get_expired_historical_candles",
            new_callable=AsyncMock, return_value=mixed,
        ):
            result = await backfill_contract(db, "token", contract)

        assert result["status"] == "partial"
        assert result["candles_fetched"] == 3
        assert result["candles_persisted"] == 1
        assert result["candles_rejected"] == 2
        assert result["error"] == OPTION_DIAGNOSTIC
        assert db.query(OptionCandle).count() == 1
        _assert_sentinels_absent(repr(result))
        _assert_logs_clean(caplog)

        all_invalid = {
            "status": "success",
            "data": {"candles": [
                _option_row(MALFORMED_TS),
                _option_row("2024-10-03T09:18:00+05:30", open_=MALFORMED_NUM),
            ]},
        }
        with patch(
            "app.tools.option_candle_backfill.get_expired_historical_candles",
            new_callable=AsyncMock, return_value=all_invalid,
        ):
            result = await backfill_contract(db, "token", contract)

        assert result["status"] == "error"
        assert result["candles_persisted"] == 0
        assert result["candles_rejected"] == 2
        assert result["error"] == OPTION_DIAGNOSTIC

        empty = {"status": "success", "data": {"candles": []}}
        with patch(
            "app.tools.option_candle_backfill.get_expired_historical_candles",
            new_callable=AsyncMock, return_value=empty,
        ):
            result = await backfill_contract(db, "token", contract)

        assert result["status"] == "empty"
        assert result["candles_fetched"] == 0
        assert result["candles_rejected"] == 0
        assert result["error"] is None

    @pytest.mark.asyncio
    async def test_contract_fully_valid_is_ok(self, db):
        from app.tools.option_candle_backfill import backfill_contract

        valid = {
            "status": "success",
            "data": {"candles": [
                _option_row("2024-10-03T09:15:00+05:30"),
                _option_row("2024-10-03T09:18:00+05:30"),
            ]},
        }
        with patch(
            "app.tools.option_candle_backfill.get_expired_historical_candles",
            new_callable=AsyncMock, return_value=valid,
        ):
            result = await backfill_contract(
                db, "token",
                {"instrument_key": "NSE_FO|1|03-10-2024",
                 "expiry": "2024-10-03"},
            )
        assert result["status"] == "ok"
        assert result["candles_persisted"] == 2
        assert result["candles_rejected"] == 0
        assert result["error"] is None

    @pytest.mark.asyncio
    async def test_run_backfill_aggregates_partial_and_error_counts(self, db):
        from app.services.contract_metadata import (
            SOURCE_UPSTOX_EXPIRED,
            upsert_contract_spec,
        )
        from app.tools.option_candle_backfill import run_backfill

        upsert_contract_spec(
            db,
            {
                "instrument_key": "NSE_FO|1|03-10-2024",
                "underlying_symbol": "NIFTY",
                "underlying_key": "NSE_INDEX|Nifty 50",
                "expiry": "2024-10-31",
                "strike_price": 22000.0,
                "instrument_type": "CE",
                "lot_size": 25,
                "minimum_lot": 25,
                "freeze_quantity": 1800,
                "tick_size": 5.0,
                "trading_symbol": "NIFTY 22000 CE 31 OCT 24",
                "segment": "NSE_FO",
                "exchange": "NSE",
                "weekly": False,
                "source_reference": "test",
                "fetched_at": datetime.now(timezone.utc),
            },
            source=SOURCE_UPSTOX_EXPIRED,
        )
        mixed = {
            "status": "success",
            "data": {"candles": [
                _option_row("2024-10-31T09:15:00+05:30"),
                _option_row(MALFORMED_TS),
            ]},
        }
        with patch(
            "app.tools.option_candle_backfill._make_db_session", return_value=db
        ), patch(
            "app.tools.option_candle_backfill._async_sleep", _no_sleep
        ), patch(
            "app.tools.option_candle_backfill.get_expired_historical_candles",
            new_callable=AsyncMock, return_value=mixed,
        ):
            stats = await run_backfill(
                "token", expiry="2024-10-31", skip_existing=False,
            )

        assert stats["contracts_partial"] == 1
        assert stats["contracts_error"] == 0
        assert stats["total_candles_persisted"] == 1
        assert stats["total_candles_rejected"] == 1
        assert stats["errors"] == [OPTION_DIAGNOSTIC]
        _assert_sentinels_absent(repr(stats))

        all_invalid = {
            "status": "success",
            "data": {"candles": [
                _option_row(MALFORMED_TS),
                _option_row("2024-10-31T09:18:00+05:30", open_=MALFORMED_NUM),
            ]},
        }
        db.query(OptionCandle).delete()
        db.commit()
        with patch(
            "app.tools.option_candle_backfill._make_db_session", return_value=db
        ), patch(
            "app.tools.option_candle_backfill._async_sleep", _no_sleep
        ), patch(
            "app.tools.option_candle_backfill.get_expired_historical_candles",
            new_callable=AsyncMock, return_value=all_invalid,
        ):
            stats = await run_backfill(
                "token", expiry="2024-10-31", skip_existing=False,
            )

        assert stats["contracts_partial"] == 0
        assert stats["contracts_error"] == 1
        assert stats["total_candles_persisted"] == 0
        assert stats["total_candles_rejected"] == 2
        assert stats["errors"] == [OPTION_DIAGNOSTIC]
        _assert_sentinels_absent(repr(stats))

    def test_cli_summary_reports_partial_and_rejected(self, capsys):
        from unittest.mock import AsyncMock as MockAsyncMock

        from app.tools import option_candle_backfill as module

        stats = {
            "contracts_discovered": 1, "contracts_skipped": 0,
            "contracts_fetched": 0, "contracts_partial": 1,
            "contracts_empty": 0, "contracts_error": 0,
            "total_candles_persisted": 1, "total_candles_rejected": 2,
            "elapsed_seconds": 0.1,
            "errors": [OPTION_DIAGNOSTIC],
        }
        with patch.object(
            module, "run_backfill", MockAsyncMock(return_value=stats)
        ), patch("app.services.token_store.get_token", return_value="token"), \
                patch("sys.argv", [
                    "option_candle_backfill.py", "--all",
                ]):
            module.main()

        output = capsys.readouterr().out
        assert "Contracts partial:    1" in output
        assert "Candles rejected:     2" in output
        assert OPTION_DIAGNOSTIC in output
        _assert_sentinels_absent(output)


# ---------------------------------------------------------------------------
# Aggregation and top-level CLI summaries
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_all_aggregates_rejected_counts(db):
    from app.services.backfill_orchestrator import (
        BackfillOrchestrator,
        BackfillResult,
    )

    orch = BackfillOrchestrator(db, _mock_client())
    with patch.object(
        orch, "run_contracts",
        AsyncMock(return_value=BackfillResult(
            operation="contract_metadata", rows_rejected=4,
        )),
    ), patch.object(
        orch, "run_nifty",
        AsyncMock(return_value=BackfillResult(
            operation="nifty_candles", rows_rejected=2,
            errors=[NIFTY_DIAGNOSTIC],
        )),
    ), patch.object(
        orch, "run_options",
        AsyncMock(return_value=BackfillResult(
            operation="option_candles", rows_rejected=3,
            errors=[OPTION_DIAGNOSTIC],
        )),
    ):
        result = await orch.run_all()

    assert result.rows_rejected == 9
    assert result.errors == [NIFTY_DIAGNOSTIC, OPTION_DIAGNOSTIC]
    assert result.status == "PARTIAL"


def test_backend_backfill_cli_prints_rejected_rows(capsys):
    import importlib

    module = importlib.import_module("run_backfill")
    result = SimpleNamespace(
        operation="backfill_all", status="PARTIAL", api_calls=2,
        rows_fetched=4, rows_inserted=1, rows_skipped=0, rows_rejected=3,
        elapsed_seconds=0.1, errors=[NIFTY_DIAGNOSTIC],
    )
    module._print_result(result)  # pylint: disable=protected-access

    output = capsys.readouterr().out
    assert "Rows rejected:3" in output
    assert NIFTY_DIAGNOSTIC in output
    _assert_sentinels_absent(output)


def test_daily_cli_prints_rejected_rows(capsys):
    import importlib

    from app.services.daily_ingestion import DailyIngestionResult

    module = importlib.import_module("run_daily")
    result = DailyIngestionResult(
        metadata={"target_date": "2026-08-24"},
        rows_rejected=2,
        errors=[OPTION_DIAGNOSTIC],
    )
    module._print_result(result)  # pylint: disable=protected-access

    output = capsys.readouterr().out
    assert "Rows rejected:      2" in output
    assert OPTION_DIAGNOSTIC in output
    _assert_sentinels_absent(output)
