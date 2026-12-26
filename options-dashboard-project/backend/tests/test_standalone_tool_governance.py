"""Fail-closed governance coverage for standalone CLI backfill tools.

These tests deliberately do NOT patch ``evaluate_effective_rights`` or use
``Base.metadata.create_all``-backed governance fixtures for the denial and
legacy-schema cases. They exercise the real gate and the real
``create_legacy_schema`` (governance-table-free) startup path.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, create_legacy_schema
from app.models import ContractSpec, NiftyCandle, OptionCandle
from app.services import historical_data_governance as gov
from app.services.contract_metadata import upsert_contract_spec, SOURCE_UPSTOX_EXPIRED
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
