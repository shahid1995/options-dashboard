"""Fail-closed governance coverage for standalone CLI backfill tools.

These tests deliberately do NOT patch ``evaluate_effective_rights`` or use
``Base.metadata.create_all``-backed governance fixtures for the denial and
legacy-schema cases. They exercise the real gate and the real
``create_legacy_schema`` (governance-table-free) startup path.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, create_legacy_schema
from app.models import ContractSpec, NiftyCandle, OptionCandle
from app.services import historical_data_governance as gov
from app.services.contract_metadata import upsert_contract_spec, SOURCE_UPSTOX_EXPIRED
from app.services.option_candles import record_option_candles
from app.tools import candle_backfill, contract_metadata_backfill, option_candle_backfill
from tests.test_helpers import authorized_pipeline_gate


def _governance_db(*, approved: bool):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    gov.seed_governance_catalog(session)
    if approved:
        gov.approve_catalog_for_private_tests(session)
    session.commit()
    return engine, session


def _legacy_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    create_legacy_schema(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, Session()


def _manifest(engine, run_id: str):
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        return gov._get_run(session, run_id)
    finally:
        session.close()


def _items(engine, run_id: str):
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        return gov.get_run_items(session, run_id)
    finally:
        session.close()


def _contract_row(instrument_key: str = "NSE_FO|47983|17-04-2025") -> dict:
    return {
        "instrument_key": instrument_key,
        "underlying_symbol": "NIFTY",
        "underlying_key": "NSE_INDEX|Nifty 50",
        "expiry": "2025-04-17",
        "strike_price": 20400.0,
        "instrument_type": "PE",
        "lot_size": 75,
        "minimum_lot": 75,
        "freeze_quantity": 1800,
        "tick_size": 5.0,
        "trading_symbol": "NIFTY 20400 PE 17 APR 25",
        "segment": "NSE_INDICES",
        "exchange": "NSE_FO",
        "weekly": False,
    }


@contextmanager
def _capture_sql(session, events: list[tuple[str, object]]):
    """Record actual SQL statements in execution order on a session engine."""
    engine = session.get_bind()

    def _before_cursor_execute(
        _conn, _cursor, statement, _parameters, _context, _executemany,
    ):
        events.append(("sql", " ".join(statement.split())))

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield events
    finally:
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)


def _event_index(
    events: list[tuple[str, object]],
    kind: str,
    *,
    contains: str | None = None,
) -> int | None:
    for index, (event_kind, value) in enumerate(events):
        if event_kind != kind:
            continue
        if contains is None or (isinstance(value, str) and contains in value):
            return index
    return None


def _protected_reads(
    events: list[tuple[str, object]], *tables: str,
) -> list[tuple[int, str]]:
    reads: list[tuple[int, str]] = []
    for index, (kind, value) in enumerate(events):
        if kind != "sql" or not isinstance(value, str):
            continue
        if not value.lstrip().upper().startswith("SELECT"):
            continue
        lower = value.lower()
        if any(f"from {table}" in lower or f"join {table}" in lower for table in tables):
            reads.append((index, value))
    return reads


def _protected_writes(
    events: list[tuple[str, object]], *tables: str,
) -> list[tuple[int, str]]:
    writes: list[tuple[int, str]] = []
    for index, (kind, value) in enumerate(events):
        if kind != "sql" or not isinstance(value, str):
            continue
        if not value.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            continue
        lower = value.lower()
        if any(table in lower for table in tables):
            writes.append((index, value))
    return writes


def _trace_gate(events: list[tuple[str, object]]):
    original = gov.prepare_standalone_run

    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        decision = result[1] if len(result) > 1 else None
        events.append(("gate", bool(decision.allowed) if decision is not None else None))
        return result

    return wrapped


def _trace_read_gate(events: list[tuple[str, object]]):
    original = gov.authorize_read_access

    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        events.append(("read_gate", bool(result.allowed)))
        return result

    return wrapped


def _seed_option_contracts(session, instrument_keys: list[str]) -> None:
    for index, instrument_key in enumerate(instrument_keys):
        row = _contract_row(instrument_key)
        row["strike_price"] = 20400.0 + index * 100
        row["trading_symbol"] = f"NIFTY {20400 + index * 100} PE 17 APR 25"
        upsert_contract_spec(session, row, source=SOURCE_UPSTOX_EXPIRED)
    session.commit()


def _seed_option_candle(session, instrument_key: str) -> None:
    record_option_candles(session, [{
        "instrument_key": instrument_key,
        "interval": "3min",
        "openTime": "2025-04-17T03:45:00Z",
        "open": 100.0,
        "high": 105.0,
        "low": 95.0,
        "close": 102.0,
        "volume": 1000.0,
        "open_interest": 50000.0,
    }])
    session.commit()


def _option_candle_response() -> dict:
    return {
        "status": "success",
        "data": {
            "candles": [[
                "2025-04-17T03:45:00+05:30",
                100.0, 105.0, 95.0, 102.0, 1000.0, 50000.0,
            ]],
        },
    }


# ---------------------------------------------------------------------------
# Candle backfill
# ---------------------------------------------------------------------------

class TestCandleToolGovernance:
    @pytest.mark.asyncio
    async def test_unapproved_catalog_blocks_before_provider_and_writes(self):
        engine, session = _governance_db(approved=False)
        try:
            fetch = AsyncMock(return_value={"status": "success", "data": {"candles": []}})
            with patch.object(candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(candle_backfill, "fetch_with_retry", fetch), \
                 patch.object(candle_backfill, "_today", return_value=date(2026, 9, 1)):
                results = await candle_backfill.run_backfill(
                    "token", date(2026, 8, 1), date(2026, 8, 28),
                    skip_existing_chunks=False,
                )
            assert results[0]["status"] == "blocked"
            fetch.assert_not_awaited()
            run_id = results[0]["governance_manifest_run_id"]
            Session = sessionmaker(bind=engine)
            with Session() as check:
                assert check.scalar(select(func.count(NiftyCandle.id))) == 0
                run = gov._get_run(check, run_id)
                assert run.status == "BLOCKED"
                assert run.error_category == "RIGHTS_DENIED"
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_legacy_schema_without_governance_fails_closed(self):
        engine, session = _legacy_db()
        try:
            fetch = AsyncMock(return_value={"status": "success", "data": {"candles": []}})
            with patch.object(candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(candle_backfill, "fetch_with_retry", fetch), \
                 patch.object(candle_backfill, "_today", return_value=date(2026, 9, 1)):
                results = await candle_backfill.run_backfill(
                    "token", date(2026, 8, 1), date(2026, 8, 28),
                    skip_existing_chunks=False,
                )
            assert results[0]["status"] == "error"
            assert "Alembic" in results[0]["message"]
            fetch.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                assert check.scalar(select(func.count(NiftyCandle.id))) == 0
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_run_records_manifest_and_items(self):
        engine, session = _governance_db(approved=True)
        try:
            response = {"status": "success", "data": {"candles": []}}
            with authorized_pipeline_gate(), \
                 patch.object(candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(candle_backfill, "fetch_with_retry", new_callable=AsyncMock, return_value=response), \
                 patch.object(candle_backfill, "_today", return_value=date(2026, 9, 1)):
                results = await candle_backfill.run_backfill(
                    "token", date(2026, 8, 1), date(2026, 8, 28),
                    skip_existing_chunks=False,
                )
            assert results[0]["status"] == "ok"
            Session = sessionmaker(bind=engine)
            with Session() as check:
                run = check.execute(
                    select(gov.HistoricalIngestionRun)
                    .where(gov.HistoricalIngestionRun.pipeline == candle_backfill.PIPELINE_TOOL_CANDLES)
                ).scalars().one()
                assert run.status == "SUCCESS"
        finally:
            session.close()
            Base.metadata.drop_all(engine)


# ---------------------------------------------------------------------------
# Contract metadata backfill
# ---------------------------------------------------------------------------

class TestContractMetadataToolGovernance:
    @pytest.mark.asyncio
    async def test_unapproved_catalog_blocks_before_provider_and_writes(self):
        engine, session = _governance_db(approved=False)
        try:
            expiries = AsyncMock(return_value=["2025-04-17"])
            contracts = AsyncMock(return_value=[_contract_row()])
            with patch.object(contract_metadata_backfill, "_get_session", return_value=session), \
                 patch.object(contract_metadata_backfill, "get_token", return_value="test-token"), \
                 patch.object(contract_metadata_backfill, "get_expired_expiries", expiries), \
                 patch.object(contract_metadata_backfill, "get_expired_option_contracts", contracts):
                stats = await contract_metadata_backfill.run_backfill(underlying="NIFTY")
            assert stats["status"] == "BLOCKED"
            assert stats["error"] == "governance_blocked"
            expiries.assert_not_awaited()
            contracts.assert_not_awaited()
            Session = sessionmaker(bind=engine)
            with Session() as check:
                assert check.scalar(select(func.count(ContractSpec.id))) == 0
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "BLOCKED"
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_legacy_schema_without_governance_fails_closed(self):
        engine, session = _legacy_db()
        try:
            expiries = AsyncMock(return_value=["2025-04-17"])
            with patch.object(contract_metadata_backfill, "_get_session", return_value=session), \
                 patch.object(contract_metadata_backfill, "get_token", return_value="test-token"), \
                 patch.object(contract_metadata_backfill, "get_expired_expiries", expiries):
                stats = await contract_metadata_backfill.run_backfill(underlying="NIFTY")
            assert stats["status"] == "FAILED"
            assert stats["error"] == "governance_unavailable"
            assert "Alembic" in stats["message"]
            expiries.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                assert check.scalar(select(func.count(ContractSpec.id))) == 0
        finally:
            session.close()
            Base.metadata.drop_all(engine)


# ---------------------------------------------------------------------------
# Option candle backfill
# ---------------------------------------------------------------------------

class TestOptionCandleToolGovernance:
    @pytest.mark.asyncio
    async def test_unapproved_catalog_blocks_before_provider_and_writes(self):
        engine, session = _governance_db(approved=False)
        try:
            upsert_contract_spec(session, _contract_row(), source=SOURCE_UPSTOX_EXPIRED)
            session.commit()
            fetch = AsyncMock(return_value={"data": {"candles": []}})
            with patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill("token", expiry="2025-04-17")
            assert stats["status"] == "BLOCKED"
            assert stats["governance_manifest_run_id"]
            fetch.assert_not_awaited()
            Session = sessionmaker(bind=engine)
            with Session() as check:
                assert check.scalar(select(func.count(OptionCandle.id))) == 0
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "BLOCKED"
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_legacy_schema_without_governance_fails_closed(self):
        engine, session = _legacy_db()
        try:
            upsert_contract_spec(session, _contract_row(), source=SOURCE_UPSTOX_EXPIRED)
            session.commit()
            fetch = AsyncMock(return_value={"data": {"candles": []}})
            with patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill("token", expiry="2025-04-17")
            assert stats["status"] == "FAILED"
            assert any("Alembic" in e for e in stats["errors"])
            fetch.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                assert check.scalar(select(func.count(OptionCandle.id))) == 0
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_denied_authorization_blocks_all_protected_work(self):
        """Real fail-closed gate: no protected read, token, provider or write."""
        engine, session = _governance_db(approved=False)
        try:
            _seed_option_contracts(
                session, ["NSE_FO|47983|17-04-2025"],
            )
            _seed_option_candle(session, "NSE_FO|47983|17-04-2025")
            events: list[tuple[str, object]] = []
            fetch = AsyncMock(return_value=_option_candle_response())
            with _capture_sql(session, events), \
                 patch.object(
                     gov, "prepare_standalone_run", new=_trace_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                )

            assert stats["status"] == "BLOCKED"
            assert _event_index(events, "gate", contains=None) is not None
            assert events[_event_index(events, "gate")][1] is False
            assert _protected_reads(events, "contract_specs", "option_candles") == []
            assert _protected_writes(events, "contract_specs", "option_candles") == []
            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                assert check.scalar(select(func.count(ContractSpec.id))) == 1
                assert check.scalar(select(func.count(OptionCandle.id))) == 1
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "BLOCKED"
                assert run.error_category == "RIGHTS_DENIED"
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_context_orders_gate_before_protected_reads_and_token(self):
        """Injected allowed context (not real owner authorization) proves ordering."""
        engine, session = _governance_db(approved=False)
        try:
            keys = ["NSE_FO|47983|17-04-2025", "NSE_FO|47984|17-04-2025"]
            _seed_option_contracts(session, keys)
            _seed_option_candle(session, keys[0])
            events: list[tuple[str, object]] = []

            def fake_get_token(session_id):
                assert session_id is None
                events.append(("token", "retrieved"))
                return "cli-token"

            async def fake_fetch(*_args, **kwargs):
                events.append(("provider", kwargs.get("expired_instrument_key")))
                return _option_candle_response()

            with authorized_pipeline_gate(), \
                 _capture_sql(session, events), \
                 patch.object(
                     gov, "prepare_standalone_run", new=_trace_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch("app.tools.option_candle_backfill.time.sleep"), \
                 patch.object(option_candle_backfill, "get_token", side_effect=fake_get_token), \
                 patch.object(
                     option_candle_backfill,
                     "get_expired_historical_candles",
                     new=fake_fetch,
                 ):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                    skip_existing=True,
                )

            assert stats["status"] == "SUCCESS"
            assert stats["contracts_discovered"] == 2
            assert stats["contracts_skipped"] == 1
            assert stats["contracts_fetched"] == 1
            gate_index = _event_index(events, "gate")
            assert gate_index is not None and events[gate_index][1] is True
            contract_reads = _protected_reads(events, "contract_specs")
            option_reads = _protected_reads(events, "option_candles")
            assert contract_reads and option_reads
            discovery_index = contract_reads[0][0]
            progress_index = option_reads[0][0]
            token_index = _event_index(events, "token")
            provider_index = _event_index(events, "provider")
            assert token_index is not None
            assert provider_index is not None
            assert gate_index < discovery_index < progress_index
            assert progress_index < token_index < provider_index
            assert min(index for index, _ in contract_reads + option_reads) > gate_index
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_context_empty_contracts_finalizes_skipped(self):
        """Injected allowed context: empty discovery still leaves an audited run."""
        engine, session = _governance_db(approved=False)
        try:
            events: list[tuple[str, object]] = []
            fetch = AsyncMock(return_value=_option_candle_response())
            with authorized_pipeline_gate(), \
                 _capture_sql(session, events), \
                 patch.object(
                     gov, "prepare_standalone_run", new=_trace_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                )

            assert stats["status"] == "SKIPPED"
            assert stats["contracts_discovered"] == 0
            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            assert _protected_writes(events, "contract_specs", "option_candles") == []
            assert _protected_reads(events, "option_candles") == []
            contract_reads = _protected_reads(events, "contract_specs")
            assert contract_reads
            gate_index = _event_index(events, "gate")
            assert gate_index is not None and events[gate_index][1] is True
            assert gate_index < contract_reads[0][0]
            with sessionmaker(bind=engine)() as check:
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "SKIPPED"
                assert run.completeness_status == "UNKNOWN"
                assert gov.get_run_items(check, run.run_id) == []
                assert check.scalar(select(func.count(OptionCandle.id))) == 0
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_context_dry_run_finalizes_skipped_without_acquisition(self):
        """Injected allowed context: dry-run is audited but acquires/writes nothing."""
        engine, session = _governance_db(approved=False)
        try:
            _seed_option_contracts(session, ["NSE_FO|47983|17-04-2025"])
            events: list[tuple[str, object]] = []
            fetch = AsyncMock(return_value=_option_candle_response())
            with authorized_pipeline_gate(), \
                 _capture_sql(session, events), \
                 patch.object(
                     gov, "prepare_standalone_run", new=_trace_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                    dry_run=True,
                    skip_existing=False,
                )

            assert stats["status"] == "SKIPPED"
            assert stats["contracts_discovered"] == 1
            assert stats["contracts_fetched"] == 0
            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            assert _protected_writes(events, "contract_specs", "option_candles") == []
            contract_reads = _protected_reads(events, "contract_specs")
            assert contract_reads
            gate_index = _event_index(events, "gate")
            assert gate_index is not None and events[gate_index][1] is True
            assert gate_index < contract_reads[0][0]
            with sessionmaker(bind=engine)() as check:
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "SKIPPED"
                assert run.completeness_status == "UNKNOWN"
                assert gov.get_run_items(check, run.run_id) == []
                assert check.scalar(select(func.count(OptionCandle.id))) == 0
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_context_all_existing_finalizes_skipped(self):
        """Injected allowed context: skip-existing no-work still has a terminal ledger."""
        engine, session = _governance_db(approved=False)
        try:
            key = "NSE_FO|47983|17-04-2025"
            _seed_option_contracts(session, [key])
            _seed_option_candle(session, key)
            events: list[tuple[str, object]] = []
            fetch = AsyncMock(return_value=_option_candle_response())
            with authorized_pipeline_gate(), \
                 _capture_sql(session, events), \
                 patch.object(
                     gov, "prepare_standalone_run", new=_trace_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                    skip_existing=True,
                )

            assert stats["status"] == "SKIPPED"
            assert stats["contracts_discovered"] == 1
            assert stats["contracts_skipped"] == 1
            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            assert _protected_writes(events, "contract_specs", "option_candles") == []
            contract_reads = _protected_reads(events, "contract_specs")
            option_reads = _protected_reads(events, "option_candles")
            assert contract_reads and option_reads
            gate_index = _event_index(events, "gate")
            assert gate_index is not None and events[gate_index][1] is True
            assert gate_index < contract_reads[0][0] < option_reads[0][0]
            with sessionmaker(bind=engine)() as check:
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "SKIPPED"
                assert run.completeness_status == "UNKNOWN"
                assert gov.get_run_items(check, run.run_id) == []
                assert check.scalar(select(func.count(OptionCandle.id))) == 1
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_context_missing_token_blocks_with_audited_manifest(self):
        """Injected allowed context: credential lookup happens only for pending work."""
        engine, session = _governance_db(approved=False)
        try:
            _seed_option_contracts(session, ["NSE_FO|47983|17-04-2025"])
            events: list[tuple[str, object]] = []
            fetch = AsyncMock(return_value=_option_candle_response())

            def fake_get_token(session_id):
                assert session_id is None
                events.append(("token", None))
                return None

            with authorized_pipeline_gate(), \
                 _capture_sql(session, events), \
                 patch.object(
                     gov, "prepare_standalone_run", new=_trace_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", side_effect=fake_get_token), \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                    skip_existing=False,
                )

            assert stats["status"] == "BLOCKED"
            assert any("No active Upstox session" in e for e in stats["errors"])
            fetch.assert_not_awaited()
            assert _protected_writes(events, "contract_specs", "option_candles") == []
            gate_index = _event_index(events, "gate")
            discovery_index = _protected_reads(events, "contract_specs")[0][0]
            token_index = _event_index(events, "token")
            assert gate_index is not None and events[gate_index][1] is True
            assert token_index is not None
            assert gate_index < discovery_index < token_index
            with sessionmaker(bind=engine)() as check:
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "BLOCKED"
                assert run.error_category == "NO_SESSION"
                assert check.scalar(select(func.count(OptionCandle.id))) == 0
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_authorized_context_discovery_exception_marks_manifest_failed(self):
        """Injected allowed context: post-auth exception leaves a terminal FAILED run."""
        engine, session = _governance_db(approved=False)
        try:
            fetch = AsyncMock(return_value=_option_candle_response())
            with authorized_pipeline_gate(), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch), \
                 patch.object(
                     option_candle_backfill,
                     "discover_contracts",
                     side_effect=RuntimeError("discovery boom"),
                 ):
                with pytest.raises(RuntimeError, match="discovery boom"):
                    await option_candle_backfill.run_backfill(
                        expiry="2025-04-17",
                    )

            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                run = check.execute(
                    select(gov.HistoricalIngestionRun).where(
                        gov.HistoricalIngestionRun.pipeline
                        == option_candle_backfill.PIPELINE_TOOL_OPTION_CANDLES,
                    )
                ).scalars().one()
                assert run.status == "FAILED"
                assert run.error_category == "UNHANDLED_EXCEPTION"
                assert "discovery boom" in (run.error_message or "")
                assert gov.get_run_items(check, run.run_id) == []
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    @pytest.mark.asyncio
    async def test_finalization_failure_leaves_manifest_failed_not_skipped(self):
        """Injected allowed context: cleanup failure is reported honestly."""
        engine, session = _governance_db(approved=False)
        try:
            _seed_option_contracts(session, ["NSE_FO|47983|17-04-2025"])
            fetch = AsyncMock(return_value=_option_candle_response())
            with authorized_pipeline_gate(), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch), \
                 patch.object(
                     gov,
                     "finalize_ingestion_run",
                     side_effect=RuntimeError("finalize boom"),
                 ):
                stats = await option_candle_backfill.run_backfill(
                    expiry="2025-04-17",
                    dry_run=True,
                )

            assert stats["status"] == "FAILED"
            assert any("Governance finalization failed" in e for e in stats["errors"])
            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                run = gov._get_run(check, stats["governance_manifest_run_id"])
                assert run.status == "FAILED"
                assert run.error_category == "FINALIZATION_FAILED"
                assert run.completeness_status == "UNKNOWN"
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    def test_main_does_not_retrieve_token_before_denied_authorization(self):
        engine, session = _governance_db(approved=False)
        try:
            fetch = AsyncMock(return_value=_option_candle_response())
            with patch.object(
                option_candle_backfill, "_make_db_session", return_value=session,
            ), \
                 patch.object(option_candle_backfill, "get_token", return_value="cli-token") as token_lookup, \
                 patch.object(option_candle_backfill, "get_expired_historical_candles", fetch), \
                 patch(
                     "sys.argv",
                     ["option_candle_backfill", "--expiry", "2025-04-17"],
                 ):
                option_candle_backfill.main()

            token_lookup.assert_not_called()
            fetch.assert_not_awaited()
            with sessionmaker(bind=engine)() as check:
                runs = check.execute(
                    select(gov.HistoricalIngestionRun).where(
                        gov.HistoricalIngestionRun.pipeline
                        == option_candle_backfill.PIPELINE_TOOL_OPTION_CANDLES,
                    )
                ).scalars().all()
                assert len(runs) == 1
                assert runs[0].status == "BLOCKED"
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    def test_report_status_denied_read_gate_blocks_protected_reads(self, capsys):
        engine, session = _governance_db(approved=False)
        try:
            _seed_option_contracts(session, ["NSE_FO|47983|17-04-2025"])
            _seed_option_candle(session, "NSE_FO|47983|17-04-2025")
            events: list[tuple[str, object]] = []
            with _capture_sql(session, events), \
                 patch.object(
                     gov, "authorize_read_access", new=_trace_read_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session):
                option_candle_backfill.report_status()

            output = capsys.readouterr().out
            assert "BLOCKED" in output
            assert "denied read access" in output
            gate_index = _event_index(events, "read_gate")
            assert gate_index is not None and events[gate_index][1] is False
            assert _protected_reads(events, "contract_specs", "option_candles") == []
        finally:
            session.close()
            Base.metadata.drop_all(engine)

    def test_report_status_allowed_read_gate_precedes_protected_reads(self, capsys):
        """Injected allowed context (not real owner authorization) proves ordering."""
        engine, session = _governance_db(approved=False)
        try:
            _seed_option_contracts(session, ["NSE_FO|47983|17-04-2025"])
            _seed_option_candle(session, "NSE_FO|47983|17-04-2025")
            events: list[tuple[str, object]] = []
            with authorized_pipeline_gate(), \
                 _capture_sql(session, events), \
                 patch.object(
                     gov, "authorize_read_access", new=_trace_read_gate(events),
                 ), \
                 patch.object(option_candle_backfill, "_make_db_session", return_value=session):
                option_candle_backfill.report_status()

            output = capsys.readouterr().out
            assert "Option candle backfill status:" in output
            assert "Total candles stored:        1" in output
            gate_index = _event_index(events, "read_gate")
            assert gate_index is not None and events[gate_index][1] is True
            protected_reads = _protected_reads(events, "contract_specs", "option_candles")
            assert protected_reads
            assert min(index for index, _ in protected_reads) > gate_index
        finally:
            session.close()
            Base.metadata.drop_all(engine)
