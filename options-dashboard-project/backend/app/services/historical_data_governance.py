"""Day 48 historical data governance services.

The governance layer is deliberately separate from ingestion mechanics. It
catalogs historical datasets, snapshots policy at ingestion-run time, derives
manifest metrics only from evidence a specific ingestion run produced, and
enforces retention only through a small static allow-list of known
tables/columns.

No function in this module contacts production services or performs deletion
unless the caller explicitly opts into execution and the catalog itself has
retention_enforced=True.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.orm import Session

import logging

logger = logging.getLogger(__name__)

from app.models import (
    ContractSpec,
    HistoricalDatasetGovernance,
    HistoricalGexSnapshot,
    HistoricalIngestionRun,
    IngestionCheckpoint,
    IngestionCheckpointHistory,
    IngestionLog,
    NiftyCandle,
    OptionCandle,
    OptionGreeks,
)
from app.utils.market_time import to_ist_naive

# Policy states are intentionally small and machine-checkable.
ENTITLEMENT_VERIFIED = "VERIFIED"
ENTITLEMENT_REVIEW_REQUIRED = "REVIEW_REQUIRED"
ENTITLEMENT_NOT_APPLICABLE = "NOT_APPLICABLE"

LICENSE_INTERNAL = "INTERNAL"
LICENSE_REVIEW_REQUIRED = "REVIEW_REQUIRED"

USAGE_INTERNAL_ONLY = "INTERNAL_ONLY"
USAGE_USER_SCOPED = "USER_SCOPED"
USAGE_PUBLIC = "PUBLIC"

REDISTRIBUTION_ALLOWED = "ALLOWED"
REDISTRIBUTION_REVIEW_REQUIRED = "REVIEW_REQUIRED"
REDISTRIBUTION_PROHIBITED = "PROHIBITED"

RETENTION_KEEP = "KEEP"
RETENTION_DELETE_AFTER_DAYS = "DELETE_AFTER_DAYS"
RETENTION_LEGAL_HOLD = "LEGAL_HOLD"

RUN_RUNNING = "RUNNING"
RUN_SUCCEEDED = "SUCCEEDED"
RUN_FAILED = "FAILED"
RUN_PARTIAL = "PARTIAL"

PURPOSE_INTERNAL_RESEARCH = "INTERNAL_RESEARCH"
PURPOSE_BACKTEST = "BACKTEST"
PURPOSE_PRIVATE_USER = "PRIVATE_USER"
PURPOSE_PUBLIC = "PUBLIC"

_ALLOWED_PURPOSES = {
    PURPOSE_INTERNAL_RESEARCH,
    PURPOSE_BACKTEST,
    PURPOSE_PRIVATE_USER,
    PURPOSE_PUBLIC,
}

_STAGE_DATASET_KEYS = {
    "contracts": "UPSTOX_CONTRACT_SPECS",
    "nifty": "UPSTOX_NIFTY_CANDLES_3MIN",
    "options": "UPSTOX_OPTION_CANDLES_3MIN",
}


class HistoricalDataGovernanceError(ValueError):
    """Raised when a governance contract cannot be satisfied safely."""


class IngestionRunLost(HistoricalDataGovernanceError):
    """Raised when a terminal manifest write lost its ownership race.

    The write is a conditional UPDATE restricted to a still-``RUNNING``
    manifest. A zero-row result means another claim already terminalized the
    run (for example the replacement attempt's abandoned-manifest recovery),
    so the caller must NOT treat its own outcome as recorded.
    """


def _utcnow_naive() -> datetime:
    """Naive UTC timestamp, matching the repository's storage convention.

    Historical tables use timezone-naive ``DateTime`` columns; writing or
    comparing with timezone-aware values breaks same-day boundaries on
    SQLite (lexicographic string comparison) and is session-TZ dependent
    on PostgreSQL, so every datetime this service stores or filters with
    is normalized to naive UTC.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(value: datetime) -> datetime:
    """Normalize an incoming datetime to naive UTC (idempotent for naive)."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class RetentionPlan:
    dataset_key: str
    tier: str
    policy: str
    cutoff: datetime | None
    candidate_rows: int
    executable: bool
    reason: str | None = None
    deleted_rows: int = 0


# IMPORTANT: retention execution never trusts the table name stored in the
# catalog to construct SQL dynamically. Each governed dataset must map to a
# known SQLAlchemy model and timestamp field here.
#
# The third element records the clock the *column actually stores*. The
# repository-wide convention (docs/PHASE_7_24_4_TIMEZONE_STANDARDIZATION.md)
# is that persisted market-data candle timestamps are naive IST, so every
# ``open_time`` target below is naive IST. ``ContractSpec.fetched_at`` is the
# one exception: it is written from ``datetime.now(timezone.utc)``. Comparing a
# naive-UTC cutoff against a naive-IST column is a 5h30 boundary error that can
# silently retain a deletable row or delete a retained one.
CLOCK_UTC = "UTC"
CLOCK_IST_NAIVE = "IST"

_RETENTION_TARGETS: dict[str, tuple[type[Any], str, str]] = {
    "UPSTOX_CONTRACT_SPECS": (ContractSpec, "fetched_at", CLOCK_UTC),
    "UPSTOX_NIFTY_CANDLES_3MIN": (NiftyCandle, "open_time", CLOCK_IST_NAIVE),
    "UPSTOX_OPTION_CANDLES_3MIN": (OptionCandle, "open_time", CLOCK_IST_NAIVE),
    "STRIKENOVA_OPTION_GREEKS": (OptionGreeks, "open_time", CLOCK_IST_NAIVE),
    "STRIKENOVA_HISTORICAL_GEX": (HistoricalGexSnapshot, "open_time", CLOCK_IST_NAIVE),
}

# Raw-data protection is a STATIC property of the target, recorded here next
# to the allow-list — never a property of the editable catalog row. The
# catalog's ``dataset_tier`` is governance metadata an operator can change;
# retiering a raw historical dataset to MODEL must not make its rows
# deletable. Only targets absent from this set (derived model/analytics
# output) can ever be executable, regardless of what the catalog says.
_RAW_RETENTION_TARGETS = frozenset(
    {
        "UPSTOX_CONTRACT_SPECS",
        "UPSTOX_NIFTY_CANDLES_3MIN",
        "UPSTOX_OPTION_CANDLES_3MIN",
    }
)


def dataset_keys_for_stages(stages: list[str]) -> list[str]:
    """Return deterministic governance keys for validated ingestion stages."""
    if not isinstance(stages, list) or not stages:
        raise HistoricalDataGovernanceError("stages must be a non-empty list")
    keys: list[str] = []
    for stage in stages:
        key = _STAGE_DATASET_KEYS.get(stage)
        if key is None:
            raise HistoricalDataGovernanceError(f"unknown ingestion stage: {stage!r}")
        if key not in keys:
            keys.append(key)
    return keys


def get_dataset(db: Session, dataset_key: str) -> HistoricalDatasetGovernance:
    row = db.scalar(
        select(HistoricalDatasetGovernance).where(
            HistoricalDatasetGovernance.dataset_key == dataset_key,
            HistoricalDatasetGovernance.active.is_(True),
        )
    )
    if row is None:
        raise HistoricalDataGovernanceError(
            f"unknown or inactive historical dataset: {dataset_key}"
        )
    return row


def _load_dependencies(row: HistoricalDatasetGovernance) -> list[str]:
    try:
        value = json.loads(row.dependencies_json or "[]")
    except (TypeError, ValueError) as exc:
        raise HistoricalDataGovernanceError(
            f"invalid dependencies_json for {row.dataset_key}: {exc}"
        ) from exc
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise HistoricalDataGovernanceError(
            f"dependencies_json for {row.dataset_key} must be a string list"
        )
    return value


def assert_entitlement_ready(
    db: Session,
    dataset_key: str,
    *,
    allow_review_required: bool = False,
) -> None:
    """Fail closed when a dataset's source entitlement is unresolved."""
    row = get_dataset(db, dataset_key)
    if row.entitlement_status == ENTITLEMENT_VERIFIED:
        return
    if allow_review_required and row.entitlement_status == ENTITLEMENT_REVIEW_REQUIRED:
        return
    if row.entitlement_status == ENTITLEMENT_NOT_APPLICABLE:
        return
    raise HistoricalDataGovernanceError(
        f"historical dataset {dataset_key} has unresolved source entitlement: "
        f"{row.entitlement_status}"
    )


def assert_redistribution_allowed(db: Session, dataset_key: str) -> None:
    """Fail closed unless redistribution rights are explicitly marked ALLOWED."""
    row = get_dataset(db, dataset_key)
    if row.redistribution_status != REDISTRIBUTION_ALLOWED:
        raise HistoricalDataGovernanceError(
            f"redistribution is not approved for {dataset_key}: "
            f"{row.redistribution_status}"
        )


def assert_usage_allowed(
    db: Session,
    dataset_key: str,
    *,
    purpose: str,
) -> None:
    """Enforce the dataset's recorded usage scope."""
    if purpose not in _ALLOWED_PURPOSES:
        raise HistoricalDataGovernanceError(f"unknown usage purpose: {purpose}")
    row = get_dataset(db, dataset_key)
    policy = row.usage_policy
    if policy == USAGE_PUBLIC:
        return
    if policy == USAGE_USER_SCOPED and purpose in {
        PURPOSE_INTERNAL_RESEARCH,
        PURPOSE_BACKTEST,
        PURPOSE_PRIVATE_USER,
    }:
        return
    if policy == USAGE_INTERNAL_ONLY and purpose in {
        PURPOSE_INTERNAL_RESEARCH,
        PURPOSE_BACKTEST,
    }:
        return
    raise HistoricalDataGovernanceError(
        f"usage purpose {purpose} is not permitted for {dataset_key}: {policy}"
    )


# Approved acquisition policy (DECISIONS.md, ADR-020). Unresolved source
# entitlement may be acquired ONLY for internal research or backtest, and
# only through the explicit ``allow_review_required`` escape hatch; the
# exception is recorded on the ingestion manifest rather than silently
# absorbed. Usage scope and redistribution rights stay fail-closed, and
# PRIVATE_USER / PUBLIC purposes never receive the exception.
ACQUISITION_REVIEW_REQUIRED_PURPOSES = frozenset(
    {PURPOSE_INTERNAL_RESEARCH, PURPOSE_BACKTEST}
)


@dataclass(frozen=True)
class AcquisitionPolicy:
    """Outcome of the acquisition gate, recorded on the manifest."""

    purpose: str
    entitlement_review_required: tuple[str, ...]
    redistribution_review_required: tuple[str, ...]


def assert_acquisition_allowed(
    db: Session,
    dataset_keys: list[str],
    *,
    purpose: str,
) -> AcquisitionPolicy:
    """Gate historical acquisition on the rights the catalog records.

    This is the enforcement point the durable ``HISTORICAL_INGESTION`` path
    calls before it acquires anything, so an unresolved or unauthorized
    catalog row fails the job instead of silently producing data.

    Acquiring data for internal analysis is not redistribution, so the
    redistribution gate blocks only when the declared purpose can publish
    (PUBLIC). Any dataset whose redistribution rights are unresolved is
    reported back so the caller can record it on the manifest.
    """
    if purpose not in _ALLOWED_PURPOSES:
        raise HistoricalDataGovernanceError(f"unknown usage purpose: {purpose}")
    if not dataset_keys:
        raise HistoricalDataGovernanceError("at least one dataset key is required")

    allow_review_required = purpose in ACQUISITION_REVIEW_REQUIRED_PURPOSES
    redistribution_gated = purpose == PURPOSE_PUBLIC

    review_required: list[str] = []
    redistribution_pending: list[str] = []
    for key in dict.fromkeys(dataset_keys):
        row = get_dataset(db, key)
        assert_entitlement_ready(
            db, key, allow_review_required=allow_review_required
        )
        if row.entitlement_status == ENTITLEMENT_REVIEW_REQUIRED:
            review_required.append(key)
        assert_usage_allowed(db, key, purpose=purpose)
        if row.redistribution_status != REDISTRIBUTION_ALLOWED:
            redistribution_pending.append(key)
            if redistribution_gated:
                assert_redistribution_allowed(db, key)

    return AcquisitionPolicy(
        purpose=purpose,
        entitlement_review_required=tuple(review_required),
        redistribution_review_required=tuple(redistribution_pending),
    )


@dataclass(frozen=True)
class AcquisitionAuthorization:
    """One immutable policy state that both authorizes and is recorded.

    ``snapshot`` is the exact catalog state the gate validated. Passing it to
    :func:`start_ingestion_run` makes the manifest record the policy that
    authorized acquisition instead of a later re-read: a policy edited between
    authorization and manifest creation no longer silently authorizes broker
    work under rules that were never checked.
    """

    policy: AcquisitionPolicy
    snapshot: dict[str, Any]


def _snapshot_dict(source, entitlement, policy, dataset_mapping):
    return {
        "source": source,
        "entitlement": entitlement,
        "policy": policy,
        "dataset_mapping": dataset_mapping,
    }


def _assert_snapshot_allowed(
    snapshot: dict[str, Any],
    dataset_keys: list[str],
    *,
    purpose: str,
) -> AcquisitionPolicy:
    """Validate an already-captured policy snapshot (no second catalog read).

    Mirrors :func:`assert_acquisition_allowed` exactly, but every decision is
    derived from the snapshot that will be recorded on the manifest, so the
    authorization decision and the recorded policy can never disagree.
    """
    if purpose not in _ALLOWED_PURPOSES:
        raise HistoricalDataGovernanceError(f"unknown usage purpose: {purpose}")
    allow_review_required = purpose in ACQUISITION_REVIEW_REQUIRED_PURPOSES
    redistribution_gated = purpose == PURPOSE_PUBLIC

    review_required: list[str] = []
    redistribution_pending: list[str] = []
    for key in dataset_keys:
        entitlement = snapshot["entitlement"].get(key) or {}
        status = entitlement.get("status")
        if status not in {
            ENTITLEMENT_VERIFIED,
            ENTITLEMENT_NOT_APPLICABLE,
        } and not (
            allow_review_required and status == ENTITLEMENT_REVIEW_REQUIRED
        ):
            raise HistoricalDataGovernanceError(
                f"historical dataset {key} has unresolved source entitlement: {status}"
            )
        if status == ENTITLEMENT_REVIEW_REQUIRED:
            review_required.append(key)

        usage = (snapshot["policy"].get(key) or {}).get("usage_policy")
        allowed_usage = (
            usage == USAGE_PUBLIC
            or (
                usage == USAGE_USER_SCOPED
                and purpose
                in {PURPOSE_INTERNAL_RESEARCH, PURPOSE_BACKTEST, PURPOSE_PRIVATE_USER}
            )
            or (
                usage == USAGE_INTERNAL_ONLY
                and purpose in {PURPOSE_INTERNAL_RESEARCH, PURPOSE_BACKTEST}
            )
        )
        if not allowed_usage:
            raise HistoricalDataGovernanceError(
                f"usage purpose {purpose} is not permitted for {key}: {usage}"
            )

        redistribution = (snapshot["policy"].get(key) or {}).get(
            "redistribution_status"
        )
        if redistribution != REDISTRIBUTION_ALLOWED:
            redistribution_pending.append(key)
            if redistribution_gated:
                raise HistoricalDataGovernanceError(
                    f"redistribution is not approved for {key}: {redistribution}"
                )

    return AcquisitionPolicy(
        purpose=purpose,
        entitlement_review_required=tuple(review_required),
        redistribution_review_required=tuple(redistribution_pending),
    )


def authorize_ingestion(
    db: Session,
    dataset_keys: list[str],
    *,
    purpose: str,
) -> AcquisitionAuthorization:
    """Authorize acquisition and capture the state that authorized it.

    One catalog read produces the snapshot; the gate validates THAT snapshot.
    The returned object is immutable and is what the manifest must record.
    """
    if purpose not in _ALLOWED_PURPOSES:
        raise HistoricalDataGovernanceError(f"unknown usage purpose: {purpose}")
    if not dataset_keys:
        raise HistoricalDataGovernanceError("at least one dataset key is required")
    unique_keys = list(dict.fromkeys(dataset_keys))
    for key in unique_keys:
        get_dataset(db, key)
    source, entitlement, policy, dataset_mapping = _snapshot_policy(db, unique_keys)
    snapshot = _snapshot_dict(source, entitlement, policy, dataset_mapping)
    return AcquisitionAuthorization(
        policy=_assert_snapshot_allowed(snapshot, unique_keys, purpose=purpose),
        snapshot=snapshot,
    )


def assert_recomputation_safe(
    db: Session,
    dataset_key: str,
    *,
    _seen: set[str] | None = None,
) -> None:
    """Verify that a dataset is reconstructible from governed dependencies."""
    row = get_dataset(db, dataset_key)
    seen = set() if _seen is None else set(_seen)
    if dataset_key in seen:
        raise HistoricalDataGovernanceError(
            f"cyclic historical-data dependency detected at {dataset_key}"
        )
    seen.add(dataset_key)

    if row.recomputable is not True:
        raise HistoricalDataGovernanceError(
            f"dataset {dataset_key} is not marked recomputable"
        )

    if row.dataset_tier == "RAW":
        if row.raw_immutable is not True:
            raise HistoricalDataGovernanceError(
                f"raw dataset {dataset_key} is not marked immutable"
            )
        return

    dependencies = _load_dependencies(row)
    if not dependencies:
        raise HistoricalDataGovernanceError(
            f"derived dataset {dataset_key} has no governed dependencies"
        )
    for dependency in dependencies:
        assert_recomputation_safe(db, dependency, _seen=seen)


def _snapshot_policy(
    db: Session,
    dataset_keys: list[str],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Snapshot the immutable dataset-mapping a run will be interpreted against.

    The run-scoped metric derivation in
    :func:`refresh_ingestion_run_metrics` must be stable for the lifetime of a
    run: a catalog edit after the run begins (including deactivating a row) must
    not change how the run's evidence is interpreted, and deactivating a row
    must not break refresh of an existing run.

    The snapshot therefore records the minimum immutable mapping needed to
    reconstruct the per-dataset ``pipeline`` and ``completeness_data_type``
    assignments at run start (the two fields that tell refresh which ingestion
    operations and checkpoints belong to which dataset). The source/entitlement
    and usage/redistribution/retention policy snapshots are extended to include
    ``dataset_tier`` so the retention path can also be validated against the
    snapshot rather than a later catalog edit.
    """
    source: dict[str, Any] = {}
    entitlement: dict[str, Any] = {}
    policy: dict[str, Any] = {}
    dataset_mapping: dict[str, Any] = {}

    for key in dataset_keys:
        row = get_dataset(db, key)
        source[key] = {
            "source": row.source,
            "source_reference": row.source_reference,
            "source_version": row.source_version,
        }
        entitlement[key] = {
            "requirement": row.entitlement_requirement,
            "status": row.entitlement_status,
            "license_status": row.license_status,
        }
        policy[key] = {
            "usage_policy": row.usage_policy,
            "redistribution_status": row.redistribution_status,
            "retention_policy": row.retention_policy,
            "retention_days": row.retention_days,
            "retention_enforced": row.retention_enforced,
            "dataset_tier": row.dataset_tier,
        }
        dataset_mapping[key] = {
            "pipeline": row.pipeline,
            "completeness_data_type": row.completeness_data_type,
            "dataset_tier": row.dataset_tier,
        }
    return source, entitlement, policy, dataset_mapping


def claim_is_owned(
    db: Session,
    background_job_id: str,
    *,
    worker_id: str,
    now: datetime | None = None,
) -> bool:
    """Shared ownership predicate: does ``worker_id`` still own a live claim?

    One predicate is used by every claim-fenced write in this module and by
    the execution path, so "is the claim still valid?" has exactly one
    definition. ``False`` is unambiguous ownership loss, never "found no
    work", which lets a stale worker stop before it creates a manifest or
    starts broker work.
    """
    if not worker_id:
        return False
    now = now or _utcnow_naive()
    from app.models import BackgroundJob, JobStatus

    return (
        db.scalar(
            select(BackgroundJob.id).where(
                BackgroundJob.id == background_job_id,
                BackgroundJob.status == JobStatus.RUNNING.value,
                BackgroundJob.lease_owner == worker_id,
                BackgroundJob.lease_expires_at.isnot(None),
                BackgroundJob.lease_expires_at > now,
            )
        )
        is not None
    )


def _claim_owned_predicate(
    background_job_id: str,
    worker_id: str,
    now: datetime,
):
    """SQL predicate: this worker still owns a live claim on the job.

    Used INSIDE the manifest terminal ``UPDATE`` so the ownership decision and
    the terminal write are ONE atomic statement. That matters on engines where
    ``SELECT ... FOR UPDATE`` is a no-op (SQLite): even without a row lock, a
    claim taken over between the check and the write makes the UPDATE match
    zero rows instead of recording a stale attempt's outcome.
    """
    from app.models import BackgroundJob, JobStatus

    return (
        select(BackgroundJob.id)
        .where(
            BackgroundJob.id == background_job_id,
            BackgroundJob.status == JobStatus.RUNNING.value,
            BackgroundJob.lease_owner == worker_id,
            BackgroundJob.lease_expires_at.isnot(None),
            BackgroundJob.lease_expires_at > now,
        )
        .exists()
    )


def _lock_owned_claim(
    db: Session,
    background_job_id: str | None,
    worker_id: str | None,
) -> bool:
    """Lock the queue row and re-verify the claim, in the caller's transaction.

    ``SELECT ... FOR UPDATE`` takes a row-level write lock on the job and this
    function deliberately does NOT commit, so the lock survives for as long as
    the caller's transaction does. On PostgreSQL that means no other worker can
    claim the job (and no heartbeat can move it to another owner) between this
    decision and the manifest commit.

    The lease deadline is compared against a clock read AFTER the lock is
    granted, so a claim that expired while this statement waited for the lock
    is rejected rather than accepted on a stale timestamp.

    Returns False when the caller does not own a live claim (or when no owner
    identity was supplied); callers must treat that as ownership loss.
    """
    if not background_job_id or not worker_id:
        return False

    from app.models import BackgroundJob, JobStatus

    still_mine = db.scalar(
        select(BackgroundJob.id)
        .where(
            BackgroundJob.id == background_job_id,
            BackgroundJob.status == JobStatus.RUNNING.value,
            BackgroundJob.lease_owner == worker_id,
        )
        .with_for_update()
    )
    if still_mine is None:
        return False

    fresh_now = _utcnow_naive()
    return (
        db.scalar(
            select(BackgroundJob.id).where(
                BackgroundJob.id == background_job_id,
                BackgroundJob.status == JobStatus.RUNNING.value,
                BackgroundJob.lease_owner == worker_id,
                BackgroundJob.lease_expires_at.isnot(None),
                BackgroundJob.lease_expires_at > fresh_now,
            )
        )
        is not None
    )


def terminalize_manifests_for_job(
    db: Session,
    background_job_id: str,
    *,
    error_message: str,
    now: datetime | None = None,
) -> int:
    """Terminalize every RUNNING manifest owned by a job that has no live claim.

    Used by the queue when a claim is dead-lettered for exhausting its attempt
    budget: the crashed attempt's manifest must not stay RUNNING with no worker
    able to finalize it. No ownership predicate applies here BY DESIGN — the
    queue transition is the authority that the claim is gone. The caller runs
    this in the SAME transaction as that transition, so the queue row and the
    manifest reach their terminal states together or not at all.
    """
    now = now or _utcnow_naive()
    from sqlalchemy import update as _sqlalchemy_update

    result = db.execute(
        _sqlalchemy_update(HistoricalIngestionRun)
        .where(HistoricalIngestionRun.background_job_id == background_job_id)
        .where(HistoricalIngestionRun.status == RUN_RUNNING)
        .values(status=RUN_FAILED, error_message=error_message, completed_at=now)
    )
    return result.rowcount or 0


def recover_abandoned_manifest(
    db: Session,
    background_job_id: str,
    *,
    worker_id: str | None = None,
    now: datetime | None = None,
) -> int:
    """Terminalize a crashed attempt's manifest when ownership transfers.

    When a durable ``HISTORICAL_INGESTION`` job's lease expires and another
    worker reclaims it, the new attempt must not coexist with the old attempt's
    still-RUNNING manifest. This helper is called by the durable execution path
    AFTER the new worker has claimed ownership and BEFORE it creates its own
    manifest, so the old attempt's manifest is terminalized as FAILED (abandoned)
    and the replacement attempt becomes the sole RUNNING manifest for the job.

    A stale worker whose lease has expired (or whose job was reclaimed) is never
    allowed to touch manifests: ownership is verified with the same conditional
    lease check ``complete_job`` uses, and unverified callers are no-ops.

    The old manifests are identified by ``started_at < now`` so the manifest the
    replacement attempt is about to create (whose ``started_at`` will be ``>= now``)
    is never touched.
    """
    if not worker_id:
        return 0
    now = now or _utcnow_naive()

    # Ownership check and recovery write share ONE transaction. The job row is
    # locked through the write, so the claim cannot be taken over between the
    # check and the manifest update: an expired claim can never terminalize
    # manifests after another worker has taken ownership.
    from app.models import BackgroundJob, JobStatus

    still_owned = db.scalar(
        select(BackgroundJob.id)
        .where(
            BackgroundJob.id == background_job_id,
            BackgroundJob.status == JobStatus.RUNNING.value,
            BackgroundJob.lease_owner == worker_id,
            BackgroundJob.lease_expires_at.isnot(None),
            BackgroundJob.lease_expires_at > now,
        )
        .with_for_update()
    )
    if still_owned is None:
        return 0

    from sqlalchemy import update as _sqlalchemy_update

    result = db.execute(
        _sqlalchemy_update(HistoricalIngestionRun)
        .where(HistoricalIngestionRun.background_job_id == background_job_id)
        .where(HistoricalIngestionRun.status == RUN_RUNNING)
        .where(HistoricalIngestionRun.started_at < now)
        .values(
            status=RUN_FAILED,
            error_message="abandoned by worker recovery: previous attempt did not finalize",
            completed_at=now,
        )
    )
    db.commit()
    return result.rowcount or 0


def start_ingestion_run(
    db: Session,
    *,
    dataset_keys: list[str],
    background_job_id: str | None = None,
    purpose: str = PURPOSE_INTERNAL_RESEARCH,
    coverage_start: str | None = None,
    coverage_end: str | None = None,
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    verified_snapshot: dict[str, Any] | None = None,
) -> HistoricalIngestionRun:
    """Create an auditable run manifest with immutable policy snapshots.

    The returned run id is the immutable identity of the manifest and is
    available even when the post-commit refresh fails (see the refresh-error
    handling in this function).

    When called by the durable ``HISTORICAL_INGESTION`` path with a
    ``background_job_id``, the caller is responsible for calling
    :func:`recover_abandoned_manifest` BEFORE this function so a crashed
    attempt's manifest is terminalized before the replacement attempt creates
    its own manifest.
    """
    if not dataset_keys:
        raise HistoricalDataGovernanceError("at least one dataset key is required")
    if purpose not in _ALLOWED_PURPOSES:
        raise HistoricalDataGovernanceError(f"unknown usage purpose: {purpose}")

    unique_keys = list(dict.fromkeys(dataset_keys))
    for key in unique_keys:
        get_dataset(db, key)

    source, entitlement, policy, dataset_mapping = _snapshot_policy(db, unique_keys)
    if verified_snapshot is not None:
        # The manifest must record the policy that AUTHORIZED acquisition. If
        # the catalog changed between authorization and manifest creation, the
        # earlier approval is invalid: refuse rather than run broker work under
        # a policy nobody validated.
        current = _snapshot_dict(source, entitlement, policy, dataset_mapping)
        if current != verified_snapshot:
            raise HistoricalDataGovernanceError(
                "dataset governance policy changed between acquisition "
                "authorization and manifest creation; earlier approval is "
                "invalid and execution is refused"
            )

    # The run id is generated BEFORE the insert/commit and kept in a local
    # scalar. ``expire_on_commit=True`` expires the instance, so reading
    # ``manifest.run_id`` after the commit can emit a refresh query; a failure
    # there would strand a committed RUNNING manifest and hide its identity.
    new_run_id = run_id or uuid4().hex
    manifest = HistoricalIngestionRun(
        run_id=new_run_id,
        background_job_id=background_job_id,
        dataset_keys_json=json.dumps(unique_keys, sort_keys=True),
        source_snapshot_json=json.dumps(source, sort_keys=True),
        entitlement_snapshot_json=json.dumps(entitlement, sort_keys=True),
        policy_snapshot_json=json.dumps(policy, sort_keys=True),
        dataset_mapping_snapshot_json=json.dumps(dataset_mapping, sort_keys=True),
        purpose=purpose,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        status=RUN_RUNNING,
        metadata_json=json.dumps(metadata or {}, sort_keys=True),
    )
    db.add(manifest)
    db.commit()
    # The run id is the immutable identity of this manifest. It was captured
    # before the commit, so a failed post-commit refresh cannot strand a
    # committed RUNNING manifest or leave the caller unsure which run exists.
    manifest_run_id = new_run_id
    try:
        db.refresh(manifest)
    except Exception:
        logger.exception(
            "historical ingestion manifest %s committed RUNNING but the "
            "post-commit refresh failed; terminalizing as failed instead of "
            "leaving it RUNNING",
            manifest_run_id,
        )
        try:
            force_terminal_ingestion_run(
                db,
                manifest_run_id,
                status=RUN_FAILED,
                error_message="historical ingestion manifest committed RUNNING but post-commit refresh failed",
            )
        except Exception:
            logger.exception(
                "could not terminalize historical ingestion manifest %s "
                "after a refresh failure; the manifest may be stranded RUNNING",
                manifest_run_id,
            )
        raise
    return manifest


def _run_dataset_keys(run: HistoricalIngestionRun) -> list[str]:
    try:
        keys = json.loads(run.dataset_keys_json or "[]")
    except (TypeError, ValueError) as exc:
        raise HistoricalDataGovernanceError(
            f"invalid dataset_keys_json for run {run.run_id}: {exc}"
        ) from exc
    if not isinstance(keys, list) or any(not isinstance(item, str) for item in keys):
        raise HistoricalDataGovernanceError(
            f"dataset_keys_json for run {run.run_id} must be a string list"
        )
    return keys


def refresh_ingestion_run_metrics(
    db: Session,
    run_id: str,
    *,
    commit: bool = True,
) -> HistoricalIngestionRun:
    """Derive manifest metrics from evidence this run produced.

    ``commit=False`` leaves the metric writes in the CALLER's transaction, so a
    finalizer can hold the queue-row lock across the metrics aggregation, the
    terminal manifest write and the commit. Committing here would release that
    lock in the middle of finalization and reopen exactly the takeover window
    the lock exists to close.

    Every count below is scoped to ``run_id``. ``DataCompleteness`` is
    deliberately NOT consulted: it is a cumulative table keyed on
    ``(instrument_key, session_date, data_type)`` with no run identity, so its
    rows describe the table's current state rather than any single
    acquisition. Aggregating it by dataset and date window let an unrelated
    historical run's rows downgrade this run to ``PARTIAL``.

    The authoritative run-scoped evidence is what the ingestion pipeline
    already writes:

    * ``IngestionLog`` — one append-only row per acquisition operation,
      carrying the run id, the operation name, its terminal status and the
      rows it retrieved.
    * ``IngestionCheckpoint`` — instrument-level progress carrying the run
      id, the declared item total, and completion state.

    A run that produced neither stays ``UNKNOWN`` rather than being reported
    complete.

    ``expected_records`` and ``actual_records`` describe the SAME population:
    the work covered by this run's checkpoints. ``expected_records`` is the
    declared ``items_total`` of the run's checkpoint-backed pipelines, and
    ``actual_records`` is the ``rows_fetched`` reported by the IngestionLog
    operations that publish exactly those pipelines. Rows fetched by an
    operation with no checkpoint-backed expectation (contract metadata, NIFTY
    candles) are excluded, because measuring them against an expectation they
    were never part of would report a surplus rather than a shortfall. Those
    operations still count towards ``completeness_status``.
    """
    run = db.scalar(
        select(HistoricalIngestionRun).where(HistoricalIngestionRun.run_id == run_id)
    )
    if run is None:
        raise HistoricalDataGovernanceError(f"unknown ingestion run: {run_id}")

    dataset_keys = _run_dataset_keys(run)

    # Historical metric interpretation must be stable for the lifetime of a run.
    # The run snapshots the immutable dataset-mapping at run start (pipeline +
    # completeness_data_type per dataset), so a catalog edit after the run begins
    # (including deactivating a row) cannot alter how this run's evidence is
    # interpreted, and deactivating a row cannot break refresh of an existing run.
    # A NEW run will snapshot the then-current catalog, so it sees any later
    # mapping; an existing run keeps the mapping it started with.
    mapping = json.loads(run.dataset_mapping_snapshot_json or "{}")
    if not isinstance(mapping, dict):
        raise HistoricalDataGovernanceError(
            f"invalid dataset_mapping_snapshot_json for run {run_id}"
        )

    pipelines: list[str] = []
    operations: list[str] = []
    # Run-scoped pipeline -> the IngestionLog operation that publishes it. This
    # is what resolves a checkpoint-backed pipeline back to the log rows that
    # retrieved its rows.
    operation_by_pipeline: dict[str, str] = {}
    for key in dataset_keys:
        mapping_for_key = mapping.get(key)
        if not isinstance(mapping_for_key, dict):
            raise HistoricalDataGovernanceError(
                f"missing dataset mapping for {key!r} in run {run_id}"
            )
        pipeline = mapping_for_key.get("pipeline")
        data_type = mapping_for_key.get("completeness_data_type")
        if pipeline:
            pipelines.append(pipeline)
        if data_type:
            operations.append(data_type)
            if pipeline:
                operation_by_pipeline.setdefault(pipeline, data_type)

    # The pipelines that actually produced run-scoped checkpoint rows. Only
    # these declared an expectation, so only these have an actual that can be
    # measured against it. This is `pipelines` narrowed to the ones that wrote
    # a checkpoint under this run id, so the checkpoint counts below are
    # unchanged by the narrowing.
    # Run-scoped checkpoint evidence is the UNION of live checkpoint rows and
    # the append-only history snapshots. The mutable checkpoint row is re-used
    # by later runs, so it alone cannot speak for a finished run: a forced
    # re-run that reassigns the row would otherwise silently rewrite this run's
    # expected/missing counts. Live rows win for the current run; history is
    # what keeps an older run's evidence intact.
    checkpoint_pipelines: list[str] = []
    checkpoint_total = 0
    checkpoint_completed = 0
    merged_checkpoints: dict[tuple[str, str], dict[str, Any]] = {}
    if pipelines:
        # Review 4841889148: live rows and archived snapshots were read by TWO
        # statements, so under READ COMMITTED an archive that commits between
        # them (live row reassigned or deleted, history row inserted) made this
        # run's evidence vanish from both reads. ONE UNION ALL statement is one
        # snapshot: a row is either live or already archived at that instant,
        # never neither.
        live_rows = select(
            literal("live").label("source"),
            IngestionCheckpoint.pipeline.label("pipeline"),
            IngestionCheckpoint.instrument_key.label("instrument_key"),
            IngestionCheckpoint.status.label("status"),
            IngestionCheckpoint.items_processed.label("items_processed"),
            IngestionCheckpoint.items_total.label("items_total"),
        ).where(
            IngestionCheckpoint.run_id == run_id,
            IngestionCheckpoint.pipeline.in_(pipelines),
        )
        history_rows = select(
            literal("history").label("source"),
            IngestionCheckpointHistory.pipeline.label("pipeline"),
            IngestionCheckpointHistory.instrument_key.label("instrument_key"),
            IngestionCheckpointHistory.status.label("status"),
            IngestionCheckpointHistory.items_processed.label("items_processed"),
            IngestionCheckpointHistory.items_total.label("items_total"),
        ).where(
            IngestionCheckpointHistory.run_id == run_id,
            IngestionCheckpointHistory.pipeline.in_(pipelines),
        )
        merged_from_history: dict[tuple[str, str], dict[str, Any]] = {}
        merged_from_live: dict[tuple[str, str], dict[str, Any]] = {}
        for row in db.execute(live_rows.union_all(history_rows)).all():
            target = (
                merged_from_live if row.source == "live" else merged_from_history
            )
            target[(row.pipeline, row.instrument_key)] = {
                "status": row.status,
                "items_processed": int(row.items_processed or 0),
                "items_total": int(row.items_total or 0),
            }
        # Per-run history wins over the live row. The live marker is mutable
        # and shared: another run can reassign it between this run's load and
        # flush, leaving one run id paired with another run's counts (review
        # 4853428104). A history snapshot is written once under this run id and
        # never reassigned, so it is the authoritative per-run evidence; the
        # live row is used only for instruments this run has no snapshot for.
        merged_checkpoints.update(merged_from_live)
        merged_checkpoints.update(merged_from_history)
        checkpoint_pipelines = sorted(
            {pipeline for pipeline, _ in merged_checkpoints}
        )
        checkpoint_total = len(merged_checkpoints)
        checkpoint_completed = sum(
            1
            for value in merged_checkpoints.values()
            if value["status"] == "COMPLETED"
        )

    # --- run-scoped operation evidence -------------------------------------
    operations_total = 0
    operations_incomplete = 0
    if operations:
        operations_total = int(
            db.scalar(
                select(func.count(IngestionLog.id)).where(
                    IngestionLog.run_id == run_id,
                    IngestionLog.operation.in_(operations),
                )
            )
            or 0
        )
        operations_incomplete = int(
            db.scalar(
                select(func.count(IngestionLog.id)).where(
                    IngestionLog.run_id == run_id,
                    IngestionLog.operation.in_(operations),
                    IngestionLog.status.in_(("PARTIAL", "FAILED")),
                )
            )
            or 0
        )

    # --- run-scoped instrument evidence ------------------------------------
    # `items_total` is the row total the producer declared for an instrument
    # and `items_processed` is how much of it it actually got through. Only
    # rows whose run id matches are counted, so a checkpoint left behind by an
    # earlier run can never speak for this one.
    #
    # Missing rows are the unprocessed remainder, not the declared total: a
    # checkpoint that retrieved 80 of 90 rows contributed 80 rows and is 10
    # short, so counting its full `items_total` would report work that
    # actually happened as missing. The remainder is computed in Python
    # (`max(0, ...)`) rather than with a SQL `CASE` expression, which keeps
    # the arithmetic identical to the checkpoint values and portable across
    # SQLite, PostgreSQL and CockroachDB.
    declared_total = sum(
        value["items_total"] for value in merged_checkpoints.values()
    )
    # The unprocessed remainder of the checkpoints that did not complete. A
    # completed checkpoint contributes nothing; an incomplete one is short by
    # exactly what it did not process.
    unprocessed_total = sum(
        max(0, value["items_total"] - value["items_processed"])
        for value in merged_checkpoints.values()
        if value["status"] != "COMPLETED"
    )

    # Actual rows come from the same checkpoints that declared the
    # expectation, never from IngestionLog.rows_fetched. A log row covers a
    # whole operation, including instruments that declared no total, so the
    # fetched sum measured a different population than `expected` and could
    # report actual > expected while work was still outstanding (review
    # 4853428111). Both fields now describe the declaring instruments only.
    actual = sum(value["items_processed"] for value in merged_checkpoints.values())

    # Rows this run expected to retrieve. Declared by the producer on the
    # checkpoints of the checkpoint-backed pipelines, and measured against the
    # rows those same pipelines' operations fetched. Absent means the run
    # declared no expectation, which is not the same as an expectation of zero.
    expected = declared_total if declared_total > 0 else None
    # Rows this run declared but did not obtain: the unprocessed remainder of
    # the checkpoints that did not complete. A completed checkpoint
    # contributes nothing. Under-counting stays the safe direction: an
    # instrument that failed before declaring a total has no remainder to
    # report and contributes nothing rather than an invented number.
    missing = int(unprocessed_total or 0)

    incomplete_units = operations_incomplete + (checkpoint_total - checkpoint_completed)
    evidence_units = operations_total + checkpoint_total
    if evidence_units == 0:
        completeness_status = "UNKNOWN"
    elif incomplete_units > 0:
        completeness_status = "PARTIAL"
    else:
        completeness_status = "COMPLETE"

    run.expected_records = expected
    run.actual_records = actual
    run.missing_records = missing
    run.checkpoints_total = checkpoint_total
    run.checkpoints_completed = checkpoint_completed
    run.completeness_status = completeness_status
    if commit:
        db.commit()
        db.refresh(run)
    return run


def _effective_terminal_status(requested: str, completeness_status: str) -> str:
    """Derive the status actually stored for a terminal manifest.

    A run asked to finish ``SUCCEEDED`` whose own refreshed evidence says the
    acquisition was ``PARTIAL`` must not be recorded as a clean success. Both
    the normal finalizer and the last-resort fallback derive the stored status
    here, and the fallback reads the completeness the metric refresh already
    committed, so the two entry points cannot disagree about the same run.
    """
    if requested == RUN_SUCCEEDED and completeness_status == "PARTIAL":
        return RUN_PARTIAL
    return requested


def finish_ingestion_run(
    db: Session,
    run_id: str,
    *,
    status: str,
    error_message: str | None = None,
    owner_job_id: str | None = None,
    owner_worker_id: str | None = None,
) -> HistoricalIngestionRun:
    """Terminalize a manifest, optionally fenced by queue-row ownership.

    When ``owner_job_id``/``owner_worker_id`` are supplied the whole
    finalization is ONE transaction that starts by locking the queue row:

    1. ``SELECT ... FOR UPDATE`` on the job plus an ownership re-verification
       against a clock read after the lock was granted (:func:`_lock_owned_claim`);
    2. the metric refresh, WITHOUT its own commit (``commit=False``);
    3. the terminal manifest UPDATE, which additionally requires the claim to
       still be live (:func:`_claim_owned_predicate`) so the ownership decision
       and the terminal write cannot be separated even on engines without row
       locks;
    4. a single commit, which releases the row lock only once the manifest is
       terminal.

    A caller that has lost ownership does not get to record the outcome it
    computed: its OWN manifest is recorded FAILED with an ownership-loss note.
    It can never touch a replacement attempt's manifest, because that attempt
    creates its own ``run_id`` and this write is keyed on ``run_id`` alone.

    Non-worker callers (no owner identity) keep the previous two-commit
    behaviour unchanged.
    """
    if status not in {RUN_SUCCEEDED, RUN_FAILED, RUN_PARTIAL}:
        raise HistoricalDataGovernanceError(f"invalid ingestion-run status: {status}")

    fenced = owner_job_id is not None and owner_worker_id is not None
    owned = True
    if fenced and not _lock_owned_claim(db, owner_job_id, owner_worker_id):
        owned = False
        status = RUN_FAILED
        lost_note = (
            "ownership lost before finalization; this attempt's manifest is "
            "recorded FAILED"
        )
        error_message = (
            f"{error_message}; {lost_note}" if error_message else lost_note
        )

    # Review 4841889156: the owner-less path used to commit the metric refresh
    # FIRST (``commit=True``), so when the terminal UPDATE below matched no
    # still-RUNNING manifest the metrics were already durable while the status
    # was not — a run whose evidence changed but which stayed RUNNING. Both
    # paths now hold the metric writes in this transaction until the terminal
    # write has succeeded.
    run = refresh_ingestion_run_metrics(db, run_id, commit=False)
    effective = _effective_terminal_status(status, run.completeness_status)
    # Fence the terminal write itself, not just the read that preceded it: the
    # UPDATE only matches a manifest still RUNNING. A stale worker whose claim
    # was reclaimed can therefore never overwrite the FAILED/ABANDONED state a
    # newer owner already recorded (a zero-row update is reported as lost
    # ownership, never as success).
    statement = (
        update(HistoricalIngestionRun)
        .where(HistoricalIngestionRun.run_id == run_id)
        .where(HistoricalIngestionRun.status == RUN_RUNNING)
        .values(
            status=effective,
            error_message=error_message,
            completed_at=_utcnow_naive(),
        )
    )
    if fenced and owned:
        # The row lock (PostgreSQL) already makes this redundant; the predicate
        # is what makes the same guarantee hold where FOR UPDATE is a no-op.
        statement = statement.where(
            _claim_owned_predicate(owner_job_id, owner_worker_id, _utcnow_naive())
        )
    result = db.execute(statement)
    if (result.rowcount or 0) != 1:
        # Discard the metric writes with the rejected terminal write: neither
        # is recorded. Then distinguish the two reasons the row did not match:
        # a manifest another owner already terminalized (leave it alone) or a
        # manifest that is STILL RUNNING because this attempt's claim lapsed
        # mid-finalization (never leave it RUNNING with no owner).
        db.rollback()
        abandoned = _abandon_still_running_manifest(
            db,
            run_id,
            note=(
                (f"{error_message}; " if error_message else "")
                + "this attempt's claim lapsed during finalization; the "
                "abandoned attempt is recorded FAILED"
            ),
        )
        raise IngestionRunLost(
            f"ingestion run {run_id} was already terminalized by another "
            "owner; this attempt's outcome was not recorded"
            if not abandoned
            else (
                f"ingestion run {run_id}: this attempt's claim lapsed during "
                "finalization; the abandoned attempt was recorded FAILED"
            )
        )
    db.commit()
    db.refresh(run)
    return run


def _abandon_still_running_manifest(
    db: Session,
    run_id: str,
    *,
    note: str,
) -> bool:
    """Record FAILED for a manifest that is STILL RUNNING but unfenceable.

    A claim lease can expire DURING finalization. The fenced terminal write
    then matches no row even though the manifest is still ``RUNNING`` and no
    other owner has recorded anything, and the queue worker treats
    :class:`IngestionRunLost` as successful terminalization — so the manifest
    stayed ``RUNNING`` until a later claim recovered it (review 4852080215).

    Writing the abandoned attempt's FAILED state here is legitimate exactly
    because the manifest is provably NOT terminal: the UPDATE is restricted to
    ``RUNNING``, so a manifest another owner already terminalized is never
    overwritten. Returns True when this attempt's FAILED state was recorded.
    """
    result = db.execute(
        update(HistoricalIngestionRun)
        .where(HistoricalIngestionRun.run_id == run_id)
        .where(HistoricalIngestionRun.status == RUN_RUNNING)
        .values(
            status=RUN_FAILED,
            error_message=note[:2000],
            completed_at=_utcnow_naive(),
        )
    )
    db.commit()
    return (result.rowcount or 0) == 1


def force_terminal_ingestion_run(
    db: Session,
    run_id: str,
    *,
    status: str,
    error_message: str | None = None,
    owner_job_id: str | None = None,
    owner_worker_id: str | None = None,
) -> HistoricalIngestionRun:
    """Record a terminal state without refreshing metrics.

    Last-resort terminalization for a caller whose metric refresh or commit
    failed: a manifest must never be left RUNNING with no owner and no
    terminal error. Evidence metrics are left exactly as the failed refresh
    left them rather than being guessed.

    The stored status is derived from a fresh recompute of the run's own
    evidence (review 4854721613), so a run whose evidence says PARTIAL is
    not recorded as a clean SUCCEEDED here: the fallback and the normal
    finalizer agree on the same derived terminal status.

    When owner identity is supplied the same ownership fence as the normal
    finalizer applies: the queue row is locked and re-verified in this
    transaction, the terminal write additionally requires a live claim, and a
    caller that has lost ownership may only record its OWN manifest as FAILED.
    """
    if status not in {RUN_SUCCEEDED, RUN_FAILED, RUN_PARTIAL}:
        raise HistoricalDataGovernanceError(f"invalid ingestion-run status: {status}")
    db.rollback()

    fenced = owner_job_id is not None and owner_worker_id is not None
    owned = True
    if fenced and not _lock_owned_claim(db, owner_job_id, owner_worker_id):
        owned = False
        status = RUN_FAILED
        lost_note = (
            "ownership lost before finalization; this attempt's manifest is "
            "recorded FAILED"
        )
        error_message = (
            f"{error_message}; {lost_note}" if error_message else lost_note
        )

    run = db.scalar(
        select(HistoricalIngestionRun).where(HistoricalIngestionRun.run_id == run_id)
    )
    if run is None:
        raise HistoricalDataGovernanceError(f"unknown ingestion run: {run_id}")
    # Review 4854721613: the normal finalizer now refreshes metrics with
    # commit=False, so a failed terminal commit rolls the computed metrics
    # back with it and this read sees the manifest's previous UNKNOWN
    # completeness. Deriving the stored status from that stale value would
    # record clean SUCCEEDED for a run whose durable evidence is partial.
    # Recompute the evidence here, in this fresh transaction, before
    # deriving the status. The refresh commits its own metrics, so the
    # rollback above cannot discard them a second time. If the recompute
    # itself fails, refresh_ingestion_run_metrics raises and no terminal
    # status is recorded at all — success stays unresolved, never false.
    stored_completeness = run.completeness_status
    try:
        run = refresh_ingestion_run_metrics(db, run_id, commit=True)
    except HistoricalDataGovernanceError:
        # A legacy run has no mapping snapshot, so refresh fails closed by
        # design. That run must still close: leave its stored completeness
        # unchanged below instead of stranding it RUNNING. Any other
        # governance error still propagates and blocks the terminal write.
        try:
            mapping = json.loads(run.dataset_mapping_snapshot_json or "{}")
        except (TypeError, ValueError):
            mapping = None
        if not isinstance(mapping, dict) or any(
            not isinstance(mapping.get(key), dict) for key in _run_dataset_keys(run)
        ):
            db.rollback()
            run = db.scalar(
                select(HistoricalIngestionRun).where(
                    HistoricalIngestionRun.run_id == run_id
                )
            )
            if run is None:
                raise HistoricalDataGovernanceError(f"unknown ingestion run: {run_id}")
            run.completeness_status = stored_completeness
        else:
            raise
    effective = _effective_terminal_status(status, run.completeness_status)
    # Same ownership fence as the normal finalizer: only a still-RUNNING
    # manifest can be terminalized, so the last-resort write can never clobber
    # a state another owner already established.
    statement = (
        update(HistoricalIngestionRun)
        .where(HistoricalIngestionRun.run_id == run_id)
        .where(HistoricalIngestionRun.status == RUN_RUNNING)
        .values(
            status=effective,
            error_message=error_message,
            completed_at=_utcnow_naive(),
        )
    )
    if fenced and owned:
        statement = statement.where(
            _claim_owned_predicate(owner_job_id, owner_worker_id, _utcnow_naive())
        )
    result = db.execute(statement)
    db.commit()
    if (result.rowcount or 0) != 1:
        # Same two-way distinction as the normal finalizer: never leave an
        # abandoned manifest RUNNING, never overwrite another owner's terminal
        # state.
        abandoned = _abandon_still_running_manifest(
            db,
            run_id,
            note=(
                (f"{error_message}; " if error_message else "")
                + "this attempt's claim lapsed before the terminal write; the "
                "abandoned attempt is recorded FAILED"
            ),
        )
        raise IngestionRunLost(
            f"ingestion run {run_id} was already terminalized by another owner"
            if not abandoned
            else (
                f"ingestion run {run_id}: this attempt's claim lapsed before "
                "the terminal write; the abandoned attempt was recorded FAILED"
            )
        )
    db.refresh(run)
    return run


def plan_retention(
    db: Session,
    dataset_key: str,
    *,
    now: datetime | None = None,
) -> RetentionPlan:
    """Create a non-destructive retention plan for one governed dataset."""
    row = get_dataset(db, dataset_key)
    if row.retention_policy in {RETENTION_KEEP, RETENTION_LEGAL_HOLD}:
        return RetentionPlan(
            dataset_key=dataset_key,
            tier=row.dataset_tier,
            policy=row.retention_policy,
            cutoff=None,
            candidate_rows=0,
            executable=False,
            reason="retention policy does not permit deletion",
        )

    if row.retention_policy != RETENTION_DELETE_AFTER_DAYS:
        raise HistoricalDataGovernanceError(
            f"unsupported retention policy for {dataset_key}: {row.retention_policy}"
        )
    if row.retention_days is None or row.retention_days < 1:
        raise HistoricalDataGovernanceError(
            f"retention_days must be >= 1 for {dataset_key}"
        )
    if dataset_key not in _RETENTION_TARGETS:
        raise HistoricalDataGovernanceError(
            f"retention target is not allow-listed: {dataset_key}"
        )

    model, timestamp_name, clock_convention = _RETENTION_TARGETS[dataset_key]
    cutoff = _retention_cutoff(row.retention_days, clock_convention, now)
    timestamp_column = getattr(model, timestamp_name)
    candidate_rows = int(
        db.scalar(select(func.count()).select_from(model).where(timestamp_column < cutoff))
        or 0
    )
    reason = None if row.retention_enforced else "catalog enforcement is disabled"
    return RetentionPlan(
        dataset_key=dataset_key,
        tier=row.dataset_tier,
        policy=row.retention_policy,
        cutoff=cutoff,
        candidate_rows=candidate_rows,
        executable=(
            row.retention_enforced
            and row.dataset_tier != "RAW"
            and dataset_key not in _RAW_RETENTION_TARGETS
        ),
        reason=reason,
    )


def _retention_cutoff(
    retention_days: int,
    clock_convention: str,
    now: datetime | None,
) -> datetime:
    """Cutoff expressed in the clock the target column actually stores.

    ``now`` is an instant; it is normalized to naive UTC first and only then
    expressed in the clock the column uses. A naive-UTC cutoff compared with a
    naive-IST column is a 5h30 boundary error.
    """
    clock = _naive_utc(now) if now is not None else _utcnow_naive()
    if clock_convention == CLOCK_IST_NAIVE:
        return to_ist_naive(clock.replace(tzinfo=timezone.utc)) - timedelta(
            days=retention_days
        )
    return clock - timedelta(days=retention_days)


def enforce_retention(
    db: Session,
    dataset_key: str,
    *,
    now: datetime | None = None,
    execute: bool = False,
) -> RetentionPlan:
    """Apply an allow-listed retention policy only on explicit opt-in.

    A plan is NOT permanent authorization to delete. The deletion transaction
    locks the catalog row and revalidates the CURRENT policy, enforcement flag,
    raw-data protection and legal-hold state before removing anything, and the
    cutoff is recomputed from the locked row. A policy set to LEGAL_HOLD/KEEP
    or an enforcement flag turned off after planning therefore blocks the
    previously planned deletion. Database row locking (not a process-local
    lock) is what makes this safe across processes.
    """
    plan = plan_retention(db, dataset_key, now=now)
    if not execute or not plan.executable:
        return plan

    # Lock the catalog row for the rest of THIS transaction: validation and
    # deletion share one protected boundary, so an operator cannot change the
    # policy between them.
    row = db.scalar(
        select(HistoricalDatasetGovernance)
        .where(HistoricalDatasetGovernance.dataset_key == dataset_key)
        .with_for_update()
    )
    if row is None:
        raise HistoricalDataGovernanceError(
            f"unknown historical dataset during retention: {dataset_key}"
        )
    if row.retention_policy in {RETENTION_KEEP, RETENTION_LEGAL_HOLD}:
        raise HistoricalDataGovernanceError(
            f"retention policy for {dataset_key} no longer permits deletion: "
            f"{row.retention_policy}"
        )
    if row.retention_policy != RETENTION_DELETE_AFTER_DAYS:
        raise HistoricalDataGovernanceError(
            f"unsupported retention policy for {dataset_key}: {row.retention_policy}"
        )
    if not row.retention_enforced:
        raise HistoricalDataGovernanceError(
            f"retention enforcement was disabled for {dataset_key} after planning; "
            "planned deletion is refused"
        )
    if row.retention_days is None or row.retention_days < 1:
        raise HistoricalDataGovernanceError(
            f"retention_days must be >= 1 for {dataset_key}"
        )
    if dataset_key in _RAW_RETENTION_TARGETS or row.dataset_tier == "RAW":
        raise HistoricalDataGovernanceError(
            f"raw historical data cannot be deleted by the Day 48 retention service: "
            f"{dataset_key}"
        )

    model_roots = _RETENTION_TARGETS[dataset_key]
    # Recompute from the LOCKED row: the deletion uses the policy in force at
    # deletion time, never the possibly-stale plan's value.
    cutoff = _retention_cutoff(
        row.retention_days, model_roots[2], now
    )

    # Finding 5: executable deletion must satisfy the EXISTING recomputation
    # contract before a single row is removed. This reuses
    # ``assert_recomputation_safe`` — the single dependency-validation
    # authority — so a non-recomputable dataset, a missing or inactive
    # dependency, or a cyclic chain blocks deletion instead of destroying
    # the last copy.
    #
    # Raw targets are refused independently of this check by the static
    # guards above, so in practice the unconditional call only ever validates
    # derived targets. Those are exactly the targets that must have a live
    # recomputation path: refusing deletion when an unrelated (and therefore
    # never retained) dependency is inactive is the conservative direction —
    # it can withhold a deletion, never destroy the last copy.
    assert_recomputation_safe(db, dataset_key)

    model, timestamp_name, _clock_convention = model_roots
    timestamp_column = getattr(model, timestamp_name)
    # Review 4817880416: ``plan.candidate_rows`` was counted BEFORE this
    # transaction took the catalog row lock, so it may reflect a different
    # retention_days/cutoff/clock convention than the deletion below. Report
    # the count of exactly the rows this deletion targets.
    candidate_rows = int(
        db.scalar(
            select(func.count()).select_from(model).where(timestamp_column < cutoff)
        )
        or 0
    )
    result = db.execute(
        delete(model).where(timestamp_column < cutoff)
    )
    db.commit()
    return RetentionPlan(
        dataset_key=plan.dataset_key,
        tier=row.dataset_tier,
        policy=row.retention_policy,
        cutoff=cutoff,
        candidate_rows=candidate_rows,
        executable=plan.executable,
        reason=plan.reason,
        deleted_rows=int(result.rowcount or 0),
    )
