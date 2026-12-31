"""PostgreSQL 16 transaction-integrity integration tests for the backfill pipeline.

Runs against a real PostgreSQL server only when the dedicated
``TEST_POSTGRES_URL`` variable points at an approved destructive-test
database, the explicit ``TEST_POSTGRES_ALLOW_DESTRUCTIVE=1`` opt-in is set,
and ``_postgres_test_db_guard.validate_destructive_test_database`` accepts
the target (loopback host, database name in the test allowlist, and not the
application ``DATABASE_URL`` target). The CI ``postgres-integration`` job
provides ``postgres:16`` with the dedicated ``strikenova_test`` database.
``DATABASE_URL`` is never used here. These tests replace the previous
connectivity-only checks with real persistence checks:

* committed batches persist and are visible through brand-new sessions;
* failed batches roll back uncommitted work and never leak partial rows;
* cancelled stages roll back unfinished batch work, record a ``CANCELLED``
  ``IngestionLog`` row (with ``completed_at``) and re-raise ``CancelledError``;
* reruns are idempotent (no duplicate rows).

Only the Upstox HTTP client is a test double. The database layer (engine,
sessions, upserts, commits, rollbacks) is the real PostgreSQL path used by
``BackfillOrchestrator``.
"""

from __future__ import annotations

import asyncio
import os
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import (  # noqa: F401  (import registers every table on Base.metadata)
    ContractSpec,
    IngestionCheckpoint,
    IngestionLog,
    NiftyCandle,
    OptionCandle,
)
from app.services.backfill_orchestrator import (
    BackfillOrchestrator,
    PIPELINE_OPTIONS,
    _generate_date_chunks,
)
from app.services.rate_limiter import GlobalRateLimiter
from tests._postgres_test_db_guard import validate_destructive_test_database

# Dedicated destructive-test target only; never DATABASE_URL (the application
# database). When this is absent or not PostgreSQL the module is skipped; when
# it is set to an unapproved target every test fails closed in the fixtures
# before any engine, DDL or TRUNCATE is created.
TEST_POSTGRES_URL = os.getenv("TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(
    not TEST_POSTGRES_URL.strip().lower().startswith("postgresql"),
    reason="Requires PostgreSQL (TEST_POSTGRES_URL not set or not PostgreSQL)",
)

EXPIRY = "2026-01-29"
EXPIRY_2 = "2026-02-26"
IK_CE = "NSE_FO|101|29-01-2026"
IK_PE = "NSE_FO|102|29-01-2026"

_TABLES = (
    "option_candles",
    "nifty_candles",
    "contract_specs",
    "ingestion_log",
    "ingestion_checkpoint",
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _create_pg_engine():
    """Validate the destructive-test target, then create the engine.

    The guard runs before ``create_engine`` so an unapproved target can never
    open a connection, run DDL or reach ``TRUNCATE``.
    """
    url = validate_destructive_test_database(TEST_POSTGRES_URL)
    engine = sqlalchemy.create_engine(url, pool_pre_ping=True)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    Base.metadata.create_all(engine, checkfirst=True)
    return engine


def _truncate_ingestion_tables(engine):
    """Validate again immediately before the destructive TRUNCATE."""
    validate_destructive_test_database(TEST_POSTGRES_URL)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE TABLE {', '.join(_TABLES)} RESTART IDENTITY CASCADE"))


@pytest.fixture(scope="module")
def pg_engine():
    engine = _create_pg_engine()
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def pg_session(pg_engine):
    """One real PostgreSQL session; ingestion tables are cleared per test."""
    _truncate_ingestion_tables(pg_engine)
    Session = sessionmaker(bind=pg_engine, autocommit=False, autoflush=False)
    session = Session()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def new_session(pg_engine):
    """Factory for independent verification sessions."""
    Session = sessionmaker(bind=pg_engine, autocommit=False, autoflush=False)

    def _make():
        return Session()

    return _make


# ---------------------------------------------------------------------------
# Test doubles & helpers
# ---------------------------------------------------------------------------

async def _no_sleep(_delay: float) -> None:
    """Pacing hook for the rate limiter: never sleeps in tests."""
    return None


class FakeUpstoxClient:
    """Only the provider HTTP client is faked; the database is real."""

    def __init__(
        self,
        *,
        expiries=None,
        contracts=None,
        nifty=None,
        option_candles=None,
        fail_contracts_for=(),
        fail_option_for=(),
        gate_instrument=None,
        gate_entered=None,
        gate_release=None,
    ):
        self.expiries = list(expiries or [])
        self.contracts = dict(contracts or {})
        self.nifty = dict(nifty or {})
        self.option_candles = dict(option_candles or {})
        self.fail_contracts_for = set(fail_contracts_for)
        self.fail_option_for = set(fail_option_for)
        self.gate_instrument = gate_instrument
        self.gate_entered = gate_entered
        self.gate_release = gate_release
        self.calls: list[tuple] = []
        self._option_chunks_seen: dict[str, int] = {}

    async def get_expiries(self, instrument_key):
        self.calls.append(("expiries", instrument_key))
        return list(self.expiries)

    async def get_contracts(self, instrument_key, expiry):
        self.calls.append(("contracts", expiry))
        if expiry in self.fail_contracts_for:
            raise RuntimeError(f"contracts fetch failed for {expiry}")
        return list(self.contracts.get(expiry, []))

    async def get_historical_candles(self, instrument_key, to_date, from_date):
        self.calls.append(("nifty", from_date, to_date))
        return list(self.nifty.get(from_date, []))

    async def get_expired_historical_candles(self, instrument_key, interval, to_iso, from_iso):
        self.calls.append(("option", instrument_key, from_iso, to_iso))
        if instrument_key == self.gate_instrument:
            self.gate_entered.set()
            await self.gate_release.wait()
        if instrument_key in self.fail_option_for:
            raise RuntimeError(f"option fetch failed for {instrument_key}")
        seen = self._option_chunks_seen.get(instrument_key, 0)
        self._option_chunks_seen[instrument_key] = seen + 1
        # Only the first chunk returns data so row counts are deterministic.
        if seen > 0:
            return []
        return list(self.option_candles.get(instrument_key, []))


def _orchestrator(db, client, **kwargs):
    return BackfillOrchestrator(
        db,
        client,
        rate_limiter=GlobalRateLimiter(sleep_fn=_no_sleep),
        **kwargs,
    )


def _contract(instrument_key, expiry, *, strike=25000.0, option_type="CE"):
    return {
        "instrument_key": instrument_key,
        "underlying_symbol": "NIFTY",
        "underlying_key": "NSE_INDEX|Nifty 50",
        "expiry": expiry,
        "strike_price": strike,
        "instrument_type": option_type,
        "lot_size": 75,
        "minimum_lot": 75,
        "freeze_quantity": 1800,
        "tick_size": 5.0,
        "trading_symbol": f"NIFTY {int(strike)} {option_type} {expiry}",
        "segment": "NSE_FO",
        "exchange": "NSE",
        "weekly": False,
    }


def _add_spec(db, instrument_key, expiry, *, strike=25000.0, option_type="CE"):
    spec = ContractSpec(
        instrument_key=instrument_key,
        underlying="NIFTY",
        underlying_key="NSE_INDEX|Nifty 50",
        expiry=expiry,
        strike_price=strike,
        instrument_type=option_type,
        lot_size=75,
        minimum_lot=75,
        trading_symbol=f"NIFTY {int(strike)} {option_type} {expiry}",
        segment="NSE_FO",
        exchange="NSE",
        source="TEST",
        source_reference="postgres-integration",
        fetched_at=datetime.now(timezone.utc),
    )
    db.add(spec)
    db.commit()
    return spec


def _raw_nifty(ts: str, base: float = 25000.0):
    return [ts, base, base + 20.0, base - 20.0, base + 5.0, 15000]


def _raw_option(ts: str, base: float = 150.0):
    return [ts, base, base + 5.0, base - 2.0, base + 2.0, 5000, 325000]


def _logs(new_session, operation=None):
    with new_session() as s:
        stmt = select(IngestionLog).order_by(IngestionLog.id.asc())
        if operation:
            stmt = stmt.where(IngestionLog.operation == operation)
        return list(s.execute(stmt).scalars().all())


# ---------------------------------------------------------------------------
# Baseline
# ---------------------------------------------------------------------------

class TestPostgresBaseline:
    def test_server_is_postgresql_16_or_newer(self, pg_session):
        version = pg_session.execute(text("SHOW server_version_num")).scalar_one()
        assert int(version) >= 160000
        assert "PostgreSQL" in pg_session.execute(text("SELECT version()")).scalar_one()


# ---------------------------------------------------------------------------
# Stage 1: contract metadata
# ---------------------------------------------------------------------------

class TestContractsTransactions:
    @pytest.mark.asyncio
    async def test_successful_run_commits_contract_specs_and_success_log(
        self, pg_session, new_session
    ):
        client = FakeUpstoxClient(
            expiries=[EXPIRY],
            contracts={EXPIRY: [
                _contract("NSE_FO|1|29-01-2026", EXPIRY, strike=25000.0, option_type="CE"),
                _contract("NSE_FO|2|29-01-2026", EXPIRY, strike=25000.0, option_type="PE"),
            ]},
        )
        orch = _orchestrator(pg_session, client)

        result = await orch.run_contracts()

        assert result.status == "SUCCESS"
        assert result.rows_inserted == 2
        assert result.rows_skipped == 0
        assert result.errors == []

        with new_session() as verify:
            rows = verify.execute(
                select(ContractSpec).order_by(ContractSpec.instrument_key)
            ).scalars().all()
            assert [r.instrument_key for r in rows] == [
                "NSE_FO|1|29-01-2026", "NSE_FO|2|29-01-2026",
            ]
            assert {r.instrument_type for r in rows} == {"CE", "PE"}
            assert all(r.lot_size == 75 and r.minimum_lot == 75 for r in rows)
            assert all(r.underlying == "NIFTY" and r.expiry == EXPIRY for r in rows)

        logs = _logs(new_session, "contract_metadata")
        assert len(logs) == 1
        assert logs[0].status == "SUCCESS"
        assert logs[0].completed_at is not None
        assert logs[0].rows_inserted == 2
        assert logs[0].api_calls == result.api_calls

    @pytest.mark.asyncio
    async def test_rerun_is_idempotent_with_no_duplicate_rows(
        self, pg_session, new_session
    ):
        contracts = {EXPIRY: [
            _contract("NSE_FO|1|29-01-2026", EXPIRY),
            _contract("NSE_FO|2|29-01-2026", EXPIRY, option_type="PE"),
        ]}
        first = await _orchestrator(
            pg_session, FakeUpstoxClient(expiries=[EXPIRY], contracts=contracts)
        ).run_contracts()
        second = await _orchestrator(
            pg_session, FakeUpstoxClient(expiries=[EXPIRY], contracts=contracts)
        ).run_contracts()

        assert first.status == "SUCCESS" and first.rows_inserted == 2
        assert second.status == "SUCCESS"
        assert second.rows_inserted == 0
        assert second.rows_skipped == 2

        with new_session() as verify:
            assert verify.execute(select(func.count(ContractSpec.id))).scalar_one() == 2
        logs = _logs(new_session, "contract_metadata")
        assert [log.status for log in logs] == ["SUCCESS", "SUCCESS"]
        assert all(log.completed_at is not None for log in logs)

    @pytest.mark.asyncio
    async def test_failed_expiry_isolated_and_committed_batch_persists(
        self, pg_session, new_session
    ):
        client = FakeUpstoxClient(
            expiries=[EXPIRY, EXPIRY_2],
            contracts={
                EXPIRY: [_contract("NSE_FO|1|29-01-2026", EXPIRY)],
                EXPIRY_2: [_contract("NSE_FO|9|26-02-2026", EXPIRY_2)],
            },
            fail_contracts_for=[EXPIRY_2],
        )
        orch = _orchestrator(pg_session, client)

        result = await orch.run_contracts()

        assert result.status == "PARTIAL"
        expected_error = (
            "contract metadata: [UNEXPECTED_BACKFILL_ERROR] "
            "Unexpected backfill error"
        )
        assert result.errors == [expected_error]
        assert EXPIRY_2 not in result.errors[0]
        assert "contracts fetch failed" not in result.errors[0]

        with new_session() as verify:
            rows = verify.execute(select(ContractSpec)).scalars().all()
            # The first expiry's batch was committed and survives the second
            # expiry's failure; nothing from the failed expiry was persisted.
            assert [r.instrument_key for r in rows] == ["NSE_FO|1|29-01-2026"]
            assert all(r.expiry == EXPIRY for r in rows)

        logs = _logs(new_session, "contract_metadata")
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].completed_at is not None
        assert logs[0].error_message == expected_error
        assert logs[0].error_category == "UNEXPECTED_BACKFILL_ERROR"
        assert EXPIRY_2 not in logs[0].error_message
        assert logs[0].rows_inserted == 1

    @pytest.mark.asyncio
    async def test_cancelled_run_rolls_back_uncommitted_contracts_and_logs_cancelled(
        self, pg_session, new_session, monkeypatch
    ):
        import app.services.contract_metadata as contract_metadata

        flushed_counts: list[int] = []

        def flush_only_upsert(db, contracts, source=None, source_reference=None):
            """Simulates a batch whose rows are flushed but not yet committed."""
            for contract in contracts:
                db.add(ContractSpec(
                    instrument_key=contract["instrument_key"],
                    underlying="NIFTY",
                    underlying_key="NSE_INDEX|Nifty 50",
                    expiry=contract["expiry"],
                    strike_price=25000.0,
                    instrument_type="CE",
                    lot_size=75,
                    minimum_lot=75,
                    trading_symbol="NIFTY 25000 CE",
                    segment="NSE_FO",
                    exchange="NSE",
                    source="TEST",
                    source_reference="postgres-integration",
                    fetched_at=datetime.now(timezone.utc),
                ))
            db.flush()
            flushed_counts.append(
                db.execute(select(func.count(ContractSpec.id))).scalar_one()
            )
            return [SimpleNamespace(action="inserted") for _ in contracts]

        async def cancel_on_sleep(_delay):
            raise asyncio.CancelledError()

        monkeypatch.setattr(contract_metadata, "upsert_contract_specs", flush_only_upsert)
        monkeypatch.setattr(
            "app.services.backfill_orchestrator._async_sleep", cancel_on_sleep
        )

        client = FakeUpstoxClient(
            expiries=[EXPIRY],
            contracts={EXPIRY: [_contract("NSE_FO|1|29-01-2026", EXPIRY)]},
        )
        orch = _orchestrator(pg_session, client)

        with pytest.raises(asyncio.CancelledError):
            await orch.run_contracts()

        # The batch really had flushed an uncommitted row inside the transaction.
        assert flushed_counts == [1]

        with new_session() as verify:
            # Rollback discarded the uncommitted batch before the cancel log.
            assert verify.execute(select(func.count(ContractSpec.id))).scalar_one() == 0

        logs = _logs(new_session, "contract_metadata")
        assert len(logs) == 1
        assert logs[0].status == "CANCELLED"
        assert logs[0].completed_at is not None
        assert logs[0].error_message == "Cancelled during stage"
        assert logs[0].rows_inserted == 1  # what the stage had counted before cancel
        assert logs[0].run_id == orch.run_id


# ---------------------------------------------------------------------------
# Stage 2: NIFTY index candles
# ---------------------------------------------------------------------------

class TestNiftyCandlesTransactions:
    @pytest.mark.asyncio
    async def test_successful_run_commits_candles_and_success_log(
        self, pg_session, new_session
    ):
        client = FakeUpstoxClient(nifty={
            "2026-01-29": [
                _raw_nifty("2026-01-29T09:15:00+05:30", 25000.0),
                _raw_nifty("2026-01-29T09:18:00+05:30", 25005.0),
            ],
        })
        orch = _orchestrator(pg_session, client)

        result = await orch.run_nifty(
            start_date=date(2026, 1, 29), end_date=date(2026, 1, 29)
        )

        assert result.status == "SUCCESS"
        assert result.rows_inserted == 2
        assert result.api_calls == 1

        with new_session() as verify:
            rows = verify.execute(
                select(NiftyCandle).order_by(NiftyCandle.open_time.asc())
            ).scalars().all()
            assert len(rows) == 2
            assert all(r.symbol == "NIFTY" and r.interval == "3min" for r in rows)
            assert rows[0].open_time == datetime(2026, 1, 29, 9, 15)
            assert rows[0].open == 25000.0 and rows[0].high == 25020.0
            assert rows[0].low == 24980.0 and rows[0].close == 25005.0
            assert rows[1].open_time == datetime(2026, 1, 29, 9, 18)

        logs = _logs(new_session, "nifty_candles")
        assert len(logs) == 1
        assert logs[0].status == "SUCCESS"
        assert logs[0].completed_at is not None
        assert logs[0].rows_inserted == 2

    @pytest.mark.asyncio
    async def test_resume_skips_chunk_with_data_and_forced_rerun_is_idempotent(
        self, pg_session, new_session
    ):
        nifty = {"2026-01-29": [_raw_nifty("2026-01-29T09:15:00+05:30")]}

        first = await _orchestrator(pg_session, FakeUpstoxClient(nifty=nifty)).run_nifty(
            start_date=date(2026, 1, 29), end_date=date(2026, 1, 29)
        )
        assert first.status == "SUCCESS" and first.rows_inserted == 1

        # Resume run (not forced): the chunk already has data -> skipped, no API call.
        resume_client = FakeUpstoxClient(nifty=nifty)
        resumed = await _orchestrator(pg_session, resume_client).run_nifty(
            start_date=date(2026, 1, 29), end_date=date(2026, 1, 29)
        )
        assert resumed.status == "SUCCESS"
        assert resumed.api_calls == 0
        assert resumed.rows_skipped == 1
        assert resume_client.calls == []

        # Forced rerun re-fetches but the unique constraint keeps rows unique.
        forced = await _orchestrator(
            pg_session, FakeUpstoxClient(nifty=nifty), force=True
        ).run_nifty(start_date=date(2026, 1, 29), end_date=date(2026, 1, 29))
        assert forced.status == "SUCCESS"
        assert forced.api_calls == 1

        with new_session() as verify:
            assert verify.execute(select(func.count(NiftyCandle.id))).scalar_one() == 1
        logs = _logs(new_session, "nifty_candles")
        assert [log.status for log in logs] == ["SUCCESS", "SUCCESS", "SUCCESS"]

    @pytest.mark.asyncio
    async def test_failed_chunk_rolls_back_uncommitted_rows_and_keeps_earlier_chunk(
        self, pg_session, new_session, monkeypatch
    ):
        import app.services.nifty_candles as nifty_candles

        chunks = _generate_date_chunks(date(2026, 1, 1), date(2026, 2, 5), 28)
        assert len(chunks) == 2
        first_start, second_start = chunks[0][0].isoformat(), chunks[1][0].isoformat()

        real_record = nifty_candles.record_candles
        calls: list[int] = []

        def flaky_record(db, candles):
            calls.append(len(candles))
            if len(calls) == 2:
                # Second chunk: rows are flushed inside the open transaction,
                # then the batch fails before any commit.
                db.add(NiftyCandle(
                    symbol="NIFTY",
                    interval="3min",
                    open_time=datetime(2026, 1, 29, 9, 15),
                    open=25000.0, high=25020.0, low=24980.0, close=25005.0,
                    volume=1000.0,
                ))
                db.flush()
                raise RuntimeError("simulated batch write failure")
            return real_record(db, candles)

        monkeypatch.setattr(nifty_candles, "record_candles", flaky_record)

        client = FakeUpstoxClient(nifty={
            first_start: [_raw_nifty("2026-01-05T09:15:00+05:30", 24000.0)],
            second_start: [_raw_nifty("2026-01-29T09:15:00+05:30", 25000.0)],
        })
        orch = _orchestrator(pg_session, client)

        result = await orch.run_nifty(
            start_date=date(2026, 1, 1), end_date=date(2026, 2, 5)
        )

        assert result.status == "PARTIAL"
        expected_error = (
            "NIFTY candles: [UNEXPECTED_BACKFILL_ERROR] "
            "Unexpected backfill error"
        )
        assert result.errors == [expected_error]
        assert "simulated batch write failure" not in result.errors[0]
        assert calls == [1, 1]  # both chunks reached persistence
        assert result.rows_inserted == 1  # only the committed chunk counts

        with new_session() as verify:
            rows = verify.execute(select(NiftyCandle)).scalars().all()
            # First chunk committed and survives; the failed chunk's flushed
            # row was rolled back and never persisted.
            assert len(rows) == 1
            assert rows[0].open_time == datetime(2026, 1, 5, 9, 15)
            assert rows[0].open == 24000.0

        logs = _logs(new_session, "nifty_candles")
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].completed_at is not None
        assert logs[0].error_message == expected_error
        assert logs[0].error_category == "UNEXPECTED_BACKFILL_ERROR"
        assert "simulated batch write failure" not in logs[0].error_message
        assert logs[0].rows_inserted == 1

    @pytest.mark.asyncio
    async def test_cancelled_run_after_committed_chunk_keeps_it_and_logs_cancelled(
        self, pg_session, new_session, monkeypatch
    ):
        chunks = _generate_date_chunks(date(2026, 1, 1), date(2026, 2, 5), 28)
        first_start = chunks[0][0].isoformat()

        sleep_calls = []

        async def cancel_on_sleep(delay):
            sleep_calls.append(delay)
            raise asyncio.CancelledError()

        monkeypatch.setattr(
            "app.services.backfill_orchestrator._async_sleep", cancel_on_sleep
        )

        client = FakeUpstoxClient(nifty={
            first_start: [
                _raw_nifty("2026-01-05T09:15:00+05:30", 24000.0),
                _raw_nifty("2026-01-05T09:18:00+05:30", 24010.0),
            ],
        })
        orch = _orchestrator(pg_session, client)

        with pytest.raises(asyncio.CancelledError):
            await orch.run_nifty(start_date=date(2026, 1, 1), end_date=date(2026, 2, 5))

        # Cancellation landed at the delay after chunk 1 committed; chunk 2
        # was never requested.
        assert len(sleep_calls) == 1
        assert result_api_calls(client) == 1

        with new_session() as verify:
            rows = verify.execute(
                select(NiftyCandle).order_by(NiftyCandle.open_time.asc())
            ).scalars().all()
            assert len(rows) == 2
            assert all(r.open_time.date() == date(2026, 1, 5) for r in rows)

        logs = _logs(new_session, "nifty_candles")
        assert len(logs) == 1
        assert logs[0].status == "CANCELLED"
        assert logs[0].completed_at is not None
        assert logs[0].error_message == "Cancelled during stage"
        assert logs[0].rows_inserted == 2
        assert logs[0].api_calls == 1
        assert logs[0].run_id == orch.run_id


def result_api_calls(client: FakeUpstoxClient) -> int:
    return sum(1 for call in client.calls if call[0] == "nifty")


# ---------------------------------------------------------------------------
# Stage 3: option candles
# ---------------------------------------------------------------------------

class TestOptionCandlesTransactions:
    @staticmethod
    def _client(**kwargs):
        return FakeUpstoxClient(
            option_candles={
                IK_CE: [
                    _raw_option("2026-01-29T09:15:00+05:30", 150.0),
                    _raw_option("2026-01-29T09:18:00+05:30", 152.0),
                ],
                IK_PE: [
                    _raw_option("2026-01-29T09:15:00+05:30", 120.0),
                ],
            },
            **kwargs,
        )

    @pytest.mark.asyncio
    async def test_run_options_commits_each_instrument_and_logs_success(
        self, pg_session, new_session
    ):
        _add_spec(pg_session, IK_CE, EXPIRY, strike=25000.0, option_type="CE")
        _add_spec(pg_session, IK_PE, EXPIRY, strike=25000.0, option_type="PE")
        client = self._client()
        orch = _orchestrator(pg_session, client)

        result = await orch.run_options(expiry=EXPIRY, concurrency=1)

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_inserted == 3
        assert result.rows_skipped == 0

        with new_session() as verify:
            ce_rows = verify.execute(
                select(OptionCandle)
                .where(OptionCandle.instrument_key == IK_CE)
                .order_by(OptionCandle.open_time.asc())
            ).scalars().all()
            pe_rows = verify.execute(
                select(OptionCandle).where(OptionCandle.instrument_key == IK_PE)
            ).scalars().all()
            assert len(ce_rows) == 2
            assert len(pe_rows) == 1
            assert [r.open_time for r in ce_rows] == [
                datetime(2026, 1, 29, 9, 15), datetime(2026, 1, 29, 9, 18),
            ]
            # Raw OI is preserved (critical for option analytics).
            assert ce_rows[0].open_interest == 325000.0
            assert ce_rows[0].close == 152.0
            assert pe_rows[0].open_interest == 325000.0

            checkpoints = verify.execute(
                select(IngestionCheckpoint)
                .where(IngestionCheckpoint.pipeline == PIPELINE_OPTIONS)
                .order_by(IngestionCheckpoint.instrument_key.asc())
            ).scalars().all()
            assert [cp.instrument_key for cp in checkpoints] == [IK_CE, IK_PE]
            assert all(cp.status == "COMPLETED" for cp in checkpoints)
            assert all(cp.completed_at is not None for cp in checkpoints)
            ce_cp = checkpoints[0]
            assert ce_cp.items_processed == 2 and ce_cp.items_total == 2
            assert ce_cp.run_id == orch.run_id

        logs = _logs(new_session, "option_candles")
        assert len(logs) == 1
        assert logs[0].status == "SUCCESS"
        assert logs[0].completed_at is not None
        assert logs[0].rows_inserted == 3

    @pytest.mark.asyncio
    async def test_rerun_skips_instruments_with_data_and_writes_no_duplicates(
        self, pg_session, new_session
    ):
        _add_spec(pg_session, IK_CE, EXPIRY, strike=25000.0, option_type="CE")
        _add_spec(pg_session, IK_PE, EXPIRY, strike=25000.0, option_type="PE")

        first = await _orchestrator(pg_session, self._client()).run_options(
            expiry=EXPIRY, concurrency=1
        )
        second_client = self._client()
        second = await _orchestrator(pg_session, second_client).run_options(
            expiry=EXPIRY, concurrency=1
        )

        assert first.status == "SUCCESS"
        assert second.status == "SUCCESS"
        assert second.rows_skipped == 2
        assert second.rows_inserted == 0
        assert [c for c in second_client.calls if c[0] == "option"] == []

        with new_session() as verify:
            assert verify.execute(select(func.count(OptionCandle.id))).scalar_one() == 3
            assert verify.execute(
                select(func.count(IngestionCheckpoint.id))
                .where(IngestionCheckpoint.pipeline == PIPELINE_OPTIONS)
            ).scalar_one() == 2
        logs = _logs(new_session, "option_candles")
        assert [log.status for log in logs] == ["SUCCESS", "SUCCESS"]
        assert all(log.completed_at is not None for log in logs)

    @pytest.mark.asyncio
    async def test_failed_instrument_persists_no_rows_and_other_instrument_commits(
        self, pg_session, new_session
    ):
        _add_spec(pg_session, IK_CE, EXPIRY, strike=25000.0, option_type="CE")
        _add_spec(pg_session, IK_PE, EXPIRY, strike=25000.0, option_type="PE")
        client = self._client(fail_option_for=[IK_PE])
        orch = _orchestrator(pg_session, client)

        result = await orch.run_options(expiry=EXPIRY, concurrency=1)

        assert result.status == "PARTIAL"
        expected_error = (
            "option candles: [UNEXPECTED_BACKFILL_ERROR] "
            "Unexpected backfill error"
        )
        assert result.errors == [expected_error]
        assert IK_PE not in result.errors[0]
        assert "option fetch failed" not in result.errors[0]

        with new_session() as verify:
            rows = verify.execute(select(OptionCandle)).scalars().all()
            assert len(rows) == 2
            assert {r.instrument_key for r in rows} == {IK_CE}

            checkpoints = {
                cp.instrument_key: cp
                for cp in verify.execute(
                    select(IngestionCheckpoint)
                    .where(IngestionCheckpoint.pipeline == PIPELINE_OPTIONS)
                ).scalars().all()
            }
            assert checkpoints[IK_CE].status == "COMPLETED"
            assert checkpoints[IK_CE].completed_at is not None
            assert checkpoints[IK_PE].status == "FAILED"
            assert checkpoints[IK_PE].error_message == expected_error
            assert IK_PE not in checkpoints[IK_PE].error_message
            assert "option fetch failed" not in checkpoints[IK_PE].error_message

        logs = _logs(new_session, "option_candles")
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].completed_at is not None
        assert logs[0].error_message == expected_error
        assert logs[0].error_category == "UNEXPECTED_BACKFILL_ERROR"
        assert IK_PE not in logs[0].error_message

    @pytest.mark.asyncio
    async def test_cancellation_mid_instrument_propagates_and_keeps_committed_instrument(
        self, pg_session, new_session
    ):
        _add_spec(pg_session, IK_CE, EXPIRY, strike=25000.0, option_type="CE")
        _add_spec(pg_session, IK_PE, EXPIRY, strike=25000.0, option_type="PE")

        entered = asyncio.Event()
        release = asyncio.Event()
        client = self._client(
            gate_instrument=IK_PE, gate_entered=entered, gate_release=release
        )
        orch = _orchestrator(pg_session, client)

        task = asyncio.create_task(orch.run_options(expiry=EXPIRY, concurrency=1))
        await asyncio.wait_for(entered.wait(), timeout=15)

        # First instrument committed; second instrument is mid-fetch.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        with new_session() as verify:
            rows = verify.execute(select(OptionCandle)).scalars().all()
            # The already-committed instrument survives; the cancelled
            # instrument persisted nothing.
            assert len(rows) == 2
            assert {r.instrument_key for r in rows} == {IK_CE}

            checkpoints = {
                cp.instrument_key: cp
                for cp in verify.execute(
                    select(IngestionCheckpoint)
                    .where(IngestionCheckpoint.pipeline == PIPELINE_OPTIONS)
                ).scalars().all()
            }
            assert checkpoints[IK_CE].status == "COMPLETED"
            assert checkpoints[IK_PE].status == "RUNNING"
            assert checkpoints[IK_PE].completed_at is None

        # Cancellation propagated out of run_options before any run log was written.
        assert _logs(new_session, "option_candles") == []