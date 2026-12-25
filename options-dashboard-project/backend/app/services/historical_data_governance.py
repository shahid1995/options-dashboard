"""Historical-data governance: catalog, rights gate, manifests, run evidence.

Phase 1 of Issue #114. This module is intentionally self-contained and
does not depend on background jobs or admin routes. All rights checks fail
closed; license status must be explicitly VERIFIED for every purpose.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.governance_models import (
    HistoricalDatasetGovernance,
    HistoricalIngestionRun,
    HistoricalIngestionRunItem,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Explicit allowed values. Unknown values never pass the gate.
# ---------------------------------------------------------------------------

DATASET_CLASSES = frozenset({"raw", "reference", "derived", "operational"})
OWNERSHIP_SCOPES = frozenset({
    "OWNER_REQUIRED", "PRIVATE_PERSONAL", "GLOBAL_REFERENCE", "SHARED_APPROVED",
})
LICENSE_STATUSES = frozenset({
    "VERIFIED", "REVIEW_REQUIRED", "UNKNOWN", "PENDING", "EXPIRED", "RESTRICTED", "PROHIBITED",
})
ENTITLEMENT_STATUSES = frozenset({
    "VERIFIED", "NOT_REQUIRED", "REVIEW_REQUIRED", "UNKNOWN", "EXPIRED", "RESTRICTED",
})
REDISTRIBUTION_STATUSES = frozenset({"ALLOWED", "RESTRICTED", "PROHIBITED"})
PURPOSES = frozenset({
    "PRIVATE_ANALYSIS", "INTERNAL_RESEARCH", "BACKTEST", "SHARED_ANALYSIS",
})
EXPOSURES = frozenset({"PRIVATE", "SHARED", "PUBLIC"})
RUN_STATUSES = frozenset({
    "PENDING", "BLOCKED", "RUNNING", "SUCCESS", "PARTIAL", "FAILED", "SKIPPED",
})
COMPLETENESS_STATUSES = frozenset({"UNKNOWN", "COMPLETE", "PARTIAL", "INCOMPLETE"})
ITEM_STATUSES = frozenset({
    "PENDING", "RUNNING", "SUCCESS", "PARTIAL", "FAILED", "BLOCKED", "SKIPPED",
})

TERMINAL_RUN_STATUSES = frozenset({"BLOCKED", "SUCCESS", "PARTIAL", "FAILED", "SKIPPED"})
ALLOWED_RUN_TRANSITIONS = {
    "PENDING": {"RUNNING", "BLOCKED", "FAILED", "SKIPPED"},
    "RUNNING": {"SUCCESS", "PARTIAL", "FAILED", "BLOCKED"},
}
_OWNERSHIP_BREADTH = {
    "OWNER_REQUIRED": 0,
    "PRIVATE_PERSONAL": 1,
    "GLOBAL_REFERENCE": 2,
    "SHARED_APPROVED": 3,
}
_REDISTRIBUTION_BREADTH = {"PROHIBITED": 0, "RESTRICTED": 1, "ALLOWED": 2}
_SHARED_EXPOSURES = frozenset({"SHARED", "PUBLIC"})


class GovernanceSchemaUnavailable(RuntimeError):
    """Raised when governance tables have not been created by Alembic."""


@dataclass
class EffectiveRightsDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    effective: dict[str, Any] = field(default_factory=dict)
    datasets: list[str] = field(default_factory=list)


@dataclass
class CompletenessResult:
    status: str
    expected_count: int | None
    actual_count: int | None
    missing_count: int | None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _sanitize_message(value: Any, limit: int = 500) -> str:
    """Return a bounded, single-line message without credential-like content."""
    text = " ".join(str(value or "").split())[:limit]
    for marker in ("Bearer ", "access_token", "refresh_token", "api_secret", "password"):
        if marker.lower() in text.lower():
            return "Sanitized error: credential-like content removed"
    return text


def _json_list(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return value


# ---------------------------------------------------------------------------
# Seed / catalog configuration
# ---------------------------------------------------------------------------

def _seed_rows() -> list[dict[str, Any]]:
    """Conservative seed rows aligned with the Alembic migration."""
    return [
        {
            "dataset_key": "contract_specs",
            "display_name": "Contract specifications",
            "source_provider": "upstox",
            "source_dataset": "contract_metadata",
            "dataset_class": "reference",
            "ownership_scope": "PRIVATE_PERSONAL",
            "ownership_enforced": False,
            "depends_on": [],
        },
        {
            "dataset_key": "nifty_candles",
            "display_name": "NIFTY index candles",
            "source_provider": "upstox",
            "source_dataset": "index_candles",
            "dataset_class": "raw",
            "ownership_scope": "PRIVATE_PERSONAL",
            "ownership_enforced": False,
            "depends_on": [],
        },
        {
            "dataset_key": "option_candles",
            "display_name": "Option candles",
            "source_provider": "upstox",
            "source_dataset": "option_candles",
            "dataset_class": "raw",
            "ownership_scope": "PRIVATE_PERSONAL",
            "ownership_enforced": False,
            "depends_on": ["contract_specs"],
        },
        {
            "dataset_key": "option_greeks",
            "display_name": "Reconstructed option Greeks",
            "source_provider": "upstox",
            "source_dataset": "derived_option_greeks",
            "dataset_class": "derived",
            "ownership_scope": "PRIVATE_PERSONAL",
            "ownership_enforced": False,
            "depends_on": ["option_candles", "nifty_candles", "contract_specs"],
        },
        {
            "dataset_key": "historical_gex",
            "display_name": "Reconstructed historical GEX",
            "source_provider": "upstox",
            "source_dataset": "derived_historical_gex",
            "dataset_class": "derived",
            "ownership_scope": "OWNER_REQUIRED",
            "ownership_enforced": False,
            "depends_on": ["option_greeks", "option_candles", "nifty_candles"],
        },
        {
            "dataset_key": "iv_observations",
            "display_name": "Implied volatility observations",
            "source_provider": "upstox",
            "source_dataset": "derived_iv_observations",
            "dataset_class": "derived",
            "ownership_scope": "PRIVATE_PERSONAL",
            "ownership_enforced": False,
            "depends_on": ["option_candles", "nifty_candles"],
        },
        {
            "dataset_key": "gex_snapshots",
            "display_name": "Captured GEX snapshots",
            "source_provider": "upstox",
            "source_dataset": "captured_gex_snapshots",
            "dataset_class": "operational",
            "ownership_scope": "OWNER_REQUIRED",
            "ownership_enforced": True,
            "depends_on": [],
            "retention_days": 90,
        },
    ]


def seed_governance_catalog(db: Session) -> int:
    """Insert any missing conservative catalog rows; never overwrite existing."""
    inserted = 0
    existing = set(db.scalars(select(HistoricalDatasetGovernance.dataset_key)).all())
    now = _utcnow()
    for spec in _seed_rows():
        if spec["dataset_key"] in existing:
            continue
        row = HistoricalDatasetGovernance(
            dataset_key=spec["dataset_key"],
            display_name=spec["display_name"],
            source_provider=spec["source_provider"],
            source_dataset=spec["source_dataset"],
            dataset_class=spec["dataset_class"],
            ownership_scope=spec["ownership_scope"],
            ownership_enforced=spec["ownership_enforced"],
            license_status="REVIEW_REQUIRED",
            entitlement_required=True,
            entitlement_status="REVIEW_REQUIRED",
            permitted_purposes=json.dumps([]),
            redistribution_status="PROHIBITED",
            depends_on=json.dumps(spec["depends_on"]),
            collection_enabled=False,
            retention_policy="KEEP",
            retention_days=spec.get("retention_days"),
            policy_version="1",
            provenance_metadata=json.dumps({"seeded_by": "issue114_phase1"}),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        inserted += 1
    db.flush()
    return inserted


def configure_catalog_entry(db: Session, dataset_key: str, **updates: Any) -> HistoricalDatasetGovernance:
    """Update explicit catalog fields. Unknown fields are rejected."""
    allowed_fields = {
        "display_name", "source_provider", "source_dataset", "dataset_class",
        "ownership_scope", "ownership_enforced", "license_status",
        "entitlement_required", "entitlement_status", "permitted_purposes",
        "redistribution_status", "depends_on", "collection_enabled",
        "retention_policy", "retention_days", "policy_version",
        "provenance_metadata",
    }
    unknown = set(updates) - allowed_fields
    if unknown:
        raise ValueError(f"Unknown catalog fields: {sorted(unknown)}")

    row = db.execute(
        select(HistoricalDatasetGovernance).where(
            HistoricalDatasetGovernance.dataset_key == dataset_key
        )
    ).scalar_one_or_none()
    if row is None:
        raise ValueError(f"Unknown dataset_key: {dataset_key}")

    for key, value in updates.items():
        if key in {"permitted_purposes", "depends_on", "provenance_metadata"}:
            value = json.dumps(value) if not isinstance(value, str) else value
        setattr(row, key, value)
    row.updated_at = _utcnow()
    db.flush()
    return row


def approve_catalog_for_private_tests(db: Session, dataset_keys: Iterable[str] | None = None) -> None:
    """Test-fixture helper: explicitly approve synthetic private test usage.

    This never runs in production. It exists so existing ingestion tests can
    opt a synthetic fixture into approved rights without weakening the
    fail-closed seed defaults. ``historical_gex`` ownership remains
    unenforced unless a test explicitly tests that policy.
    """
    keys = list(dataset_keys) if dataset_keys is not None else [
        row.dataset_key
        for row in db.scalars(select(HistoricalDatasetGovernance)).all()
    ]
    for key in keys:
        updates: dict[str, Any] = {
            "license_status": "VERIFIED",
            "entitlement_status": "VERIFIED",
            "permitted_purposes": ["PRIVATE_ANALYSIS", "INTERNAL_RESEARCH", "BACKTEST"],
            "redistribution_status": "PROHIBITED",
            "collection_enabled": True,
        }
        configure_catalog_entry(db, key, **updates)


# ---------------------------------------------------------------------------
# Catalog lookup and effective-rights evaluation
# ---------------------------------------------------------------------------

def _serialize_entry(row: HistoricalDatasetGovernance) -> dict[str, Any]:
    return {
        "dataset_key": row.dataset_key,
        "display_name": row.display_name,
        "source_provider": row.source_provider,
        "source_dataset": row.source_dataset,
        "dataset_class": row.dataset_class,
        "ownership_scope": row.ownership_scope,
        "ownership_enforced": bool(row.ownership_enforced),
        "license_status": row.license_status,
        "entitlement_required": bool(row.entitlement_required),
        "entitlement_status": row.entitlement_status,
        "permitted_purposes": row.permitted_purposes,
        "redistribution_status": row.redistribution_status,
        "depends_on": row.depends_on,
        "collection_enabled": bool(row.collection_enabled),
        "retention_policy": row.retention_policy,
        "retention_days": row.retention_days,
        "policy_version": row.policy_version,
        "provenance_metadata": row.provenance_metadata,
    }


def _load_entries(db: Session, dataset_keys: Iterable[str]) -> dict[str, HistoricalDatasetGovernance]:
    try:
        keys = list(dict.fromkeys(dataset_keys))
        rows = db.scalars(
            select(HistoricalDatasetGovernance).where(
                HistoricalDatasetGovernance.dataset_key.in_(keys)
            )
        ).all()
        return {row.dataset_key: row for row in rows}
    except SQLAlchemyError as exc:
        raise GovernanceSchemaUnavailable(
            "governance catalog is unavailable; run Alembic migrations first"
        ) from exc


def build_policy_snapshot(
    db: Session, dataset_keys: Iterable[str],
) -> dict[str, Any]:
    """Return a JSON-serializable policy snapshot for the requested datasets."""
    keys = list(dict.fromkeys(dataset_keys))
    entries = _load_entries(db, keys)
    # Include transitive dependencies known to the catalog, even when the
    # caller requested only a derived dataset.
    pending = list(keys)
    seen = set(keys)
    while pending:
        key = pending.pop()
        row = entries.get(key)
        if row is None:
            continue
        deps = _json_list(row.depends_on) or []
        missing = [d for d in deps if d not in seen]
        if missing:
            seen.update(missing)
            pending.extend(missing)
            entries.update(_load_entries(db, missing))
    return {
        "requested_datasets": keys,
        "entries": {
            key: _serialize_entry(entries[key])
            for key in sorted(entries)
        },
    }


def evaluate_effective_rights(
    db: Session,
    dataset_keys: Iterable[str],
    *,
    purpose: str = "PRIVATE_ANALYSIS",
    owner_id: str | None = None,
    exposure: str = "PRIVATE",
    entries: dict[str, HistoricalDatasetGovernance] | None = None,
) -> EffectiveRightsDecision:
    """Compute transitive effective rights and fail closed on any gap."""
    keys = list(dict.fromkeys(dataset_keys))
    reasons: list[str] = []
    reason_set: set[str] = set()

    def deny(reason: str) -> None:
        if reason not in reason_set:
            reason_set.add(reason)
            reasons.append(reason)

    if not keys:
        return EffectiveRightsDecision(
            allowed=False, reasons=["no datasets requested"], datasets=[],
        )
    if purpose not in PURPOSES:
        deny(f"unknown purpose: {purpose!r}")
    if exposure not in EXPOSURES:
        deny(f"unknown exposure: {exposure!r}")

    if entries is None:
        snapshot = build_policy_snapshot(db, keys)
        entries = {
            key: _CatalogSnapshotEntry(**value)
            for key, value in snapshot.get("entries", {}).items()
        }

    resolved: dict[str, dict[str, Any]] = {}
    visiting: set[str] = set()

    def resolve(key: str, chain: tuple[str, ...] = ()) -> dict[str, Any] | None:
        if key in resolved:
            return resolved[key]
        if key in visiting:
            deny(f"dependency cycle detected at {key}")
            return None
        if key in chain:
            deny(f"dependency cycle detected at {key}")
            return None

        row = entries.get(key)
        if row is None:
            # The requested row may have been supplied in entries; for a
            # missing transitive dependency attempt a lookup only if this is
            # a nested key. Root keys are already loaded.
            deny(f"missing catalog entry: {key}")
            return None

        visiting.add(key)
        own_errors_before = len(reasons)
        depends_on = _json_list(row.depends_on)
        if depends_on is None:
            deny(f"{key}: invalid depends_on metadata")
            depends_on = []
        if row.dataset_class not in DATASET_CLASSES:
            deny(f"{key}: invalid dataset_class {row.dataset_class!r}")
        if row.dataset_class == "derived" and not depends_on:
            deny(f"{key}: derived dataset has no declared dependency")
        if row.license_status not in LICENSE_STATUSES:
            deny(f"{key}: invalid license_status {row.license_status!r}")
        if row.license_status != "VERIFIED":
            deny(f"{key}: license_status is {row.license_status or 'MISSING'}")
        if row.entitlement_status not in ENTITLEMENT_STATUSES:
            deny(f"{key}: invalid entitlement_status {row.entitlement_status!r}")
        if row.entitlement_required:
            if row.entitlement_status != "VERIFIED":
                deny(f"{key}: required entitlement is {row.entitlement_status or 'MISSING'}")
        elif row.entitlement_status not in {"NOT_REQUIRED", "VERIFIED"}:
            deny(f"{key}: entitlement_status is {row.entitlement_status or 'MISSING'}")
        if row.ownership_scope not in OWNERSHIP_SCOPES:
            deny(f"{key}: invalid ownership_scope {row.ownership_scope!r}")
        if row.redistribution_status not in REDISTRIBUTION_STATUSES:
            deny(f"{key}: invalid redistribution_status {row.redistribution_status!r}")

        permitted = _json_list(row.permitted_purposes)
        if permitted is None:
            deny(f"{key}: invalid permitted_purposes metadata")
            permitted = []
        if purpose not in permitted:
            deny(f"{key}: purpose {purpose} is not permitted")
        if not row.collection_enabled:
            deny(f"{key}: collection is disabled")

        dep_results = []
        for dep in depends_on:
            dep_result = resolve(dep, chain + (key,))
            if dep_result is None:
                deny(f"{key}: unresolved dependency {dep}")
            else:
                dep_results.append(dep_result)

        if len(reasons) > own_errors_before and dep_results:
            # Structural errors still allow us to aggregate the parts that
            # resolved so diagnostics are useful, but the overall decision
            # remains denied through the reasons list.
            pass

        breadth = _OWNERSHIP_BREADTH.get(row.ownership_scope, 0)
        redist = _REDISTRIBUTION_BREADTH.get(row.redistribution_status, 0)
        effective_purposes = set(permitted)
        enforced = True
        all_collection_enabled = bool(row.collection_enabled)
        for dep_result in dep_results:
            breadth = min(breadth, dep_result["ownership_breadth"])
            redist = min(redist, dep_result["redistribution_breadth"])
            effective_purposes &= dep_result["permitted_purposes"]
            enforced = enforced and dep_result["ownership_enforced"]
            all_collection_enabled = all_collection_enabled and dep_result["collection_enabled"]
            if purpose not in dep_result["permitted_purposes"]:
                deny(f"{key}: purpose {purpose} is not permitted by an upstream dataset")

        if not effective_purposes:
            deny(f"{key}: effective permitted purposes are empty")
        if row.ownership_scope == "OWNER_REQUIRED" and not row.ownership_enforced:
            enforced = False

        result = {
            "dataset_key": key,
            "ownership_scope": row.ownership_scope,
            "ownership_breadth": breadth,
            "ownership_enforced": enforced,
            "license_ok": len(reasons) == own_errors_before,
            "redistribution_breadth": redist,
            "permitted_purposes": effective_purposes,
            "collection_enabled": all_collection_enabled,
            "depends_on": depends_on,
        }
        visiting.discard(key)
        resolved[key] = result
        return result

    top_results = [resolve(key, ()) for key in keys]
    valid_results = [r for r in top_results if r is not None]

    if valid_results:
        eff_breadth = min(r["ownership_breadth"] for r in valid_results)
        eff_scope = next(
            name for name, rank in _OWNERSHIP_BREADTH.items() if rank == eff_breadth
        )
        eff_redist = min(r["redistribution_breadth"] for r in valid_results)
        eff_redist_name = next(
            name for name, rank in _REDISTRIBUTION_BREADTH.items() if rank == eff_redist
        )
        eff_enforced = all(r["ownership_enforced"] for r in valid_results)
        eff_purposes = sorted(set.intersection(*(r["permitted_purposes"] for r in valid_results)))
        eff_collection = all(r["collection_enabled"] for r in valid_results)
        if eff_scope == "OWNER_REQUIRED":
            if not eff_enforced:
                deny("effective ownership is OWNER_REQUIRED but owner enforcement is missing")
            if not owner_id:
                deny("effective ownership is OWNER_REQUIRED and no owner_id was supplied")
        if exposure in _SHARED_EXPOSURES or purpose == "SHARED_ANALYSIS":
            if eff_redist_name != "ALLOWED":
                deny(f"effective redistribution is {eff_redist_name}; shared exposure denied")
            if eff_scope != "SHARED_APPROVED":
                deny(f"effective ownership is {eff_scope}; shared exposure denied")
        if not eff_collection:
            deny("effective collection is disabled")
    else:
        eff_scope = "OWNER_REQUIRED"
        eff_redist_name = "PROHIBITED"
        eff_enforced = False
        eff_purposes = []
        eff_collection = False

    allowed = not reasons
    effective = {
        "purpose": purpose,
        "owner_id_present": bool(owner_id),
        "exposure": exposure,
        "ownership_scope": eff_scope,
        "ownership_enforced": eff_enforced,
        "redistribution_status": eff_redist_name,
        "permitted_purposes": eff_purposes,
        "collection_enabled": eff_collection,
        "datasets": resolved,
    }
    return EffectiveRightsDecision(
        allowed=allowed,
        reasons=reasons,
        effective=effective,
        datasets=keys,
    )


# ---------------------------------------------------------------------------
# Manifest lifecycle
# ---------------------------------------------------------------------------

def _get_run(db: Session, run_id: str) -> HistoricalIngestionRun | None:
    return db.execute(
        select(HistoricalIngestionRun).where(HistoricalIngestionRun.run_id == run_id)
    ).scalar_one_or_none()


def create_ingestion_run(
    db: Session,
    *,
    run_id: str,
    pipeline: str,
    datasets: Iterable[str],
    purpose: str = "PRIVATE_ANALYSIS",
    owner_id: str | None = None,
) -> HistoricalIngestionRun:
    """Create the PENDING manifest before acquisition rights are evaluated."""
    dataset_keys = list(dict.fromkeys(datasets))
    if not dataset_keys:
        raise ValueError("at least one dataset key is required")
    snapshot = build_policy_snapshot(db, dataset_keys)
    now = _utcnow()
    run = HistoricalIngestionRun(
        run_id=run_id,
        pipeline=pipeline,
        purpose=purpose,
        owner_id=owner_id,
        requested_datasets=json.dumps(dataset_keys),
        policy_snapshot=json.dumps(snapshot, sort_keys=True, default=str),
        status="PENDING",
        completeness_status="UNKNOWN",
        started_at=now,
        updated_at=now,
    )
    db.add(run)
    db.flush()
    return run


def transition_run_status(run: HistoricalIngestionRun, new_status: str) -> None:
    if new_status not in RUN_STATUSES:
        raise ValueError(f"Unknown run status: {new_status}")
    if run.status == new_status:
        return
    if run.status in TERMINAL_RUN_STATUSES:
        raise ValueError(f"Cannot transition terminal run from {run.status} to {new_status}")
    if new_status not in ALLOWED_RUN_TRANSITIONS.get(run.status, set()):
        raise ValueError(f"Invalid run transition {run.status} -> {new_status}")
    run.status = new_status
    run.updated_at = _utcnow()


def mark_run_running(db: Session, run_id: str) -> HistoricalIngestionRun:
    run = _get_run(db, run_id)
    if run is None:
        raise ValueError(f"Unknown run_id: {run_id}")
    transition_run_status(run, "RUNNING")
    db.flush()
    return run


def mark_run_blocked(db: Session, run_id: str, reasons: Iterable[str]) -> HistoricalIngestionRun:
    run = _get_run(db, run_id)
    if run is None:
        raise ValueError(f"Unknown run_id: {run_id}")
    if run.status == "PENDING":
        transition_run_status(run, "BLOCKED")
    elif run.status == "RUNNING":
        transition_run_status(run, "BLOCKED")
    run.completeness_status = "UNKNOWN"
    run.error_category = "RIGHTS_DENIED"
    run.error_message = _sanitize_message("; ".join(reasons) or "acquisition denied")
    run.completed_at = _utcnow()
    db.flush()
    return run


def start_governed_run(
    db: Session,
    *,
    run_id: str,
    pipeline: str,
    datasets: Iterable[str],
    purpose: str = "PRIVATE_ANALYSIS",
    owner_id: str | None = None,
    exposure: str = "PRIVATE",
) -> tuple[HistoricalIngestionRun, EffectiveRightsDecision]:
    """Create manifest, evaluate rights from the frozen snapshot, and start."""
    dataset_keys = list(dict.fromkeys(datasets))
    run = create_ingestion_run(
        db, run_id=run_id, pipeline=pipeline, datasets=dataset_keys,
        purpose=purpose, owner_id=owner_id,
    )
    snapshot = json.loads(run.policy_snapshot)
    stored = snapshot.get("entries", {})
    entries = {
        key: _CatalogSnapshotEntry(**value)  # type: ignore[arg-type]
        for key, value in stored.items()
    }
    decision = evaluate_effective_rights(
        db, dataset_keys, purpose=purpose, owner_id=owner_id,
        exposure=exposure, entries=entries,
    )
    if decision.allowed:
        mark_run_running(db, run_id)
    else:
        mark_run_blocked(db, run_id, decision.reasons)
    db.flush()
    return run, decision


class _CatalogSnapshotEntry:
    """Lightweight catalog row view restored from the frozen policy snapshot."""

    def __init__(self, **values: Any):
        for key, value in values.items():
            setattr(self, key, value)


# ---------------------------------------------------------------------------
# Run-scoped item evidence and completeness
# ---------------------------------------------------------------------------

def record_run_item(
    db: Session,
    *,
    run_id: str,
    dataset_key: str,
    pipeline: str,
    instrument_key: str,
    status: str,
    expected_count: int | None = None,
    actual_count: int = 0,
    error_category: str | None = None,
    error_message: str | None = None,
) -> HistoricalIngestionRunItem:
    """Create/update one run-scoped work-item evidence row.

    A finalized run's rows are never modified. A later run has a different
    ``run_id`` and therefore cannot overwrite earlier evidence.
    """
    if status not in ITEM_STATUSES:
        raise ValueError(f"Unknown item status: {status}")
    if expected_count is not None and expected_count < 0:
        raise ValueError("expected_count must be non-negative")
    if actual_count < 0:
        raise ValueError("actual_count must be non-negative")

    run = _get_run(db, run_id)
    if run is not None and run.status in TERMINAL_RUN_STATUSES:
        existing = db.execute(
            select(HistoricalIngestionRunItem).where(
                HistoricalIngestionRunItem.run_id == run_id,
                HistoricalIngestionRunItem.dataset_key == dataset_key,
                HistoricalIngestionRunItem.pipeline == pipeline,
                HistoricalIngestionRunItem.instrument_key == instrument_key,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    item = db.execute(
        select(HistoricalIngestionRunItem).where(
            HistoricalIngestionRunItem.run_id == run_id,
            HistoricalIngestionRunItem.dataset_key == dataset_key,
            HistoricalIngestionRunItem.pipeline == pipeline,
            HistoricalIngestionRunItem.instrument_key == instrument_key,
        )
    ).scalar_one_or_none()
    now = _utcnow()
    missing = None
    if expected_count is not None:
        missing = max(0, expected_count - actual_count)
    if item is None:
        item = HistoricalIngestionRunItem(
            run_id=run_id,
            dataset_key=dataset_key,
            pipeline=pipeline,
            instrument_key=instrument_key,
            expected_count=expected_count,
            actual_count=actual_count,
            missing_count=missing,
            status=status,
            error_category=error_category,
            error_message=_sanitize_message(error_message) if error_message else None,
            started_at=now,
            updated_at=now,
            completed_at=now if status in {"SUCCESS", "PARTIAL", "FAILED", "BLOCKED", "SKIPPED"} else None,
        )
        db.add(item)
    else:
        item.expected_count = expected_count
        item.actual_count = actual_count
        item.missing_count = missing
        item.status = status
        item.error_category = error_category
        item.error_message = _sanitize_message(error_message) if error_message else None
        item.updated_at = now
        if status in {"SUCCESS", "PARTIAL", "FAILED", "BLOCKED", "SKIPPED"}:
            item.completed_at = now
    db.flush()
    return item


def initialize_run_items(
    db: Session,
    *,
    run_id: str,
    dataset_key: str,
    pipeline: str,
    instrument_keys: Iterable[str],
    expected_count: int | None = 1,
) -> None:
    """Create PENDING items for a known work-item population."""
    for key in instrument_keys:
        record_run_item(
            db, run_id=run_id, dataset_key=dataset_key, pipeline=pipeline,
            instrument_key=str(key), status="PENDING", expected_count=expected_count,
        )


def get_run_items(db: Session, run_id: str) -> list[HistoricalIngestionRunItem]:
    return list(db.scalars(
        select(HistoricalIngestionRunItem).where(
            HistoricalIngestionRunItem.run_id == run_id
        ).order_by(HistoricalIngestionRunItem.id)
    ).all())


def calculate_run_completeness(db: Session, run_id: str) -> CompletenessResult:
    """Compute completeness only from one run's declared item population."""
    items = get_run_items(db, run_id)
    if not items:
        return CompletenessResult("UNKNOWN", None, None, None)

    actual_total = sum(item.actual_count for item in items)
    if any(item.expected_count is None or item.missing_count is None for item in items):
        return CompletenessResult("UNKNOWN", None, actual_total, None)

    expected_total = sum(item.expected_count for item in items)
    missing_total = sum(item.missing_count or 0 for item in items)
    if expected_total == 0:
        # Zero declared expectations never prove completeness.
        return CompletenessResult("UNKNOWN", 0, actual_total, None)

    incomplete_item = any(
        item.status != "SUCCESS" or (item.missing_count or 0) > 0 for item in items
    )
    if missing_total == 0 and not incomplete_item:
        status = "COMPLETE"
    elif actual_total > 0:
        status = "PARTIAL"
    else:
        status = "INCOMPLETE"
    return CompletenessResult(status, expected_total, actual_total, missing_total)


def finalize_ingestion_run(
    db: Session,
    *,
    run_id: str,
    status: str,
    error_category: str | None = None,
    error_message: str | None = None,
) -> HistoricalIngestionRun:
    """Finalize a run atomically with honest completeness values."""
    run = _get_run(db, run_id)
    if run is None:
        raise ValueError(f"Unknown run_id: {run_id}")
    if run.status in TERMINAL_RUN_STATUSES:
        return run
    if status not in {"SUCCESS", "PARTIAL", "FAILED", "BLOCKED", "SKIPPED"}:
        status = "FAILED"
    transition_run_status(run, status)
    completeness = calculate_run_completeness(db, run_id)
    run.completeness_status = completeness.status
    run.expected_count = completeness.expected_count
    run.actual_count = completeness.actual_count
    run.missing_count = completeness.missing_count
    run.error_category = error_category
    run.error_message = _sanitize_message(error_message) if error_message else None
    run.completed_at = _utcnow()
    run.updated_at = run.completed_at
    db.flush()
    return run


def force_fail_run(
    db: Session, run_id: str, message: str, category: str = "FINALIZATION_FAILED",
) -> None:
    """Best-effort recovery so an exception cannot strand RUNNING."""
    try:
        run = _get_run(db, run_id)
        if run is not None and run.status not in TERMINAL_RUN_STATUSES:
            run.status = "FAILED"
            run.completeness_status = "UNKNOWN"
            run.error_category = category
            run.error_message = _sanitize_message(message)
            run.completed_at = _utcnow()
            run.updated_at = run.completed_at
            db.flush()
    except SQLAlchemyError:
        logger.exception("Failed to force-fail run manifest %s", run_id)


def governance_schema_available(db: Session) -> bool:
    try:
        inspector = inspect(db.get_bind())
        return all(
            inspector.has_table(name)
            for name in (
                "historical_dataset_governance",
                "historical_ingestion_runs",
                "historical_ingestion_run_items",
            )
        )
    except SQLAlchemyError:
        return False
