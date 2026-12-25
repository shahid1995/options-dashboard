"""Issue #114 — Historical Data Governance Phase 1 tests.

Covers the fail-closed acquisition rights gate, catalog validation,
transitive derived-rights inheritance, manifest lifecycle, run-scoped item
evidence and completeness, orchestrator/daily manifest integration, and
Alembic-owned governance schema.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker

from app.db import Base, create_legacy_schema, GOVERNANCE_TABLES
from app.models import (
    ContractSpec,
    DataCompleteness,
    IngestionCheckpoint,
    NiftyCandle,
    OptionCandle,
    OptionGreeks,
)
from app.services import historical_data_governance as gov
from app.services.backfill_orchestrator import (
    PIPELINE_CONTRACTS,
    PIPELINE_NIFTY,
    PIPELINE_OPTIONS,
    BackfillOrchestrator,
)
from app.services.daily_ingestion import DailyIngestionPipeline
from app.services.upstox_client import (
    UpstoxAuthenticationError,
    UpstoxClient,
    UpstoxEntitlementError,
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    """Isolated in-memory SQLite session; governance catalog is NOT seeded."""
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture()
def seeded_db(db):
    """Session with conservative catalog seed and explicit private test approval."""
    gov.seed_governance_catalog(db)
    gov.approve_catalog_for_private_tests(db)
    db.commit()
    return db


def _fresh_seed(db):
    gov.seed_governance_catalog(db)
    db.commit()


def _approved(db):
    gov.seed_governance_catalog(db)
    gov.approve_catalog_for_private_tests(db)
    db.commit()


class _TokenProvider:
    def __init__(self, token: str | None = "valid-token"):
        self.token = token

    def get_token(self):
        return self.token


def _mock_client(*, expiries=None, contracts=None):
    client = AsyncMock(spec=UpstoxClient)
    client._token_provider = _TokenProvider()
    client.get_expiries = AsyncMock(
        return_value=["2026-07-28", "2026-06-26"] if expiries is None else expiries
    )
    client.get_contracts = AsyncMock(
        return_value=contracts if contracts is not None else [
            {
                "instrument_key": "NSE_FO|63935|28-07-2026",
                "underlying_symbol": "NIFTY",
                "underlying_key": "NSE_INDEX|Nifty 50",
                "expiry": "2026-07-28",
                "strike_price": 24500,
                "instrument_type": "CE",
                "option_type": "CE",
                "lot_size": 75,
                "minimum_lot": 75,
                "trading_symbol": "NIFTY26JUL24500CE",
                "segment": "NSE_FO",
                "exchange": "NSE",
            },
        ]
    )
    client.get_historical_candles = AsyncMock(return_value=[
        ["2026-07-28T09:15:00+05:30", 24500, 24520, 24480, 24510, 15000, 0],
        ["2026-07-28T09:18:00+05:30", 24510, 24530, 24500, 24525, 12000, 0],
    ])
    client.get_expired_historical_candles = AsyncMock(return_value=[
        ["2026-07-28T09:15:00+05:30", 150.5, 155.0, 148.0, 152.3, 5000, 325000],
    ])
    client.metrics = MagicMock()
    client.metrics.snapshot.return_value = {"total_requests": 0}
    return client


def _add_spec(
    db, instrument_key="NSE_FO|63935|28-07-2026", expiry="2026-07-28",
    strike=24500, option_type="CE",
):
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


def _set_cleared(db, key="nifty_candles", **overrides):
    updates = {
        "license_status": "VERIFIED",
        "entitlement_required": True,
        "entitlement_status": "VERIFIED",
        "permitted_purposes": list(gov.PURPOSES),
        "redistribution_status": "PROHIBITED",
        "collection_enabled": True,
    }
    updates.update(overrides)
    gov.configure_catalog_entry(db, key, **updates)
    db.commit()


def _runs(db):
    from app.governance_models import HistoricalIngestionRun

    return list(db.scalars(
        select(HistoricalIngestionRun).order_by(HistoricalIngestionRun.id)
    ).all())


def _items(db, run_id):
    from app.governance_models import HistoricalIngestionRunItem

    return list(db.scalars(
        select(HistoricalIngestionRunItem)
        .where(HistoricalIngestionRunItem.run_id == run_id)
        .order_by(HistoricalIngestionRunItem.id)
    ).all())


# ---------------------------------------------------------------------------
# Catalog and fail-closed rights evaluation
# ---------------------------------------------------------------------------

class TestFailClosedCatalogAndRights:
    def test_missing_catalog_denies_acquisition(self, db):
        decision = gov.evaluate_effective_rights(db, ["nifty_candles"])
        assert decision.allowed is False
        assert any("missing catalog entry" in r for r in decision.reasons)

        run, decision = gov.start_governed_run(
            db, run_id="missing-catalog-run", pipeline="test",
            datasets=["nifty_candles"],
        )
        db.commit()
        assert decision.allowed is False
        assert run.status == "BLOCKED"
        assert run.completeness_status == "UNKNOWN"

    @pytest.mark.parametrize("purpose", sorted(gov.PURPOSES))
    @pytest.mark.parametrize("license_status", ["REVIEW_REQUIRED", "UNKNOWN", "PENDING", ""])
    def test_unresolved_or_unknown_license_denies_all_purposes(
        self, db, purpose, license_status,
    ):
        _fresh_seed(db)
        _set_cleared(db, license_status=license_status)
        decision = gov.evaluate_effective_rights(
            db, ["nifty_candles"], purpose=purpose,
        )
        assert decision.allowed is False
        assert any("license_status" in r for r in decision.reasons)

    @pytest.mark.parametrize("purpose", ["PRIVATE_ANALYSIS", "INTERNAL_RESEARCH", "BACKTEST"])
    def test_seeded_review_required_license_denies_even_internal_research(
        self, db, purpose,
    ):
        _fresh_seed(db)
        row = db.scalar(
            select(gov.HistoricalDatasetGovernance).where(
                gov.HistoricalDatasetGovernance.dataset_key == "nifty_candles"
            )
        )
        assert row.license_status == "REVIEW_REQUIRED"
        assert json.loads(row.permitted_purposes) == []
        assert row.collection_enabled is False
        decision = gov.evaluate_effective_rights(
            db, ["nifty_candles"], purpose=purpose,
        )
        assert decision.allowed is False

    @pytest.mark.parametrize(
        "field,value",
        [
            ("dataset_class", "mystery"),
            ("ownership_scope", "PUBLIC"),
            ("entitlement_status", "WEIRD"),
            ("redistribution_status", "FREE"),
            ("depends_on", "not-json"),
            ("permitted_purposes", "{}"),
            ("license_status", "MAYBE"),
        ],
    )
    def test_incomplete_or_invalid_metadata_denies(self, seeded_db, field, value):
        gov.configure_catalog_entry(seeded_db, "nifty_candles", **{field: value})
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["nifty_candles"])
        assert decision.allowed is False

    def test_derived_without_dependency_and_missing_dependency_deny(self, seeded_db):
        gov.configure_catalog_entry(seeded_db, "option_greeks", depends_on=[])
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["option_greeks"])
        assert decision.allowed is False
        assert any("no declared dependency" in r for r in decision.reasons)

        _approved(seeded_db)
        gov.configure_catalog_entry(
            seeded_db, "option_candles", depends_on=["ghost_dataset"],
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["option_candles"])
        assert decision.allowed is False
        assert any("missing catalog entry: ghost_dataset" in r for r in decision.reasons)

    def test_dependency_cycle_denies(self, seeded_db):
        gov.configure_catalog_entry(
            seeded_db, "option_candles", depends_on=["option_greeks"],
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["option_greeks"])
        assert decision.allowed is False
        assert any("cycle" in r.lower() for r in decision.reasons)

        _approved(seeded_db)
        gov.configure_catalog_entry(
            seeded_db, "nifty_candles", depends_on=["nifty_candles"],
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["nifty_candles"])
        assert decision.allowed is False
        assert any("cycle" in r.lower() for r in decision.reasons)

    def test_unverified_entitlement_denies(self, seeded_db):
        gov.configure_catalog_entry(
            seeded_db, "nifty_candles",
            entitlement_required=True,
            entitlement_status="REVIEW_REQUIRED",
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["nifty_candles"])
        assert decision.allowed is False
        assert any("required entitlement" in r for r in decision.reasons)

        # Explicitly non-required entitlement still requires honest metadata.
        _approved(seeded_db)
        gov.configure_catalog_entry(
            seeded_db, "nifty_candles",
            entitlement_required=False,
            entitlement_status="REVIEW_REQUIRED",
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(seeded_db, ["nifty_candles"])
        assert decision.allowed is False

        _set_cleared(
            seeded_db, entitlement_required=False, entitlement_status="NOT_REQUIRED",
        )
        decision = gov.evaluate_effective_rights(seeded_db, ["nifty_candles"])
        assert decision.allowed is True

    def test_redistribution_shared_or_public_requires_clearance_and_scope(
        self, seeded_db,
    ):
        # Default private approval leaves redistribution PROHIBITED.
        for exposure in ("SHARED", "PUBLIC"):
            decision = gov.evaluate_effective_rights(
                seeded_db, ["nifty_candles"], exposure=exposure,
            )
            assert decision.allowed is False
            assert any("redistribution" in r for r in decision.reasons)

        gov.configure_catalog_entry(
            seeded_db, "nifty_candles",
            redistribution_status="ALLOWED",
            ownership_scope="SHARED_APPROVED",
            ownership_enforced=True,
            permitted_purposes=list(gov.PURPOSES),
        )
        seeded_db.commit()
        for exposure in ("SHARED", "PUBLIC"):
            decision = gov.evaluate_effective_rights(
                seeded_db, ["nifty_candles"],
                purpose="SHARED_ANALYSIS", exposure=exposure,
            )
            assert decision.allowed is True

        gov.configure_catalog_entry(
            seeded_db, "nifty_candles", redistribution_status="RESTRICTED",
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(
            seeded_db, ["nifty_candles"],
            purpose="SHARED_ANALYSIS", exposure="SHARED",
        )
        assert decision.allowed is False

        gov.configure_catalog_entry(
            seeded_db, "nifty_candles",
            redistribution_status="ALLOWED",
            ownership_scope="PRIVATE_PERSONAL",
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(
            seeded_db, ["nifty_candles"],
            purpose="SHARED_ANALYSIS", exposure="PUBLIC",
        )
        assert decision.allowed is False

    def test_derived_rights_inherit_most_restrictive_upstream(self, seeded_db):
        # Make the derived row itself maximally permissive while its upstream
        # sources remain PRIVATE_PERSONAL / redistribution PROHIBITED.
        _set_cleared(
            seeded_db, "option_greeks",
            ownership_scope="SHARED_APPROVED",
            ownership_enforced=True,
            redistribution_status="ALLOWED",
            permitted_purposes=list(gov.PURPOSES),
        )
        decision = gov.evaluate_effective_rights(
            seeded_db, ["option_greeks"],
            purpose="PRIVATE_ANALYSIS", exposure="SHARED",
        )
        assert decision.allowed is False
        effective = decision.effective
        assert effective["ownership_scope"] == "PRIVATE_PERSONAL"
        assert effective["redistribution_status"] == "PROHIBITED"
        resolved_greeks = effective["datasets"]["option_greeks"]
        assert resolved_greeks["ownership_breadth"] == 1
        assert resolved_greeks["redistribution_breadth"] == 0

        # Restricting one upstream license denies the derived dataset too.
        gov.configure_catalog_entry(
            seeded_db, "nifty_candles", license_status="UNKNOWN",
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(
            seeded_db, ["option_greeks"], purpose="PRIVATE_ANALYSIS",
        )
        assert decision.allowed is False
        assert any(
            "nifty_candles: license_status is UNKNOWN" in r
            for r in decision.reasons
        )

        # Restoring license but restricting upstream purpose still denies.
        _approved(seeded_db)
        gov.configure_catalog_entry(
            seeded_db, "nifty_candles",
            permitted_purposes=["PRIVATE_ANALYSIS"],
        )
        seeded_db.commit()
        decision = gov.evaluate_effective_rights(
            seeded_db, ["option_greeks"], purpose="BACKTEST",
        )
        assert decision.allowed is False
        assert any("not permitted" in r for r in decision.reasons)

    def test_ownerless_derived_historical_gex_cannot_be_owner_enforced_or_shared(
        self, seeded_db,
    ):
        row = seeded_db.scalar(
            select(gov.HistoricalDatasetGovernance).where(
                gov.HistoricalDatasetGovernance.dataset_key == "historical_gex"
            )
        )
        assert row.ownership_scope == "OWNER_REQUIRED"
        assert row.ownership_enforced is False

        decision = gov.evaluate_effective_rights(
            seeded_db, ["historical_gex"],
            purpose="PRIVATE_ANALYSIS", owner_id="owner-1", exposure="PRIVATE",
        )
        assert decision.allowed is False
        assert any("owner enforcement is missing" in r for r in decision.reasons)

        decision = gov.evaluate_effective_rights(
            seeded_db, ["historical_gex"],
            purpose="PRIVATE_ANALYSIS", owner_id="owner-1", exposure="SHARED",
        )
        assert decision.allowed is False

        run, decision = gov.start_governed_run(
            seeded_db, run_id="gex-denied", pipeline="test",
            datasets=["historical_gex"], owner_id="owner-1",
        )
        seeded_db.commit()
        assert decision.allowed is False
        assert run.status == "BLOCKED"

    def test_seed_catalog_is_fail_closed_and_never_overwrites_existing(self, db):
        assert gov.seed_governance_catalog(db) == 7
        db.commit()
        rows = db.scalars(select(gov.HistoricalDatasetGovernance)).all()
        assert len(rows) == 7
        for row in rows:
            assert row.license_status == "REVIEW_REQUIRED"
            assert row.entitlement_required is True
            assert row.entitlement_status == "REVIEW_REQUIRED"
            assert json.loads(row.permitted_purposes) == []
            assert row.redistribution_status == "PROHIBITED"
            assert row.collection_enabled is False
            assert row.retention_policy == "KEEP"
        by_key = {row.dataset_key: row for row in rows}
        assert by_key["historical_gex"].ownership_scope == "OWNER_REQUIRED"
        assert by_key["historical_gex"].ownership_enforced is False
        assert by_key["gex_snapshots"].ownership_scope == "OWNER_REQUIRED"
        assert by_key["gex_snapshots"].ownership_enforced is True
        assert by_key["gex_snapshots"].retention_days == 90

        # Explicit approvals survive a re-seed; seeding never resets them.
        _set_cleared(db)
        assert gov.seed_governance_catalog(db) == 0
        db.commit()
        row = db.scalar(
            select(gov.HistoricalDatasetGovernance).where(
                gov.HistoricalDatasetGovernance.dataset_key == "nifty_candles"
            )
        )
        assert row.license_status == "VERIFIED"
        assert row.collection_enabled is True


# ---------------------------------------------------------------------------
# Manifest lifecycle, frozen policy snapshot, run evidence and completeness
# ---------------------------------------------------------------------------

class TestManifestAndRunEvidence:
    def test_manifest_created_pending_with_frozen_policy_snapshot(self, seeded_db):
        run = gov.create_ingestion_run(
            seeded_db, run_id="snap-run", pipeline="test",
            datasets=["option_greeks"],
        )
        seeded_db.commit()
        assert run.status == "PENDING"
        assert run.completeness_status == "UNKNOWN"
        snapshot = json.loads(run.policy_snapshot)
        # Snapshot includes transitive dependencies of the requested derived row.
        for key in (
            "option_greeks", "option_candles", "nifty_candles", "contract_specs",
        ):
            assert key in snapshot["entries"]
        assert snapshot["entries"]["option_greeks"]["license_status"] == "VERIFIED"

        gov.configure_catalog_entry(
            seeded_db, "option_greeks", license_status="UNKNOWN",
        )
        seeded_db.commit()
        seeded_db.refresh(run)
        frozen = json.loads(run.policy_snapshot)
        assert frozen["entries"]["option_greeks"]["license_status"] == "VERIFIED"

    def test_start_governed_run_transitions_and_terminal_states(self, seeded_db):
        run, decision = gov.start_governed_run(
            seeded_db, run_id="allowed-run", pipeline="test",
            datasets=["nifty_candles"],
        )
        seeded_db.commit()
        assert decision.allowed is True
        assert run.status == "RUNNING"
        assert run.completeness_status == "UNKNOWN"

        finalized = gov.finalize_ingestion_run(
            seeded_db, run_id="allowed-run", status="SUCCESS",
        )
        seeded_db.commit()
        assert finalized.status == "SUCCESS"
        assert finalized.completeness_status == "UNKNOWN"
        assert finalized.completed_at is not None

        # Finalization is idempotent and cannot reopen a terminal run.
        again = gov.finalize_ingestion_run(
            seeded_db, run_id="allowed-run", status="FAILED",
        )
        assert again.status == "SUCCESS"

        denied, decision = gov.start_governed_run(
            seeded_db, run_id="denied-run", pipeline="test",
            datasets=["historical_gex"], owner_id="owner-1",
        )
        seeded_db.commit()
        assert decision.allowed is False
        assert denied.status == "BLOCKED"
        assert denied.completeness_status == "UNKNOWN"
        assert denied.error_category == "RIGHTS_DENIED"

    def test_run_status_and_completeness_are_independent(self, seeded_db):
        # SUCCESS run with no item evidence -> completeness is UNKNOWN.
        run, decision = gov.start_governed_run(
            seeded_db, run_id="status-ind-1", pipeline="test",
            datasets=["nifty_candles"],
        )
        assert decision.allowed is True
        gov.finalize_ingestion_run(seeded_db, run_id="status-ind-1", status="SUCCESS")
        seeded_db.commit()
        assert run.status == "SUCCESS"
        assert run.completeness_status == "UNKNOWN"

        # FAILED run with complete item evidence -> status and completeness differ.
        run2, decision = gov.start_governed_run(
            seeded_db, run_id="status-ind-2", pipeline="test",
            datasets=["nifty_candles"],
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="status-ind-2", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_key="k1", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        gov.finalize_ingestion_run(seeded_db, run_id="status-ind-2", status="FAILED")
        seeded_db.commit()
        assert run2.status == "FAILED"
        assert run2.completeness_status == "COMPLETE"

    def test_zero_rows_and_no_expectations_never_imply_complete(self, seeded_db):
        assert gov.calculate_run_completeness(seeded_db, "absent-run").status == "UNKNOWN"

        run, decision = gov.start_governed_run(
            seeded_db, run_id="zero-exp", pipeline="test",
            datasets=["nifty_candles"],
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="zero-exp", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_key="k0", status="SUCCESS",
            expected_count=0, actual_count=0,
        )
        seeded_db.commit()
        assert gov.calculate_run_completeness(seeded_db, "zero-exp").status == "UNKNOWN"

        run2, decision = gov.start_governed_run(
            seeded_db, run_id="unknown-exp", pipeline="test",
            datasets=["nifty_candles"],
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="unknown-exp", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_key="k1", status="SUCCESS",
            expected_count=None, actual_count=5,
        )
        seeded_db.commit()
        result = gov.calculate_run_completeness(seeded_db, "unknown-exp")
        assert result.status == "UNKNOWN"
        assert result.expected_count is None

    def test_completeness_uses_declared_population_and_unprocessed_remainder(
        self, seeded_db,
    ):
        run, decision = gov.start_governed_run(
            seeded_db, run_id="comp-run", pipeline="test",
            datasets=["nifty_candles"],
        )
        assert decision.allowed is True
        gov.initialize_run_items(
            seeded_db, run_id="comp-run", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_keys=["a", "b", "c"],
            expected_count=1,
        )
        seeded_db.commit()
        initial = gov.calculate_run_completeness(seeded_db, "comp-run")
        assert initial.status == "INCOMPLETE"
        assert (initial.expected_count, initial.actual_count, initial.missing_count) == (3, 0, 3)

        gov.record_run_item(
            seeded_db, run_id="comp-run", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_key="a", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        seeded_db.commit()
        partial = gov.calculate_run_completeness(seeded_db, "comp-run")
        assert partial.status == "PARTIAL"
        assert (partial.expected_count, partial.actual_count, partial.missing_count) == (3, 1, 2)

        for key in ("b", "c"):
            gov.record_run_item(
                seeded_db, run_id="comp-run", dataset_key="nifty_candles",
                pipeline=PIPELINE_NIFTY, instrument_key=key, status="SUCCESS",
                expected_count=1, actual_count=1,
            )
        seeded_db.commit()
        gov.finalize_ingestion_run(seeded_db, run_id="comp-run", status="SUCCESS")
        seeded_db.commit()
        assert run.completeness_status == "COMPLETE"
        assert (run.expected_count, run.actual_count, run.missing_count) == (3, 3, 0)

    def test_completeness_ignores_data_completeness_and_other_run_rows(
        self, seeded_db,
    ):
        seeded_db.add(DataCompleteness(
            instrument_key="NSE_INDEX|Nifty 50",
            session_date="2026-07-28",
            data_type="nifty_candles",
            expected_count=1,
            actual_count=1,
            missing_count=0,
            status="COMPLETE",
        ))
        seeded_db.commit()

        gov.start_governed_run(
            seeded_db, run_id="other-evidence", pipeline="test",
            datasets=["nifty_candles"],
        )
        gov.record_run_item(
            seeded_db, run_id="other-evidence", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_key="k1", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        gov.finalize_ingestion_run(seeded_db, run_id="other-evidence", status="SUCCESS")
        gov.create_ingestion_run(
            seeded_db, run_id="no-evidence", pipeline="test",
            datasets=["nifty_candles"],
        )
        seeded_db.commit()

        # Cumulative DataCompleteness and another run's items never leak in.
        assert gov.calculate_run_completeness(seeded_db, "no-evidence").status == "UNKNOWN"

        gov.record_run_item(
            seeded_db, run_id="no-evidence", dataset_key="nifty_candles",
            pipeline=PIPELINE_NIFTY, instrument_key="k1", status="SUCCESS",
            expected_count=2, actual_count=1,
        )
        seeded_db.commit()
        result = gov.calculate_run_completeness(seeded_db, "no-evidence")
        assert result.status == "PARTIAL"
        assert (result.expected_count, result.actual_count, result.missing_count) == (2, 1, 1)

    def test_item_identity_and_finalized_evidence_immutability(self, seeded_db):
        gov.start_governed_run(
            seeded_db, run_id="item-run", pipeline="test",
            datasets=["option_candles"],
        )
        identity = dict(
            run_id="item-run", dataset_key="option_candles",
            pipeline=PIPELINE_OPTIONS, instrument_key="NSE_FO|1",
        )
        gov.record_run_item(
            seeded_db, **identity, status="RUNNING", expected_count=1, actual_count=0,
        )
        gov.record_run_item(
            seeded_db, **identity, status="SUCCESS", expected_count=1, actual_count=1,
        )
        # Same instrument in a different pipeline/dataset is a separate row.
        gov.record_run_item(
            seeded_db, run_id="item-run", dataset_key="option_candles",
            pipeline="other_pipeline", instrument_key="NSE_FO|1",
            status="SUCCESS", expected_count=1, actual_count=1,
        )
        seeded_db.commit()
        rows = _items(seeded_db, "item-run")
        assert len(rows) == 2
        original = next(r for r in rows if r.pipeline == PIPELINE_OPTIONS)
        assert original.status == "SUCCESS"
        assert original.actual_count == 1

        gov.finalize_ingestion_run(seeded_db, run_id="item-run", status="SUCCESS")
        seeded_db.commit()
        returned = gov.record_run_item(
            seeded_db, **identity, status="FAILED", expected_count=1, actual_count=0,
            error_category="UNKNOWN", error_message="late overwrite attempt",
        )
        seeded_db.commit()
        assert returned.id == original.id
        seeded_db.refresh(original)
        assert original.status == "SUCCESS"
        assert original.actual_count == 1
        assert original.error_message is None

    def test_successive_runs_and_checkpoint_overwrite_preserve_earlier_evidence(
        self, seeded_db,
    ):
        _add_spec(seeded_db, "NSE_FO|63935|28-07-2026", "2026-07-28", 24500, "CE")
        client1 = _mock_client()
        orch1 = BackfillOrchestrator(seeded_db, client1)
        asyncio.run(orch1.run_options(concurrency=1))

        first_manifest = [r for r in _runs(seeded_db) if r.pipeline == PIPELINE_OPTIONS][0]
        first_items = _items(seeded_db, first_manifest.run_id)
        assert len(first_items) == 1
        first_item_id = first_items[0].id
        first_status = first_items[0].status

        client2 = _mock_client()
        orch2 = BackfillOrchestrator(seeded_db, client2, force=True)
        asyncio.run(orch2.run_options(concurrency=1))

        manifests = [r for r in _runs(seeded_db) if r.pipeline == PIPELINE_OPTIONS]
        assert len(manifests) == 2
        assert manifests[0].run_id != manifests[1].run_id

        # The mutable checkpoint now points at the later orchestrator run.
        checkpoint = seeded_db.scalar(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS,
                IngestionCheckpoint.instrument_key == "NSE_FO|63935|28-07-2026",
            )
        )
        assert checkpoint.run_id == orch2.run_id
        assert checkpoint.run_id != orch1.run_id

        # Earlier run evidence remains intact and cannot be overwritten.
        seeded_db.expire_all()
        preserved = seeded_db.get(
            type(first_items[0]), first_item_id,
        )
        assert preserved.run_id == first_manifest.run_id
        assert preserved.status == first_status
        assert gov.calculate_run_completeness(
            seeded_db, first_manifest.run_id,
        ).status == "COMPLETE"
        assert len(_items(seeded_db, manifests[1].run_id)) == 1


# ---------------------------------------------------------------------------
# Orchestrator and daily pipeline integration
# ---------------------------------------------------------------------------

class TestOrchestratorGovernance:
    def test_run_all_creates_single_shared_manifest(self, seeded_db):
        client = _mock_client(expiries=[])
        orch = BackfillOrchestrator(seeded_db, client)
        result = asyncio.run(orch.run_all())

        assert result.status == "SUCCESS"
        manifests = _runs(seeded_db)
        assert len(manifests) == 1
        manifest = manifests[0]
        assert manifest.pipeline == "backfill_all"
        assert json.loads(manifest.requested_datasets) == [
            "contract_specs", "nifty_candles", "option_candles",
        ]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "COMPLETE"
        assert result.metadata["governance_manifest_run_id"] == manifest.run_id
        items = _items(seeded_db, manifest.run_id)
        assert items
        assert all(item.dataset_key == "nifty_candles" for item in items)
        assert all(item.status == "SUCCESS" for item in items)
        assert all(item.expected_count == 1 for item in items)
        # Nested stage calls did not create their own manifests.
        assert all(r.pipeline == "backfill_all" for r in manifests)

    def test_direct_stage_creates_one_manifest_with_work_items(self, seeded_db):
        client = _mock_client(expiries=["2026-07-28", "2026-06-26"])
        orch = BackfillOrchestrator(seeded_db, client)
        result = asyncio.run(orch.run_contracts())

        assert result.status == "SUCCESS"
        manifests = _runs(seeded_db)
        assert len(manifests) == 1
        manifest = manifests[0]
        assert manifest.pipeline == PIPELINE_CONTRACTS
        assert json.loads(manifest.requested_datasets) == ["contract_specs"]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "COMPLETE"
        items = _items(seeded_db, manifest.run_id)
        assert sorted(i.instrument_key for i in items) == ["2026-06-26", "2026-07-28"]
        assert all(i.status == "SUCCESS" for i in items)
        assert all(i.actual_count == 1 for i in items)

    def test_dry_run_creates_no_manifest_and_makes_no_provider_calls(self, seeded_db):
        client = _mock_client()
        orch = BackfillOrchestrator(seeded_db, client, dry_run=True)
        result = asyncio.run(orch.run_contracts())
        result_nifty = asyncio.run(orch.run_nifty())

        assert result.status == "DRY_RUN"
        assert result_nifty.status == "DRY_RUN"
        client.get_expiries.assert_not_called()
        client.get_contracts.assert_not_called()
        client.get_historical_candles.assert_not_called()
        assert _runs(seeded_db) == []

    def test_denied_manifest_blocks_with_zero_provider_calls(self, db):
        _fresh_seed(db)
        # Catalog seed is REVIEW_REQUIRED / collection disabled.
        client = _mock_client()
        orch = BackfillOrchestrator(db, client)
        result = asyncio.run(orch.run_nifty())

        assert result.status == "BLOCKED"
        assert any("governance" in e.lower() for e in result.errors)
        client.get_historical_candles.assert_not_called()
        client.get_expiries.assert_not_called()
        manifests = _runs(db)
        assert len(manifests) == 1
        manifest = manifests[0]
        assert manifest.status == "BLOCKED"
        assert manifest.completeness_status == "UNKNOWN"
        assert manifest.completed_at is not None
        assert "REVIEW_REQUIRED" in manifest.policy_snapshot
        assert _items(db, manifest.run_id) == []

    def test_authentication_token_does_not_bypass_unverified_entitlement(self, db):
        _fresh_seed(db)
        _set_cleared(
            db, "contract_specs",
            entitlement_required=True,
            entitlement_status="REVIEW_REQUIRED",
        )
        client = _mock_client()
        # Valid token proves authentication only; it is not an entitlement.
        assert client._token_provider.get_token() == "valid-token"
        orch = BackfillOrchestrator(db, client)
        result = asyncio.run(orch.run_contracts())

        assert result.status == "BLOCKED"
        client.get_expiries.assert_not_called()
        client.get_contracts.assert_not_called()
        manifest = _runs(db)[0]
        assert manifest.status == "BLOCKED"
        assert "entitlement" in manifest.error_message.lower()

    def test_udapi1149_entitlement_failure_is_blocked_with_no_retry_or_writes(
        self, seeded_db,
    ):
        _add_spec(seeded_db, "NSE_FO|1|03-10-2024", "2024-10-03", 25000, "CE")
        _add_spec(seeded_db, "NSE_FO|2|03-10-2024", "2024-10-03", 25000, "PE")
        calls = []

        async def raise_entitlement(*args, **kwargs):
            calls.append(args)
            raise UpstoxEntitlementError(
                "Upstox Plus entitlement required", error_code="UDAPI1149",
            )

        client = _mock_client()
        client.get_expired_historical_candles = raise_entitlement
        orch = BackfillOrchestrator(seeded_db, client)
        result = asyncio.run(orch.run_options(concurrency=1))

        assert result.status == "BLOCKED"
        assert result.metadata["entitlement_required"] is True
        assert result.metadata["entitlement_error_code"] == "UDAPI1149"
        assert len(calls) == 1  # permanent: no retry, no further chunk requests
        assert seeded_db.scalars(select(OptionCandle)).all() == []

        manifests = [r for r in _runs(seeded_db) if r.pipeline == PIPELINE_OPTIONS]
        assert len(manifests) == 1
        manifest = manifests[0]
        assert manifest.status == "BLOCKED"
        assert manifest.error_category == "ENTITLEMENT_REQUIRED"
        assert manifest.completeness_status == "INCOMPLETE"
        items = _items(seeded_db, manifest.run_id)
        blocked_items = [i for i in items if i.status == "BLOCKED"]
        pending_items = [i for i in items if i.status == "PENDING"]
        assert len(blocked_items) == 1
        assert blocked_items[0].error_category == "ENTITLEMENT_REQUIRED"
        assert blocked_items[0].actual_count == 0
        assert len(pending_items) == 1
        assert pending_items[0].missing_count == 1

    def test_unhandled_exception_does_not_strand_running_manifest(
        self, seeded_db, monkeypatch,
    ):
        async def boom(self, expiry=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(BackfillOrchestrator, "_run_contracts_impl", boom)
        orch = BackfillOrchestrator(seeded_db, _mock_client())
        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(orch.run_contracts())

        manifest = _runs(seeded_db)[0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "UNHANDLED_EXCEPTION"
        assert manifest.completeness_status == "UNKNOWN"

    def test_finalization_failure_does_not_strand_running_manifest(
        self, seeded_db, monkeypatch,
    ):
        def fail_finalize(*args, **kwargs):
            raise RuntimeError("finalize failed")

        monkeypatch.setattr(gov, "finalize_ingestion_run", fail_finalize)
        orch = BackfillOrchestrator(seeded_db, _mock_client(expiries=[]))
        result = asyncio.run(orch.run_contracts())

        assert result.status == "FAILED"
        assert any("finalization failed" in e.lower() for e in result.errors)
        manifest = _runs(seeded_db)[0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "FINALIZATION_FAILED"

    def test_setup_failure_leaves_no_running_or_partial_manifest(
        self, seeded_db, monkeypatch,
    ):
        def fail_evaluate(*args, **kwargs):
            raise RuntimeError("rights evaluation exploded")

        monkeypatch.setattr(gov, "evaluate_effective_rights", fail_evaluate)
        client = _mock_client()
        orch = BackfillOrchestrator(seeded_db, client)
        result = asyncio.run(orch.run_contracts())

        assert result.status == "FAILED"
        assert "Governance manifest setup failed" in result.errors[0]
        client.get_expiries.assert_not_called()
        assert _runs(seeded_db) == []

    def test_schema_unavailable_fails_closed_without_provider_calls(self):
        from sqlalchemy.pool import StaticPool

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        create_legacy_schema(engine)
        Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        session = Session()
        try:
            assert not any(
                inspect(engine).has_table(t) for t in GOVERNANCE_TABLES
            )
            client = _mock_client()
            orch = BackfillOrchestrator(session, client)
            result = asyncio.run(orch.run_contracts())
            assert result.status == "FAILED"
            assert "governance schema unavailable" in result.errors[0].lower()
            client.get_expiries.assert_not_called()
        finally:
            session.close()
            engine.dispose()

    def test_raw_candles_and_gex_formula_are_unchanged(self, seeded_db):
        from app.services.historical_gex import compute_raw_gex, compute_signed_gex

        # Raw NIFTY candle values are persisted without transformation.
        _add_spec(seeded_db, "NSE_FO|63935|28-07-2026", "2026-07-28", 24500, "CE")
        client = _mock_client()
        orch = BackfillOrchestrator(seeded_db, client)
        asyncio.run(orch.run_nifty())
        candle = seeded_db.scalar(
            select(NiftyCandle).where(NiftyCandle.symbol == "NIFTY").limit(1)
        )
        assert candle is not None
        assert (
            candle.open, candle.high, candle.low, candle.close, candle.volume
        ) == (24500, 24520, 24480, 24510, 15000)

        # Independent expected values for the unchanged GEX formula.
        raw = compute_raw_gex(gamma=0.0025, oi=120000, spot=24500)
        assert raw == pytest.approx(0.0025 * 120000 * (24500 ** 2) * 0.01)
        assert compute_signed_gex("CE", raw) == pytest.approx(raw)
        assert compute_signed_gex("PE", raw) == pytest.approx(-raw)


class TestDailyGovernance:
    def test_daily_run_creates_one_shared_manifest_and_stage_items(self, seeded_db):
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),  # Monday
            skip_greeks=True, skip_gex=True,
        )
        result = asyncio.run(pipeline.run())

        assert result.status == "SUCCESS"
        manifests = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ]
        assert len(manifests) == 1
        manifest = manifests[0]
        assert manifest.pipeline == "daily_ingestion"
        assert json.loads(manifest.requested_datasets) == [
            "nifty_candles", "contract_specs", "option_candles",
        ]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "COMPLETE"
        assert result.metadata["governance_manifest_run_id"] == manifest.run_id

        items = _items(seeded_db, manifest.run_id)
        datasets = {i.dataset_key for i in items}
        assert datasets == {"nifty_candles", "contract_specs", "option_candles"}
        assert all(i.status == "SUCCESS" for i in items)
        assert all(i.expected_count == 1 for i in items)

    def test_daily_denied_rights_blocks_with_zero_provider_calls(self, db):
        _fresh_seed(db)
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            db, client, target_date=date(2026, 8, 24),
            skip_greeks=True, skip_gex=True,
        )
        result = asyncio.run(pipeline.run())

        assert result.status == "BLOCKED"
        client.get_expiries.assert_not_called()
        client.get_contracts.assert_not_called()
        client.get_historical_candles.assert_not_called()
        client.get_expired_historical_candles.assert_not_called()
        manifests = [r for r in _runs(db) if r.pipeline == "daily_ingestion"]
        assert len(manifests) == 1
        assert manifests[0].status == "BLOCKED"
        assert manifests[0].completeness_status == "UNKNOWN"
        assert manifests[0].completed_at is not None

    def test_daily_greeks_unknown_expectations_keep_completeness_unknown(
        self, seeded_db,
    ):
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_nifty=True, skip_contracts=True, skip_options=True,
            skip_greeks=False, skip_gex=True,
        )
        asyncio.run(pipeline.run())

        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "UNKNOWN"
        items = _items(seeded_db, manifest.run_id)
        assert {i.dataset_key for i in items} == {"option_greeks"}
        assert all(i.expected_count is None for i in items)
        assert all(i.instrument_key == "batch" for i in items)

    def test_daily_historical_gex_request_is_blocked_fail_closed(self, seeded_db):
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_nifty=True, skip_contracts=True, skip_options=True,
            skip_greeks=True, skip_gex=False,
        )
        result = asyncio.run(pipeline.run())

        assert result.status == "BLOCKED"
        client.get_expiries.assert_not_called()
        client.get_historical_candles.assert_not_called()
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        assert manifest.status == "BLOCKED"
        assert manifest.completeness_status == "UNKNOWN"
        assert _items(seeded_db, manifest.run_id) == []

    def test_daily_weekend_skips_without_rights_gate(self, db):
        # Catalog is still conservative/uncleared.
        _fresh_seed(db)
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            db, client, target_date=date(2026, 8, 29),  # Saturday
        )
        result = asyncio.run(pipeline.run())

        assert result.status == "SKIPPED"
        manifests = [
            r for r in _runs(db) if r.pipeline == "daily_ingestion"
        ]
        assert len(manifests) == 1
        assert manifests[0].status == "SKIPPED"
        assert manifests[0].completeness_status == "UNKNOWN"
        assert json.loads(manifests[0].requested_datasets) == [
            "nifty_candles", "contract_specs", "option_candles",
            "option_greeks", "historical_gex",
        ]
        client.get_expiries.assert_not_called()
        client.get_historical_candles.assert_not_called()

    def test_daily_all_stages_skipped_starts_no_manifest(self, seeded_db):
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_nifty=True, skip_contracts=True, skip_options=True,
            skip_greeks=True, skip_gex=True,
        )
        result = asyncio.run(pipeline.run())

        assert result.status == "SUCCESS"
        assert _runs(seeded_db) == []
        client.get_expiries.assert_not_called()
        client.get_historical_candles.assert_not_called()

    def test_daily_finalization_failure_marks_manifest_failed(
        self, seeded_db, monkeypatch,
    ):
        def fail_finalize(*args, **kwargs):
            raise RuntimeError("daily finalize failed")

        monkeypatch.setattr(gov, "finalize_ingestion_run", fail_finalize)
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_greeks=True, skip_gex=True,
        )
        result = asyncio.run(pipeline.run())

        assert result.status == "FAILED"
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "FINALIZATION_FAILED"

    def test_daily_schema_unavailable_fails_closed(self):
        from sqlalchemy.pool import StaticPool

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        create_legacy_schema(engine)
        Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        session = Session()
        try:
            client = _mock_client()
            pipeline = DailyIngestionPipeline(
                session, client, target_date=date(2026, 8, 24),
                skip_greeks=True, skip_gex=True,
            )
            result = asyncio.run(pipeline.run())
            assert result.status == "FAILED"
            assert "governance schema unavailable" in result.errors[0].lower()
            client.get_expiries.assert_not_called()
            client.get_historical_candles.assert_not_called()
        finally:
            session.close()
            engine.dispose()


# ---------------------------------------------------------------------------
# Alembic schema ownership and CLI schema separation
# ---------------------------------------------------------------------------

def _alembic_config(url: str):
    from alembic.config import Config

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _sqlite_url(tmp_path) -> tuple[str, str]:
    db_path = tmp_path / "governance_migration.db"
    return str(db_path), f"sqlite:///{db_path}"


def test_alembic_creates_governance_schema_and_fail_closed_seed(tmp_path):
    from alembic import command

    _, url = _sqlite_url(tmp_path)
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")

    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        for table in GOVERNANCE_TABLES:
            assert table in tables
        gov_cols = {
            c["name"] for c in inspector.get_columns("historical_dataset_governance")
        }
        assert {
            "dataset_key", "display_name", "source_provider", "source_dataset",
            "dataset_class", "ownership_scope", "ownership_enforced",
            "license_status", "entitlement_required", "entitlement_status",
            "permitted_purposes", "redistribution_status", "depends_on",
            "collection_enabled", "retention_policy", "retention_days",
            "policy_version", "provenance_metadata", "created_at", "updated_at",
        } <= gov_cols
        item_cols = {
            c["name"] for c in inspector.get_columns("historical_ingestion_run_items")
        }
        assert {
            "run_id", "dataset_key", "pipeline", "instrument_key",
            "expected_count", "actual_count", "missing_count", "status",
            "error_category", "error_message", "started_at", "updated_at",
            "completed_at",
        } <= item_cols
        unique_names = {
            u["name"] for u in inspector.get_unique_constraints(
                "historical_ingestion_run_items"
            )
        }
        assert "uq_historical_run_item_identity" in unique_names

        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT dataset_key, ownership_scope, ownership_enforced, "
                "license_status, entitlement_status, permitted_purposes, "
                "redistribution_status, depends_on, collection_enabled, "
                "retention_policy, retention_days "
                "FROM historical_dataset_governance ORDER BY dataset_key"
            )).fetchall()
            assert len(rows) == 7
            by_key = {
                r[0]: {
                    "ownership_scope": r[1], "ownership_enforced": bool(r[2]),
                    "license_status": r[3], "entitlement_status": r[4],
                    "permitted_purposes": json.loads(r[5]),
                    "redistribution_status": r[6], "depends_on": json.loads(r[7]),
                    "collection_enabled": bool(r[8]), "retention_policy": r[9],
                    "retention_days": r[10],
                }
                for r in rows
            }
            for key, row in by_key.items():
                assert row["license_status"] == "REVIEW_REQUIRED", key
                assert row["entitlement_status"] == "REVIEW_REQUIRED", key
                assert row["permitted_purposes"] == [], key
                assert row["redistribution_status"] == "PROHIBITED", key
                assert row["collection_enabled"] is False, key
                assert row["retention_policy"] == "KEEP", key
            assert by_key["historical_gex"]["ownership_scope"] == "OWNER_REQUIRED"
            assert by_key["historical_gex"]["ownership_enforced"] is False
            assert set(by_key["historical_gex"]["depends_on"]) == {
                "option_greeks", "option_candles", "nifty_candles",
            }
            assert by_key["gex_snapshots"]["ownership_scope"] == "OWNER_REQUIRED"
            assert by_key["gex_snapshots"]["ownership_enforced"] is True
            assert by_key["gex_snapshots"]["retention_days"] == 90
            version = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            assert version == "c3d4e5f6a7b8"
    finally:
        engine.dispose()


def test_alembic_upgrade_is_idempotent_and_has_single_head(tmp_path):
    from alembic import command
    from alembic.script import ScriptDirectory

    _, url = _sqlite_url(tmp_path)
    cfg = _alembic_config(url)
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert heads == ["c3d4e5f6a7b8"]
    rev = script.get_revision("c3d4e5f6a7b8")
    assert rev.down_revision == "b2c3d4e5f6a7"

    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")  # second run must be a no-op

    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        with engine.connect() as conn:
            count = conn.execute(text(
                "SELECT COUNT(*) FROM historical_dataset_governance"
            )).scalar_one()
            assert count == 7
            version_count = conn.execute(text(
                "SELECT COUNT(*) FROM alembic_version"
            )).scalar_one()
            assert version_count == 1
    finally:
        engine.dispose()


def test_legacy_schema_never_creates_governance_tables_and_cli_setup_uses_it(
    tmp_path, monkeypatch,
):
    legacy_source = Path(
        Path(__file__).resolve().parents[1] / "app" / "db.py"
    ).read_text(encoding="utf-8").split("def create_legacy_schema", 1)[1].split(
        "def init_db", 1
    )[0]
    # The helper may only call create_all with the governance-excluded table list.
    assert "tables=legacy_tables" in legacy_source
    assert "GOVERNANCE_TABLES" in legacy_source

    engine1 = create_engine(
        f"sqlite:///{tmp_path / 'helper.db'}", connect_args={"check_same_thread": False},
    )
    try:
        create_legacy_schema(engine1)
        tables = set(inspect(engine1).get_table_names())
        assert GOVERNANCE_TABLES.isdisjoint(tables)
        assert {"users", "contract_specs", "nifty_candles", "option_candles"} <= tables
    finally:
        engine1.dispose()

    # Actual CLI session setup uses the legacy helper and cannot create them.
    import run_backfill
    import run_daily

    for index, module in enumerate((run_daily, run_backfill)):
        url = f"sqlite:///{tmp_path / f'cli_{index}.db'}"
        monkeypatch.setattr(module.settings, "DATABASE_URL", url)
        session = module._get_db_session()
        try:
            bound = session.get_bind()
            tables = set(inspect(bound).get_table_names())
            assert GOVERNANCE_TABLES.isdisjoint(tables)
            assert "contract_specs" in tables
        finally:
            session.close()
            bound.dispose()


@pytest.mark.skipif(
    not os.environ.get("GOVERNANCE_POSTGRES_URL"),
    reason="PostgreSQL 16 rehearsal URL not configured",
)
def test_alembic_governance_migration_on_postgresql_16():
    """Disposable PostgreSQL 16 rehearsal (never hosted Neon).

    CI provides a local postgres:16 service via GOVERNANCE_POSTGRES_URL.
    The database must be disposable: the test upgrades, verifies seed rows,
    downgrades, and re-upgrades.
    """
    from alembic import command
    from sqlalchemy import create_engine

    url = os.environ["GOVERNANCE_POSTGRES_URL"]
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")

    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        for table in GOVERNANCE_TABLES:
            assert table in tables
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT dataset_key, license_status, collection_enabled, "
                "ownership_scope, ownership_enforced "
                "FROM historical_dataset_governance"
            )).fetchall()
            assert len(rows) == 7
            for row in rows:
                assert row[1] == "REVIEW_REQUIRED"
                assert bool(row[2]) is False
            by_key = {
                r[0]: (r[3], bool(r[4])) for r in rows
            }
            assert by_key["historical_gex"] == ("OWNER_REQUIRED", False)
            assert by_key["gex_snapshots"] == ("OWNER_REQUIRED", True)
    finally:
        engine.dispose()

    command.downgrade(cfg, "b2c3d4e5f6a7")
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            count = conn.execute(text(
                "SELECT COUNT(*) FROM historical_dataset_governance"
            )).scalar_one()
            assert count == 7
    finally:
        engine.dispose()
