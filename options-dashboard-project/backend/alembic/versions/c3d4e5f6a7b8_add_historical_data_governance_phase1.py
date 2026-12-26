"""Add historical-data governance catalog and run evidence tables.

Phase 1, Issue #114. Seeded rows are deliberately fail-closed:
license/entitlement are REVIEW_REQUIRED, permitted purposes are empty,
redistribution is PROHIBITED and collection is disabled.

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-25 18:00:00.000000
"""

import json
import os
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

DESTRUCTIVE_DOWNGRADE_ENV = "GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE"


revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def upgrade() -> None:
    op.create_table(
        "historical_dataset_governance",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dataset_key", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(160), nullable=False),
        sa.Column("source_provider", sa.String(64), nullable=False),
        sa.Column("source_dataset", sa.String(128), nullable=False),
        sa.Column("dataset_class", sa.String(16), nullable=False),
        sa.Column("ownership_scope", sa.String(32), nullable=False),
        sa.Column("ownership_enforced", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("license_status", sa.String(32), nullable=False),
        sa.Column("entitlement_required", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("entitlement_status", sa.String(32), nullable=False),
        sa.Column("permitted_purposes", sa.Text(), nullable=False),
        sa.Column("redistribution_status", sa.String(32), nullable=False),
        sa.Column("depends_on", sa.Text(), nullable=False),
        sa.Column("collection_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("retention_policy", sa.String(32), nullable=False),
        sa.Column("retention_days", sa.Integer(), nullable=True),
        sa.Column("policy_version", sa.String(64), nullable=False),
        sa.Column("provenance_metadata", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_historical_dataset_governance_dataset_key",
        "historical_dataset_governance",
        ["dataset_key"],
        unique=True,
    )

    op.create_table(
        "historical_ingestion_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("pipeline", sa.String(64), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("owner_id", sa.String(128), nullable=True),
        sa.Column("requested_datasets", sa.Text(), nullable=False),
        sa.Column("policy_snapshot", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("completeness_status", sa.String(16), nullable=False),
        sa.Column("expected_count", sa.Integer(), nullable=True),
        sa.Column("actual_count", sa.Integer(), nullable=True),
        sa.Column("missing_count", sa.Integer(), nullable=True),
        sa.Column("error_category", sa.String(32), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_historical_ingestion_runs_run_id",
        "historical_ingestion_runs", ["run_id"], unique=True,
    )
    op.create_index(
        "ix_historical_ingestion_runs_owner_id",
        "historical_ingestion_runs", ["owner_id"],
    )
    op.create_index(
        "ix_historical_ingestion_runs_status",
        "historical_ingestion_runs", ["status"],
    )

    op.create_table(
        "historical_ingestion_run_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("dataset_key", sa.String(64), nullable=False),
        sa.Column("pipeline", sa.String(64), nullable=False),
        sa.Column("instrument_key", sa.String(128), nullable=False),
        sa.Column("expected_count", sa.Integer(), nullable=True),
        sa.Column("actual_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missing_count", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_category", sa.String(32), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "run_id", "dataset_key", "pipeline", "instrument_key",
            name="uq_historical_run_item_identity",
        ),
    )
    op.create_index(
        "ix_historical_ingestion_run_items_run_id",
        "historical_ingestion_run_items", ["run_id"],
    )
    op.create_index(
        "ix_historical_ingestion_run_items_dataset_key",
        "historical_ingestion_run_items", ["dataset_key"],
    )

    now = _utcnow()
    table = sa.table(
        "historical_dataset_governance",
        sa.column("dataset_key", sa.String),
        sa.column("display_name", sa.String),
        sa.column("source_provider", sa.String),
        sa.column("source_dataset", sa.String),
        sa.column("dataset_class", sa.String),
        sa.column("ownership_scope", sa.String),
        sa.column("ownership_enforced", sa.Boolean),
        sa.column("license_status", sa.String),
        sa.column("entitlement_required", sa.Boolean),
        sa.column("entitlement_status", sa.String),
        sa.column("permitted_purposes", sa.Text),
        sa.column("redistribution_status", sa.String),
        sa.column("depends_on", sa.Text),
        sa.column("collection_enabled", sa.Boolean),
        sa.column("retention_policy", sa.String),
        sa.column("retention_days", sa.Integer),
        sa.column("policy_version", sa.String),
        sa.column("provenance_metadata", sa.Text),
        sa.column("created_at", sa.DateTime),
        sa.column("updated_at", sa.DateTime),
    )

    def row(key, name, source_dataset, dataset_class, ownership_scope,
            ownership_enforced, depends_on, retention_days=None):
        return {
            "dataset_key": key,
            "display_name": name,
            "source_provider": "upstox",
            "source_dataset": source_dataset,
            "dataset_class": dataset_class,
            "ownership_scope": ownership_scope,
            "ownership_enforced": ownership_enforced,
            "license_status": "REVIEW_REQUIRED",
            "entitlement_required": True,
            "entitlement_status": "REVIEW_REQUIRED",
            "permitted_purposes": json.dumps([]),
            "redistribution_status": "PROHIBITED",
            "depends_on": json.dumps(depends_on),
            "collection_enabled": False,
            "retention_policy": "KEEP",
            "retention_days": retention_days,
            "policy_version": "1",
            "provenance_metadata": json.dumps({"seeded_by": "issue114_phase1"}),
            "created_at": now,
            "updated_at": now,
        }

    op.bulk_insert(table, [
        row("contract_specs", "Contract specifications", "contract_metadata",
            "reference", "PRIVATE_PERSONAL", False, []),
        row("nifty_candles", "NIFTY index candles", "index_candles",
            "raw", "PRIVATE_PERSONAL", False, []),
        row("option_candles", "Option candles", "option_candles",
            "raw", "PRIVATE_PERSONAL", False, ["contract_specs"]),
        row("option_greeks", "Reconstructed option Greeks", "derived_option_greeks",
            "derived", "PRIVATE_PERSONAL", False,
            ["option_candles", "nifty_candles", "contract_specs"]),
        row("historical_gex", "Reconstructed historical GEX", "derived_historical_gex",
            "derived", "OWNER_REQUIRED", False,
            ["option_greeks", "option_candles", "nifty_candles"]),
        row("iv_observations", "Implied volatility observations", "derived_iv_observations",
            "derived", "PRIVATE_PERSONAL", False,
            ["option_candles", "nifty_candles"]),
        row("gex_snapshots", "Captured GEX snapshots", "captured_gex_snapshots",
            "operational", "OWNER_REQUIRED", True, [], 90),
    ])


def _destructive_downgrade_allowed() -> bool:
    return os.environ.get(DESTRUCTIVE_DOWNGRADE_ENV, "").strip().lower() in {
        "1", "true", "yes",
    }


def _governance_row_count(bind) -> int:
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    total = 0
    for table_name in (
        "historical_dataset_governance",
        "historical_ingestion_runs",
        "historical_ingestion_run_items",
    ):
        if table_name in existing:
            total += int(
                bind.execute(
                    sa.text(f'SELECT COUNT(*) FROM "{table_name}"')
                ).scalar_one()
            )
    return total


def downgrade() -> None:
    """Drop governance tables unless explicitly approved for disposable data.

    Governance rows are the rights catalog and acquisition evidence ledger.
    A blind downgrade destroys them, so fail closed by default whenever any
    governance data exists. Approved disposable/test contexts may opt in by
    setting ``GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE=1``.
    """
    bind = op.get_bind()
    existing_rows = _governance_row_count(bind)
    if existing_rows and not _destructive_downgrade_allowed():
        raise RuntimeError(
            "Refusing destructive governance downgrade: "
            f"{existing_rows} governance row(s) exist across the catalog and "
            "run-evidence tables. Archive the data in an approved context or "
            f"set {DESTRUCTIVE_DOWNGRADE_ENV}=1 only for an approved "
            "disposable database."
        )
    op.drop_index("ix_historical_ingestion_run_items_dataset_key", table_name="historical_ingestion_run_items")
    op.drop_index("ix_historical_ingestion_run_items_run_id", table_name="historical_ingestion_run_items")
    op.drop_table("historical_ingestion_run_items")
    op.drop_index("ix_historical_ingestion_runs_status", table_name="historical_ingestion_runs")
    op.drop_index("ix_historical_ingestion_runs_owner_id", table_name="historical_ingestion_runs")
    op.drop_index("ix_historical_ingestion_runs_run_id", table_name="historical_ingestion_runs")
    op.drop_table("historical_ingestion_runs")
    op.drop_index("ix_historical_dataset_governance_dataset_key", table_name="historical_dataset_governance")
    op.drop_table("historical_dataset_governance")
