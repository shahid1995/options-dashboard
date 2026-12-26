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
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import (
    Column, MetaData, String, Table,
    and_, create_engine, delete, inspect, or_, select, text,
)
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, create_legacy_schema, GOVERNANCE_TABLES
from app.models import (
    ContractSpec,
    DataCompleteness,
    GexSnapshot,
    IngestionCheckpoint,
    NiftyCandle,
    OptionCandle,
    OptionGreeks,
)
from app.services import gex_history, historical_data_governance as gov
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
from tests.test_helpers import authorized_pipeline_gate, create_test_identity


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    """Isolated in-memory SQLite session; governance catalog is NOT seeded."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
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
    def __init__(self, value: str | None = "valid-token"):
        self.token = value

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


def _running_run(db, run_id: str, datasets):
    """Create a RUNNING manifest for completeness/evidence unit tests."""
    gov.create_ingestion_run(
        db, run_id=run_id, pipeline="test", datasets=datasets,
        owner_id="owner-1",
    )
    gov.mark_run_running(db, run_id)
    db.commit()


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

        # A genuinely owner-enforced dataset can pass once metadata is honest.
        _set_cleared(
            seeded_db, "gex_snapshots",
            entitlement_required=False, entitlement_status="NOT_REQUIRED",
        )
        decision = gov.evaluate_effective_rights(
            seeded_db, ["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        assert decision.effective["ownership_scope"] == "OWNER_REQUIRED"
        assert decision.effective["ownership_enforced"] is True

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
            permitted_purposes=["PRIVATE_ANALYSIS", "INTERNAL_RESEARCH", "BACKTEST"],
        )
        seeded_db.commit()
        # Shared exposure additionally requires SHARED_ANALYSIS to be permitted.
        decision = gov.evaluate_effective_rights(
            seeded_db, ["nifty_candles"],
            purpose="SHARED_ANALYSIS", exposure="SHARED",
        )
        assert decision.allowed is False
        assert any("SHARED_ANALYSIS" in r for r in decision.reasons)

        gov.configure_catalog_entry(
            seeded_db, "nifty_candles",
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

    def test_verified_owner_dataset_requires_explicit_owner(self, seeded_db):
        assert gov.verify_owner_enforcement("gex_snapshots") == (True, "")
        for owner in (None, ""):
            decision = gov.evaluate_effective_rights(
                seeded_db, ["gex_snapshots"], owner_id=owner,
            )
            assert decision.allowed is False
            assert any("no owner_id" in r for r in decision.reasons)

        allowed = gov.evaluate_effective_rights(
            seeded_db, ["gex_snapshots"], owner_id="owner-1",
        )
        assert allowed.allowed is True
        assert allowed.effective["owner_id_present"] is True
        assert allowed.effective["ownership_scope"] == "OWNER_REQUIRED"

        run, decision = gov.start_governed_run(
            seeded_db, run_id="gex-owner-run", pipeline="test",
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        seeded_db.commit()
        assert decision.allowed is True
        assert run.status == "RUNNING"
        assert run.owner_id == "owner-1"

    def test_owner_id_without_mechanism_and_catalog_boolean_cannot_bypass(
        self, seeded_db,
    ):
        for key in ("nifty_candles", "option_greeks", "historical_gex"):
            gov.configure_catalog_entry(seeded_db, key, ownership_enforced=True)
        seeded_db.commit()
        for key in ("nifty_candles", "option_greeks", "historical_gex"):
            ok, reason = gov.verify_owner_enforcement(key)
            assert ok is False
            assert "owner enforcement is missing" in reason
            decision = gov.evaluate_effective_rights(
                seeded_db, [key], owner_id="owner-1",
            )
            assert decision.allowed is False
            assert any(
                "owner enforcement is missing" in r for r in decision.reasons
            )

        # A global table flagged ownership_enforced=True still cannot pass
        # private acquisition; the catalog boolean alone proves nothing.
        run, decision = gov.start_governed_run(
            seeded_db, run_id="boolean-not-proof", pipeline="test",
            datasets=["nifty_candles"], owner_id="owner-1",
        )
        seeded_db.commit()
        assert decision.allowed is False
        assert run.status == "BLOCKED"
        assert run.error_category == "RIGHTS_DENIED"

    def test_owner_scoped_snapshots_are_inaccessible_across_owners(
        self, seeded_db,
    ):
        from app.services.gex_history import (
            count_gex_snapshots,
            get_gex_snapshots,
            get_latest_snapshot,
            record_gex_snapshot,
        )

        snapshot = {
            "symbol": "NIFTY",
            "expiry": "2026-08-28",
            "spot": 25000.0,
            "availabilityStatus": "available",
            "capturedAt": "2026-08-22T09:05:00+00:00",
        }
        assert record_gex_snapshot(
            seeded_db, snapshot, owner_id="owner-a", data_source="api_upload",
        ) == 1

        assert count_gex_snapshots(
            seeded_db, symbol="NIFTY", owner_id="owner-a",
        ) == 1
        assert count_gex_snapshots(
            seeded_db, symbol="NIFTY", owner_id="owner-b",
        ) == 0
        assert get_gex_snapshots(
            seeded_db, symbol="NIFTY", owner_id="owner-b",
        ) == []
        assert get_latest_snapshot(
            seeded_db, symbol="NIFTY", owner_id="owner-b",
        ) is None
        assert len(get_gex_snapshots(
            seeded_db, symbol="NIFTY", owner_id="owner-a",
        )) == 1

        # A different caller may pass their own explicit owner id, but that
        # never grants access to another owner's rows.
        allowed_b = gov.evaluate_effective_rights(
            seeded_db, ["gex_snapshots"], owner_id="owner-b",
        )
        assert allowed_b.allowed is True
        assert get_gex_snapshots(
            seeded_db, symbol="NIFTY", owner_id="owner-b",
        ) == []

    def test_owner_is_never_inferred_or_fabricated(self, seeded_db):
        from uuid import uuid4

        session_id, user_id = create_test_identity(
            seeded_db, f"tok-owner-infer-{uuid4().hex}",
        )
        seeded_db.commit()
        assert session_id and user_id  # an authenticated principal exists

        # Authentication/session/token context never stands in for an
        # explicit owner_id on private owner-required datasets.
        decision = gov.evaluate_effective_rights(
            seeded_db, ["gex_snapshots"], owner_id=None,
        )
        assert decision.allowed is False
        assert any("no owner_id" in r for r in decision.reasons)

        read_decision = gov.authorize_read_access(
            seeded_db, ["gex_snapshots"], owner_id=None,
        )
        assert read_decision.allowed is False

        run, run_decision = gov.start_governed_run(
            seeded_db, run_id="no-owner-run", pipeline="test",
            datasets=["gex_snapshots"], owner_id=None,
        )
        seeded_db.commit()
        assert run_decision.allowed is False
        assert run.status == "BLOCKED"
        assert run.owner_id is None  # owner id is never manufactured

        snapshot = json.loads(run.policy_snapshot)
        assert "owner_id" not in json.dumps(snapshot["entries"])

        # Existing rows without an owner are never retrofitted to this user.
        from app.services.gex_history import get_gex_snapshots

        assert get_gex_snapshots(
            seeded_db, symbol="NIFTY", owner_id=user_id,
        ) == []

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


class TestOwnerEnforcementVerifier:
    """Verifier must prove real owner storage and enforcement behavior."""

    def test_real_gex_snapshot_mechanism_is_verified(self):
        assert gov.verify_owner_enforcement("gex_snapshots") == (True, "")

    @pytest.mark.parametrize(
        "model",
        [
            SimpleNamespace(
                __tablename__="gex_snapshots",
                __table__=SimpleNamespace(columns={"id": None}),
            ),
            SimpleNamespace(
                __tablename__="not_gex_snapshots",
                __table__=SimpleNamespace(columns={"owner_id": None}),
            ),
            SimpleNamespace(__tablename__="gex_snapshots", __table__=None),
        ],
    )
    def test_missing_storage_owner_column_fails_closed(self, monkeypatch, model):
        monkeypatch.setattr("app.models.GexSnapshot", model)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "no owner_id storage column" in reason

    def test_missing_history_callable_fails_closed(self, monkeypatch):
        monkeypatch.setattr(gex_history, "count_gex_snapshots", None)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "count_gex_snapshots" in reason

    def test_callable_without_owner_parameter_fails_closed(self, monkeypatch):
        def legacy_read(db, symbol):
            return []

        monkeypatch.setattr(gex_history, "get_gex_snapshots", legacy_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "get_gex_snapshots" in reason
        assert "owner_id" in reason

    def test_optional_default_owner_parameter_fails_closed(self, monkeypatch):
        def optional_read(db, symbol, *, owner_id=None):
            return []

        monkeypatch.setattr(gex_history, "get_latest_snapshot", optional_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "get_latest_snapshot" in reason
        assert "owner_id must be required" in reason

    def test_optional_annotated_owner_parameter_fails_closed(self, monkeypatch):
        def optional_read(db, symbol, *, owner_id: str | None):
            return []

        monkeypatch.setattr(gex_history, "get_latest_snapshot", optional_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "get_latest_snapshot" in reason
        assert "owner_id must be non-optional" in reason

    def test_read_allowing_ownerless_query_fails_closed(self, monkeypatch):
        def permissive_read(db, symbol, *, owner_id: str):
            db.scalars(select(GexSnapshot).where(GexSnapshot.symbol == symbol))
            return []

        monkeypatch.setattr(gex_history, "get_gex_snapshots", permissive_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "allows ownerless access" in reason

    def test_decorative_owner_parameter_fails_closed(self, monkeypatch):
        def decorative_read(db, symbol, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            return []

        monkeypatch.setattr(gex_history, "count_gex_snapshots", decorative_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "did not execute an owner-scoped query" in reason

    def test_read_query_without_owner_filter_fails_closed(self, monkeypatch):
        def unfiltered_read(db, symbol, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            stmt = select(GexSnapshot).where(GexSnapshot.symbol == symbol)
            return list(db.scalars(stmt))

        monkeypatch.setattr(gex_history, "get_latest_snapshot", unfiltered_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "not filtered by the explicit owner_id" in reason

    def test_read_query_with_wrong_owner_filter_fails_closed(self, monkeypatch):
        def wrong_owner_read(db, symbol, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            stmt = select(GexSnapshot).where(
                GexSnapshot.owner_id == "owner-probe-a",
            )
            return list(db.scalars(stmt))

        monkeypatch.setattr(gex_history, "get_gex_snapshots", wrong_owner_read)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "not filtered by the explicit owner_id" in reason

    def test_write_accepting_ownerless_call_fails_closed(self, monkeypatch):
        def permissive_write(db, snapshot, owner_id: str):
            db.add(SimpleNamespace(owner_id=owner_id))
            db.commit()
            return 1

        monkeypatch.setattr(gex_history, "record_gex_snapshot", permissive_write)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "allows ownerless access" in reason

    def test_write_not_persisting_owner_fails_closed(self, monkeypatch):
        def wrong_owner_write(db, snapshot, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.add(SimpleNamespace(owner_id="someone-else"))
            db.commit()
            return 1

        monkeypatch.setattr(gex_history, "record_gex_snapshot", wrong_owner_write)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "does not persist the explicit owner_id" in reason

    def test_write_without_commit_fails_closed(self, monkeypatch):
        def uncommitted_write(db, snapshot, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.add(SimpleNamespace(owner_id=owner_id))
            return 1

        monkeypatch.setattr(gex_history, "record_gex_snapshot", uncommitted_write)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "did not commit the snapshot with owner_id" in reason

    def test_prune_without_owner_parameter_fails_closed(self, monkeypatch):
        def legacy_delete(db, retention_days=90):
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", legacy_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "owner_id" in reason

    def test_prune_optional_default_owner_parameter_fails_closed(self, monkeypatch):
        def optional_delete(db, retention_days=90, *, owner_id=None):
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", optional_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "owner_id must be required" in reason

    def test_prune_optional_annotated_owner_parameter_fails_closed(self, monkeypatch):
        def optional_delete(db, retention_days=90, *, owner_id: str | None):
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", optional_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "owner_id must be non-optional" in reason

    def test_prune_accepting_ownerless_call_fails_closed(self, monkeypatch):
        def permissive_delete(db, retention_days=90, *, owner_id: str):
            db.execute(
                delete(GexSnapshot).where(GexSnapshot.owner_id == owner_id),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", permissive_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "allows ownerless deletion" in reason

    def test_prune_unfiltered_delete_fails_closed(self, monkeypatch):
        def unfiltered_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(delete(GexSnapshot))
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", unfiltered_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_delete_filtered_by_different_owner_fails_closed(self, monkeypatch):
        def wrong_owner_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(
                    GexSnapshot.owner_id == "owner-probe-a",
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", wrong_owner_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_owner_equality_with_cutoff_and_is_accepted(self, monkeypatch):
        cutoff = datetime.now(timezone.utc) - timedelta(days=90)

        def scoped_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(
                    and_(
                        GexSnapshot.captured_at < cutoff,
                        GexSnapshot.owner_id == owner_id,
                    ),
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", scoped_delete)
        assert gov.verify_owner_enforcement("gex_snapshots") == (True, "")

    @pytest.mark.parametrize(
        "schema",
        [None, "shadow"],
        ids=["unrelated_same_name_table", "different_schema_same_name_table"],
    )
    def test_prune_same_named_non_canonical_table_fails_closed(
        self, monkeypatch, schema,
    ):
        shadow_table = Table(
            "gex_snapshots",
            MetaData(),
            Column("owner_id", String(128)),
            schema=schema,
        )

        def shadow_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(shadow_table).where(
                    shadow_table.c.owner_id == owner_id,
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", shadow_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "did not execute a real gex_snapshots DELETE" in reason

    def test_prune_owner_equality_or_true_bypass_fails_closed(self, monkeypatch):
        def or_true_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(
                    or_(GexSnapshot.owner_id == owner_id, text("1 = 1")),
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", or_true_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_owner_equality_or_other_owner_branch_fails_closed(self, monkeypatch):
        def or_other_owner_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(
                    or_(
                        GexSnapshot.owner_id == owner_id,
                        GexSnapshot.owner_id == "owner-probe-b",
                    ),
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(
            gex_history, "prune_gex_snapshots", or_other_owner_delete,
        )
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_nested_non_mandatory_owner_equality_fails_closed(self, monkeypatch):
        cutoff = datetime.now(timezone.utc) - timedelta(days=90)

        def nested_or_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(
                    and_(
                        GexSnapshot.captured_at < cutoff,
                        or_(
                            GexSnapshot.owner_id == owner_id,
                            GexSnapshot.symbol == "NIFTY",
                        ),
                    ),
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", nested_or_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_missing_owner_filter_with_cutoff_fails_closed(self, monkeypatch):
        cutoff = datetime.now(timezone.utc) - timedelta(days=90)

        def cutoff_only_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(GexSnapshot.captured_at < cutoff),
            )
            db.commit()
            return 0

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", cutoff_only_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_mismatched_owner_expression_fails_closed(self, monkeypatch):
        def mismatched_owner_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            db.execute(
                delete(GexSnapshot).where(
                    GexSnapshot.owner_id == f"{owner_id}-other",
                ),
            )
            db.commit()
            return 0

        monkeypatch.setattr(
            gex_history, "prune_gex_snapshots", mismatched_owner_delete,
        )
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "delete is not filtered by the explicit owner_id" in reason

    def test_prune_predicate_inspection_exception_fails_closed(self, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("predicate inspection failed")

        monkeypatch.setattr(gov, "_predicate_requires_owner", explode)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason

    def test_prune_probe_exception_fails_closed(self, monkeypatch):
        def exploding_delete(db, retention_days=90, *, owner_id: str):
            if not owner_id or not owner_id.strip():
                raise ValueError("owner required")
            raise RuntimeError("probe failed")

        monkeypatch.setattr(gex_history, "prune_gex_snapshots", exploding_delete)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "prune_gex_snapshots" in reason
        assert "delete probe failed" in reason

    def test_prune_inspection_exception_fails_closed(self, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("inspection failed")

        monkeypatch.setattr(gov, "_statement_filters_by_owner", explode)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "verification error" in reason

    def test_import_failure_fails_closed(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def blocked_import(name, *args, **kwargs):
            if name == "app.models":
                raise ImportError("blocked for test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", blocked_import)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "import failure" in reason

    def test_storage_inspection_exception_fails_closed(self, monkeypatch):
        class _ExplodingMeta(type):
            @property
            def __table__(cls):
                raise RuntimeError("inspection failed")

        class _ExplodingModel(metaclass=_ExplodingMeta):
            __tablename__ = "gex_snapshots"

        monkeypatch.setattr("app.models.GexSnapshot", _ExplodingModel)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "verification error" in reason

    def test_verifier_internal_exception_fails_closed(self, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(gov, "_verify_gex_lookup_callable", explode)
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "verification error" in reason

    def test_registered_verifier_exception_fails_closed(self, monkeypatch):
        def explode():
            raise RuntimeError("boom")

        monkeypatch.setitem(
            gov._OWNER_MECHANISM_VERIFIERS, "gex_snapshots", explode,
        )
        ok, reason = gov.verify_owner_enforcement("gex_snapshots")
        assert ok is False
        assert "owner enforcement is missing" in reason
        assert "verification error" in reason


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
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        seeded_db.commit()
        assert decision.allowed is True
        assert run.status == "RUNNING"
        assert run.owner_id == "owner-1"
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
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        gov.finalize_ingestion_run(seeded_db, run_id="status-ind-1", status="SUCCESS")
        seeded_db.commit()
        assert run.status == "SUCCESS"
        assert run.completeness_status == "UNKNOWN"

        # FAILED run with complete item evidence -> status and completeness differ.
        run2, decision = gov.start_governed_run(
            seeded_db, run_id="status-ind-2", pipeline="test",
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="status-ind-2", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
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
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="zero-exp", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k0", status="SUCCESS",
            expected_count=0, actual_count=0,
        )
        seeded_db.commit()
        assert gov.calculate_run_completeness(seeded_db, "zero-exp").status == "UNKNOWN"

        run2, decision = gov.start_governed_run(
            seeded_db, run_id="unknown-exp", pipeline="test",
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="unknown-exp", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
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
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        gov.initialize_run_items(
            seeded_db, run_id="comp-run", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_keys=["a", "b", "c"],
            expected_count=1,
        )
        seeded_db.commit()
        initial = gov.calculate_run_completeness(seeded_db, "comp-run")
        assert initial.status == "INCOMPLETE"
        assert (initial.expected_count, initial.actual_count, initial.missing_count) == (3, 0, 3)

        gov.record_run_item(
            seeded_db, run_id="comp-run", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="a", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        seeded_db.commit()
        partial = gov.calculate_run_completeness(seeded_db, "comp-run")
        assert partial.status == "PARTIAL"
        assert (partial.expected_count, partial.actual_count, partial.missing_count) == (3, 1, 2)

        for key in ("b", "c"):
            gov.record_run_item(
                seeded_db, run_id="comp-run", dataset_key="gex_snapshots",
                pipeline="snapshots", instrument_key=key, status="SUCCESS",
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
            expected_count=125,
            actual_count=125,
            missing_count=0,
            status="COMPLETE",
        ))
        seeded_db.commit()

        gov.start_governed_run(
            seeded_db, run_id="other-evidence", pipeline="test",
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        gov.record_run_item(
            seeded_db, run_id="other-evidence", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        gov.finalize_ingestion_run(seeded_db, run_id="other-evidence", status="SUCCESS")
        seeded_db.commit()

        # Cumulative DataCompleteness and another run's items never leak in.
        _running_run(seeded_db, "no-evidence", ["gex_snapshots"])
        assert gov.calculate_run_completeness(seeded_db, "no-evidence").status == "UNKNOWN"

        gov.record_run_item(
            seeded_db, run_id="no-evidence", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
            expected_count=2, actual_count=1,
        )
        seeded_db.commit()
        result = gov.calculate_run_completeness(seeded_db, "no-evidence")
        assert result.status == "PARTIAL"
        assert (result.expected_count, result.actual_count, result.missing_count) == (2, 1, 1)

    def test_item_identity_and_finalized_evidence_immutability(self, seeded_db):
        gov.start_governed_run(
            seeded_db, run_id="item-run", pipeline="test",
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        identity = dict(
            run_id="item-run", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="NSE_FO|1",
        )
        gov.record_run_item(
            seeded_db, **identity, status="RUNNING", expected_count=1, actual_count=0,
        )
        gov.record_run_item(
            seeded_db, **identity, status="SUCCESS", expected_count=1, actual_count=1,
        )
        # Same instrument in a different pipeline is a separate identity row.
        gov.record_run_item(
            seeded_db, run_id="item-run", dataset_key="gex_snapshots",
            pipeline="other_pipeline", instrument_key="NSE_FO|1",
            status="SUCCESS", expected_count=1, actual_count=1,
        )
        seeded_db.commit()
        rows = _items(seeded_db, "item-run")
        assert len(rows) == 2
        original = next(r for r in rows if r.pipeline == "snapshots")
        assert original.status == "SUCCESS"
        assert original.actual_count == 1

        gov.finalize_ingestion_run(seeded_db, run_id="item-run", status="SUCCESS")
        seeded_db.commit()

        # Existing item identity and brand-new identities are both rejected.
        with pytest.raises(gov.RunEvidenceError, match="terminal run"):
            gov.record_run_item(
                seeded_db, **identity, status="FAILED", expected_count=1, actual_count=0,
                error_category="UNKNOWN", error_message="late overwrite attempt",
            )
        with pytest.raises(gov.RunEvidenceError, match="terminal run"):
            gov.record_run_item(
                seeded_db, run_id="item-run", dataset_key="gex_snapshots",
                pipeline="snapshots", instrument_key="NSE_FO|NEW",
                status="SUCCESS", expected_count=1, actual_count=1,
            )
        with pytest.raises(gov.RunEvidenceError, match="Unknown run_id"):
            gov.record_run_item(
                seeded_db, run_id="missing-run", dataset_key="gex_snapshots",
                pipeline="snapshots", instrument_key="NSE_FO|1",
                status="SUCCESS", expected_count=1, actual_count=1,
            )
        seeded_db.commit()
        seeded_db.refresh(original)
        assert original.status == "SUCCESS"
        assert original.actual_count == 1
        assert original.error_message is None
        assert len(_items(seeded_db, "item-run")) == 2

    def test_finalized_run_completeness_and_policy_snapshot_are_immutable(
        self, seeded_db,
    ):
        run, decision = gov.start_governed_run(
            seeded_db, run_id="immutable-run", pipeline="test",
            datasets=["gex_snapshots"], owner_id="owner-1",
        )
        assert decision.allowed is True
        gov.record_run_item(
            seeded_db, run_id="immutable-run", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        gov.finalize_ingestion_run(
            seeded_db, run_id="immutable-run", status="SUCCESS",
        )
        seeded_db.commit()
        seeded_db.refresh(run)
        snapshot = run.policy_snapshot
        assert run.completeness_status == "COMPLETE"
        assert (run.expected_count, run.actual_count, run.missing_count) == (1, 1, 0)

        # A second finalization is an idempotent no-op; terminal facts cannot
        # be changed, including completeness and the frozen policy snapshot.
        returned = gov.finalize_ingestion_run(
            seeded_db, run_id="immutable-run", status="FAILED",
            error_category="UNKNOWN", error_message="late overwrite",
        )
        seeded_db.commit()
        assert returned.run_id == run.run_id
        seeded_db.refresh(run)
        assert run.status == "SUCCESS"
        assert run.completeness_status == "COMPLETE"
        assert run.policy_snapshot == snapshot
        assert run.error_category is None
        assert run.error_message is None

        gov.force_fail_run(seeded_db, run.run_id, "late force fail")
        seeded_db.commit()
        seeded_db.refresh(run)
        assert run.status == "SUCCESS"
        assert run.completeness_status == "COMPLETE"
        assert run.policy_snapshot == snapshot
        assert run.error_message is None

        # A late denial attempt cannot rewrite terminal facts either.
        returned = gov.mark_run_blocked(seeded_db, run.run_id, ["late denial"])
        seeded_db.commit()
        seeded_db.refresh(run)
        assert returned.run_id == run.run_id
        assert run.status == "SUCCESS"
        assert run.completeness_status == "COMPLETE"
        assert run.policy_snapshot == snapshot
        assert run.error_category is None
        assert run.error_message is None

        with pytest.raises(gov.RunEvidenceError, match="Unknown run_id"):
            gov.finalize_ingestion_run(
                seeded_db, run_id="missing-run", status="SUCCESS",
            )

    def test_successive_runs_and_checkpoint_overwrite_preserve_earlier_evidence(
        self, seeded_db,
    ):
        _add_spec(seeded_db, "NSE_FO|63935|28-07-2026", "2026-07-28", 24500, "CE")
        client1 = _mock_client()
        orch1 = BackfillOrchestrator(seeded_db, client1)
        with authorized_pipeline_gate():
            asyncio.run(orch1.run_options(concurrency=1))

        first_manifest = [r for r in _runs(seeded_db) if r.pipeline == PIPELINE_OPTIONS][0]
        first_items = _items(seeded_db, first_manifest.run_id)
        assert len(first_items) == 1
        first_item_id = first_items[0].id
        first_status = first_items[0].status
        assert first_items[0].expected_count is None
        # Four observed provider candle rows across the contract's chunks.
        assert first_items[0].actual_count == 4
        assert first_items[0].missing_count is None

        client2 = _mock_client()
        orch2 = BackfillOrchestrator(seeded_db, client2, force=True)
        with authorized_pipeline_gate():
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
        with pytest.raises(gov.RunEvidenceError, match="terminal run"):
            gov.record_run_item(
                seeded_db, run_id=first_manifest.run_id,
                dataset_key="option_candles", pipeline=PIPELINE_OPTIONS,
                instrument_key="NSE_FO|63935|28-07-2026", status="FAILED",
                actual_count=0,
            )
        # Unknown expectations keep completeness UNKNOWN, never COMPLETE.
        assert gov.calculate_run_completeness(
            seeded_db, first_manifest.run_id,
        ).status == "UNKNOWN"
        assert len(_items(seeded_db, manifests[1].run_id)) == 1

    def test_evidence_and_finalization_recheck_terminal_status_despite_stale_identity_map(
        self, tmp_path,
    ):
        from app.governance_models import HistoricalIngestionRun

        engine = create_engine(
            f"sqlite:///{tmp_path / 'stale-identity.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=engine)
        Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        writer = Session()
        finalizer = Session()
        run_ids = ("stale-evidence", "stale-finalize")
        try:
            gov.seed_governance_catalog(finalizer)
            finalizer.commit()
            for run_id in run_ids:
                gov.create_ingestion_run(
                    finalizer, run_id=run_id, pipeline="test",
                    datasets=["nifty_candles"], owner_id="owner-1",
                )
                gov.mark_run_running(finalizer, run_id)
            finalizer.commit()

            cached = {
                r.run_id: r for r in writer.scalars(
                    select(HistoricalIngestionRun)
                ).all()
            }
            assert {r.status for r in cached.values()} == {"RUNNING"}

            for run_id in run_ids:
                gov.finalize_ingestion_run(
                    finalizer, run_id=run_id, status="FAILED",
                )
            finalizer.commit()

            with pytest.raises(gov.RunEvidenceError, match="terminal run"):
                gov.record_run_item(
                    writer, run_id="stale-evidence",
                    dataset_key="nifty_candles", pipeline="test",
                    instrument_key="k", status="FAILED",
                )
            # The locking read refreshed the stale identity-map instance.
            assert cached["stale-evidence"].status == "FAILED"

            late = gov.finalize_ingestion_run(
                writer, run_id="stale-finalize", status="SUCCESS",
            )
            assert late.status == "FAILED"
            writer.commit()

            fresh = Session()
            try:
                persisted = fresh.scalar(
                    select(HistoricalIngestionRun).where(
                        HistoricalIngestionRun.run_id == "stale-finalize"
                    )
                )
                assert persisted.status == "FAILED"
            finally:
                fresh.close()
        finally:
            writer.close()
            finalizer.close()
            engine.dispose()


# ---------------------------------------------------------------------------
# Orchestrator and daily pipeline integration
# ---------------------------------------------------------------------------

class TestOrchestratorGovernance:
    def test_run_all_creates_single_shared_manifest(self, seeded_db):
        client = _mock_client(expiries=[])
        orch = BackfillOrchestrator(seeded_db, client)
        with authorized_pipeline_gate():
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
        # Observation counts are present but expectations are unknown and not
        # every requested dataset has item evidence -> UNKNOWN, never COMPLETE.
        assert manifest.completeness_status == "UNKNOWN"
        assert manifest.expected_count is None
        assert result.metadata["governance_manifest_run_id"] == manifest.run_id
        items = _items(seeded_db, manifest.run_id)
        assert items
        assert all(item.dataset_key == "nifty_candles" for item in items)
        # One chunk observes existing rows from the repeated mock provider
        # response and is honestly marked SKIPPED with the verifiable row
        # count; skipped is never coverage.
        statuses = [item.status for item in items]
        assert statuses.count("SKIPPED") == 1
        assert all(s in ("SUCCESS", "SKIPPED") for s in statuses)
        assert all(item.expected_count is None for item in items)
        assert all(item.actual_count == 2 for item in items)
        assert all(item.missing_count is None for item in items)
        # Nested stage calls did not create their own manifests.
        assert all(r.pipeline == "backfill_all" for r in manifests)

    def test_direct_stage_creates_one_manifest_with_work_items(self, seeded_db):
        client = _mock_client(expiries=["2026-07-28", "2026-06-26"])
        orch = BackfillOrchestrator(seeded_db, client)
        with authorized_pipeline_gate():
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
        # Genuine observation counts: 1 provider contract per expiry, 1
        # persisted/processed contract spec per expiry.
        assert all(i.expected_count == 1 for i in items)
        assert all(i.actual_count == 1 for i in items)

    def test_mid_batch_contract_failure_records_partial_progress(self, seeded_db):
        client = _mock_client(expiries=["2026-07-28"])
        valid = client.get_contracts.return_value[0]
        invalid = dict(
            valid,
            instrument_key="NSE_FO|63936|28-07-2026",
            strike_price="bad",
        )
        client.get_contracts = AsyncMock(return_value=[valid, invalid])
        orch = BackfillOrchestrator(seeded_db, client)
        with authorized_pipeline_gate():
            result = asyncio.run(orch.run_contracts())

        assert result.status == "PARTIAL"
        assert result.rows_inserted == 1
        assert result.rows_fetched == 2
        seeded_db.expire_all()
        persisted = seeded_db.scalars(select(ContractSpec)).all()
        assert [c.instrument_key for c in persisted] == [
            "NSE_FO|63935|28-07-2026",
        ]
        manifest = _runs(seeded_db)[0]
        item = next(
            i for i in _items(seeded_db, manifest.run_id)
            if i.instrument_key == "2026-07-28"
        )
        assert item.status == "FAILED"
        assert item.expected_count == 2
        assert item.actual_count == 1
        assert item.missing_count == 1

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
        with authorized_pipeline_gate():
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
        # Unknown expectations never fabricate missing counts.
        assert manifest.completeness_status == "UNKNOWN"
        assert manifest.expected_count is None
        items = _items(seeded_db, manifest.run_id)
        blocked_items = [i for i in items if i.status == "BLOCKED"]
        pending_items = [i for i in items if i.status == "PENDING"]
        assert len(blocked_items) == 1
        assert blocked_items[0].error_category == "ENTITLEMENT_REQUIRED"
        assert blocked_items[0].actual_count == 0
        assert blocked_items[0].expected_count is None
        assert blocked_items[0].missing_count is None
        assert len(pending_items) == 1
        assert pending_items[0].expected_count is None
        assert pending_items[0].missing_count is None

    def test_unhandled_exception_does_not_strand_running_manifest(
        self, seeded_db, monkeypatch,
    ):
        async def boom(self, expiry=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(BackfillOrchestrator, "_run_contracts_impl", boom)
        orch = BackfillOrchestrator(seeded_db, _mock_client())
        with authorized_pipeline_gate():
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
        with authorized_pipeline_gate():
            result = asyncio.run(orch.run_contracts())

        assert result.status == "FAILED"
        assert any("finalization failed" in e.lower() for e in result.errors)
        manifest = _runs(seeded_db)[0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "FINALIZATION_FAILED"

    def test_failed_flush_finalization_recovers_manifest_in_fresh_session(
        self, seeded_db, monkeypatch,
    ):
        from app.governance_models import HistoricalIngestionRunItem

        def poison_finalize(db, *, run_id, status, **_kwargs):
            db.add(HistoricalIngestionRunItem(
                run_id=run_id, dataset_key="nifty_candles", pipeline="dup",
                instrument_key="k", status="SUCCESS",
            ))
            db.flush()
            db.add(HistoricalIngestionRunItem(
                run_id=run_id, dataset_key="nifty_candles", pipeline="dup",
                instrument_key="k", status="SUCCESS",
            ))
            db.flush()  # IntegrityError leaves the session pending rollback.

        monkeypatch.setattr(gov, "finalize_ingestion_run", poison_finalize)
        orch = BackfillOrchestrator(seeded_db, _mock_client(expiries=[]))
        with authorized_pipeline_gate():
            result = asyncio.run(orch.run_contracts())

        assert result.status == "FAILED"
        manifest_id = result.metadata["governance_manifest_run_id"]
        fresh = sessionmaker(bind=seeded_db.get_bind())()
        try:
            manifest = next(r for r in _runs(fresh) if r.run_id == manifest_id)
            assert manifest.status == "FAILED"
            assert manifest.error_category == "FINALIZATION_FAILED"
            assert manifest.completeness_status == "UNKNOWN"
            assert _items(fresh, manifest_id) == []
        finally:
            fresh.close()

    def test_run_evidence_rejection_is_not_swallowed(
        self, seeded_db, monkeypatch,
    ):
        def reject(*args, **kwargs):
            raise gov.RunEvidenceError(
                "Cannot write evidence for terminal run test-run"
            )

        monkeypatch.setattr(gov, "record_run_item", reject)
        orch = BackfillOrchestrator(seeded_db, _mock_client(expiries=[]))
        with authorized_pipeline_gate():
            with pytest.raises(gov.RunEvidenceError, match="terminal run"):
                asyncio.run(orch.run_nifty(
                    start_date=date(2026, 7, 1), end_date=date(2026, 7, 2),
                ))
        manifest = _runs(seeded_db)[0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "UNHANDLED_EXCEPTION"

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
        with authorized_pipeline_gate():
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
        from datetime import timedelta

        today = date.today()
        client = _mock_client(expiries=[
            (today + timedelta(days=7)).isoformat(),
            (today + timedelta(days=14)).isoformat(),
        ])
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),  # Monday
            skip_greeks=True, skip_gex=True,
        )
        with authorized_pipeline_gate():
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
        # Mixed stages are never summed: nifty/options have unknown
        # expectations and contracts has known expectations, so combined
        # completeness is UNKNOWN and top-level counts stay unset.
        assert manifest.completeness_status == "UNKNOWN"
        assert manifest.expected_count is None
        assert manifest.actual_count is None
        assert manifest.missing_count is None
        assert result.metadata["governance_manifest_run_id"] == manifest.run_id

        items = _items(seeded_db, manifest.run_id)
        by_dataset: dict[str, list] = {}
        for item in items:
            by_dataset.setdefault(item.dataset_key, []).append(item)
        assert set(by_dataset) == {"nifty_candles", "contract_specs", "option_candles"}
        assert all(i.status == "SUCCESS" for i in items)
        # Observation/data-record counts per dataset stage.
        assert len(by_dataset["nifty_candles"]) == 1
        assert by_dataset["nifty_candles"][0].expected_count is None
        assert by_dataset["nifty_candles"][0].actual_count == 2
        assert len(by_dataset["contract_specs"]) == 2
        assert all(i.expected_count == 1 and i.actual_count == 1
                   for i in by_dataset["contract_specs"])
        assert len(by_dataset["option_candles"]) == 1
        assert by_dataset["option_candles"][0].expected_count is None
        # Four observed provider candle rows across the contract's chunks.
        assert by_dataset["option_candles"][0].actual_count == 4

        # Stage breakdown never mixes counts across datasets.
        stage_data = json.loads(manifest.policy_snapshot)
        assert stage_data["requested_datasets"] == [
            "nifty_candles", "contract_specs", "option_candles",
        ]
        completeness = gov.calculate_run_completeness(seeded_db, manifest.run_id)
        stages = {s["dataset_key"]: s for s in completeness.stages}
        assert stages["nifty_candles"]["status"] == "UNKNOWN"
        assert stages["nifty_candles"]["expected_count"] is None
        assert stages["nifty_candles"]["actual_count"] == 2
        assert stages["contract_specs"]["status"] == "COMPLETE"
        assert stages["contract_specs"]["expected_count"] == 2
        assert stages["contract_specs"]["actual_count"] == 2
        assert stages["contract_specs"]["missing_count"] == 0
        assert stages["option_candles"]["status"] == "UNKNOWN"
        assert stages["option_candles"]["expected_count"] is None
        assert stages["option_candles"]["actual_count"] == 4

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
        with authorized_pipeline_gate():
            asyncio.run(pipeline.run())

        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "UNKNOWN"
        items = _items(seeded_db, manifest.run_id)
        assert {i.dataset_key for i in items} == {"option_greeks"}
        assert all(i.expected_count is None for i in items)
        assert all(i.missing_count is None for i in items)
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
        with authorized_pipeline_gate():
            result = asyncio.run(pipeline.run())

        assert result.status == "FAILED"
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "FINALIZATION_FAILED"

    def test_daily_contracts_mid_batch_failure_records_partial_progress(
        self, seeded_db,
    ):
        from datetime import timedelta

        today = date.today()
        client = _mock_client(expiries=[(today + timedelta(days=7)).isoformat()])
        valid = client.get_contracts.return_value[0]
        invalid = dict(
            valid,
            instrument_key="NSE_FO|63936|28-07-2026",
            strike_price="bad",
        )
        client.get_contracts = AsyncMock(return_value=[valid, invalid])
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_nifty=True, skip_options=True,
            skip_greeks=True, skip_gex=True,
        )
        with authorized_pipeline_gate():
            result = asyncio.run(pipeline.run())

        assert result.status == "PARTIAL"
        assert result.contracts_refreshed == 1
        seeded_db.expire_all()
        persisted = seeded_db.scalars(select(ContractSpec)).all()
        assert [c.instrument_key for c in persisted] == [
            "NSE_FO|63935|28-07-2026",
        ]
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        items = _items(seeded_db, manifest.run_id)
        assert len(items) == 1
        item = items[0]
        assert item.status == "FAILED"
        assert item.expected_count == 2
        assert item.actual_count == 1
        assert item.missing_count == 1

    def test_daily_failed_flush_finalization_recovers_manifest_in_fresh_session(
        self, seeded_db, monkeypatch,
    ):
        from app.governance_models import HistoricalIngestionRunItem

        def poison_finalize(db, *, run_id, status, **_kwargs):
            db.add(HistoricalIngestionRunItem(
                run_id=run_id, dataset_key="nifty_candles", pipeline="dup",
                instrument_key="k", status="SUCCESS",
            ))
            db.flush()
            db.add(HistoricalIngestionRunItem(
                run_id=run_id, dataset_key="nifty_candles", pipeline="dup",
                instrument_key="k", status="SUCCESS",
            ))
            db.flush()

        monkeypatch.setattr(gov, "finalize_ingestion_run", poison_finalize)
        pipeline = DailyIngestionPipeline(
            seeded_db, _mock_client(expiries=[]),
            target_date=date(2026, 8, 24),
            skip_greeks=True, skip_gex=True,
        )
        with authorized_pipeline_gate():
            result = asyncio.run(pipeline.run())

        assert result.status == "FAILED"
        manifest_id = result.metadata["governance_manifest_run_id"]
        fresh = sessionmaker(bind=seeded_db.get_bind())()
        try:
            manifest = next(r for r in _runs(fresh) if r.run_id == manifest_id)
            assert manifest.status == "FAILED"
            assert manifest.error_category == "FINALIZATION_FAILED"
            assert manifest.completeness_status == "UNKNOWN"
            # The poisoned flush rolled back; only genuine stage evidence remains.
            assert all(
                i.pipeline != "dup" for i in _items(fresh, manifest_id)
            )
        finally:
            fresh.close()

    def test_daily_evidence_rejection_is_not_swallowed(
        self, seeded_db, monkeypatch,
    ):
        def reject(*args, **kwargs):
            raise gov.RunEvidenceError(
                "Cannot write evidence for terminal run daily-test"
            )

        monkeypatch.setattr(gov, "record_run_item", reject)
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_contracts=True, skip_options=True,
            skip_greeks=True, skip_gex=True,
        )
        with authorized_pipeline_gate():
            with pytest.raises(gov.RunEvidenceError, match="terminal run"):
                asyncio.run(pipeline.run())
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][0]
        assert manifest.status == "FAILED"
        assert manifest.error_category == "UNHANDLED_EXCEPTION"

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
# Observation completeness semantics and read-path isolation
# ---------------------------------------------------------------------------

class TestObservationCompletenessAndReadIsolation:
    def test_empty_successful_provider_response_is_unknown(self, seeded_db):
        client = _mock_client()
        client.get_historical_candles = AsyncMock(return_value=[])
        orch = BackfillOrchestrator(seeded_db, client)
        with authorized_pipeline_gate():
            result = asyncio.run(orch.run_nifty(
                start_date=date(2026, 7, 1), end_date=date(2026, 7, 2),
            ))

        assert result.status == "SUCCESS"
        manifest = _runs(seeded_db)[0]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "UNKNOWN"
        assert manifest.expected_count is None
        items = _items(seeded_db, manifest.run_id)
        assert items
        assert all(i.status == "SUCCESS" for i in items)
        assert all(i.expected_count is None for i in items)
        assert all(i.actual_count == 0 for i in items)
        assert all(i.missing_count is None for i in items)

    def test_failed_unknown_expectation_does_not_fabricate_missing(
        self, seeded_db,
    ):
        _running_run(seeded_db, "failed-unknown", ["gex_snapshots"])
        item = gov.record_run_item(
            seeded_db, run_id="failed-unknown", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="FAILED",
            expected_count=None, actual_count=0,
            error_category="CLIENT_ERROR", error_message="boom",
        )
        seeded_db.commit()
        assert item.expected_count is None
        assert item.missing_count is None
        result = gov.calculate_run_completeness(seeded_db, "failed-unknown")
        assert result.status == "UNKNOWN"
        assert result.expected_count is None
        assert result.missing_count is None

        gov.finalize_ingestion_run(
            seeded_db, run_id="failed-unknown", status="FAILED",
        )
        seeded_db.commit()
        run = next(r for r in _runs(seeded_db) if r.run_id == "failed-unknown")
        assert run.status == "FAILED"
        assert run.completeness_status == "UNKNOWN"
        assert run.missing_count is None

    def test_known_expectations_distinguish_incomplete_partial_complete(
        self, seeded_db,
    ):
        _running_run(seeded_db, "known-exp", ["gex_snapshots"])
        identity = dict(
            run_id="known-exp", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1",
        )
        # Known expectation, zero observed records -> INCOMPLETE.
        gov.record_run_item(
            seeded_db, **identity, status="SUCCESS",
            expected_count=5, actual_count=0,
        )
        seeded_db.commit()
        r = gov.calculate_run_completeness(seeded_db, "known-exp")
        assert (r.status, r.expected_count, r.actual_count, r.missing_count) == (
            "INCOMPLETE", 5, 0, 5,
        )

        # Partial observations -> PARTIAL with honest missing count.
        gov.record_run_item(
            seeded_db, **identity, status="SUCCESS",
            expected_count=5, actual_count=3,
        )
        seeded_db.commit()
        r = gov.calculate_run_completeness(seeded_db, "known-exp")
        assert (r.status, r.expected_count, r.actual_count, r.missing_count) == (
            "PARTIAL", 5, 3, 2,
        )

        # Present records but non-SUCCESS status never counts as complete.
        gov.record_run_item(
            seeded_db, **identity, status="FAILED",
            expected_count=5, actual_count=5, error_category="UNKNOWN",
        )
        seeded_db.commit()
        r = gov.calculate_run_completeness(seeded_db, "known-exp")
        assert r.status == "PARTIAL"
        assert (r.expected_count, r.actual_count, r.missing_count) == (5, 5, 0)

        # All successful and fully present -> COMPLETE.
        gov.record_run_item(
            seeded_db, **identity, status="SUCCESS",
            expected_count=5, actual_count=5,
        )
        gov.finalize_ingestion_run(seeded_db, run_id="known-exp", status="SUCCESS")
        seeded_db.commit()
        run = next(r for r in _runs(seeded_db) if r.run_id == "known-exp")
        assert run.completeness_status == "COMPLETE"
        assert (run.expected_count, run.actual_count, run.missing_count) == (5, 5, 0)

    def test_skipped_item_and_existing_data_never_imply_coverage(
        self, seeded_db,
    ):
        # A SKIPPED marker with known expected/actual counts is not coverage.
        _running_run(seeded_db, "skip-direct", ["gex_snapshots"])
        gov.record_run_item(
            seeded_db, run_id="skip-direct", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SKIPPED",
            expected_count=1, actual_count=1,
        )
        seeded_db.commit()
        result = gov.calculate_run_completeness(seeded_db, "skip-direct")
        assert result.status == "PARTIAL"  # never COMPLETE for a skipped item

        # Pipeline existing-data skip reports the verifiable database record
        # count, not a hardcoded success count.
        for minute in (15, 18, 21):
            seeded_db.add(NiftyCandle(
                symbol="NIFTY", interval="3min",
                open_time=datetime(2026, 8, 24, 9, minute),
                open=25000.0, high=25010.0, low=24990.0,
                close=25005.0, volume=1000.0,
            ))
        seeded_db.commit()
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_contracts=True, skip_options=True,
            skip_greeks=True, skip_gex=True,
        )
        with authorized_pipeline_gate():
            daily_result = asyncio.run(pipeline.run())
        assert daily_result.status == "SUCCESS"
        client.get_historical_candles.assert_not_called()
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][-1]
        assert manifest.completeness_status == "UNKNOWN"
        items = _items(seeded_db, manifest.run_id)
        assert len(items) == 1
        assert items[0].status == "SKIPPED"
        assert items[0].expected_count is None
        assert items[0].actual_count == 3
        assert items[0].missing_count is None

    def test_stages_do_not_mix_counts_and_missing_stage_is_unknown(
        self, seeded_db,
    ):
        _running_run(
            seeded_db, "stage-mix", ["gex_snapshots", "option_candles"],
        )
        gov.record_run_item(
            seeded_db, run_id="stage-mix", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
            expected_count=2, actual_count=2,
        )
        gov.record_run_item(
            seeded_db, run_id="stage-mix", dataset_key="option_candles",
            pipeline="options", instrument_key="k2", status="SUCCESS",
            expected_count=3, actual_count=3,
        )
        seeded_db.commit()
        result = gov.calculate_run_completeness(seeded_db, "stage-mix")
        assert result.status == "COMPLETE"
        # Top-level counts stay unset instead of summing across stages.
        assert (result.expected_count, result.actual_count, result.missing_count) == (
            None, None, None,
        )
        stages = {s["dataset_key"]: s for s in result.stages}
        assert stages["gex_snapshots"]["actual_count"] == 2
        assert stages["gex_snapshots"]["expected_count"] == 2
        assert stages["option_candles"]["actual_count"] == 3
        assert stages["option_candles"]["expected_count"] == 3

        # Requested dataset with no item evidence makes the overall result
        # UNKNOWN even when another stage is complete.
        _running_run(
            seeded_db, "stage-missing", ["gex_snapshots", "option_candles"],
        )
        gov.record_run_item(
            seeded_db, run_id="stage-missing", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
            expected_count=2, actual_count=2,
        )
        seeded_db.commit()
        missing = gov.calculate_run_completeness(seeded_db, "stage-missing")
        assert missing.status == "UNKNOWN"
        assert any(
            s["dataset_key"] == "gex_snapshots" and s["status"] == "COMPLETE"
            for s in missing.stages
        )

        # Evidence from another run is ignored.
        _running_run(seeded_db, "stage-other", ["gex_snapshots"])
        assert gov.calculate_run_completeness(seeded_db, "stage-other").status == "UNKNOWN"

    def test_derived_greeks_and_gex_counts_do_not_imply_raw_completeness(
        self, seeded_db,
    ):
        _running_run(
            seeded_db, "derived-direct", ["option_greeks", "historical_gex"],
        )
        gov.record_run_item(
            seeded_db, run_id="derived-direct", dataset_key="option_greeks",
            pipeline="daily_greeks", instrument_key="batch", status="SUCCESS",
            expected_count=None, actual_count=25,
        )
        gov.record_run_item(
            seeded_db, run_id="derived-direct", dataset_key="historical_gex",
            pipeline="daily_gex", instrument_key="batch", status="SUCCESS",
            expected_count=None, actual_count=10,
        )
        seeded_db.commit()
        result = gov.calculate_run_completeness(seeded_db, "derived-direct")
        assert result.status == "UNKNOWN"
        assert result.expected_count is None
        stages = {s["dataset_key"]: s for s in result.stages}
        assert stages["option_greeks"]["actual_count"] == 25
        assert stages["option_greeks"]["status"] == "UNKNOWN"
        assert stages["historical_gex"]["actual_count"] == 10
        assert stages["historical_gex"]["status"] == "UNKNOWN"

        # Pipeline GEX stage records derived counts without fabricating raw
        # source expectations or completeness.
        client = _mock_client()
        pipeline = DailyIngestionPipeline(
            seeded_db, client, target_date=date(2026, 8, 24),
            skip_nifty=True, skip_contracts=True, skip_options=True,
            skip_greeks=True, skip_gex=False,
        )
        with authorized_pipeline_gate():
            daily_result = asyncio.run(pipeline.run())
        assert daily_result.status == "SUCCESS"
        manifest = [
            r for r in _runs(seeded_db) if r.pipeline == "daily_ingestion"
        ][-1]
        assert manifest.status == "SUCCESS"
        assert manifest.completeness_status == "UNKNOWN"
        items = _items(seeded_db, manifest.run_id)
        assert len(items) == 1
        assert items[0].dataset_key == "historical_gex"
        assert items[0].expected_count is None
        assert items[0].missing_count is None

    def test_blocked_status_is_independent_of_completeness(self, seeded_db):
        _running_run(seeded_db, "blocked-complete", ["gex_snapshots"])
        gov.record_run_item(
            seeded_db, run_id="blocked-complete", dataset_key="gex_snapshots",
            pipeline="snapshots", instrument_key="k1", status="SUCCESS",
            expected_count=1, actual_count=1,
        )
        gov.finalize_ingestion_run(
            seeded_db, run_id="blocked-complete", status="BLOCKED",
            error_category="BLOCKED",
        )
        seeded_db.commit()
        run = next(
            r for r in _runs(seeded_db) if r.run_id == "blocked-complete"
        )
        assert run.status == "BLOCKED"
        assert run.completeness_status == "COMPLETE"
        assert (run.expected_count, run.actual_count, run.missing_count) == (1, 1, 0)

    def _client_for(self, db, session_id):
        from fastapi.testclient import TestClient
        from app.db import get_db
        from app.main import app

        app.dependency_overrides[get_db] = lambda: db
        client = TestClient(app)
        return app, client, {"X-Session-Id": session_id}

    def test_candle_routes_fail_closed_for_authenticated_users(self, seeded_db):
        from uuid import uuid4

        seeded_db.add(NiftyCandle(
            symbol="NIFTY", interval="3min",
            open_time=datetime(2026, 8, 24, 9, 15),
            open=25500.0, high=25520.0, low=25480.0,
            close=25510.0, volume=15000.0,
        ))
        seeded_db.commit()
        session_id, _ = create_test_identity(
            seeded_db, f"tok-candle-{uuid4().hex}",
        )
        seeded_db.commit()
        app, client, headers = self._client_for(seeded_db, session_id)
        try:
            for path in ("/candles", "/candles/count", "/candles/coverage"):
                resp = client.get(path, headers=headers)
                assert resp.status_code == 403, path
                assert "governance" in resp.text.lower()
                # No private-origin/global data leaks in the error response.
                assert "25500" not in resp.text
                payload = resp.json()
                assert "candles" not in payload
                assert "count" not in payload
        finally:
            app.dependency_overrides.clear()

    def test_historical_gex_routes_fail_closed_for_authenticated_users(
        self, seeded_db,
    ):
        from uuid import uuid4

        session_id, _ = create_test_identity(
            seeded_db, f"tok-hgex-route-{uuid4().hex}",
        )
        seeded_db.commit()
        app, client, headers = self._client_for(seeded_db, session_id)
        endpoints = (
            "/gex/history", "/gex/regime", "/gex/flip", "/gex/walls",
            "/gex/analytics", "/gex/stats", "/gex/research",
            "/gex/data-quality",
        )
        try:
            for endpoint in endpoints:
                resp = client.get(endpoint, headers=headers)
                assert resp.status_code == 403, endpoint
                assert "governance" in resp.text.lower()
        finally:
            app.dependency_overrides.clear()

    def test_route_read_gate_denies_when_catalog_is_missing(self, db):
        from uuid import uuid4

        session_id, _ = create_test_identity(
            db, f"tok-no-catalog-{uuid4().hex}",
        )
        db.commit()
        app, client, headers = self._client_for(db, session_id)
        try:
            for path in ("/candles", "/gex/history"):
                resp = client.get(path, headers=headers)
                assert resp.status_code == 403, path
                assert "governance" in resp.text.lower()
        finally:
            app.dependency_overrides.clear()

    def test_gex_snapshot_routes_isolate_owners(self, seeded_db):
        from uuid import uuid4

        sid_a, _ = create_test_identity(
            seeded_db, f"tok-snap-a-{uuid4().hex}",
        )
        sid_b, _ = create_test_identity(
            seeded_db, f"tok-snap-b-{uuid4().hex}",
        )
        seeded_db.commit()
        app, client, _ = self._client_for(seeded_db, sid_a)
        headers_a = {"X-Session-Id": sid_a}
        headers_b = {"X-Session-Id": sid_b}
        body = {
            "symbol": "NIFTY",
            "expiry": "2026-08-28",
            "spot": 25000.0,
            "methodology": "GEX_STANDARD_V1",
            "signConvention": "NAIVE_DEALER_CONVENTION",
            "callGex": 100.0,
            "putGex": -50.0,
            "netGex": 50.0,
            "availabilityStatus": "available",
            "validStrikeCount": 1,
            "totalStrikeCount": 1,
            "capturedAt": datetime.now(timezone.utc).isoformat(),
        }
        try:
            resp = client.post("/gex/snapshots", headers=headers_a, json=body)
            assert resp.status_code == 200, resp.text
            assert resp.json()["ok"] is True

            own = client.get(
                "/gex/snapshots", headers=headers_a,
                params={"symbol": "NIFTY"},
            )
            assert own.status_code == 200
            assert own.json()["count"] == 1

            other = client.get(
                "/gex/snapshots", headers=headers_b,
                params={"symbol": "NIFTY"},
            )
            assert other.status_code == 200
            assert other.json()["count"] == 0
            assert other.json()["snapshots"] == []

            other_count = client.get(
                "/gex/snapshots/count", headers=headers_b,
                params={"symbol": "NIFTY"},
            )
            assert other_count.status_code == 200
            assert other_count.json()["count"] == 0

            other_latest = client.get(
                "/gex/snapshots/latest", headers=headers_b,
                params={"symbol": "NIFTY"},
            )
            assert other_latest.status_code == 200
            assert other_latest.json() is None
        finally:
            app.dependency_overrides.clear()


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
        # Single unique mechanism per identity, matching ORM unique indexes.
        gov_unique = {
            u["name"] for u in inspector.get_unique_constraints(
                "historical_dataset_governance"
            )
        }
        assert "uq_historical_dataset_governance_key" not in gov_unique
        run_unique = {
            u["name"] for u in inspector.get_unique_constraints(
                "historical_ingestion_runs"
            )
        }
        assert "uq_historical_ingestion_runs_run_id" not in run_unique
        pipeline_col = next(
            c for c in inspector.get_columns("historical_ingestion_run_items")
            if c["name"] == "pipeline"
        )
        assert pipeline_col["type"].length == 64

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


def test_governance_tables_constant_matches_model_tablenames():
    from app import db as app_db
    from app.governance_models import (
        HistoricalDatasetGovernance,
        HistoricalIngestionRun,
        HistoricalIngestionRunItem,
    )

    expected = frozenset({
        HistoricalDatasetGovernance.__tablename__,
        HistoricalIngestionRun.__tablename__,
        HistoricalIngestionRunItem.__tablename__,
    })
    assert app_db.GOVERNANCE_TABLES == expected
    assert GOVERNANCE_TABLES == expected


def test_alembic_downgrade_refuses_with_governance_data_and_requires_opt_in(
    tmp_path, monkeypatch,
):
    from alembic import command

    monkeypatch.delenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", raising=False)
    _, url = _sqlite_url(tmp_path)
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")

    with pytest.raises(RuntimeError, match="Refusing destructive governance downgrade"):
        command.downgrade(cfg, "b2c3d4e5f6a7")

    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        tables = set(inspect(engine).get_table_names())
        for table in GOVERNANCE_TABLES:
            assert table in tables
        with engine.connect() as conn:
            assert conn.execute(text(
                "SELECT COUNT(*) FROM historical_dataset_governance"
            )).scalar_one() == 7
            assert conn.execute(text(
                "SELECT version_num FROM alembic_version"
            )).scalar_one() == "c3d4e5f6a7b8"
    finally:
        engine.dispose()

    monkeypatch.setenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", "1")
    command.downgrade(cfg, "b2c3d4e5f6a7")
    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        tables = set(inspect(engine).get_table_names())
        assert GOVERNANCE_TABLES.isdisjoint(tables)
        with engine.connect() as conn:
            assert conn.execute(text(
                "SELECT version_num FROM alembic_version"
            )).scalar_one() == "b2c3d4e5f6a7"
    finally:
        engine.dispose()

    monkeypatch.delenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", raising=False)
    command.upgrade(cfg, "head")
    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        with engine.connect() as conn:
            assert conn.execute(text(
                "SELECT COUNT(*) FROM historical_dataset_governance"
            )).scalar_one() == 7
    finally:
        engine.dispose()


def test_alembic_downgrade_allows_empty_governance_tables_without_opt_in(
    tmp_path, monkeypatch,
):
    from alembic import command

    monkeypatch.delenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", raising=False)
    _, url = _sqlite_url(tmp_path)
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")
    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM historical_dataset_governance"))
    finally:
        engine.dispose()

    command.downgrade(cfg, "b2c3d4e5f6a7")
    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        assert GOVERNANCE_TABLES.isdisjoint(set(inspect(engine).get_table_names()))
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
def test_alembic_governance_migration_on_postgresql_16(monkeypatch):
    """Disposable PostgreSQL 16 rehearsal (never hosted Neon).

    CI provides a local postgres:16 service via GOVERNANCE_POSTGRES_URL.
    The database must be disposable: the test upgrades, verifies seed rows,
    proves the default downgrade fails closed while preserving schema/data,
    then opts in to a destructive downgrade and re-upgrades.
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

    monkeypatch.delenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", raising=False)
    with pytest.raises(RuntimeError, match="Refusing destructive governance downgrade"):
        command.downgrade(cfg, "b2c3d4e5f6a7")
    engine = create_engine(url)
    try:
        assert not GOVERNANCE_TABLES.isdisjoint(set(inspect(engine).get_table_names()))
        with engine.connect() as conn:
            assert conn.execute(text(
                "SELECT COUNT(*) FROM historical_dataset_governance"
            )).scalar_one() == 7
            assert conn.execute(text(
                "SELECT version_num FROM alembic_version"
            )).scalar_one() == "c3d4e5f6a7b8"
    finally:
        engine.dispose()

    monkeypatch.setenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", "1")
    command.downgrade(cfg, "b2c3d4e5f6a7")
    monkeypatch.delenv("GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE", raising=False)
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


@pytest.mark.skipif(
    not os.environ.get("GOVERNANCE_POSTGRES_URL"),
    reason="PostgreSQL 16 rehearsal URL not configured",
)
def test_postgresql_16_terminal_finalization_serializes_evidence_write():
    """Finalization row lock blocks a concurrent evidence write on PG16.

    Disposable PostgreSQL 16 rehearsal only (never hosted Neon).  The
    finalizer holds SELECT ... FOR UPDATE on the run row; a concurrent writer
    must wait, then observe the terminal status and fail with RunEvidenceError
    instead of inserting or mutating item evidence.
    """
    import threading
    import time as _time

    from alembic import command
    from sqlalchemy import delete
    from sqlalchemy.orm import sessionmaker as _sessionmaker

    from app.governance_models import (
        HistoricalIngestionRun,
        HistoricalIngestionRunItem,
    )

    url = os.environ["GOVERNANCE_POSTGRES_URL"]
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    Session = _sessionmaker(bind=engine, autocommit=False, autoflush=False)
    run_id = f"pg16-race-{os.getpid()}-{int(_time.time() * 1000)}"
    outcome: dict[str, str] = {}
    writer_ready = threading.Event()
    thread = None
    try:
        setup = Session()
        try:
            gov.seed_governance_catalog(setup)
            gov.approve_catalog_for_private_tests(setup)
            gov.create_ingestion_run(
                setup, run_id=run_id, pipeline="pg16_race",
                datasets=["gex_snapshots"], owner_id="owner-pg",
            )
            gov.mark_run_running(setup, run_id)
            setup.commit()
        finally:
            setup.close()

        finalizer = Session()
        try:
            gov.finalize_ingestion_run(finalizer, run_id=run_id, status="SUCCESS")
            finalizer.flush()  # holds SELECT ... FOR UPDATE on the run row

            def do_write():
                writer = Session()
                try:
                    writer_ready.set()
                    gov.record_run_item(
                        writer, run_id=run_id, dataset_key="gex_snapshots",
                        pipeline="pg16_race", instrument_key="k1",
                        status="SUCCESS", expected_count=1, actual_count=1,
                    )
                    writer.commit()
                    outcome["write"] = "accepted"
                except gov.RunEvidenceError as exc:
                    writer.rollback()
                    outcome["write"] = "rejected"
                    outcome["error"] = str(exc)
                except Exception as exc:  # pragma: no cover - diagnostic
                    writer.rollback()
                    outcome["write"] = f"unexpected:{type(exc).__name__}"
                finally:
                    writer.close()

            thread = threading.Thread(target=do_write)
            thread.start()
            assert writer_ready.wait(timeout=5)
            _time.sleep(0.5)
            assert outcome == {}, f"writer was not blocked by row lock: {outcome}"
            finalizer.commit()
        finally:
            finalizer.close()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert outcome.get("write") == "rejected"
        assert "terminal run" in outcome.get("error", "")

        check = Session()
        try:
            run = check.scalar(
                select(HistoricalIngestionRun).where(
                    HistoricalIngestionRun.run_id == run_id
                )
            )
            items = check.scalars(
                select(HistoricalIngestionRunItem).where(
                    HistoricalIngestionRunItem.run_id == run_id
                )
            ).all()
            assert run is not None
            assert run.status == "SUCCESS"
            assert run.completeness_status == "UNKNOWN"
            assert items == []
        finally:
            check.close()
    finally:
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        cleanup = Session()
        try:
            cleanup.execute(delete(HistoricalIngestionRunItem).where(
                HistoricalIngestionRunItem.run_id == run_id
            ))
            cleanup.execute(delete(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == run_id
            ))
            cleanup.commit()
        except Exception:  # pragma: no cover - best-effort cleanup
            cleanup.rollback()
        finally:
            cleanup.close()
        engine.dispose()


def _postgres_gex_row(*, owner_id, captured_at, net_gex, symbol="NIFTY"):
    """Build one real GexSnapshot row for disposable PostgreSQL 16 tests."""
    return GexSnapshot(
        owner_id=owner_id,
        symbol=symbol,
        expiry="2026-08-28",
        spot=25000.0,
        methodology="GEX_STANDARD_V1",
        sign_convention="NAIVE_DEALER_CONVENTION",
        availability_status="available",
        valid_strike_count=0,
        total_strike_count=0,
        captured_at=captured_at,
        net_gex=net_gex,
        strike_data="[]",
        expiry_data="[]",
        methodology_metadata="{}",
    )


def _postgres_gex_rows(session, owners, legacy_symbol):
    """Load only the rows created for one disposable PG16 test."""
    return session.scalars(
        select(GexSnapshot).where(
            or_(
                GexSnapshot.owner_id.in_(list(owners)),
                and_(
                    GexSnapshot.owner_id.is_(None),
                    GexSnapshot.symbol == legacy_symbol,
                ),
            ),
        ),
    ).all()


def _cleanup_postgres_gex_rows(session_factory, owners, legacy_symbol):
    """Remove rows created for one disposable PG16 test."""
    cleanup = session_factory()
    try:
        cleanup.execute(
            delete(GexSnapshot).where(
                GexSnapshot.owner_id.in_(list(owners)),
            ),
        )
        cleanup.execute(
            delete(GexSnapshot).where(
                GexSnapshot.owner_id.is_(None),
                GexSnapshot.symbol == legacy_symbol,
            ),
        )
        cleanup.commit()
    except Exception:  # pragma: no cover - best-effort cleanup
        cleanup.rollback()
    finally:
        cleanup.close()


@contextmanager
def _postgres_gex_work_session(prefix):
    """Prepare an isolated disposable PG16 fixture and clean it up afterward."""
    from alembic import command
    from sqlalchemy.orm import sessionmaker as _sessionmaker

    url = os.environ["GOVERNANCE_POSTGRES_URL"]
    command.upgrade(_alembic_config(url), "head")
    engine = create_engine(url)
    Session = _sessionmaker(bind=engine, autocommit=False, autoflush=False)
    tag = f"{prefix}-{os.urandom(4).hex()}"
    owners = (f"{tag}-a", f"{tag}-b")
    legacy_symbol = f"LEG{os.urandom(4).hex().upper()}"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old = now - timedelta(days=200)
    recent = now - timedelta(days=10)
    work = None
    try:
        setup = Session()
        try:
            setup.add_all([
                _postgres_gex_row(
                    owner_id=owners[0], captured_at=old, net_gex=1.0,
                ),
                _postgres_gex_row(
                    owner_id=owners[0], captured_at=recent, net_gex=2.0,
                ),
                _postgres_gex_row(
                    owner_id=owners[1], captured_at=old, net_gex=3.0,
                ),
                _postgres_gex_row(
                    owner_id=owners[1], captured_at=recent, net_gex=4.0,
                ),
                _postgres_gex_row(
                    owner_id=None, captured_at=old, net_gex=5.0,
                    symbol=legacy_symbol,
                ),
            ])
            setup.commit()
        finally:
            setup.close()
        work = Session()
        yield work, owners, legacy_symbol
    finally:
        if work is not None:
            work.close()
        _cleanup_postgres_gex_rows(Session, owners, legacy_symbol)
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("GOVERNANCE_POSTGRES_URL"),
    reason="PostgreSQL 16 rehearsal URL not configured",
)
def test_postgresql_16_prune_gex_snapshots_isolates_owners():
    """Real disposable PG16 cleanup must not cross owners or delete legacy rows."""
    with _postgres_gex_work_session("pg16-prune") as (work, owners, legacy_symbol):
        owner_a, owner_b = owners
        deleted = gex_history.prune_gex_snapshots(
            work, retention_days=90, owner_id=owner_a,
        )
        assert deleted == 1
        rows = _postgres_gex_rows(work, owners, legacy_symbol)
        assert sorted(row.net_gex for row in rows) == [2.0, 3.0, 4.0, 5.0]
        assert sum(row.owner_id == owner_a for row in rows) == 1
        assert sum(row.owner_id == owner_b for row in rows) == 2
        legacy_rows = [row for row in rows if row.owner_id is None]
        assert len(legacy_rows) == 1
        assert legacy_rows[0].net_gex == 5.0
        assert legacy_rows[0].symbol == legacy_symbol

        # Owner B cleanup must also leave the ownerless legacy row intact.
        work.expire_all()
        deleted_b = gex_history.prune_gex_snapshots(
            work, retention_days=90, owner_id=owner_b,
        )
        assert deleted_b == 1
        work.expire_all()
        remaining = _postgres_gex_rows(work, owners, legacy_symbol)
        assert sorted(row.net_gex for row in remaining) == [2.0, 4.0, 5.0]
        assert [
            row.owner_id for row in remaining if row.owner_id is None
        ] == [None]


@pytest.mark.skipif(
    not os.environ.get("GOVERNANCE_POSTGRES_URL"),
    reason="PostgreSQL 16 rehearsal URL not configured",
)
def test_postgresql_16_retention_wrapper_owner_isolation_and_pass_through(
    monkeypatch,
):
    """PG16 wrapper rejects blank owners and forwards the exact owner to pruning."""
    from app.services.gex_capture import get_retention_days, run_retention_cleanup

    calls = []
    real_prune = gex_history.prune_gex_snapshots

    def recording_prune(session, retention_days=90, *, owner_id):
        calls.append((session, retention_days, owner_id))
        return real_prune(
            session, retention_days=retention_days, owner_id=owner_id,
        )

    with _postgres_gex_work_session("pg16-wrapper") as (
        work, owners, legacy_symbol,
    ):
        owner_a, owner_b = owners
        for invalid_owner in (None, "", "   "):
            with pytest.raises(ValueError, match="owner_id is required"):
                run_retention_cleanup(work, owner_id=invalid_owner)
        assert calls == []
        untouched = _postgres_gex_rows(work, owners, legacy_symbol)
        assert sorted(row.net_gex for row in untouched) == [
            1.0, 2.0, 3.0, 4.0, 5.0,
        ]

        monkeypatch.setattr(
            "app.services.gex_capture.prune_gex_snapshots",
            recording_prune,
        )
        work.expire_all()
        deleted = run_retention_cleanup(work, owner_id=owner_a)
        assert deleted == 1
        assert calls == [(work, get_retention_days(), owner_a)]
        work.expire_all()
        remaining = _postgres_gex_rows(work, owners, legacy_symbol)
        assert sorted(row.net_gex for row in remaining) == [2.0, 3.0, 4.0, 5.0]
        assert sum(row.owner_id == owner_a for row in remaining) == 1
        assert sum(row.owner_id == owner_b for row in remaining) == 2
        assert [
            row.net_gex for row in remaining if row.owner_id is None
        ] == [5.0]
