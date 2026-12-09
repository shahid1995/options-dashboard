"""Day 47 — durable background-job service.

Implements the queue/worker boundary on top of the ``background_jobs``
table (see ``app/models.py``). The database is the durable queue: every
transition is a plain transaction on the application database, so queued
jobs survive process restart by construction.

Boundaries
----------
* **Producer** — :func:`enqueue` is the only way work enters the queue.
  It is idempotent per ``idempotency_key``: a duplicate enqueue of a live
  job returns the existing row unchanged (racing INSERTs collapse through
  the unique constraint), and re-enqueueing a terminal job re-arms the
  same row instead of duplicating it.
* **Worker acquisition** — :func:`claim_next` hands a job to exactly one
  worker through a single conditional ``UPDATE ... WHERE`` (the same
  proven pattern as the ADR-017 migration-lock acquire): the winning
  worker sets a lease owner + deadline; losers observe ``rowcount == 0``
  and move on. A crashed worker's lease simply expires, making the job
  claimable again — no cleanup process is needed.
* **Heartbeat (lease renewal)** — while a claimed job executes, the worker
  renews its lease every ~lease/3 (floored) through :func:`renew_lease`, an
  atomic conditional UPDATE requiring the row to still be ``RUNNING``, still
  leased to the same worker, and unexpired at renewal time. Each renewal runs
  on its own session/transaction (execution work never shares it). The
  heartbeat stops the moment execution ends — normally or via exception — and
  a lost or failed renewal is logged, never fabricated into success. A crashed
  process stops renewing by construction, so its lease expires and the job is
  reclaimed: crash recovery is unchanged.
* **Completion / failure** — :func:`complete_job` and :func:`fail_job`
  are the only transitions out of ``RUNNING``. Retryable failures are
  rescheduled with bounded exponential backoff; non-retryable failures
  and exhausted attempt budgets become ``DEAD_LETTERED`` rows that stay
  inspectable (never silently deleted).
* **Execution** — :func:`execute_job` dispatches by job type. Day 47
  scope: ``HISTORICAL_INGESTION`` executes the real
  ``BackfillOrchestrator`` through the application service boundary (the
  same object the CLI drives); the CLI's checkpoint/resume semantics
  provide execution idempotency, so a retry after a crash never
  duplicates durable ingestion rows.

Attempt accounting: ``attempt_count`` is incremented atomically inside
the claim UPDATE (an "attempt" = one execution start). A job whose
attempt budget is exhausted is dead-lettered at claim time instead of
being started again, so a crash-looping worker cannot retry forever.

Retryability: a failure is retryable when it is transient — SQLSTATE
40001/40P01/55P03, serialization/deadlock/lock/connection markers, or
``JobExecutionError(retryable=True)``. Authentication failures are
explicitly NON-retryable (they require human re-authentication).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import and_, func, or_, select, update  # noqa: F401 (func: coalesce)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import BackgroundJob, JobStatus, JobType
from app.services.historical_data_governance import (
    PURPOSE_INTERNAL_RESEARCH,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_SUCCEEDED,
    HistoricalDataGovernanceError,
    IngestionRunLost,
    authorize_ingestion,
    claim_is_owned,
    dataset_keys_for_stages,
    finish_ingestion_run,
    force_terminal_ingestion_run,
    recover_abandoned_manifest,
    start_ingestion_run,
    terminalize_manifests_for_job,
)
from app.services.rate_limiter import GlobalRateLimiter  # stdlib-only module, no cycle
from app.utils.retry import retry_on_serialization  # noqa: E402 (patch point for tests)

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Defaults (overridable per job through the payload policy keys)
# --------------------------------------------------------------------------
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE_SECONDS = 30.0
DEFAULT_BACKOFF_CAP_SECONDS = 3600.0
DEFAULT_LEASE_SECONDS = 900
# Largest accepted lease: one day. This is a REFUSAL bound, not a clamp: a
# larger value (e.g. 10**30) overflows ``timedelta`` and would leave the due
# job at the queue head forever, blocking every later job.
MAX_LEASE_SECONDS = 86400

# Heartbeat period floor: a lease shorter than ~1.5s (test-scale only) still
# gets at least this long between renewal attempts instead of busy-looping.
_MIN_HEARTBEAT_INTERVAL_SECONDS = 0.5

# Consecutive claim failures a ONE-SHOT (``once=True``) drain tolerates before
# it fails loudly. A transient claim error must not be mistaken for an empty
# queue, and an unreachable database must not turn ``--once`` into an
# unbounded silent loop: after this many consecutive failures the worker
# raises ``WorkerClaimError`` so the CLI exits non-zero.
_ONCE_CLAIM_RETRY_LIMIT = 3

_TERMINAL_STATUSES = frozenset(
    {
        JobStatus.SUCCEEDED.value,
        JobStatus.DEAD_LETTERED.value,
        JobStatus.CANCELLED.value,
    }
)

# SQLSTATE codes treated as transient: serialization failure (CRDB/PG),
# deadlock detection, and lock-not-available.
_RETRYABLE_SQLSTATES = frozenset({"40001", "40P01", "55P03"})

# Historical-ingestion stages that a job payload may request (F9).
_KNOWN_STAGES = frozenset({"contracts", "nifty", "options"})

_RETRYABLE_MESSAGE_MARKERS = (
    "serialization",
    "could not serialize",
    "restart transaction",
    "deadlock",
    "lock not available",
    "tuple concurrently updated",
    "database table is locked",
    "database is locked",
    "connection reset",
    "connection refused",
    "server closed the connection",
    "terminating connection",
    "timed out",
    "timeout",
)


class JobExecutionError(RuntimeError):
    """Raised by job executors to signal failure with a retryability verdict."""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class ClaimDeferred(RuntimeError):
    """A claim could not be completed, but the queue is NOT known to be empty.

    ``claim_next`` returns ``None`` both when nothing is runnable and when the
    dead-letter transition of an exhausted job fails transiently (the row stays
    claimable). A caller that must not confuse those two outcomes opts in with
    ``claim_next(..., raise_on_defer=True)`` and receives this exception
    instead of an ambiguous ``None``.
    """


class WorkerClaimError(RuntimeError):
    """A one-shot worker ran out of bounded claim retries.

    Raised instead of reporting a completed drain: the queue state is unknown,
    so claiming success would be a false statement about the work left behind.
    """


@dataclass(frozen=True)
class JobPolicy:
    """Retry/lease policy resolved from a job's payload (with defaults)."""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS
    backoff_cap_seconds: float = DEFAULT_BACKOFF_CAP_SECONDS
    lease_seconds: int = DEFAULT_LEASE_SECONDS


@dataclass(frozen=True)
class ClaimResult:
    """Outcome of ONE claim attempt, including transitions it performed.

    ``dead_lettered_job_ids`` names exactly the attempt-budget dead-letter
    transitions THIS call committed while looking for runnable work. The
    worker loop accounts those in its summary from here rather than from a
    global row count, which another worker may have changed for unrelated
    rows.
    """

    job: BackgroundJob | None = None
    dead_lettered_job_ids: tuple[str, ...] = ()


def _utcnow() -> datetime:
    """Naive UTC timestamp.

    The job table stores naive UTC (matching what PostgreSQL/CRDB TIMESTAMPS
    hold after the driver strips tzinfo, and what SQLite string-comparison
    semantics require). All scheduling comparisons bind THIS application
    clock as a parameter, so claim/retry behavior is identical across
    SQLite, PostgreSQL and CockroachDB and free of server-clock skew.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _validated_lease_seconds(value: Any) -> int | None:
    """Return a representable lease duration, or ``None`` when it is not.

    The bound is explicit and the timestamp arithmetic is exercised, so a
    value that passes the numeric check but overflows ``timedelta`` is still
    refused. ``None`` means "invalid", never "clamp".
    """
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    if seconds < 1 or seconds > MAX_LEASE_SECONDS:
        return None
    try:
        _utcnow() + timedelta(seconds=seconds)
    except (OverflowError, ValueError):  # pragma: no cover - defensive
        return None
    return seconds


def _validated_max_attempts(value: Any) -> int | None:
    """Return a representable attempt budget, or None when it is not one.

    ``int(float('inf'))`` raises ``OverflowError`` rather than ``ValueError``,
    so an infinity stored in a payload escaped every caller's error handling
    and made the claiming worker raise on every poll (review 4841889133).
    """
    try:
        attempts = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # A representable budget below one keeps the existing floor at one attempt.
    return max(1, attempts)


# Largest accepted retry delay: 30 days. A delay is a REFUSAL bound for the
# same reason as ``MAX_LEASE_SECONDS``: ``timedelta(seconds=1e20)`` raises, so a
# policy that passes enqueue would strand the job in RUNNING on its first
# retryable failure (review 4852080199).
MAX_BACKOFF_SECONDS = 2_592_000.0


def _validated_backoff_seconds(value: Any) -> float | None:
    """Return a finite, representable retry delay, or ``None`` when it is not.

    ``float('inf')`` and ``float('nan')`` both pass a bare ``float()`` call and
    only fail later, inside ``timedelta``, when the worker tries to reschedule
    the job. ``None`` means "invalid", never "clamp".
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0.0 or seconds > MAX_BACKOFF_SECONDS:
        return None
    try:
        _utcnow() + timedelta(seconds=seconds)
    except (OverflowError, ValueError):  # pragma: no cover - defensive
        return None
    return seconds


def _validate_new_policy(payload: dict[str, Any] | None) -> None:
    """Fail closed on a NEWLY supplied unrepresentable retry/lease policy.

    A policy stored by an older/other writer is tolerated at claim time (it
    falls back to the default so queue progress is never blocked), but a new
    enqueue must not record one.
    """
    if not isinstance(payload, dict):
        return
    policy = payload.get("policy")
    if not isinstance(policy, dict):
        return
    if "lease_seconds" in policy:
        seconds = _validated_lease_seconds(policy.get("lease_seconds"))
        if seconds is None:
            raise ValueError(
                "payload policy 'lease_seconds' must be a whole number of seconds "
                f"between 1 and {MAX_LEASE_SECONDS}"
            )
    if "max_attempts" in policy:
        if _validated_max_attempts(policy.get("max_attempts")) is None:
            # Reject it at the producer: the claim path raises on a
            # non-representable budget, and a due row that raises there would
            # be selected again ahead of later jobs instead of being claimed.
            raise ValueError(
                "payload policy 'max_attempts' must be a positive whole number"
            )
    for key in ("backoff_base_seconds", "backoff_cap_seconds"):
        if key in policy:
            if _validated_backoff_seconds(policy.get(key)) is None:
                # Reject it at the producer: the value only fails later, inside
                # ``timedelta``, when the worker tries to reschedule the job.
                raise ValueError(
                    f"payload policy '{key}' must be a finite number of seconds "
                    f"between 0 and {MAX_BACKOFF_SECONDS:g}"
                )


def policy_from_payload(payload_json: str | None) -> JobPolicy:
    """Resolve the retry/lease policy stored in the job payload JSON.

    An unrepresentable persisted ``lease_seconds`` falls back to
    ``DEFAULT_LEASE_SECONDS``: one malformed row must not block the queue.
    """
    try:
        data = json.loads(payload_json or "{}")
    except (TypeError, ValueError):
        return JobPolicy()
    policy = data.get("policy") if isinstance(data, dict) else None
    if not isinstance(policy, dict):
        return JobPolicy()
    stored_lease = _validated_lease_seconds(
        policy.get("lease_seconds", DEFAULT_LEASE_SECONDS)
    )
    if stored_lease is None:
        logger.warning(
            "stored job policy has an unrepresentable lease_seconds (%r); "
            "using the default so the queue keeps making progress",
            policy.get("lease_seconds"),
        )
        stored_lease = DEFAULT_LEASE_SECONDS
    stored_attempts = _validated_max_attempts(
        policy.get("max_attempts", DEFAULT_MAX_ATTEMPTS)
    )
    if stored_attempts is None:
        logger.warning(
            "stored job policy has an unrepresentable max_attempts (%r); "
            "using the default so the queue keeps making progress",
            policy.get("max_attempts"),
        )
        stored_attempts = DEFAULT_MAX_ATTEMPTS
    stored_base = _validated_backoff_seconds(
        policy.get("backoff_base_seconds", DEFAULT_BACKOFF_BASE_SECONDS)
    )
    if stored_base is None:
        logger.warning(
            "stored job policy has a non-representable backoff_base_seconds "
            "(%r); using the default so a retry can always be scheduled",
            policy.get("backoff_base_seconds"),
        )
        stored_base = DEFAULT_BACKOFF_BASE_SECONDS
    stored_cap = _validated_backoff_seconds(
        policy.get("backoff_cap_seconds", DEFAULT_BACKOFF_CAP_SECONDS)
    )
    if stored_cap is None:
        logger.warning(
            "stored job policy has a non-representable backoff_cap_seconds "
            "(%r); using the default so a retry can always be scheduled",
            policy.get("backoff_cap_seconds"),
        )
        stored_cap = DEFAULT_BACKOFF_CAP_SECONDS
    return JobPolicy(
        max_attempts=stored_attempts,
        backoff_base_seconds=stored_base,
        backoff_cap_seconds=max(stored_cap, stored_base),
        lease_seconds=stored_lease,
    )


def backoff_delay_seconds(policy: JobPolicy, failed_attempt: int) -> float:
    """Bounded exponential backoff for the given failed attempt number.

    First failure waits ``base``, second waits ``2 * base``, then
    ``4 * base`` ... capped at ``backoff_cap_seconds``. Deterministic (no
    jitter) so scheduling is exactly testable.
    """
    exponent = min(max(0, failed_attempt - 1), 62)
    try:
        delay = policy.backoff_base_seconds * float(2**exponent)
    except OverflowError:  # pragma: no cover - defensive: exponent is bounded
        return min(policy.backoff_cap_seconds, MAX_BACKOFF_SECONDS)
    if not math.isfinite(delay):  # pragma: no cover - defensive
        delay = MAX_BACKOFF_SECONDS
    return min(policy.backoff_cap_seconds, MAX_BACKOFF_SECONDS, delay)


def is_retryable_failure(exc: BaseException) -> bool:
    """Classify an execution failure as retryable or permanent.

    ``JobExecutionError`` carries an explicit verdict. Authentication
    failures are never retried. Everything else is retried only when it
    looks transient (SQLSTATE 40001/40P01/55P03 or known transient
    message markers); unknown errors are treated as non-retryable so a
    deterministic bug cannot burn the retry budget.
    """
    verdict = getattr(exc, "retryable", None)
    if verdict is not None:
        return bool(verdict)
    if type(exc).__name__ == "UpstoxAuthenticationError":
        return False
    state = getattr(exc, "sqlstate", None) or getattr(
        getattr(exc, "orig", None), "sqlstate", None
    )
    if state:
        return str(state) in _RETRYABLE_SQLSTATES
    message = str(exc).lower()
    return any(marker in message for marker in _RETRYABLE_MESSAGE_MARKERS)


# --------------------------------------------------------------------------
# Producer boundary
# --------------------------------------------------------------------------


def enqueue(
    db: Session,
    *,
    job_type: str,
    idempotency_key: str,
    payload: dict[str, Any] | None = None,
    user_scope: str | None = None,
    available_at: datetime | None = None,
) -> tuple[BackgroundJob, bool]:
    """Enqueue a job idempotently. Returns ``(job, created)``.

    ``created`` is True only when a NEW row was inserted. Duplicate
    enqueues of a live job (PENDING/RUNNING/FAILED_RETRYABLE) return the
    existing row unchanged. Re-enqueueing a terminal job (SUCCEEDED /
    DEAD_LETTERED / CANCELLED) re-arms that same row as a fresh lifecycle
    (PENDING, attempt budget reset, failure info cleared) — one row per
    idempotency key, ever, so duplicate triggers can never multiply jobs
    and dead-letter history is never silently duplicated or lost.
    """
    job = (
        db.execute(
            select(BackgroundJob).where(
                BackgroundJob.idempotency_key == idempotency_key
            )
        )
        .scalars()
        .first()
    )
    if job is not None:
        if job.status in _TERMINAL_STATUSES:
            _validate_new_policy(payload)
            if _rearm(
                db, job, payload=payload, available_at=available_at or _utcnow()
            ):
                return job, False
            # Lost the race: the row is no longer terminal (a worker claimed
            # the re-armed job, or another producer re-armed it first). Return
            # the CURRENT row unchanged — never a stale PENDING overwrite of a
            # live claim, and never a reset of a RUNNING job.
            db.refresh(job)
        return job, False

    _validate_new_policy(payload)
    job = BackgroundJob(
        id=str(uuid.uuid4()),
        job_type=job_type,
        idempotency_key=idempotency_key,
        payload=json.dumps(payload or {}),
        user_scope=user_scope,
        status=JobStatus.PENDING.value,
        attempt_count=0,
        available_at=available_at or _utcnow(),
    )
    db.add(job)
    try:
        db.commit()
        return job, True
    except IntegrityError:
        # A concurrent producer inserted the same idempotency key first.
        # Collapse onto the winner's row; re-arm it if it was terminal.
        db.rollback()
        winner = (
            db.execute(
                select(BackgroundJob).where(
                    BackgroundJob.idempotency_key == idempotency_key
                )
            )
            .scalars()
            .first()
        )
        if winner is None:  # pragma: no cover - defensive
            raise
        if winner.status in _TERMINAL_STATUSES:
            if _rearm(
                db, winner, payload=payload, available_at=available_at or _utcnow()
            ):
                return winner, False
            db.refresh(winner)
        return winner, False


def _rearm(
    db: Session,
    job: BackgroundJob,
    *,
    payload: dict[str, Any] | None,
    available_at: datetime,
) -> bool:
    """Reset a TERMINAL row to a fresh PENDING lifecycle, atomically.

    The reset is a single conditional UPDATE restricted to the terminal
    states. Two producers may both read the same terminal row; only the first
    UPDATE matches (it moves the row to PENDING). The second producer's UPDATE
    then matches zero rows — including the case where a worker already claimed
    the re-armed row and moved it to RUNNING — and it must return the current
    row instead of writing PENDING over a live claim.

    Returns True when this caller performed the reset.
    """
    if payload is not None:
        new_payload = json.dumps(payload)
    else:
        try:
            new_payload = json.dumps(json.loads(job.payload or "{}"))
        except (TypeError, ValueError):
            new_payload = "{}"
    result = db.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == job.id)
        .where(BackgroundJob.status.in_(list(_TERMINAL_STATUSES)))
        .values(
            status=JobStatus.PENDING.value,
            attempt_count=0,
            payload=new_payload,
            available_at=available_at,
            lease_owner=None,
            lease_expires_at=None,
            started_at=None,
            completed_at=None,
            last_error=None,
            dead_letter_reason=None,
        )
    )
    db.commit()
    return (result.rowcount or 0) == 1


# --------------------------------------------------------------------------
# Worker acquisition boundary
# --------------------------------------------------------------------------


def claim_next_detailed(
    db: Session,
    *,
    worker_id: str,
    job_type: str | None = None,
    lease_seconds: int | None = None,
    max_attempts: int | None = None,
    raise_on_defer: bool = False,
) -> ClaimResult:
    """Atomically claim the next runnable job, reporting what the claim did.

    A single conditional ``UPDATE`` transfers ownership, so concurrent
    workers can never own the same attempt: losers see ``rowcount == 0``
    and loop to the next candidate. The claim also recovers jobs whose
    lease expired (crashed worker) and dead-letters jobs whose attempt
    budget is exhausted instead of starting them again.

    Lease-duration precedence (deterministic):
    1. explicit ``lease_seconds`` argument (worker/CLI override)
    2. the job payload's ``policy.lease_seconds`` (per-job override)
    3. ``DEFAULT_LEASE_SECONDS``

    The returned :class:`ClaimResult` carries the claimed row (or ``None``)
    plus the ids of any jobs THIS call dead-lettered for exhausting their
    attempt budget, so the worker summary can account for a terminal
    transition that happens before execution starts.
    """
    def _runnable(now):
        """Claimable-now conditions: due queued work, or an expired lease."""
        due = (
            BackgroundJob.status.in_(
                [JobStatus.PENDING.value, JobStatus.FAILED_RETRYABLE.value]
            ),
            BackgroundJob.available_at <= now,
        )
        expired = (
            BackgroundJob.status == JobStatus.RUNNING.value,
            BackgroundJob.lease_expires_at.isnot(None),
            BackgroundJob.lease_expires_at <= now,
        )
        return or_(and_(*due), and_(*expired))

    dead_lettered: list[str] = []
    # Ids whose dead-letter transition failed in THIS call. They stay
    # claimable, but selecting one again would block every healthy job behind
    # it for the whole poll: the row is still at the head of the runnable
    # queue and its manifest update keeps failing (review 4853428090). The
    # worker loop owns the retry cadence, so this call skips the candidate and
    # tries the next one. ``raise_on_defer`` keeps the strict single-candidate
    # contract for callers that ask for it.
    deferred: list[str] = []

    while True:
        # Re-read the clock on EVERY pass. A `now` captured once before the
        # loop made a rolled-back attempt re-select the same expired-lease row
        # with the same stale cutoff, so the `continue` paths could spin
        # without ever honouring the caller's poll interval.
        now = _utcnow()
        conditions = [_runnable(now)]
        if job_type is not None:
            conditions.append(BackgroundJob.job_type == job_type)
        if deferred:
            conditions.append(BackgroundJob.id.notin_(deferred))

        candidate = (
            db.execute(
                select(BackgroundJob)
                .where(*conditions)
                .order_by(BackgroundJob.available_at.asc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        if candidate is None:
            db.commit()
            return ClaimResult(dead_lettered_job_ids=tuple(dead_lettered))

        # Capture the lifecycle this decision is based on as PLAIN SCALARS, from
        # the attributes the SELECT just loaded. Earlier loop iterations commit
        # or roll back, which expires every ORM instance, so reading
        # ``candidate.status`` / ``candidate.attempt_count`` later emits an
        # implicit refresh as a separate round-trip — or raises on a session
        # that was just rolled back (review 4852084401 / 4852084409). It would
        # also make the fence below compare refreshed values rather than the
        # observed ones, which is not a fence at all.
        candidate_id = candidate.id
        candidate_status = candidate.status
        candidate_attempts = candidate.attempt_count
        candidate_last_error = candidate.last_error
        candidate_payload = candidate.payload

        stored = policy_from_payload(candidate_payload)
        explicit_lease = (
            _validated_lease_seconds(lease_seconds)
            if lease_seconds is not None
            else None
        )
        if lease_seconds is not None and explicit_lease is None:
            logger.warning(
                "ignoring unrepresentable lease_seconds override %r; using the "
                "job's stored policy",
                lease_seconds,
            )
        effective_lease = (
            explicit_lease if explicit_lease is not None else stored.lease_seconds
        )
        if max_attempts is not None:
            policy = JobPolicy(lease_seconds=effective_lease, max_attempts=max_attempts)
        else:
            policy = JobPolicy(
                lease_seconds=effective_lease, max_attempts=stored.max_attempts
            )

        budget_exhausted = candidate_attempts >= policy.max_attempts
        if budget_exhausted:
            reason = (
                f"max attempts ({policy.max_attempts}) exhausted "
                f"after {candidate_attempts} attempts; "
                f"last error: {candidate_last_error or 'n/a'}"
            )
            try:
                updated = db.execute(
                    update(BackgroundJob)
                    .where(BackgroundJob.id == candidate_id)
                    .where(_runnable(now))
                    # Review 4841889139: fence the dead letter on the lifecycle
                    # it was DECIDED from. Between the SELECT above and this
                    # UPDATE the row can be re-armed (status PENDING,
                    # attempt_count 0) or re-claimed; ``_runnable`` alone still
                    # matches a fresh PENDING row, so a stale budget verdict
                    # could dead-letter a job before its first new attempt.
                    .where(BackgroundJob.status == candidate_status)
                    .where(BackgroundJob.attempt_count == candidate_attempts)
                    .values(
                        status=JobStatus.DEAD_LETTERED.value,
                        lease_owner=None,
                        lease_expires_at=None,
                        completed_at=now,
                        dead_letter_reason=reason,
                    )
                )
                if (updated.rowcount or 0) == 0:
                    db.rollback()
                    continue  # lost the row to a racing worker; try the next
                # A worker that crashed on its FINAL permitted attempt leaves a
                # committed RUNNING manifest with no claim that can finalize it.
                # Terminalize it in the SAME transaction as the queue
                # transition, so the two terminal states commit together or
                # not at all (a failure here rolls the dead-letter back and
                # the next poll retries both).
                terminalize_manifests_for_job(
                    db,
                    candidate.id,
                    error_message=(
                        "abandoned attempt: job dead-lettered after exhausting "
                        f"{policy.max_attempts} attempts before the manifest "
                        "was finalized"
                    ),
                    now=now,
                )
                db.commit()
            except Exception as exc:
                db.rollback()
                logger.exception(
                    "could not dead-letter exhausted job %s atomically with its "
                    "manifest; leaving it claimable for the next poll",
                    candidate.id,
                )
                # Return to the caller instead of `continue`-ing on the same
                # row: the row is still claimable, and the worker's poll loop
                # (which owns the configured interval) retries it. Looping
                # here would re-select it immediately on every failure.
                #
                # ``None`` here means "could not claim", NOT "queue empty"; a
                # caller that must tell those apart opts in to the exception.
                if raise_on_defer:
                    raise ClaimDeferred(
                        "dead-letter transition for job "
                        f"{candidate.id} failed; the row remains claimable"
                    ) from exc
                deferred.append(candidate_id)
                continue
            logger.warning(
                "job %s dead-lettered after exhausting %s attempts",
                candidate.id,
                policy.max_attempts,
            )
            dead_lettered.append(candidate.id)
            continue

        result = db.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == candidate.id)
            .where(_runnable(now))
            # Review 4852080181: fence the CLAIM on the lifecycle the lease
            # policy was resolved from. Between the SELECT and this UPDATE the
            # row can be finished by another worker and re-armed by a producer
            # with a new policy; ``_runnable`` alone still matches that fresh
            # PENDING row, so the claim would apply the PREVIOUS payload's
            # lease while the heartbeat reads the new one. On a mismatch the
            # update matches no row and the loop re-resolves the policy.
            .where(BackgroundJob.status == candidate_status)
            .where(BackgroundJob.attempt_count == candidate_attempts)
            .values(
                status=JobStatus.RUNNING.value,
                lease_owner=worker_id,
                lease_expires_at=now + timedelta(seconds=policy.lease_seconds),
                attempt_count=BackgroundJob.attempt_count + 1,
                started_at=func.coalesce(BackgroundJob.started_at, now),
            )
        )
        db.commit()
        if (result.rowcount or 0) == 1:
            # attribute access refreshes post-commit state
            return ClaimResult(
                job=candidate, dead_lettered_job_ids=tuple(dead_lettered)
            )
        # Lost the race: another worker claimed this row between our SELECT
        # and UPDATE. Loop; the PENDING/RUNNING population only shrinks, so
        # this terminates.


def claim_next(
    db: Session,
    *,
    worker_id: str,
    job_type: str | None = None,
    lease_seconds: int | None = None,
    max_attempts: int | None = None,
    raise_on_defer: bool = False,
) -> BackgroundJob | None:
    """Claim the next runnable job, or return ``None``.

    Backward-compatible wrapper over :func:`claim_next_detailed` for callers
    that only need the row (the public contract is unchanged).
    """
    return claim_next_detailed(
        db,
        worker_id=worker_id,
        job_type=job_type,
        lease_seconds=lease_seconds,
        max_attempts=max_attempts,
        raise_on_defer=raise_on_defer,
    ).job


def complete_job(db: Session, job: BackgroundJob, *, worker_id: str) -> bool:
    """Mark the OWNED RUNNING attempt SUCCEEDED. Returns True on success.

    Ownership-protected: a single atomic conditional UPDATE requires the
    row to still be RUNNING, still leased to ``worker_id``, with an
    UNEXPIRED lease. A stale worker whose lease expired and whose job was
    reclaimed by another worker CANNOT overwrite the replacement attempt
    (returns False; the row is left untouched).
    """
    now = _utcnow()
    result = db.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == job.id)
        .where(BackgroundJob.status == JobStatus.RUNNING.value)
        .where(BackgroundJob.lease_owner == worker_id)
        .where(BackgroundJob.lease_expires_at.isnot(None))
        .where(BackgroundJob.lease_expires_at > now)
        .values(
            status=JobStatus.SUCCEEDED.value,
            completed_at=now,
            lease_owner=None,
            lease_expires_at=None,
            last_error=None,
        )
    )
    db.commit()
    return (result.rowcount or 0) == 1


def renew_lease(
    db: Session,
    job_id: str,
    *,
    worker_id: str,
    lease_seconds: int,
) -> bool:
    """Extend the OWNED, still-valid lease by ``lease_seconds``. Returns True
    on renewal, False when the caller may no longer renew.

    Ownership-protected exactly like :func:`complete_job`: a single atomic
    conditional UPDATE requires the row to still be ``RUNNING``, still
    leased to ``worker_id``, and its CURRENT lease to be unexpired at
    renewal time. False therefore means one of:

    * the job was reclaimed by another worker after our lease expired, or
    * our lease already expired (another worker may claim it at any
      instant), or
    * the row reached a terminal state.

    A ``False`` return is the stale-worker signal: the caller must stop
    renewing and rely on the ownership-protected transitions; it must
    never overwrite a replacement attempt. The heartbeat machinery lives
    in :func:`_heartbeat_loop`.
    """
    now = _utcnow()
    result = db.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == job_id)
        .where(BackgroundJob.status == JobStatus.RUNNING.value)
        .where(BackgroundJob.lease_owner == worker_id)
        .where(BackgroundJob.lease_expires_at.isnot(None))
        .where(BackgroundJob.lease_expires_at > now)
        .values(lease_expires_at=now + timedelta(seconds=lease_seconds))
    )
    db.commit()
    return (result.rowcount or 0) == 1


def heartbeat_interval(lease_seconds: int) -> float:
    """Heartbeat period derived from the lease: ~lease/3 with a floor.

    Short leases (typically test-scale) clamp to
    ``_MIN_HEARTBEAT_INTERVAL_SECONDS`` so tests with sub-second leases run
    quickly without busy-looping the renewal thread.
    """
    return max(_MIN_HEARTBEAT_INTERVAL_SECONDS, lease_seconds / 3.0)


def _heartbeat_loop(
    session_factory: Callable[[], Session] | sessionmaker,
    job_id: str,
    *,
    worker_id: str,
    lease_seconds: int,
    stop: threading.Event,
) -> None:
    """Renew the claimed job's lease until ``stop`` is set or ownership is
    lost.

    Runs on its own thread with its own session per renewal (execution work
    NEVER shares the heartbeat's transaction). Each cycle waits
    :func:`heartbeat_interval` and then attempts one renewal. The loop
    exits when ``stop`` is set (normal completion, exception, or worker
    shutdown) or when a renewal reports ownership loss / expiry.

    A database failure — during session acquisition OR during the renewal
    itself — is logged and NOT treated as a successful renewal; ownership
    safeguards remain the only authority for the final outcome. A
    heartbeat thread is always a daemon, so a worker process death cannot
    leak it or keep it alive.
    """
    interval = heartbeat_interval(lease_seconds)
    while not stop.wait(interval):
        session = None
        try:
            # Session acquisition is INSIDE the error-handling path: a
            # transient failure to obtain a connection (pool exhaustion,
            # connection loss) is logged and retried next cycle exactly like
            # a renewal failure — it must never terminate the heartbeat and
            # leave a long-running job without lease renewal.
            session = session_factory()
            renewed = renew_lease(
                session, job_id, worker_id=worker_id, lease_seconds=lease_seconds
            )
        except Exception:
            # Renewal failure (transient DB error, connection loss, ...) is
            # logged and retried next cycle. It is NEVER reported as a
            # successful renewal, and it never kills the thread: the
            # ownership-protected transitions remain the final authority.
            logger.warning(
                "heartbeat cycle for job %s failed transiently (session "
                "acquisition or renewal); the lease safeguard remains "
                "authoritative",
                job_id,
                exc_info=True,
            )
            continue
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:  # pragma: no cover - defensive
                    logger.warning(
                        "heartbeat session failed to close cleanly", exc_info=True
                    )
        if not renewed:
            logger.warning(
                "heartbeat for job %s stopped: worker %s no longer owns a "
                "valid lease (reclaimed, expired, or terminal)",
                job_id,
                worker_id,
            )
            return


# Outcomes of a failure transition.
FAIL_RETRIED = "retry"          # rescheduled with backoff by the owning worker
FAIL_DEAD_LETTERED = "dead"     # permanently failed by the owning worker
FAIL_STALE = "stale"            # ownership lost; the row was left untouched
# The terminal transition was WITHHELD because the governance manifest this
# attempt left RUNNING could not be terminalized with it. The row keeps its
# live lease, so lease expiry re-delivers it to a claim that recovers the
# manifest before doing new work. Failing closed is the only safe option: a
# committed dead letter would strand the manifest with no worker able to
# finalize it.
FAIL_DEFERRED = "defer"


def fail_job(
    db: Session,
    job: BackgroundJob,
    exc: BaseException | str,
    *,
    worker_id: str,
    attempt_count: int | None = None,
) -> str:
    """Handle a failed attempt for the OWNED claim; returns the outcome.

    Ownership-protected exactly like :func:`complete_job`: the transition
    is a single atomic conditional UPDATE (RUNNING + owner + unexpired
    lease). A stale worker cannot mark a replacement attempt failed, clear
    its lease, or overwrite its error state — it gets ``FAIL_STALE`` and
    the row is untouched.

    The attempt was already counted at claim time; ``attempt_count`` may be
    supplied when the caller read it before its session became unusable
    (it only feeds the backoff calculation — ownership comes from the row
    itself). Retryable failures are rescheduled (``FAILED_RETRYABLE`` with
    a future ``available_at``); non-retryable failures become
    ``DEAD_LETTERED`` with the reason and last error preserved.

    The dead-letter and the terminalization of any governance manifest this
    attempt left RUNNING are ONE transaction (P1 review, ``discussion_r4822700210``).
    A dead-lettered row is never claimed again, so a manifest left RUNNING by
    it would have no finalizer: the claim-time terminalization only runs for
    attempt-budget exhaustion, never for this path. The manifest write is
    therefore part of the dead letter — if it fails, the dead letter is rolled
    back with it and ``FAIL_DEFERRED`` tells the caller the terminal transition
    did not happen (the live lease makes the row recoverable).
    """
    policy = policy_from_payload(job.payload)
    message = str(exc)[:2000]
    # Review 4810262918: ``exc`` may be a plain string (the retryable check
    # below wraps it into a ``JobExecutionError``). Recording
    # ``type(exc).__name__`` then persists the uninformative "str"; the reason
    # must name the failure type the caller will see in ``last_error``.
    failure_label = (
        type(exc).__name__
        if isinstance(exc, BaseException)
        else JobExecutionError.__name__
    )
    counted = attempt_count if attempt_count is not None else job.attempt_count
    now = _utcnow()
    # Read identity while the session is known-good: after a rollback the ORM
    # instance is expired, and re-reading an attribute would itself hit the
    # failing database.
    job_id = job.id

    _owned = (
        BackgroundJob.id == job_id,
        BackgroundJob.status == JobStatus.RUNNING.value,
        BackgroundJob.lease_owner == worker_id,
        BackgroundJob.lease_expires_at.isnot(None),
        BackgroundJob.lease_expires_at > now,
    )

    if not is_retryable_failure(
        exc if isinstance(exc, BaseException) else JobExecutionError(exc, retryable=False)
    ):
        # Invariant (P1): a job must never be DEAD_LETTERED while a governance
        # manifest it owns is still RUNNING. Terminalize that manifest in the
        # SAME transaction as the queue transition, so the two terminal states
        # commit together or not at all. The ownership predicate on the queue
        # UPDATE runs first: a stale worker (rowcount 0) returns FAIL_STALE
        # without touching any manifest, so it can never terminalize a
        # replacement attempt's manifest.
        try:
            result = db.execute(
                update(BackgroundJob)
                .where(*_owned)
                .values(
                    status=JobStatus.DEAD_LETTERED.value,
                    completed_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    last_error=message,
                    dead_letter_reason=f"non-retryable failure: {failure_label}",
                )
            )
            if (result.rowcount or 0) != 1:
                db.rollback()
                return FAIL_STALE
            terminalize_manifests_for_job(
                db,
                job_id,
                error_message=(
                    "queue job dead-lettered after a non-retryable failure: "
                    f"{message}"
                )[:2000],
                now=now,
            )
            db.commit()
        except Exception:
            # Fail closed: neither transition is recorded. The row is still
            # RUNNING under this worker's (unexpired) lease, so a later claim
            # recovers the manifest instead of inheriting an unrecoverable one.
            db.rollback()
            logger.exception(
                "could not dead-letter job %s atomically with its governance "
                "manifest; withholding the terminal transition so lease expiry "
                "re-delivers the attempt for recovery",
                job_id,
            )
            return FAIL_DEFERRED
        logger.warning("job %s dead-lettered: non-retryable failure", job_id)
        return FAIL_DEAD_LETTERED

    delay = backoff_delay_seconds(policy, counted)
    result = db.execute(
        update(BackgroundJob)
        .where(*_owned)
        .values(
            status=JobStatus.FAILED_RETRYABLE.value,
            available_at=now + timedelta(seconds=delay),
            lease_owner=None,
            lease_expires_at=None,
            last_error=message,
        )
    )
    db.commit()
    if (result.rowcount or 0) == 1:
        logger.info(
            "job %s failed (attempt %s); retrying in %.1fs",
            job_id,
            counted,
            delay,
        )
        return FAIL_RETRIED
    return FAIL_STALE


# --------------------------------------------------------------------------
# Execution boundary
# --------------------------------------------------------------------------


def prepare_run_rate_limiter(
    limiter: Any | None,
    *,
    concurrency: int,
) -> Any:
    """Adapt the worker's shared limiter for one job run.

    The ``GlobalRateLimiter`` is a WORKER-LIFETIME (in-process) global
    limiter — the same scope ``run_backfill.py`` uses for its whole CLI
    process: adaptive/cooldown state (429 cooldown, widened pacing
    interval, consecutive-429 count, cumulative request metrics) must
    survive job boundaries so a cooldown earned by one job still protects
    the next. The PER-JOB concurrency ceiling is the current job's policy:
    this re-points the adaptive recovery ceiling (``config.initial_concurrency``)
    and force-applies the semaphore ceiling to the job's request without
    touching the preserved adaptive state.

    ``limiter=None`` creates a fresh limiter — every direct caller (CLI
    tools, tests) gets exactly the per-job construction this module always
    had; only ``run_worker`` shares one limiter across its jobs.
    """
    if limiter is None:
        limiter = GlobalRateLimiter()
    # One resizable gate, never a replacement semaphore: a job boundary may
    # arrive while waiters/in-flight tasks depend on the shared limiter (the
    # worker preserves it across jobs), so resizing must preserve them.
    limiter.apply_run_ceiling(max(1, int(concurrency)))
    return limiter


def execute_historical_ingestion(
    db: Session,
    job: BackgroundJob,
    *,
    rate_limiter: Any | None = None,
    worker_id: str | None = None,
) -> dict[str, Any]:
    """Execute a HISTORICAL_INGESTION job through the real orchestrator.

    Drives the same ``BackfillOrchestrator`` application service the CLI
    uses — never a subprocess — against the worker's session. Execution
    idempotency comes from the orchestrator's durable checkpoint resume
    plus the ingestion tables' unique-constraint insert semantics.

    ``rate_limiter`` is the worker's shared limiter when called from the
    worker loop (adaptive state persists across jobs); omitted, a fresh
    limiter is constructed for this run (direct/CLI/test callers).

    ``worker_id`` is the durable worker's identity for the ownership boundary.
    When provided, the durable path calls :func:`recover_abandoned_manifest`
    after claiming the job and before creating its manifest, so a crashed
    attempt's manifest is terminalized (FAILED) before the replacement attempt
    creates its own manifest. A stale worker whose lease has expired (or whose
    job was reclaimed) is never allowed to touch manifests.

    Raises :class:`JobExecutionError` with a retryability verdict:
    authentication problems are permanent (human re-authentication
    required); other stage failures are retryable because the orchestrator
    resumes from durable checkpoints.
    """
    from app.services.backfill_orchestrator import (
        MAX_CONCURRENCY,
        BackfillOrchestrator,
        TokenBridge,
        resolve_nifty_window,
    )
    from app.services.upstox_client import UpstoxClient

    try:
        params = json.loads(job.payload or "{}")
    except (TypeError, ValueError) as exc:
        raise JobExecutionError(
            f"job payload is not valid JSON: {exc}", retryable=False
        ) from exc
    if not isinstance(params, dict):
        raise JobExecutionError(
            "job payload must be a JSON object", retryable=False
        )

    # F9: the payload MUST name a valid, non-empty list of known stages.
    # Malformed input dead-letters the job (non-retryable) instead of
    # silently defaulting to full ingestion or reporting false success.
    stages = params.get("stages")
    if not isinstance(stages, list) or not stages:
        raise JobExecutionError(
            "payload 'stages' must be a non-empty list of known stages "
            f"{sorted(_KNOWN_STAGES)}; got {stages!r}",
            retryable=False,
        )
    validated: list[str] = []
    for stage in stages:
        if not isinstance(stage, str) or stage not in _KNOWN_STAGES:
            raise JobExecutionError(
                f"unknown ingestion stage {stage!r}; known stages: "
                f"{sorted(_KNOWN_STAGES)}",
                retryable=False,
            )
        if stage in validated:
            raise JobExecutionError(
                f"duplicate ingestion stage {stage!r} in payload",
                retryable=False,
            )
        validated.append(stage)
    stages = validated

    try:
        concurrency = max(1, min(int(params.get("concurrency", 1)), 100))
    except (TypeError, ValueError) as exc:
        raise JobExecutionError(
            f"payload 'concurrency' must be an integer: {exc}", retryable=False
        ) from exc
    # Review 4841889094 / finding 4799841301: the option stage clamps its own
    # concurrency to ``MAX_CONCURRENCY``. A payload above that ceiling used to
    # be accepted and then silently reduced, so an operator who asked for 20
    # ran 6 and was told nothing. The request is rejected instead, naming the
    # ceiling the acquisition path actually supports.
    if concurrency > MAX_CONCURRENCY:
        raise JobExecutionError(
            f"payload 'concurrency' {concurrency} exceeds the supported ceiling "
            f"{MAX_CONCURRENCY}; the option stage cannot run more than "
            f"{MAX_CONCURRENCY} concurrent broker requests",
            retryable=False,
        )
    start_raw = params.get("nifty_start_date")
    nifty_start_date = None
    if start_raw:
        from datetime import date as _date

        try:
            nifty_start_date = _date.fromisoformat(str(start_raw))
        except ValueError as exc:
            # Same contract as every other payload field: a malformed value is
            # a non-retryable validation failure that names the field, not a
            # bare ValueError whose message reaches the dead-letter reason as
            # "non-retryable failure: ValueError".
            raise JobExecutionError(
                f"payload 'nifty_start_date' must be an ISO date (YYYY-MM-DD): {exc}",
                retryable=False,
            ) from exc
    # Day 48 audit window: the authoritative effective NIFTY window is
    # resolved INSIDE run_all after contract discovery (Finding A) and is
    # returned via result.metadata["nifty_coverage_*"] (Finding B). Here we
    # only compute provisional bounds for the manifest so a NIFTY run that
    # fails before execution still has a best-known window recorded; the
    # manifest is updated below with the actual executed window once run_all
    # returns. A run that never requests the NIFTY stage acquires no NIFTY
    # candles, so it must claim NO coverage window (Finding 6): committing
    # the provisional resolver bounds for a contracts-only or options-only
    # job would describe dates this run never worked.
    coverage_start: str | None = None
    coverage_end: str | None = None
    if "nifty" in stages:
        try:
            provisional_nifty_start, provisional_nifty_end = resolve_nifty_window(
                db, start_date=nifty_start_date
            )
        except ValueError as exc:
            # Review 4841889076: an inverted window used to yield no chunks, a
            # SUCCESS and an inverted window recorded as executed coverage. It
            # is a payload defect, so it fails closed before a manifest exists.
            raise JobExecutionError(
                f"payload 'nifty_start_date' produces an invalid coverage "
                f"window: {exc}",
                retryable=False,
            ) from exc
        coverage_start = provisional_nifty_start.isoformat()
        coverage_end = provisional_nifty_end.isoformat()
    force = bool(params.get("force", False))

    token_bridge = TokenBridge()
    client = UpstoxClient(token_provider=token_bridge)
    # Worker-lifetime adaptive limiter; the job's requested concurrency is
    # applied as THIS job's ceiling (per-job policy), preserving any
    # cooldown/pacing state earned by earlier jobs in the same worker.
    rate_limiter = prepare_run_rate_limiter(rate_limiter, concurrency=concurrency)
    dataset_keys = dataset_keys_for_stages(stages)

    # Day 48 rights boundary: acquisition is gated on what the catalog
    # records BEFORE anything is acquired. This runs before the manifest is
    # created, so a job refused by policy leaves no manifest behind at all.
    try:
        # ONE catalog read authorizes AND supplies the snapshot the manifest
        # records. A policy edited after this point cannot silently authorize
        # broker work: start_ingestion_run re-reads the catalog and refuses if
        # it no longer equals the state this gate approved.
        authorization = authorize_ingestion(
            db,
            dataset_keys,
            purpose=PURPOSE_INTERNAL_RESEARCH,
        )
        acquisition_policy = authorization.policy
    except HistoricalDataGovernanceError as exc:
        raise JobExecutionError(
            "historical acquisition is not permitted by the dataset "
            f"governance catalog: {exc}",
            retryable=False,
        ) from exc

    # Day 48 Finding 2: if a previous attempt's lease expired and this worker
    # has just reclaimed the job, terminalize the old attempt's still-RUNNING
    # manifest as FAILED (abandoned) BEFORE creating the replacement manifest,
    # so the two attempts never coexist as RUNNING for the same job. Ownership
    # is verified with the same conditional lease check ``complete_job`` uses,
    # so a stale worker whose lease expired (or whose job was reclaimed) is a
    # no-op here.
    if worker_id is not None:
        if not claim_is_owned(db, job.id, worker_id=worker_id):
            # A stale worker must stop BEFORE creating a manifest or starting
            # broker work. This is distinguishable from "nothing to recover":
            # ownership is queried directly, not inferred from a recovery count.
            raise JobExecutionError(
                "claim is no longer valid before manifest creation; refusing "
                "to start ingestion",
                retryable=False,
            )
        recover_abandoned_manifest(db, job.id, worker_id=worker_id)
        if not claim_is_owned(db, job.id, worker_id=worker_id):
            raise JobExecutionError(
                "claim was lost while recovering the abandoned manifest; "
                "refusing to start ingestion",
                retryable=False,
            )

    # Review 4839602740: capture the immutable ownership identity as a plain
    # scalar BEFORE any failure-prone work. ``job`` and ``governance_run`` are
    # ORM instances whose attributes are expired by every commit below, so
    # reading ``governance_run.background_job_id`` in the ``finally`` block
    # emits a refresh. When the coverage commit fails during flush the session
    # requires a rollback, and that refresh raises ``PendingRollbackError``
    # from inside the ``finally`` — before ``_finalize_governance_run`` can
    # roll back and write the terminal state, leaving the manifest RUNNING.
    # The owner identity must therefore never come from ORM state at
    # finalization time.
    owner_job_id = job.id

    governance_run = start_ingestion_run(
        db,
        dataset_keys=dataset_keys,
        background_job_id=owner_job_id,
        purpose=PURPOSE_INTERNAL_RESEARCH,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        verified_snapshot=authorization.snapshot,
        metadata={
            "job_type": job.job_type,
            "stages": stages,
            # The rights this run proceeded under, so an applied exception is
            # auditable on the manifest rather than silent.
            "entitlement_review_required": list(
                acquisition_policy.entitlement_review_required
            ),
            "redistribution_review_required": list(
                acquisition_policy.redistribution_review_required
            ),
        },
    )
    governance_run_id = governance_run.run_id

    # From here the manifest is committed as RUNNING, so every exit path must
    # leave it terminal. `terminal_status` is decided inside the guarded
    # region and applied in `finally`.
    terminal_status = None
    terminal_error = None
    pending_failure = None
    finalization_failed = False
    summary = {}
    try:
        orchestrator = BackfillOrchestrator(
            db, client, force=force, rate_limiter=rate_limiter
        )
        # The existing orchestrator already owns the checkpoint/log run_id.
        # Reuse the governance manifest ID so the audit snapshot joins the
        # durable ingestion records instead of creating a parallel run
        # identity.
        orchestrator.run_id = governance_run_id
        # F5: forward the requested concurrency so the option stage's limiter
        # ceiling is the job's request, not the orchestrator default.
        result = asyncio.run(
            orchestrator.run_all(
                stages=list(stages),
                nifty_start_date=nifty_start_date,
                options_concurrency=concurrency,
            )
        )

        # The orchestrator result is the single authority for the window the
        # execution actually used; record it on the manifest before
        # finalization so the run's evidence is read over exactly the
        # executed window. Only trust the metadata when the NIFTY stage ran.
        executed_start = result.metadata.get("nifty_coverage_start")
        executed_end = result.metadata.get("nifty_coverage_end")
        if executed_start and executed_end and "nifty" in stages:
            governance_run.coverage_start = executed_start
            governance_run.coverage_end = executed_end
            db.commit()

        summary = {
            "operation": result.operation,
            "status": result.status,
            "api_calls": result.api_calls,
            "rows_fetched": result.rows_fetched,
            "rows_inserted": result.rows_inserted,
            "rows_skipped": result.rows_skipped,
            "errors": result.errors[:10],
            "governance_run_id": governance_run_id,
        }

        error_detail = "; ".join(result.errors[:3]) or "no error detail"
        if result.status == "SUCCESS":
            terminal_status = RUN_SUCCEEDED
        else:
            terminal_status = (
                RUN_PARTIAL if result.status == "PARTIAL" else RUN_FAILED
            )
            terminal_error = error_detail
            auth_failure = any(
                "AUTH_EXPIRED" in e or "Authentication" in e for e in result.errors
            )
            pending_failure = JobExecutionError(
                f"historical ingestion ended with status {result.status}: "
                + error_detail,
                retryable=not auth_failure,
            )
    except BaseException as exc:
        # Finding 8: KeyboardInterrupt, SystemExit and asyncio.CancelledError
        # bypass `except Exception`, but the manifest was already committed
        # RUNNING above — it must still be terminalized. The original
        # exception propagates unchanged; asyncio may hand back its own
        # CancelledError instance for a coroutine-raised one, in which case
        # its message is empty and the type name carries the cause.
        terminal_status = RUN_FAILED
        terminal_error = (str(exc).strip() or type(exc).__name__)[:2000]
        raise
    finally:
        # Ownership boundary AT the manifest write (Day 48 Finding 2, hardened):
        # the ownership decision and the terminal manifest write are ONE
        # transaction. ``finish_ingestion_run`` locks the queue row with
        # ``SELECT ... FOR UPDATE``, re-reads the clock, refreshes metrics
        # WITHOUT an intermediate commit, and only then writes the terminal
        # state — plus an atomic claim predicate inside the UPDATE itself for
        # engines where FOR UPDATE is a no-op. A worker whose lease expired, or
        # whose job a replacement attempt has reclaimed, therefore cannot
        # record SUCCESS for a manifest it no longer owns: it can only record
        # its OWN manifest FAILED. The replacement attempt keeps its own
        # manifest, which has a distinct run_id.
        #
        # Invariant: once committed as RUNNING, a governance manifest is
        # finalized on EVERY exit path — success, failure, cancellation or
        # shutdown — and the `or RUN_FAILED` fallback keeps that guarantee
        # even if a future exit path forgets to decide a status.
        finalized = _finalize_governance_run(
            db,
            governance_run_id,
            status=terminal_status or RUN_FAILED,
            error_message=terminal_error,
            owner_job_id=owner_job_id,
            owner_worker_id=worker_id,
        )
        if not finalized:
            finalization_failed = True

    if pending_failure is not None:
        raise pending_failure
    if finalization_failed:
        # The manifest is still RUNNING with no terminal write recorded. The
        # queue must not mark this job SUCCEEDED while its manifest is
        # unresolved: surface it as a retryable execution failure so the next
        # claim re-runs and recovery/terminalization completes.
        raise JobExecutionError(
            "historical ingestion finished but its governance manifest could "
            "not be terminalized; the queue job is left unresolved for retry",
            retryable=True,
        )
    return summary


def _finalize_governance_run(
    db: Session,
    run_id: str,
    *,
    status: str,
    error_message: str | None,
    owner_job_id: str | None = None,
    owner_worker_id: str | None = None,
) -> bool:
    """Leave a manifest terminal even when the metric refresh itself fails.

    Returns True when a terminal state is known to be recorded: either this
    attempt wrote it, or another owner already terminalized the run (the
    conditional write reports that as lost ownership — the manifest is still
    terminal, which is all this function promises). Returns False when BOTH
    attempts failed, which the caller must treat as an unresolved outcome.
    """
    try:
        finish_ingestion_run(
            db,
            run_id,
            status=status,
            error_message=error_message,
            owner_job_id=owner_job_id,
            owner_worker_id=owner_worker_id,
        )
        return True
    except IngestionRunLost:
        logger.warning(
            "run %s was already terminalized by another owner; not overwriting",
            run_id,
        )
        return True
    except Exception:
        logger.exception(
            "metrics refresh failed while finalizing historical governance "
            "run %s; writing a bare terminal state",
            run_id,
        )
        # Review 4799888526: when the failure came from a flush (for example a
        # failed coverage UPDATE), the session's transaction is already doomed
        # and every further statement raises PendingRollbackError — including
        # the fallback below, which would then never reach the write and leave
        # the manifest RUNNING. Roll back first so the ownership check and the
        # forced terminal write run on a usable transaction.
        try:
            db.rollback()
        except Exception:  # pragma: no cover - defensive
            logger.warning(
                "rollback before the forced terminal write for run %s failed; "
                "continuing with the fallback",
                run_id,
                exc_info=True,
            )
    try:
        force_terminal_ingestion_run(
            db,
            run_id,
            status=status,
            error_message=error_message,
            owner_job_id=owner_job_id,
            owner_worker_id=owner_worker_id,
        )
        return True
    except IngestionRunLost:
        logger.warning(
            "run %s was already terminalized by another owner; not overwriting",
            run_id,
        )
        return True
    except Exception:
        logger.exception(
            "could not write a terminal state for historical governance run %s",
            run_id,
        )
        return False


def execute_job(
    db: Session,
    job: BackgroundJob,
    *,
    rate_limiter: Any | None = None,
    worker_id: str | None = None,
) -> dict[str, Any]:
    """Dispatch a claimed job by type.

    ``rate_limiter`` (optional) is the worker's shared limiter; direct
    callers may omit it, exactly as before.

    ``worker_id`` (optional) is the claiming worker's identity, forwarded to
    the historical-ingestion dispatch so the ownership-protected
    abandoned-manifest recovery runs during normal worker execution
    (Day-48 Finding 2). Direct/non-worker callers may omit it, exactly as
    before.
    """
    if job.job_type == JobType.HISTORICAL_INGESTION.value:
        return execute_historical_ingestion(
            db, job, rate_limiter=rate_limiter, worker_id=worker_id
        )
    raise JobExecutionError(
        f"unknown job type: {job.job_type!r}", retryable=False
    )


# --------------------------------------------------------------------------
# Worker loop
# --------------------------------------------------------------------------


def _execute_one(
    *,
    session_factory: Callable[[], Session] | sessionmaker,
    job_id: str,
    worker_id: str,
    lease_seconds: int | None = None,
    rate_limiter: Any | None = None,
) -> str:
    """Execute one claimed job with ownership-protected transitions.

    Failure-isolated: no database problem during lookup, execution, or
    transition may escape to the worker loop. Returns one of
    ``"succeeded"``, ``"retried"``, ``"deferred"`` (a non-retryable dead
    letter was withheld because the attempt's manifest could not be
    terminalized with it; the lease expires and recovery reclaims the
    attempt), ``"dead_lettered"``, ``"stale"`` (ownership lost before
    completion) or ``"lost"`` (claimed row could not be safely re-loaded;
    its lease expires and recovery reclaims it).

    A ``BaseException`` raised by the execution seam (KeyboardInterrupt,
    SystemExit, asyncio.CancelledError) is NOT a failure-isolated outcome: the
    attempt is recorded as a retryable failure first (so the row never stays
    RUNNING with no transition), then the original exception is re-raised so a
    shutdown still stops the worker.

    ``lease_seconds`` is the effective lease claim_next applied for this
    claim (explicit override > payload policy > default); the heartbeat
    renews with exactly this value (F3). While the job runs, a daemon
    heartbeat thread extends the lease every ~lease/3 on its own session,
    so a long execution never expires its own lease. The heartbeat stops
    when execution ends — success or exception — and a crashed process
    stops it by construction (lease expiry stays the recovery path). If
    ownership is lost, renewal reports False and the ownership-protected
    transitions still refuse to touch the row.
    """
    db = session_factory()
    try:
        try:
            job = db.get(BackgroundJob, job_id)
        except Exception as lookup_exc:
            # F6: a lookup failure must never raise UnboundLocalError or
            # kill the worker. Roll back defensively, log, and abandon the
            # attempt — the row is NOT mutated blindly; lease expiry makes
            # it recoverable by another worker.
            try:
                db.rollback()
            except Exception as rollback_exc:  # pragma: no cover - defensive
                logger.warning(
                    "rollback after job %s lookup failure also failed; continuing",
                    job_id,
                    exc_info=rollback_exc,
                )
            logger.warning(
                "could not load claimed job %s; leaving it to lease expiry",
                job_id,
                exc_info=lookup_exc,
            )
            return "lost"

        if job is None:  # pragma: no cover - row vanished mid-flight
            logger.warning("claimed job %s no longer exists", job_id)
            return "lost"

        effective_lease = (
            lease_seconds
            if lease_seconds is not None
            else policy_from_payload(job.payload).lease_seconds
        )
        stop_heartbeat = threading.Event()
        heartbeat = threading.Thread(
            target=_heartbeat_loop,
            args=(session_factory, job_id),
            kwargs={
                "worker_id": worker_id,
                "lease_seconds": effective_lease,
                "stop": stop_heartbeat,
            },
            name=f"heartbeat-{job_id[:8]}",
            daemon=True,
        )
        heartbeat.start()
        try:
            execute_job(db, job, rate_limiter=rate_limiter, worker_id=worker_id)
        except BaseException as exc:
            # Review 4799841338: ``execute_historical_ingestion`` re-raises
            # ``BaseException`` (KeyboardInterrupt / SystemExit /
            # asyncio.CancelledError) after terminalizing its manifest, so
            # catching only ``Exception`` here skipped the failure transition
            # entirely and left the queue row RUNNING until lease expiry. The
            # attempt is recorded for EVERY exception; a control-flow
            # exception is recorded as retryable (the job did not fail on its
            # own) and then re-raised unchanged so it still stops the worker.
            #
            # F7: persist the failure transition on a FRESH session via the
            # repository's serialization retry — the execution session may
            # be in a broken transaction state, and a transient error during
            # the transition must not escape and terminate the loop.
            #
            # Read the attempt counter FIRST: the claim commit expired the
            # instance, so this value is only loadable while the session can
            # still emit the refresh. Reading it after ``rollback()``/``close()``
            # raises ``DetachedInstanceError`` on a closed session, which the
            # guard below would swallow into ``attempt=None`` and silently drop.
            try:
                attempt = job.attempt_count
            except Exception:  # pragma: no cover - session too broken to read
                attempt = None
            try:
                db.rollback()
            except Exception as rollback_exc:  # pragma: no cover - defensive
                logger.warning(
                    "rollback after execution failure of job %s failed; "
                    "continuing with failure transition",
                    job_id,
                    exc_info=rollback_exc,
                )
            finally:
                db.close()

            interrupted = not isinstance(exc, Exception)
            recorded_failure: BaseException | str = (
                JobExecutionError(
                    f"{type(exc).__name__} interrupted the worker before the "
                    "job completed",
                    retryable=True,
                )
                if interrupted
                else exc
            )

            def _transition(session: Session) -> str:
                fresh = session.get(BackgroundJob, job_id)
                if fresh is None:  # pragma: no cover - row vanished
                    return FAIL_STALE
                return fail_job(
                    session,
                    fresh,
                    recorded_failure,
                    worker_id=worker_id,
                    attempt_count=attempt,
                )

            # Review 4852080207: recording the failure must never REPLACE a
            # shutdown signal. If the fresh transition session cannot reach the
            # database, this call used to raise before the ``raise`` below, so
            # ``run_worker`` logged the database error and kept polling after a
            # worker was asked to stop. The original interruption is re-raised
            # unconditionally; for an ordinary execution error the unrecorded
            # transition is reported as ``lost`` (the row stays RUNNING and its
            # lease expiry recovers it).
            verdict: str | None = None
            transition_error: BaseException | None = None
            try:
                verdict = retry_on_serialization(_transition, session_factory)
            except BaseException as transition_exc:  # noqa: BLE001 - re-raised below
                if not isinstance(transition_exc, Exception):
                    # Review 4853428098: a shutdown signal delivered WHILE the
                    # transition is being recorded (Ctrl+C during the retry) is
                    # not an ordinary transition failure. Swallowing it here
                    # would return "lost" and the worker would start another
                    # job after it was asked to stop.
                    logger.error(
                        "job %s: shutdown signal received while recording its "
                        "failure; propagating it",
                        job_id,
                    )
                    raise
                transition_error = transition_exc
                logger.exception(
                    "could not record the failure transition for job %s; the "
                    "queue row stays RUNNING and lease expiry recovers it",
                    job_id,
                )
            if interrupted:
                # The interruption must propagate even when the attempt could
                # not be recorded (a shutdown is not a completed job).
                if transition_error is not None:
                    logger.error(
                        "job %s: the interruption was raised with its failure "
                        "transition unrecorded; lease expiry recovers the row",
                        job_id,
                    )
                raise
            if transition_error is not None:
                return "lost"
            if verdict == FAIL_DEAD_LETTERED:
                return "dead_lettered"
            if verdict == FAIL_STALE:
                return "stale"
            if verdict == FAIL_DEFERRED:
                return "deferred"
            return "retried"
        finally:
            # The heartbeat stops before this function returns on every
            # path: on success it is stopped before the completion
            # transition below (no renewal races the final update); on
            # failure it keeps the owner's lease alive while the failure
            # transition persists, then stops. No thread or session leaks.
            stop_heartbeat.set()
            heartbeat.join(timeout=10.0)
            if heartbeat.is_alive():  # pragma: no cover - defensive
                logger.warning(
                    "heartbeat thread for job %s did not stop within 10s; "
                    "it is a daemon and cannot block worker shutdown",
                    job_id,
                )

        # Completion retry: the SUCCESS transition gets the same durable
        # treatment as the failure transition. The execution session is
        # closed and the ownership-protected completion runs on a FRESH
        # session through the repository's serialization retry — only the
        # idempotent state transition is retried, never the ingestion work.
        db.close()

        def _complete_transition(session: Session) -> bool:
            fresh = session.get(BackgroundJob, job_id)
            if fresh is None:  # pragma: no cover - row vanished mid-flight
                return False
            return complete_job(session, fresh, worker_id=worker_id)

        owned = retry_on_serialization(_complete_transition, session_factory)
        if owned:
            return "succeeded"
        # F1/F10: our lease expired mid-execution and another worker
        # reclaimed the job. The row belongs to the replacement attempt —
        # the stale outcome is discarded and the row stays untouched.
        logger.warning(
            "worker %s lost ownership of job %s before completion; "
            "discarding stale outcome",
            worker_id,
            job_id,
        )
        return "stale"
    finally:
        try:
            db.close()
        except Exception:  # pragma: no cover - defensive
            logger.warning(
                "worker execution session failed to close cleanly", exc_info=True
            )


def run_worker(
    *,
    session_factory: Callable[[], Session] | sessionmaker,
    poll_interval_seconds: float = 5.0,
    once: bool = False,
    worker_id: str | None = None,
    job_type: str | None = None,
    lease_seconds: int | None = None,
    stop: Any = None,
) -> dict[str, int]:
    """Poll-and-drain worker loop.

    Each claim runs on a FRESH session/transaction; a worker process may
    be terminated at any instant — claimed-but-unfinished jobs simply
    keep their lease until it expires and another worker picks them up.
    Nothing is held in memory across restarts.

    ``lease_seconds`` is the explicit worker/CLI override (precedence:
    explicit override > job payload policy > system default).

    ``once=True`` drains until no runnable job remains (used by tests and
    administrative runs). ``stop`` is an optional ``threading.Event``.
    Returns a summary of transitions performed: ``failed`` counts COMMITTED
    retryable reschedules, ``deferred`` counts outcomes whose terminal
    transition was withheld (no retry scheduled), and ``stale`` counts outcomes
    discarded because the attempt's lease was lost.

    Claim failure vs empty queue (Issue #178 review, `4810262923`): a claim
    that raises, or that defers a dead-letter transition, is NOT an empty
    queue. The loop retries after ``poll_interval_seconds``; a one-shot drain
    tolerates ``_ONCE_CLAIM_RETRY_LIMIT`` consecutive failures and then raises
    ``WorkerClaimError`` so the CLI exits non-zero instead of reporting a
    drain that did not happen. The long-lived polling worker keeps retrying
    (that is its contract) and logs every failure.
    """
    wid = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    summary = {
        "claimed": 0,
        "succeeded": 0,
        "failed": 0,
        # Review 4841889177: a WITHHELD dead letter (the terminal transition
        # rolled back and the row is still leased) is not a scheduled retry.
        # Counting it as ``failed`` made the CLI print
        # ``retry-scheduled=<n>`` for outcomes that scheduled none.
        "deferred": 0,
        "dead_lettered": 0,
        "stale": 0,
    }

    # ONE GlobalRateLimiter for the worker's lifetime (the same in-process
    # scope run_backfill.py gives its whole CLI process): 429 cooldown,
    # widened pacing, and adaptive-concurrency state survive job boundaries
    # so a cooldown earned by one job still protects the next. Each job's
    # requested concurrency is applied per-run by
    # prepare_run_rate_limiter without touching the preserved state.
    worker_rate_limiter = GlobalRateLimiter()

    effective_lease_box: dict[str, int | None] = {}

    def _claim_id(db: Session) -> str | None:
        # Read the id while the claim session is still open: ORM instances
        # expire on commit and cannot be refreshed after the session closes.
        result = claim_next_detailed(
            db,
            worker_id=wid,
            job_type=job_type,
            lease_seconds=lease_seconds,
            # A deferred dead-letter transition must not be mistaken for an
            # empty queue by the drain loop.
            raise_on_defer=True,
        )
        # Account for terminal transitions THIS claim performed. A job
        # dead-lettered for exhausting its attempt budget is transitioned
        # before ``_execute_one`` ever sees it, so counting only execution
        # outcomes would report zero dead letters for a claim that produced one.
        effective_lease_box["dead_lettered"] = len(result.dead_lettered_job_ids)
        claimed = result.job
        if claimed is None:
            return None
        # F3: remember the effective lease claim_next applied (explicit
        # override > payload policy > default) so execution, heartbeat, and
        # completion all use the SAME value.
        effective_lease_box["lease"] = (
            lease_seconds
            if lease_seconds is not None
            else policy_from_payload(claimed.payload).lease_seconds
        )
        return claimed.id

    consecutive_claim_failures = 0

    while stop is None or not stop.is_set():
        job_id = None
        claim_failed = False
        # Review 4810123894: the claim session belongs to
        # ``retry_on_serialization``, which opens (and closes) one per attempt.
        # Opening another session here only borrowed a pooled connection for
        # every idle poll iteration without ever being used.
        try:
            job_id = retry_on_serialization(_claim_id, session_factory)
        except ClaimDeferred as exc:
            # The queue may still hold claimable work: never read this as
            # "nothing left to do".
            claim_failed = True
            logger.warning("worker claim deferred: %s", exc)
        except Exception:  # pragma: no cover - defensive: never crash the loop
            claim_failed = True
            logger.exception("worker claim failed")

        claim_dead_letters = effective_lease_box.pop("dead_lettered", 0)
        if claim_dead_letters:
            summary["dead_lettered"] += claim_dead_letters

        if job_id is None:
            if claim_failed:
                consecutive_claim_failures += 1
                if once and consecutive_claim_failures >= _ONCE_CLAIM_RETRY_LIMIT:
                    raise WorkerClaimError(
                        "one-shot worker could not claim work after "
                        f"{consecutive_claim_failures} consecutive claim "
                        "failures; the queue state is unknown, so this is NOT "
                        "a completed drain"
                    )
                # Honour the configured poll interval before retrying: a
                # transient failure must not become a hot retry loop.
                if stop is not None:
                    stop.wait(poll_interval_seconds)
                else:
                    import time as _time

                    _time.sleep(poll_interval_seconds)
                continue
            # No claim and no failure: the queue is genuinely empty.
            consecutive_claim_failures = 0
            if once:
                break
            if stop is not None:
                stop.wait(poll_interval_seconds)
            else:
                import time as _time

                _time.sleep(poll_interval_seconds)
            continue

        consecutive_claim_failures = 0

        summary["claimed"] += 1
        # Execute on a FRESH session with fully isolated failure semantics;
        # nothing raised here may terminate the loop.
        try:
            outcome = _execute_one(
                session_factory=session_factory,
                job_id=job_id,
                worker_id=wid,
                lease_seconds=effective_lease_box.get("lease"),
                rate_limiter=worker_rate_limiter,
            )
        except Exception:  # pragma: no cover - defensive belt-and-braces
            logger.exception("job %s execution failed unexpectedly", job_id)
            continue

        if outcome == "succeeded":
            summary["succeeded"] += 1
        elif outcome == "retried":
            # A retry WAS committed (FAILED_RETRYABLE with a future
            # ``available_at``), so only this outcome may be reported as a
            # scheduled retry.
            summary["failed"] += 1
        elif outcome == "deferred":
            # "deferred" is a failure transition that could NOT be persisted
            # (the dead letter and the manifest terminalization rolled back
            # together). It is not a success, not a dead letter and NOT a
            # scheduled retry: the row keeps its live lease and is re-delivered
            # after lease expiry. It is reported separately so the CLI cannot
            # claim a retry that was never committed.
            summary["deferred"] += 1
        elif outcome == "dead_lettered":
            summary["dead_lettered"] += 1
        elif outcome in ("stale", "lost"):
            summary["stale"] += 1

        if once and stop is None:
            continue  # drain until claim_next returns None
    return summary
