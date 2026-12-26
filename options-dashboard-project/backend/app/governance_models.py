"""Persistence models for historical-data governance.

These tables are part of the shared SQLAlchemy metadata so Alembic can
target them, but operational ``Base.metadata.create_all`` call sites use
``app.db.create_legacy_schema`` and explicitly exclude these tables.
Alembic is the only production/CLI schema authority for governance.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class HistoricalDatasetGovernance(Base):
    """Catalog row describing rights and lifecycle policy for one dataset."""

    __tablename__ = "historical_dataset_governance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dataset_key: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    source_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    source_dataset: Mapped[str] = mapped_column(String(128), nullable=False)
    dataset_class: Mapped[str] = mapped_column(String(16), nullable=False)

    ownership_scope: Mapped[str] = mapped_column(String(32), nullable=False, default="OWNER_REQUIRED")
    ownership_enforced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    license_status: Mapped[str] = mapped_column(String(32), nullable=False, default="REVIEW_REQUIRED")
    entitlement_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    entitlement_status: Mapped[str] = mapped_column(String(32), nullable=False, default="REVIEW_REQUIRED")

    # JSON-encoded list of explicitly permitted purposes.
    permitted_purposes: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    redistribution_status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROHIBITED")

    # JSON-encoded list of upstream dataset keys.
    depends_on: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    collection_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    retention_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="KEEP")
    retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)

    policy_version: Mapped[str] = mapped_column(String(64), nullable=False, default="1")
    provenance_metadata: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow,
    )


class HistoricalIngestionRun(Base):
    """One durable manifest per top-level historical-ingestion invocation."""

    __tablename__ = "historical_ingestion_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    pipeline: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)

    # JSON snapshots. Policy snapshot is immutable for the life of the run.
    requested_datasets: Mapped[str] = mapped_column(Text, nullable=False)
    policy_snapshot: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", index=True)
    completeness_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="UNKNOWN",
    )

    expected_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    missing_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    error_category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class HistoricalIngestionRunItem(Base):
    """Immutable-after-finalization run-scoped evidence for one work item.

    This is intentionally separate from ``ingestion_checkpoint``: the
    checkpoint is the mutable resume mechanism and its ``run_id`` is
    overwritten by later runs. Each row here is scoped to ``run_id`` and is
    never rewritten by a subsequent run.
    """

    __tablename__ = "historical_ingestion_run_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    dataset_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    pipeline: Mapped[str] = mapped_column(String(64), nullable=False)
    instrument_key: Mapped[str] = mapped_column(String(128), nullable=False)

    expected_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    error_category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "run_id", "dataset_key", "pipeline", "instrument_key",
            name="uq_historical_run_item_identity",
        ),
    )


# Single source of truth for the Alembic-owned governance tables; operational
# ``create_legacy_schema`` excludes these by class ``__tablename__``.
GOVERNANCE_TABLES = frozenset({
    HistoricalDatasetGovernance.__tablename__,
    HistoricalIngestionRun.__tablename__,
    HistoricalIngestionRunItem.__tablename__,
})
