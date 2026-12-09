"""Day 47 — durable background job service tests (hermetic, SQLite).

Covers the Day 47 acceptance areas that do not require a real network
database: idempotent enqueue, lease-claim exclusivity, success/retry/
dead-letter transitions, bounded backoff math, restart recovery, the
worker loop, and the historical-ingestion execution verdicts.

Real PostgreSQL/CockroachDB concurrency and migration rehearsal live in
``tests/test_background_jobs_integration.py`` (skipped without
``TEST_DATABASE_URL`` / ``TEST_COCKROACHDB_URL``).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import BackgroundJob, ContractSpec, DataCompleteness, HistoricalDatasetGovernance, HistoricalIngestionRun, IngestionCheckpoint, IngestionLog, JobStatus
from app.services import background_jobs as bj


def _utcnow():
    """Match the service's storage convention: naive UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)



@pytest.fixture()
def session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    seed = sessionmaker(bind=engine, autocommit=False, autoflush=False)()
    seed.add_all(
        [
            HistoricalDatasetGovernance(
                dataset_key="UPSTOX_OPTION_CANDLES_3MIN",
                domain="MARKET_DATA",
                dataset_tier="RAW",
                table_name="option_candles",
                pipeline="backfill_options",
                completeness_data_type="option_candles",
                source="UPSTOX",
                source_reference="test",
                source_version="test",
                entitlement_requirement="TEST",
                entitlement_status="REVIEW_REQUIRED",
                license_status="REVIEW_REQUIRED",
                usage_policy="INTERNAL_ONLY",
                redistribution_status="REVIEW_REQUIRED",
                retention_policy="KEEP",
                raw_immutable=True,
                recomputable=True,
                dependencies_json="[]",
            ),
            HistoricalDatasetGovernance(
                dataset_key="UPSTOX_NIFTY_CANDLES_3MIN",
                domain="MARKET_DATA",
                dataset_tier="RAW",
                table_name="nifty_candles",
                pipeline="backfill_nifty",
                completeness_data_type="nifty_candles",
                source="UPSTOX",
                source_reference="test",
                source_version="test",
                entitlement_requirement="TEST",
                entitlement_status="REVIEW_REQUIRED",
                license_status="REVIEW_REQUIRED",
                usage_policy="INTERNAL_ONLY",
                redistribution_status="REVIEW_REQUIRED",
                retention_policy="KEEP",
                raw_immutable=True,
                recomputable=True,
                dependencies_json="[]",
            ),
            HistoricalDatasetGovernance(
                dataset_key="UPSTOX_CONTRACT_SPECS",
                domain="MARKET_DATA",
                dataset_tier="RAW",
                table_name="contract_specs",
                pipeline="backfill_contracts",
                completeness_data_type="contract_metadata",
                source="UPSTOX",
                source_reference="test",
                source_version="test",
                entitlement_requirement="TEST",
                entitlement_status="REVIEW_REQUIRED",
                license_status="REVIEW_REQUIRED",
                usage_policy="INTERNAL_ONLY",
                redistribution_status="REVIEW_REQUIRED",
                retention_policy="KEEP",
                raw_immutable=True,
                recomputable=True,
                dependencies_json="[]",
            ),
        ]
    )
    seed.commit()
    seed.close()
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    yield factory
    engine.dispose()


def _enqueue(db, key: str, **kwargs):
    return bj.enqueue(
        db,
        job_type=kwargs.pop("job_type", "HISTORICAL_INGESTION"),
        idempotency_key=key,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. Job creation / enqueue idempotency
# ---------------------------------------------------------------------------


class TestEnqueueIdempotency:
    def test_first_enqueue_creates_pending_row(self, session_factory):
        db = session_factory()
        job, created = _enqueue(db, "backfill:all:2024-01-01", payload={"stages": ["contracts"]})
        assert created is True
        assert job.status == JobStatus.PENDING.value
        assert job.attempt_count == 0
        assert json.loads(job.payload) == {"stages": ["contracts"]}
        assert job.user_scope is None
        assert len(job.id) == 36

    def test_duplicate_enqueue_collapses_onto_same_row(self, session_factory):
        db = session_factory()
        job1, created1 = _enqueue(db, "backfill:all", payload={"stages": ["nifty"]})
        job2, created2 = _enqueue(db, "backfill:all", payload={"stages": ["nifty"]})
        assert created1 is True and created2 is False
        assert job1.id == job2.id
        total = db.scalar(select(func.count(BackgroundJob.id)))
        assert total == 1

    def test_different_keys_create_different_jobs(self, session_factory):
        db = session_factory()
        job1, _ = _enqueue(db, "backfill:all")
        job2, _ = _enqueue(db, "backfill:nifty-only")
        assert job1.id != job2.id

    def test_reenqueue_terminal_success_rearms_same_row(self, session_factory):
        db = session_factory()
        job, _ = _enqueue(db, "backfill:all")
        claimed = bj.claim_next(db, worker_id="w1")
        assert bj.complete_job(db, claimed, worker_id="w1") is True
        requeued, created = _enqueue(db, "backfill:all", payload={"stages": ["options"]})
        assert created is False
        assert requeued.id == job.id
        assert requeued.status == JobStatus.PENDING.value
        assert requeued.attempt_count == 0
        assert requeued.completed_at is None
        assert json.loads(requeued.payload) == {"stages": ["options"]}

    def test_reenqueue_dead_lettered_rearms_and_clears_failure(self, session_factory):
        db = session_factory()
        _enqueue(db, "backfill:all")
        job = bj.claim_next(db, worker_id="w1")
        assert bj.fail_job(db, job, bj.JobExecutionError("bad request shape", retryable=False), worker_id="w1") == bj.FAIL_DEAD_LETTERED
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.DEAD_LETTERED.value

        requeued, created = _enqueue(db, "backfill:all")
        assert created is False
        assert requeued.status == JobStatus.PENDING.value
        assert requeued.dead_letter_reason is None
        assert requeued.last_error is None

    def test_reenqueue_live_running_job_is_noop(self, session_factory):
        db = session_factory()
        _enqueue(db, "backfill:all")
        job = bj.claim_next(db, worker_id="w1")
        requeued, created = _enqueue(db, "backfill:all", payload={"stages": ["other"]})
        assert created is False
        assert requeued.id == job.id
        assert requeued.status == JobStatus.RUNNING.value
        assert requeued.lease_owner == "w1"
        # live jobs are never silently re-armed or re-parameterized
        assert json.loads(requeued.payload) != {"stages": ["other"]}


# ---------------------------------------------------------------------------
# 2. Claiming
# ---------------------------------------------------------------------------


class TestClaiming:
    def test_claim_returns_none_when_queue_empty(self, session_factory):
        db = session_factory()
        assert bj.claim_next(db, worker_id="w1") is None

    def test_claim_sets_lease_and_counts_attempt(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        before = _utcnow()
        job = bj.claim_next(db, worker_id="worker-a")
        assert job is not None
        assert job.status == JobStatus.RUNNING.value
        assert job.lease_owner == "worker-a"
        assert job.attempt_count == 1
        assert job.started_at is not None
        assert job.lease_expires_at is not None
        assert job.lease_expires_at > before

    def test_claim_orders_by_available_at(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:older", available_at=datetime.now(timezone.utc) - timedelta(minutes=5))
        _enqueue(db, "job:newer")
        first = bj.claim_next(db, worker_id="w1")
        assert first.idempotency_key == "job:older"

    def test_claim_picks_up_ready_retries(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        assert bj.fail_job(db, job, bj.JobExecutionError("transient", retryable=True), worker_id="w1") == bj.FAIL_RETRIED
        # backoff is in the future by default -> not claimable yet
        assert bj.claim_next(db, worker_id="w2") is None
        # after the backoff window passes, the retry is claimable
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        row.available_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        again = bj.claim_next(db, worker_id="w2")
        assert again is not None
        assert again.attempt_count == 2
        assert again.lease_owner == "w2"

    def test_claim_does_not_pick_terminal_jobs(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        assert bj.complete_job(db, job, worker_id="w1") is True
        assert bj.claim_next(db, worker_id="w2") is None

    def test_job_type_filter(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:ingest", job_type="HISTORICAL_INGESTION")
        _enqueue(db, "job:other", job_type="SOMETHING_ELSE")
        job = bj.claim_next(db, worker_id="w1", job_type="HISTORICAL_INGESTION")
        assert job.idempotency_key == "job:ingest"


# ---------------------------------------------------------------------------
# 3. Concurrent claim protection (sequential interleaving; real concurrency
#    is proven on PostgreSQL/CockroachDB in the integration module)
# ---------------------------------------------------------------------------


class TestConcurrentClaimProtection:
    def test_second_worker_cannot_claim_running_job(self, session_factory):
        db1 = session_factory()
        db2 = session_factory()
        _enqueue(db1, "job:1")
        winner = bj.claim_next(db1, worker_id="w1")
        assert winner is not None
        loser = bj.claim_next(db2, worker_id="w2")
        assert loser is None
        db2.expire_all()
        row = db2.scalar(select(BackgroundJob))
        assert row.lease_owner == "w1"
        assert row.attempt_count == 1

    def test_expired_lease_allows_takeover_by_new_worker(self, session_factory):
        db1 = session_factory()
        _enqueue(db1, "job:1")
        job = bj.claim_next(db1, worker_id="w1", lease_seconds=1)
        # simulate a crashed worker: its lease expires with the job stuck RUNNING
        db1.expire_all()
        row = db1.scalar(select(BackgroundJob))
        row.lease_expires_at = _utcnow() - timedelta(seconds=1)
        db1.commit()

        db2 = session_factory()
        takeover = bj.claim_next(db2, worker_id="w2")
        assert takeover is not None
        assert takeover.lease_owner == "w2"
        assert takeover.attempt_count == 2
        db2.expire_all()
        row = db2.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "w2"


# ---------------------------------------------------------------------------
# 4. Success / failure transitions
# ---------------------------------------------------------------------------


class TestTransitions:
    def test_complete_job(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        job.last_error = None
        assert bj.complete_job(db, job, worker_id="w1") is True
        assert job.status == JobStatus.SUCCEEDED.value
        assert job.completed_at is not None
        assert job.lease_owner is None
        assert job.lease_expires_at is None

    def test_retryable_failure_schedules_backoff(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        out = bj.fail_job(db, job, bj.JobExecutionError("connection reset", retryable=True), worker_id="w1")
        assert out == bj.FAIL_RETRIED
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.FAILED_RETRYABLE.value
        assert row.lease_owner is None
        assert row.attempt_count == 1
        assert "connection reset" in row.last_error
        delta = (row.available_at - _utcnow()).total_seconds()
        assert 25 <= delta <= 35  # base backoff 30s for attempt 1

    def test_non_retryable_failure_dead_letters(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        out = bj.fail_job(db, job, bj.JobExecutionError("malformed payload", retryable=False), worker_id="w1")
        assert out == bj.FAIL_DEAD_LETTERED
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.DEAD_LETTERED.value
        assert "non-retryable" in row.dead_letter_reason
        assert row.completed_at is not None
        assert row.lease_owner is None

    def test_plain_string_failure_is_non_retryable(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        out = bj.fail_job(db, job, "deterministic bug", worker_id="w1")
        assert out == bj.FAIL_DEAD_LETTERED

    def test_unknown_exception_is_non_retryable_by_default(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1")
        job = bj.claim_next(db, worker_id="w1")
        out = bj.fail_job(db, job, ValueError("unexpected"), worker_id="w1")
        assert out == bj.FAIL_DEAD_LETTERED

    def test_max_attempts_dead_letters_at_claim_time(self, session_factory):
        db = session_factory()
        _enqueue(db, "job:1", payload={"policy": {"max_attempts": 2}})
        # attempt 1: fail retryably
        job = bj.claim_next(db, worker_id="w1")
        assert job.attempt_count == 1
        assert bj.fail_job(db, job, bj.JobExecutionError("transient", retryable=True), worker_id="w1") == bj.FAIL_RETRIED
        # force the backoff window to pass
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        row.available_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        # attempt 2: fail retryably again -> budget now exhausted
        job = bj.claim_next(db, worker_id="w2")
        assert job.attempt_count == 2
        assert bj.fail_job(db, job, bj.JobExecutionError("transient again", retryable=True), worker_id="w2") == bj.FAIL_RETRIED
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        row.available_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        # attempt 3 is refused: claim dead-letters instead of executing
        result = bj.claim_next(db, worker_id="w3")
        assert result is None
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.DEAD_LETTERED.value
        assert "max attempts (2) exhausted" in row.dead_letter_reason
        assert row.lease_owner is None


# ---------------------------------------------------------------------------
# 5. Retry policy math
# ---------------------------------------------------------------------------


class TestBackoffAndPolicy:
    def test_backoff_doubles_and_caps(self):
        policy = bj.JobPolicy(backoff_base_seconds=30.0, backoff_cap_seconds=120.0)
        assert bj.backoff_delay_seconds(policy, 1) == 30.0
        assert bj.backoff_delay_seconds(policy, 2) == 60.0
        assert bj.backoff_delay_seconds(policy, 3) == 120.0
        assert bj.backoff_delay_seconds(policy, 10) == 120.0

    def test_policy_from_payload(self):
        assert bj.policy_from_payload(None) == bj.JobPolicy()
        assert bj.policy_from_payload("not json") == bj.JobPolicy()
        policy = bj.policy_from_payload(
            json.dumps({"policy": {"max_attempts": 7, "lease_seconds": 60}})
        )
        assert policy.max_attempts == 7
        assert policy.lease_seconds == 60

    def test_policy_max_attempts_floor(self):
        policy = bj.policy_from_payload(json.dumps({"policy": {"max_attempts": 0}}))
        assert policy.max_attempts == 1

    def test_unrepresentable_stored_attempt_budget_falls_back_to_the_default(self):
        # Review 4841889133: ``int(float('inf'))`` raises OverflowError, which
        # used to escape the claim path and re-select the same due row forever.
        policy = bj.policy_from_payload('{"policy": {"max_attempts": Infinity}}')
        assert policy.max_attempts == bj.DEFAULT_MAX_ATTEMPTS


class TestUnrepresentableAttemptBudget:
    def test_enqueue_rejects_an_infinite_attempt_budget(self, session_factory):
        db = session_factory()
        try:
            with pytest.raises(ValueError):
                _enqueue(
                    db,
                    "job:infinite-budget",
                    payload={"policy": {"max_attempts": float("inf")}},
                )
        finally:
            db.close()

    def test_a_stored_infinite_budget_does_not_block_the_queue(self, session_factory):
        # A row written by an older/other producer must stay claimable rather
        # than raising on every poll ahead of later jobs.
        db = session_factory()
        try:
            db.add(
                BackgroundJob(
                    id="budget-inf-1",
                    job_type="HISTORICAL_INGESTION",
                    idempotency_key="job:stored-inf",
                    payload='{"policy": {"max_attempts": Infinity}}',
                    status="PENDING",
                    attempt_count=0,
                    available_at=_utcnow(),
                    created_at=_utcnow(),
                    updated_at=_utcnow(),
                )
            )
            db.commit()
            claimed = bj.claim_next(db, worker_id="w-budget")
            assert claimed is not None
            assert claimed.idempotency_key == "job:stored-inf"
            assert claimed.attempt_count == 1
        finally:
            db.close()


class TestRetryabilityClassification:
    def test_explicit_verdict_wins(self):
        assert bj.is_retryable_failure(bj.JobExecutionError("x", retryable=True)) is True
        assert bj.is_retryable_failure(bj.JobExecutionError("x", retryable=False)) is False

    def test_serialization_sqlstate_is_retryable(self):
        err = Exception("conflict")
        err.sqlstate = "40001"
        assert bj.is_retryable_failure(err) is True

    def test_transient_markers_are_retryable(self):
        for message in ("deadlock detected", "connection reset by peer", "could not serialize"):
            assert bj.is_retryable_failure(Exception(message)) is True

    def test_unknown_error_is_not_retryable(self):
        assert bj.is_retryable_failure(Exception("something happened")) is False

    def test_authentication_error_is_not_retryable(self):
        class UpstoxAuthenticationError(Exception):
            pass

        assert bj.is_retryable_failure(UpstoxAuthenticationError("token expired")) is False


# ---------------------------------------------------------------------------
# 6. Worker loop
# ---------------------------------------------------------------------------


class TestWorkerLoop:
    def test_once_drains_queue_and_records_summary(self, session_factory, monkeypatch):
        db = session_factory()
        for key in ("job:1", "job:2", "job:3"):
            _enqueue(db, key)
        db.close()

        executed = []

        def fake_execute(db, job, **kwargs):
            executed.append(job.idempotency_key)
            return {"ok": True}

        monkeypatch.setattr(bj, "execute_job", fake_execute)
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert executed == ["job:1", "job:2", "job:3"]
        assert summary == {
            "claimed": 3, "succeeded": 3, "failed": 0, "deferred": 0,
            "dead_lettered": 0, "stale": 0,
        }
        db = session_factory()
        statuses = {
            j.idempotency_key: j.status
            for j in db.execute(select(BackgroundJob)).scalars()
        }
        assert set(statuses.values()) == {JobStatus.SUCCEEDED.value}

    def test_retryable_failure_is_rescheduled_then_dead_lettered_at_budget(
        self, session_factory, monkeypatch
    ):
        _enqueue(
            session_factory(),
            "job:flaky",
            payload={"policy": {"max_attempts": 2, "backoff_base_seconds": 0.0}},
        )

        calls = {"n": 0}

        def fake_execute(db, job, **kwargs):
            calls["n"] += 1
            raise bj.JobExecutionError("transient", retryable=True)

        monkeypatch.setattr(bj, "execute_job", fake_execute)
        summary = bj.run_worker(session_factory=session_factory, once=True)
        # attempt 1 executes and is rescheduled (backoff 0 => immediately
        # available); attempt 2 executes; the third claim refuses to start
        # the job and dead-letters it at claim time (no third execution).
        assert calls["n"] == 2
        assert summary["claimed"] == 2
        assert summary["failed"] == 2
        # budget-exhaustion dead-letters happen during claiming; the row is
        # the authoritative inspectable evidence (plus the worker warning log)
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.DEAD_LETTERED.value
        assert "max attempts (2) exhausted" in row.dead_letter_reason
        assert row.lease_owner is None

    def test_non_retryable_failure_dead_letters_immediately(
        self, session_factory, monkeypatch
    ):
        _enqueue(session_factory(), "job:bad")

        def fake_execute(db, job, **kwargs):
            raise bj.JobExecutionError("malformed", retryable=False)

        monkeypatch.setattr(bj, "execute_job", fake_execute)
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert summary["dead_lettered"] == 1
        assert summary["succeeded"] == 0


# ---------------------------------------------------------------------------
# 7. Restart / durability semantics
# ---------------------------------------------------------------------------


class TestRestartRecovery:
    def test_jobs_survive_session_and_engine_restart(self, tmp_path):
        db_path = tmp_path / "jobs.db"
        url = f"sqlite:///{db_path}"

        def make_factory():
            engine = create_engine(url, connect_args={"check_same_thread": False})
            Base.metadata.create_all(bind=engine)
            return sessionmaker(bind=engine, autocommit=False, autoflush=False), engine

        factory1, engine1 = make_factory()
        db = factory1()
        _enqueue(db, "survivor:1")
        _enqueue(db, "survivor:2")
        job = bj.claim_next(db, worker_id="worker-crashed", lease_seconds=1)
        db.close()
        engine1.dispose()  # simulate the worker process dying
        # Lease expiry must already be in the past so the new worker's claim
        # is deterministic (no wall-clock waiting in the test).
        factory1b, _ = make_factory()
        db1b = factory1b()
        row = db1b.scalar(select(BackgroundJob).where(BackgroundJob.idempotency_key == "survivor:1"))
        row.lease_expires_at = _utcnow() - timedelta(seconds=1)
        db1b.commit()
        db1b.close()

        factory2, engine2 = make_factory()  # brand-new "process"
        db2 = factory2()
        rows = {
            r.idempotency_key: r.status
            for r in db2.execute(select(BackgroundJob)).scalars()
        }
        assert rows == {
            "survivor:1": JobStatus.RUNNING.value,  # claimed before the crash
            "survivor:2": JobStatus.PENDING.value,  # never claimed
        }
        # the new worker recovers the abandoned job and runs the pending one
        recovered = bj.claim_next(db2, worker_id="worker-new")
        assert recovered.idempotency_key == "survivor:1"
        assert recovered.attempt_count == 2
        engine2.dispose()


# ---------------------------------------------------------------------------
# 8. Historical-ingestion execution boundary
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, status="SUCCESS", errors=None):
        self.operation = "backfill_all"
        self.status = status
        self.api_calls = 1
        self.rows_fetched = 2
        self.rows_inserted = 3
        self.rows_skipped = 0
        self.errors = errors or []
        self.metadata = {}


class _FakeOrchestrator:
    last_instance = None

    def __init__(self, db, client, *, force=False, rate_limiter=None):
        self.db = db
        self.client = client
        self.force = force
        self.rate_limiter = rate_limiter
        _FakeOrchestrator.last_instance = self

    async def run_all(self, *, stages=None, nifty_start_date=None, options_concurrency=None):
        self.stages = stages
        self.nifty_start_date = nifty_start_date
        self.options_concurrency = options_concurrency
        return self._result


class TestHistoricalIngestionExecution:
    def _patch_dependencies(self, monkeypatch, fake):
        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as client_mod

        class _FakeTokenBridge:
            pass

        class _FakeClient:
            def __init__(self, token_provider=None):
                self.token_provider = token_provider

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", fake)
        monkeypatch.setattr(orch_mod, "TokenBridge", _FakeTokenBridge)
        monkeypatch.setattr(client_mod, "UpstoxClient", _FakeClient)

    def test_success_returns_summary(self, session_factory, monkeypatch):
        fake = type("FakeOK", (_FakeOrchestrator,), {"_result": _FakeResult()})
        self._patch_dependencies(monkeypatch, fake)
        db = session_factory()
        job, _ = _enqueue(db, "job:1", payload={"stages": ["contracts", "nifty"]})
        summary = bj.execute_historical_ingestion(db, job)
        assert summary["status"] == "SUCCESS"
        assert summary["rows_inserted"] == 3
        assert _FakeOrchestrator.last_instance.stages == ["contracts", "nifty"]

    def test_start_date_and_force_are_forwarded(self, session_factory, monkeypatch):
        fake = type("FakeOK", (_FakeOrchestrator,), {"_result": _FakeResult()})
        self._patch_dependencies(monkeypatch, fake)
        db = session_factory()
        job, _ = _enqueue(
            db,
            "job:1",
            payload={"stages": ["nifty"], "nifty_start_date": "2024-01-01", "force": True},
        )
        bj.execute_historical_ingestion(db, job)
        assert str(_FakeOrchestrator.last_instance.nifty_start_date) == "2024-01-01"
        assert _FakeOrchestrator.last_instance.force is True

    def test_auth_failure_is_non_retryable(self, session_factory, monkeypatch):
        fake = type(
            "FakeAuthFail",
            (_FakeOrchestrator,),
            {"_result": _FakeResult(status="FAILED", errors=["Authentication failed. Please re-authenticate."])},
        )
        self._patch_dependencies(monkeypatch, fake)
        db = session_factory()
        job, _ = _enqueue(db, "job:1", payload={"stages": ["contracts"]})
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_historical_ingestion(db, job)
        assert excinfo.value.retryable is False

    def test_partial_failure_is_retryable(self, session_factory, monkeypatch):
        fake = type(
            "FakePartial",
            (_FakeOrchestrator,),
            {"_result": _FakeResult(status="PARTIAL", errors=["some chunk failed"])},
        )
        self._patch_dependencies(monkeypatch, fake)
        db = session_factory()
        job, _ = _enqueue(db, "job:1", payload={"stages": ["contracts"]})
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_historical_ingestion(db, job)
        assert excinfo.value.retryable is True

    def test_unknown_job_type_is_non_retryable(self, session_factory):
        db = session_factory()
        job, _ = _enqueue(db, "job:1", job_type="NOT_A_REAL_TYPE")
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_job(db, job)
        assert excinfo.value.retryable is False


class TestReview4841889Remediation:
    """Regressions for the fourth independent-review round."""

    def _patch(self, monkeypatch, fake):
        TestHistoricalIngestionExecution()._patch_dependencies(monkeypatch, fake)

    def test_a_concurrency_above_the_broker_ceiling_is_rejected_not_clamped(
        self, session_factory, monkeypatch
    ):
        """Finding 4799841301: the advertised range must be the real range."""
        _FakeOrchestrator.last_instance = None
        self._patch(monkeypatch, _FakeOrchestrator)
        db = session_factory()
        job, _ = _enqueue(
            db, "job:conc", payload={"stages": ["options"], "concurrency": 7}
        )
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_historical_ingestion(db, job)
        assert excinfo.value.retryable is False
        assert "ceiling 6" in str(excinfo.value)
        # No broker work and no manifest were started for a request that cannot
        # be honoured: the ceiling is named instead of silently applied.
        assert _FakeOrchestrator.last_instance is None
        assert db.scalar(
            select(func.count(HistoricalIngestionRun.id))
        ) == 0

    def test_an_inverted_nifty_window_is_rejected_before_a_manifest_exists(
        self, session_factory, monkeypatch
    ):
        """Review 4841889076: no SUCCESS, no inverted executed-coverage window."""
        _FakeOrchestrator.last_instance = None
        self._patch(monkeypatch, _FakeOrchestrator)
        db = session_factory()
        job, _ = _enqueue(
            db,
            "job:inverted",
            payload={"stages": ["nifty"], "nifty_start_date": "2999-01-01"},
        )
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_historical_ingestion(db, job)
        assert excinfo.value.retryable is False
        assert "inverted" in str(excinfo.value)
        assert _FakeOrchestrator.last_instance is None
        assert db.scalar(select(func.count(HistoricalIngestionRun.id))) == 0

    def test_the_budget_decision_uses_the_observed_lifecycle_not_a_refreshed_row(
        self, tmp_path, monkeypatch
    ):
        """Reviews 4841889139 and 4852084401/4852084409.

        The row is observed EXHAUSTED (attempt 1 of a budget of 1). Before the
        dead-letter decision a producer re-arms the same row (PENDING, attempt
        0) and the claim session expires its loaded rows. Two properties must
        hold:

        1. the fresh lifecycle is not dead-lettered on the stale budget verdict
           (the fence compares the OBSERVED values, so it matches no row);
        2. the decision does not re-read the ORM instance. An implicit refresh
           would be an extra ``SELECT`` on ``background_jobs`` before the
           UPDATE — reviews 4852084401 / 4852084409 — so the test counts the
           statements. Exactly ONE select runs (the loop's re-read after the
           fence correctly rejected the stale verdict).
        """
        from sqlalchemy import event, update

        engine = create_engine(
            f"sqlite:///{tmp_path / 'rearm.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=engine)
        factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

        db = factory()
        job, _ = _enqueue(
            db,
            "job:rearm",
            payload={"stages": ["contracts"], "policy": {"max_attempts": 1}},
        )
        job.status = JobStatus.FAILED_RETRYABLE.value
        job.attempt_count = 1
        job.available_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        db.close()

        selects = {"count": 0}

        def _count_job_selects(conn, cursor, statement, parameters, context, many):
            normalized = statement.strip().upper()
            if normalized.startswith("SELECT") and "FROM BACKGROUND_JOBS" in normalized:
                selects["count"] += 1

        event.listen(engine, "before_cursor_execute", _count_job_selects)

        original = bj.policy_from_payload
        claim_db = factory()
        state = {"rearmed": False}

        def rearm_then_resolve(payload):
            if state["rearmed"]:
                return original(payload)
            state["rearmed"] = True
            # A producer re-arms the row between the claim's SELECT and its
            # dead-letter UPDATE: fresh lifecycle, attempt budget restored.
            # The claim session then DETACHES its loaded rows, so any attempt
            # to re-read ``candidate.status``/``attempt_count`` after this point
            # raises ``DetachedInstanceError`` instead of silently refreshing
            # (review 4852084401 / 4852084409). The decision must already be
            # based on plain scalars captured from the SELECT.
            other = factory()
            other.execute(
                update(BackgroundJob)
                .where(BackgroundJob.idempotency_key == "job:rearm")
                .values(
                    status=JobStatus.PENDING.value,
                    attempt_count=0,
                    available_at=_utcnow() - timedelta(seconds=1),
                    completed_at=None,
                    dead_letter_reason=None,
                )
            )
            other.commit()
            other.close()
            # Expire (not expunge) the claim session's rows: a later attribute
            # read must now emit a refresh round-trip.
            claim_db.expire_all()
            # Count only the statements issued from this point on.
            selects["count"] = 0
            return original(payload)

        monkeypatch.setattr(bj, "policy_from_payload", rearm_then_resolve)
        result = bj.claim_next_detailed(claim_db, worker_id="w-fence")
        observed_selects = selects["count"]
        assert result.dead_lettered_job_ids == (
        ), "the re-armed row was dead-lettered on a stale budget verdict"
        assert result.job is not None
        claim_db.close()

        # Verify the persisted row, not the (deliberately expired) instance.
        check = factory()
        row = check.scalar(
            select(BackgroundJob).where(BackgroundJob.idempotency_key == "job:rearm")
        )
        assert row.status == JobStatus.RUNNING.value
        assert row.attempt_count == 1
        assert row.dead_letter_reason is None
        assert row.lease_owner == "w-fence"
        check.close()
        engine.dispose()
        assert observed_selects == 1, (
            "the dead-letter decision re-read the expired ORM instance "
            f"({observed_selects} select statements instead of 1)"
        )


# ---------------------------------------------------------------------------
# 9. Reviewer remediation evidence
# ---------------------------------------------------------------------------


class TestCliSchemaAuthority:
    """F1: the operational CLI must never create or mutate schema.

    Alembic is the sole schema authority (ADR-002). The CLI session factory
    connects and assumes the migrated schema; on an uninitialized database
    it must fail with a normal database error, not silently create tables.
    """

    def test_session_factory_never_calls_create_all(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            Base.metadata,
            "create_all",
            lambda **kwargs: calls.append(kwargs),
        )
        import run_jobs

        factory = run_jobs._get_session_factory()
        assert calls == [], "CLI must not issue DDL through create_all"
        # The factory is a working sessionmaker bound to a real engine.
        assert factory.kw["bind"] is not None

    def test_uninitialized_sqlite_database_fails_closed(self, tmp_path, monkeypatch):
        import run_jobs

        db_file = tmp_path / "unmigrated.db"
        monkeypatch.setattr(
            run_jobs.settings, "DATABASE_URL", f"sqlite:///{db_file}", raising=False
        )
        factory = run_jobs._get_session_factory()
        db = factory()
        from sqlalchemy import select
        from sqlalchemy.exc import OperationalError

        # Assert the SPECIFIC missing-table failure mode: a normal database
        # error, NOT automatic schema creation and NOT an unrelated exception
        # whose message merely contains the table name.
        with pytest.raises(OperationalError) as excinfo:
            db.execute(select(BackgroundJob)).scalars().first()
        assert "background_jobs" in str(excinfo.value)
        db.close()


class TestJobDatetimeSemantics:
    """F2: one explicit datetime representation for Day 47 scheduling.

    Model defaults and service-generated timestamps must be compatible
    WITHOUT implicit timezone stripping at comparison sites.
    """

    def test_model_defaults_are_naive_utc(self, session_factory):
        db = session_factory()
        job = BackgroundJob(
            id="dt-1", job_type="HISTORICAL_INGESTION", idempotency_key="dt:1"
        )
        db.add(job)
        db.flush()  # Python-side defaults applied
        assert job.available_at.tzinfo is None
        assert job.created_at.tzinfo is None
        assert job.updated_at.tzinfo is None

    def test_service_transitions_are_naive_and_mutually_comparable(
        self, session_factory
    ):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="dt:2")
        job = bj.claim_next(db, worker_id="w1")
        # started_at / lease_expires_at come from the service's naive clock
        assert job.started_at.tzinfo is None
        assert job.lease_expires_at.tzinfo is None
        # direct comparison with the service clock: no TypeError possible
        assert job.lease_expires_at > bj._utcnow()
        assert bj.complete_job(db, job, worker_id="w1") is True
        assert job.completed_at.tzinfo is None
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        # model default (created_at) and service value (started_at) compare
        assert row.created_at <= row.started_at

    def test_retry_scheduling_stays_in_the_same_representation(
        self, session_factory
    ):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="dt:3")
        job = bj.claim_next(db, worker_id="w1")
        out = bj.fail_job(db, job, bj.JobExecutionError("transient", retryable=True), worker_id="w1")
        assert out == bj.FAIL_RETRIED
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.available_at.tzinfo is None
        assert row.available_at > bj._utcnow()  # pure naive-vs-naive comparison


class TestScratchIdentifierValidation:
    """F5: database identifiers are validated before DDL interpolation."""

    def test_rejects_unsafe_identifiers(self):
        from tests.test_background_jobs_integration import _validate_identifier

        for unsafe in (
            "bad; DROP TABLE users",  # statement injection
            "db-name",  # dash not allowed
            "db.name",  # dot not allowed
            "db name",  # whitespace
            "1leadingdigit",  # must not start with a digit
            "a" * 64,  # exceeds 63-byte PG/CRDB identifier limit
            'quote"x',  # double quote (identifier escape char)
        ):
            with pytest.raises(ValueError):
                _validate_identifier(unsafe)

    def test_accepts_safe_identifiers(self):
        from tests.test_background_jobs_integration import _validate_identifier

        for safe in ("jobs_queue_test", "strikenova_jobs_mig", "_leading", "A9_"):
            assert _validate_identifier(safe) == safe


class TestWorkerRollbackFailureLogging:
    """F3: rollback failure is logged, never swallowed silently."""

    def test_rollback_failure_logs_warning_and_loop_survives(
        self, session_factory, monkeypatch, caplog
    ):
        import logging

        from sqlalchemy.exc import SQLAlchemyError
        from sqlalchemy.orm import Session

        bj.enqueue(session_factory(), job_type="HISTORICAL_INGESTION", idempotency_key="rb:1")

        def boom(self):
            raise SQLAlchemyError("rollback itself failed")

        monkeypatch.setattr(Session, "rollback", boom)
        monkeypatch.setattr(
            bj,
            "execute_job",
            lambda db, job, **kwargs: (_ for _ in ()).throw(RuntimeError("executor exploded")),
        )

        def fake_fail_job(db, job, exc, *, worker_id, attempt_count=None):
            # invoked AFTER the (failed) rollback; records the transition
            return bj.FAIL_RETRIED

        monkeypatch.setattr(bj, "fail_job", fake_fail_job)

        with caplog.at_level(logging.WARNING):
            summary = bj.run_worker(session_factory=session_factory, once=True)

        assert summary["failed"] == 1  # the loop survived the rollback error
        rollback_warnings = [
            r for r in caplog.records if "rollback" in r.getMessage().lower()
        ]
        assert rollback_warnings, "rollback failure must be logged"
        assert rollback_warnings[0].exc_info is not None  # exception info attached


# ---------------------------------------------------------------------------
# 10. Qodo round-2 remediation (F1-F9)


class TestStaleWorkerOwnershipProtection:
    """F1/F10: a stale worker cannot mutate a replacement worker's attempt."""

    def _stale_scenario(self, session_factory):
        """worker A claims -> lease expires -> worker B reclaims."""
        dbA = session_factory()
        bj.enqueue(dbA, job_type="HISTORICAL_INGESTION", idempotency_key="stale:1")
        jobA = bj.claim_next(dbA, worker_id="worker-A", lease_seconds=1)
        assert jobA is not None
        # Simulate the lease expiring while A is still "executing".
        dbA.expire_all()
        row = dbA.scalar(select(BackgroundJob))
        row.lease_expires_at = _utcnow() - timedelta(seconds=1)
        dbA.commit()
        # Worker B reclaims the same row (attempt 2).
        dbB = session_factory()
        jobB = bj.claim_next(dbB, worker_id="worker-B")
        assert jobB is not None
        assert jobB.attempt_count == 2
        return jobA.id, jobB.id

    def test_stale_worker_cannot_complete_replacement_attempt(self, session_factory):
        jobA_id, _jobB_id = self._stale_scenario(session_factory)
        dbA = session_factory()
        fresh = dbA.get(BackgroundJob, jobA_id)
        assert bj.complete_job(dbA, fresh, worker_id="worker-A") is False
        dbA.expire_all()
        row = dbA.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "worker-B"
        assert row.attempt_count == 2
        assert row.completed_at is None

    def test_stale_worker_cannot_fail_replacement_attempt(self, session_factory):
        jobA_id, _jobB_id = self._stale_scenario(session_factory)
        dbA = session_factory()
        fresh = dbA.get(BackgroundJob, jobA_id)
        outcome = bj.fail_job(
            dbA,
            fresh,
            bj.JobExecutionError("transient", retryable=True),
            worker_id="worker-A",
        )
        assert outcome == bj.FAIL_STALE
        dbA.expire_all()
        row = dbA.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "worker-B"
        assert row.last_error is None
        assert row.dead_letter_reason is None

    def test_current_owner_still_completes_normally(self, session_factory):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="own:1")
        job = bj.claim_next(db, worker_id="worker-A")
        assert bj.complete_job(db, job, worker_id="worker-A") is True
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.SUCCEEDED.value

    def test_expired_lease_blocks_owner_transition(self, session_factory):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="own:2")
        job = bj.claim_next(db, worker_id="worker-A", lease_seconds=1)
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        row.lease_expires_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        assert bj.complete_job(db, job, worker_id="worker-A") is False
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value

    def test_wrong_worker_id_cannot_complete(self, session_factory):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="own:3")
        job = bj.claim_next(db, worker_id="worker-A")
        assert bj.complete_job(db, job, worker_id="worker-IMPOSTOR") is False
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "worker-A"

    def test_worker_loop_records_stale_outcome(self, session_factory, monkeypatch):
        session_factory()
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="stale:loop",
        )

        def slow_execute(db, job, **kwargs):
            s = session_factory()
            row = s.scalar(select(BackgroundJob))
            row.lease_expires_at = _utcnow() - timedelta(seconds=1)
            s.commit()
            s.close()
            reclaimer = session_factory()
            assert bj.claim_next(reclaimer, worker_id="worker-B") is not None
            reclaimer.close()

        monkeypatch.setattr(bj, "execute_job", slow_execute)
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 0
        assert summary["stale"] == 1
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "worker-B"


class TestWorkerIdPropagationToHistoricalIngestion:
    """Finding 2: the claiming worker's identity must actually reach
    ``execute_historical_ingestion`` on the REAL worker path
    (``run_worker`` -> ``_execute_one`` -> ``execute_job`` -> dispatch),
    otherwise the ownership-protected abandoned-manifest recovery is
    bypassed during normal worker execution and only direct callers get
    the ownership boundary."""

    @staticmethod
    def _capture(captured):
        def _fake(db, job, *, rate_limiter=None, worker_id=None):
            captured["worker_id"] = worker_id
            return {"operation": "backfill_all", "status": "SUCCESS"}

        return _fake

    def test_execute_job_forwards_worker_id(self, session_factory, monkeypatch):
        db = session_factory()
        job, _ = _enqueue(db, "prop:forward", payload={"stages": ["contracts"]})
        captured = {}
        monkeypatch.setattr(
            bj, "execute_historical_ingestion", self._capture(captured)
        )

        bj.execute_job(db, job, worker_id="worker-W")
        assert captured["worker_id"] == "worker-W"

        # Direct/non-worker callers that omit worker_id stay backward
        # compatible: the dispatch still works and passes no identity.
        bj.execute_job(db, job)
        assert captured["worker_id"] is None

    def test_execute_one_forwards_its_worker_id(self, session_factory, monkeypatch):
        db = session_factory()
        job, _ = _enqueue(db, "prop:one", payload={"stages": ["contracts"]})
        claimed = bj.claim_next(db, worker_id="worker-chain", lease_seconds=900)
        assert claimed is not None
        job_id = claimed.id
        captured = {}
        monkeypatch.setattr(bj, "execute_job", self._capture(captured))

        verdict = bj._execute_one(
            session_factory=session_factory,
            job_id=job_id,
            worker_id="worker-chain",
        )
        assert verdict == "succeeded"
        assert captured["worker_id"] == "worker-chain"

    def test_run_worker_chain_delivers_worker_id(self, session_factory, monkeypatch):
        db = session_factory()
        _enqueue(db, "prop:loop", payload={"stages": ["contracts"]})
        captured = {}
        monkeypatch.setattr(
            bj, "execute_historical_ingestion", self._capture(captured)
        )

        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-loop"
        )
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 1
        assert captured["worker_id"] == "worker-loop"


class TestLeaseRecoveryManifestTerminalization:
    """Finding 2 integration: lease expiry -> reclamation -> replacement
    recovery must terminalize the abandoned manifest, and a stale worker
    must never record a successful final state for a reclaimed attempt.

    Uses the repository's existing background-job seams: ``claim_next`` for
    claims, an explicit past ``lease_expires_at`` for deterministic lease
    expiry, ``run_worker(once=True)`` for the replacement worker's real
    path, and the stubbed orchestrator so no network is touched.
    """

    class _SuccessResult:
        operation = "backfill_all"
        status = "SUCCESS"
        api_calls = 1
        rows_fetched = 0
        rows_inserted = 0
        rows_skipped = 0
        errors = []
        metadata = {}

    @staticmethod
    def _stub(monkeypatch, orchestrator_cls):
        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", orchestrator_cls)
        monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
        monkeypatch.setattr(
            upstox_mod,
            "UpstoxClient",
            type("C", (), {"__init__": lambda self, token_provider=None: None}),
        )

    def test_replacement_worker_recovery_terminalizes_abandoned_manifest(
        self, session_factory, monkeypatch
    ):
        """Full worker chain: A claims and leaves a RUNNING manifest, then
        loses its lease; B reclaims through ``run_worker`` and its REAL
        ``execute_historical_ingestion`` path must terminalize A's manifest
        before creating its own, so the two never coexist as RUNNING, while
        B's attempt finishes normally and A's manifest stays FAILED."""
        from app.services import historical_data_governance as hdg

        result = self._SuccessResult()

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None,
                options_concurrency=None,
            ):
                return result

        self._stub(monkeypatch, _Orch)

        db_a = session_factory()
        job, _ = _enqueue(db_a, "f2:recovery", payload={"stages": ["contracts"]})
        job_id = job.id
        job_a = bj.claim_next(db_a, worker_id="worker-A", lease_seconds=900)
        assert job_a is not None

        # Worker A's in-flight governance manifest, committed RUNNING.
        old_run = hdg.start_ingestion_run(
            db_a,
            dataset_keys=["UPSTOX_CONTRACT_SPECS"],
            background_job_id=job_a.id,
        )
        old_run_id = old_run.run_id
        # Deterministic recovery ordering: the old manifest predates recovery.
        old_run.started_at = _utcnow() - timedelta(seconds=30)
        db_a.commit()
        db_a.close()

        # A's lease expires while A is still "executing".
        expired = session_factory()
        row = expired.scalar(select(BackgroundJob))
        row.lease_expires_at = _utcnow() - timedelta(seconds=1)
        expired.commit()
        expired.close()

        # Replacement worker B reclaims and runs the REAL worker loop, which
        # must deliver worker_id="worker-B" all the way into
        # execute_historical_ingestion so recovery actually runs.
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-B"
        )
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 1

        check = session_factory()
        old_run_row = check.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == old_run_id
            )
        )
        # The abandoned manifest is terminal FAILED, not stranded RUNNING ...
        assert old_run_row.status == hdg.RUN_FAILED
        assert "abandoned by worker recovery" in (old_run_row.error_message or "")

        # ... B's replacement manifest exists and succeeded, and no manifest
        # for this job is left RUNNING (A's was terminalized before B's
        # attempt created its own).
        job_runs = check.scalars(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.background_job_id == job_id
            )
        ).all()
        assert len(job_runs) == 2
        assert not any(r.status == hdg.RUN_RUNNING for r in job_runs)
        b_run = [r for r in job_runs if r.run_id != old_run_id][0]
        assert b_run.status == hdg.RUN_SUCCEEDED

        job_row = check.scalar(
            select(BackgroundJob).where(BackgroundJob.id == job_id)
        )
        assert job_row.status == JobStatus.SUCCEEDED.value
        # The terminal transition releases the lease; attempt_count==2 proves
        # this is the REPLACEMENT worker's attempt that completed the job.
        assert job_row.lease_owner is None
        assert job_row.lease_expires_at is None
        assert job_row.attempt_count == 2
        check.close()

    def test_stale_worker_cannot_record_success_for_reclaimed_attempt(
        self, session_factory, monkeypatch
    ):
        """A worker still inside ``execute_historical_ingestion`` when its
        lease is reclaimed must not finalize its manifest as SUCCEEDED, even
        though its orchestrator reports SUCCESS: the finalization-time
        ownership check forces FAILED, and the job row stays with the
        replacement attempt."""
        from app.services import historical_data_governance as hdg

        result = self._SuccessResult()

        class _ReclaimingOrch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None,
                options_concurrency=None,
            ):
                # Mid-execution: A's lease expires and worker B reclaims.
                s = session_factory()
                r = s.scalar(select(BackgroundJob))
                r.lease_expires_at = _utcnow() - timedelta(seconds=1)
                s.commit()
                s.close()
                reclaim = session_factory()
                assert bj.claim_next(reclaim, worker_id="worker-B") is not None
                reclaim.close()
                return result

        self._stub(monkeypatch, _ReclaimingOrch)

        db = session_factory()
        job, _ = _enqueue(db, "f2:stale-final", payload={"stages": ["contracts"]})
        job_a = bj.claim_next(db, worker_id="worker-A", lease_seconds=900)
        assert job_a is not None

        summary = bj.execute_historical_ingestion(db, job_a, worker_id="worker-A")

        # Despite the orchestrator's SUCCESS, the stale worker could not
        # record a successful final state for the reclaimed attempt.
        db.expire_all()
        manifest = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        assert manifest.status == hdg.RUN_FAILED
        assert "ownership lost before finalization" in (manifest.error_message or "")

        # The job row belongs to the replacement attempt, untouched by A.
        job_row = db.scalar(
            select(BackgroundJob).where(BackgroundJob.id == job.id)
        )
        assert job_row.status == JobStatus.RUNNING.value
        assert job_row.lease_owner == "worker-B"
        assert job_row.attempt_count == 2
        db.close()


class TestFailureTransitionPersistence:
    """F7: the failure transition survives transient database errors."""

    def test_transient_error_during_transition_is_retried(
        self, session_factory, monkeypatch
    ):
        from app.utils.retry import RetryExhausted

        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="f7:1",
        )
        outcome_box = {}

        def fake_execute(db, job, **kwargs):
            outcome_box["attempt_count"] = job.attempt_count
            outcome_box["job_id"] = job.id
            raise bj.JobExecutionError("connection reset", retryable=True)

        monkeypatch.setattr(bj, "execute_job", fake_execute)

        # Make the FIRST failure-transition attempt raise a genuine CRDB
        # serialization failure; the real retry loop must re-run the
        # transition, which then lands. Proves F7 without faking the retry
        # helper itself.
        calls = {"n": 0}
        real_fail_job = bj.fail_job

        def flaky_transition(db, job, exc, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                orig = Exception("restart transaction")
                orig.sqlstate = "40001"
                from sqlalchemy.exc import OperationalError

                raise OperationalError("UPDATE background_jobs ...", {}, orig)
            return real_fail_job(db, job, exc, **kwargs)

        monkeypatch.setattr(bj, "fail_job", flaky_transition)
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert calls["n"] == 2, "transition must be retried, not fatal"
        assert summary["failed"] == 1
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.FAILED_RETRYABLE.value
        assert "connection reset" in row.last_error


class TestWorkerLookupFailure:
    """F6: a db.get failure must not crash the worker (no UnboundLocal)."""

    def test_lookup_failure_leaves_job_recoverable(self, session_factory, monkeypatch):
        from sqlalchemy.orm import Session

        bj.enqueue(session_factory(), job_type="HISTORICAL_INGESTION", idempotency_key="f6:1")

        def boom(self, entity, key):
            raise RuntimeError("connection lost during get")

        monkeypatch.setattr(Session, "get", boom)
        executed = []
        monkeypatch.setattr(bj, "execute_job", lambda db, job, **kwargs: executed.append(job.id))

        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 0
        assert executed == []
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner is not None

    def test_worker_continues_after_lookup_failure(self, session_factory, monkeypatch):
        from sqlalchemy.orm import Session

        bj.enqueue(session_factory(), job_type="HISTORICAL_INGESTION", idempotency_key="f6:bad")
        bj.enqueue(session_factory(), job_type="HISTORICAL_INGESTION", idempotency_key="f6:good")

        state = {"gets": 0}
        original_get = Session.get

        def flaky_get(self, entity, key):
            state["gets"] += 1
            if state["gets"] == 1:
                raise RuntimeError("transient lookup failure")
            return original_get(self, entity, key)

        monkeypatch.setattr(Session, "get", flaky_get)
        monkeypatch.setattr(bj, "execute_job", lambda db, job, **kwargs: None)
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert summary["claimed"] == 2


class TestLeasePolicyPrecedence:
    """F8: explicit override > payload policy > default."""

    def test_payload_lease_used_when_no_override(self, session_factory):
        db = session_factory()
        bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="lease:1",
            payload={"policy": {"lease_seconds": 7777}},
        )
        job = bj.claim_next(db, worker_id="w1")
        delta = (job.lease_expires_at - job.started_at).total_seconds()
        assert 7770 <= delta <= 7790

    def test_explicit_override_beats_payload(self, session_factory):
        db = session_factory()
        bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="lease:2",
            payload={"policy": {"lease_seconds": 7777}},
        )
        job = bj.claim_next(db, worker_id="w1", lease_seconds=42)
        delta = (job.lease_expires_at - job.started_at).total_seconds()
        assert 41 <= delta <= 43

    def test_default_lease_without_payload_or_override(self, session_factory):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="lease:3")
        job = bj.claim_next(db, worker_id="w1")
        delta = (job.lease_expires_at - job.started_at).total_seconds()
        assert 899 <= delta <= 901

    def test_invalid_payload_lease_is_rejected_at_enqueue(self, session_factory):
        """A NEW unrepresentable lease is refused, never silently clamped."""
        db = session_factory()
        with pytest.raises(ValueError, match="lease_seconds"):
            bj.enqueue(
                db,
                job_type="HISTORICAL_INGESTION",
                idempotency_key="lease:4",
                payload={"policy": {"lease_seconds": "not-a-number"}},
            )
        assert db.scalar(select(bj.BackgroundJob)) is None

    def test_unrepresentable_stored_lease_does_not_block_the_queue(
        self, session_factory
    ):
        """A legacy persisted 10**30 lease must not pin the queue head.

        The stored policy is tolerated at claim time and falls back to the
        default, so a later valid job is still claimable.
        """
        db = session_factory()
        db.add(
            bj.BackgroundJob(
                id="bad-lease",
                job_type="HISTORICAL_INGESTION",
                idempotency_key="lease:4",
                payload=json.dumps({"policy": {"lease_seconds": 10**30}}),
                status=bj.JobStatus.PENDING.value,
                attempt_count=0,
                available_at=datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(minutes=5),
            )
        )
        db.commit()
        bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="lease:5",
        )
        first = bj.claim_next(db, worker_id="w1")
        assert first is not None
        delta = (first.lease_expires_at - first.started_at).total_seconds()
        assert 899 <= delta <= 901

    def test_over_long_lease_override_is_ignored(self, session_factory):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="lease:6")
        job = bj.claim_next(db, worker_id="w1", lease_seconds=10**30)
        delta = (job.lease_expires_at - job.started_at).total_seconds()
        assert 899 <= delta <= 901


class TestStageValidation:
    """F9: malformed stage payloads must dead-letter, never false-succeed."""

    def _enqueue_and_run(self, session_factory, payload):
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key=f"stages:{json.dumps(payload, sort_keys=True)}",
            payload=payload,
        )
        return bj.run_worker(session_factory=session_factory, once=True)

    def test_empty_stages_list_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {"stages": []})
        assert summary["dead_lettered"] == 1, summary
        row = db_scalar_helper(session_factory)
        assert "non-empty list" in row.last_error

    def test_missing_stages_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {})
        assert summary["dead_lettered"] == 1
        row = db_scalar_helper(session_factory)
        assert "non-empty list" in row.last_error

    def test_string_stages_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {"stages": "nifty"})
        assert summary["dead_lettered"] == 1
        row = db_scalar_helper(session_factory)
        assert "non-empty list" in row.last_error

    def test_none_stages_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {"stages": None})
        assert summary["dead_lettered"] == 1
        row = db_scalar_helper(session_factory)
        assert "non-empty list" in row.last_error

    def test_unknown_stage_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {"stages": ["nifty", "gex"]})
        assert summary["dead_lettered"] == 1
        row = db_scalar_helper(session_factory)
        assert "unknown ingestion stage" in row.last_error
        assert "'gex'" in row.last_error

    def test_non_string_stage_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {"stages": ["nifty", 7]})
        assert summary["dead_lettered"] == 1
        row = db_scalar_helper(session_factory)
        assert "unknown ingestion stage" in row.last_error

    def test_duplicate_stages_rejected(self, session_factory):
        summary = self._enqueue_and_run(session_factory, {"stages": ["nifty", "nifty"]})
        assert summary["dead_lettered"] == 1
        row = db_scalar_helper(session_factory)
        assert "duplicate" in row.last_error

    def test_valid_stages_pass_and_reach_executor(self, session_factory, monkeypatch):
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="stages:ok",
            payload={"stages": ["contracts", "options"]},
        )
        seen = []
        monkeypatch.setattr(
            bj,
            "execute_job",
            lambda db, job, **kwargs: seen.append(json.loads(job.payload)["stages"]),
        )
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert summary["succeeded"] == 1
        assert seen == [["contracts", "options"]]


def db_scalar_helper(session_factory):
    db = session_factory()
    row = db.scalar(select(BackgroundJob).order_by(BackgroundJob.created_at.desc()))
    db.close()
    return row


class TestMalformedPayloadJson:
    def test_invalid_json_dead_letters_non_retryably(self, session_factory):
        db = session_factory()
        job, _ = bj.enqueue(
            db, job_type="HISTORICAL_INGESTION", idempotency_key="json:bad"
        )
        job.payload = "{not json"
        db.commit()
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_job(db, job)
        assert excinfo.value.retryable is False


class TestConcurrencyPropagation:
    """F5: payload concurrency reaches run_all -> run_options."""

    def test_requested_concurrency_forwarded_to_run_all(
        self, session_factory, monkeypatch
    ):
        captured = {}

        class _FakeResult:
            operation = "backfill_all"
            status = "SUCCESS"
            api_calls = 1
            rows_fetched = 0
            rows_inserted = 0
            rows_skipped = 0
            errors = []
            metadata = {}

        class _FakeOrchestrator:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None, options_concurrency=None
            ):
                captured["options_concurrency"] = options_concurrency
                captured["orchestrator_run_id"] = self.run_id
                return _FakeResult()

        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", _FakeOrchestrator)
        monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
        monkeypatch.setattr(
            upstox_mod,
            "UpstoxClient",
            type("C", (), {"__init__": lambda self, token_provider=None: None}),
        )

        db = session_factory()
        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="conc:1",
            payload={"stages": ["options"], "concurrency": 4},
        )
        summary = bj.execute_historical_ingestion(db, job)
        assert captured["options_concurrency"] == 4
        assert summary["governance_run_id"]
        assert captured["orchestrator_run_id"] == summary["governance_run_id"]

        audit = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        assert audit is not None
        assert json.loads(audit.dataset_keys_json) == ["UPSTOX_OPTION_CANDLES_3MIN"]
        assert audit.status == "SUCCEEDED"
        assert audit.background_job_id == job.id

    def test_orchestrator_run_all_forwards_to_run_options(self):
        """Direct regression: run_all(options_concurrency=N) reaches the
        option-stage limiter ceiling (smallest-compatible-change proof)."""
        import asyncio

        from app.services.backfill_orchestrator import BackfillOrchestrator

        from app.services.backfill_orchestrator import BackfillResult

        recorded = {}

        class _MiniOrchestrator(BackfillOrchestrator):
            async def run_options(self, **kwargs):
                recorded.update(kwargs)
                return BackfillResult(operation="options", status="SUCCESS")

            async def run_contracts(self):
                return BackfillResult(operation="contracts", status="SUCCESS")

            async def run_nifty(self, start_date=None):
                return BackfillResult(operation="nifty", status="SUCCESS")

        orch = _MiniOrchestrator.__new__(_MiniOrchestrator)
        asyncio.run(orch.run_all(stages=["options"], options_concurrency=4))
        assert recorded.get("concurrency") == 4

    def test_orchestrator_default_unchanged_without_request(self):
        import asyncio

        from app.services.backfill_orchestrator import BackfillOrchestrator

        from app.services.backfill_orchestrator import BackfillResult

        recorded = {}

        class _MiniOrchestrator(BackfillOrchestrator):
            async def run_options(self, **kwargs):
                recorded.update(kwargs)
                return BackfillResult(operation="options", status="SUCCESS")

            async def run_contracts(self):
                return BackfillResult(operation="contracts", status="SUCCESS")

            async def run_nifty(self, start_date=None):
                return BackfillResult(operation="nifty", status="SUCCESS")

        orch = _MiniOrchestrator.__new__(_MiniOrchestrator)
        asyncio.run(orch.run_all(stages=["options"]))
        assert "concurrency" not in recorded  # run_options default preserved


class TestHistoricalGovernanceFailureAudit:
    def test_orchestrator_failure_finalizes_governance_run(
        self, session_factory, monkeypatch
    ):
        class _FailingOrchestrator:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                pass

            async def run_all(
                self, *, stages=None, nifty_start_date=None, options_concurrency=None
            ):
                raise RuntimeError("synthetic ingestion failure")

        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", _FailingOrchestrator)
        monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
        monkeypatch.setattr(
            upstox_mod,
            "UpstoxClient",
            type("C", (), {"__init__": lambda self, token_provider=None: None}),
        )

        db = session_factory()
        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="gov-fail:1",
            payload={"stages": ["options"]},
        )
        with pytest.raises(RuntimeError, match="synthetic ingestion failure"):
            bj.execute_historical_ingestion(db, job)

        audit = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.background_job_id == job.id
            )
        )
        assert audit is not None
        assert audit.status == "FAILED"
        assert "synthetic ingestion failure" in (audit.error_message or "")


class TestGovernanceAuditWindow:
    """Day 48 audit-window: the governance manifest's coverage window must
    be the SAME effective window the NIFTY stage actually ingests —
    resolved once and shared — so completeness aggregation cannot be
    skewed by DataCompleteness rows from outside this run's window.
    (CodeRabbit finding on 8b0071b.)"""

    def _seed_nifty_expiry(self, db, expiry: str):
        db.add(
            ContractSpec(
                instrument_key="NSE_FO|58124|TESTCE",
                underlying="NIFTY",
                underlying_key="NSE_FO|58124",
                expiry=expiry,
                strike_price=25000.0,
                instrument_type="CE",
                trading_symbol="NIFTY",
                segment="NSE_FO",
                exchange="NSE",
                source="TEST",
                source_reference="test",
                fetched_at=datetime(2026, 9, 1),
            )
        )
        db.commit()

    def _enqueue_and_run(self, monkeypatch, session_factory, payload, captured, result_metadata=None, key=None):
        class _FakeResult:
            operation = "backfill_all"
            status = "SUCCESS"
            api_calls = 1
            rows_fetched = 0
            rows_inserted = 0
            rows_skipped = 0
            errors = []
            metadata = result_metadata or {}

        class _FakeOrch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self,
                *,
                stages=None,
                nifty_start_date=None,
                nifty_end_date=None,
                options_concurrency=None,
            ):
                captured["nifty_start"] = nifty_start_date
                captured["nifty_end"] = nifty_end_date
                captured["orchestrator_run_id"] = self.run_id
                return _FakeResult()

        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", _FakeOrch)
        monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
        monkeypatch.setattr(
            upstox_mod,
            "UpstoxClient",
            type("C", (), {"__init__": lambda self, token_provider=None: None}),
        )
        db = session_factory()
        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key=key
            or f"gov-window:{payload.get('nifty_start_date', 'default')}",
            payload=payload,
        )
        summary = bj.execute_historical_ingestion(db, job)
        audit = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        db.close()
        return job, summary, audit

    def test_explicit_start_shared_between_governance_and_ingestion(
        self, session_factory, monkeypatch
    ):
        """Case A: an explicit nifty_start_date reaches run_nifty unchanged
        AND the manifest records exactly that start plus the effective end
        (today), not NULL bounds."""
        db = session_factory()
        self._seed_nifty_expiry(db, "2026-12-24")
        db.close()

        captured = {}
        job, summary, audit = self._enqueue_and_run(
            monkeypatch,
            session_factory,
            {"stages": ["nifty"], "nifty_start_date": "2024-01-01"},
            captured,
        )

        today = datetime.now(timezone.utc).date()
        assert captured["nifty_start"] == datetime(2024, 1, 1).date()
        assert audit.coverage_start == "2024-01-01"
        assert audit.coverage_end == today.isoformat()
        assert captured["orchestrator_run_id"] == summary["governance_run_id"]
    def test_omitted_start_records_resolved_default_window(
        self, session_factory, monkeypatch
    ):
        """Case B: with no explicit start, run_nifty's normal default
        (earliest NIFTY expiry - 3 days, or today - 365 without a registry)
        must be recorded on the manifest — not NULL — so the audit window
        equals the execution window."""
        captured = {}
        job, summary, audit = self._enqueue_and_run(
            monkeypatch,
            session_factory,
            {"stages": ["nifty"]},
            captured,
        )

        today = datetime.now(timezone.utc).date()
        expected_default_start = today - timedelta(days=365)
        # background_jobs forwards the RAW payload start (None when omitted);
        # default resolution happens inside run_all after contract discovery.
        assert captured["nifty_start"] is None
        assert audit.coverage_start == expected_default_start.isoformat()
        assert audit.coverage_end == today.isoformat()

    def test_run_nifty_resolution_matches_shared_window(
        self, session_factory
    ):
        """Case B (execution side): run_nifty via run_all with no explicit
        start must produce the SAME chunks the shared resolver computes —
        proving the execution window equals the audit window (run_nifty in
        dry-run mode returns the resolved chunk plan without API calls)."""
        import asyncio

        from app.services.backfill_orchestrator import (
            BackfillOrchestrator,
            resolve_nifty_window,
        )

        db = session_factory()
        orch = BackfillOrchestrator.__new__(BackfillOrchestrator)
        orch.db = db
        orch.dry_run = True

        result = asyncio.run(orch.run_nifty())

        today = datetime.now(timezone.utc).date()
        expected_start, expected_end = today - timedelta(days=365), today
        resolved_start, resolved_end = resolve_nifty_window(db)
        assert (resolved_start, resolved_end) == (expected_start, expected_end)
        chunks = result.metadata["chunks"]
        assert chunks[0]["from"] == expected_start.isoformat()
        assert chunks[-1]["to"] == expected_end.isoformat()

    def test_completeness_evidence_from_another_run_cannot_contaminate_this_run(
        self, session_factory
    ):
        """Case C: completeness must come from evidence THIS run produced.

        Run A failed partway and run B completed. Run B must not inherit run
        A's gap, and the SUCCEEDED->PARTIAL downgrade must not fire for it.
        DataCompleteness rows from an unrelated acquisition are equally
        irrelevant: the table carries no run identity.
        """
        from app.models import IngestionCheckpoint, IngestionLog
        from app.services import historical_data_governance as hdg

        db = session_factory()
        run_a = hdg.start_ingestion_run(
            db,
            dataset_keys=["UPSTOX_NIFTY_CANDLES_3MIN"],
            coverage_start="2026-01-01",
            coverage_end="2026-01-02",
            run_id="run-a",
        )
        run_b = hdg.start_ingestion_run(
            db,
            dataset_keys=["UPSTOX_NIFTY_CANDLES_3MIN"],
            coverage_start="2026-01-01",
            coverage_end="2026-01-02",
            run_id="run-b",
        )
        db.add_all(
            [
                # Run A: a PARTIAL operation and an instrument that failed.
                IngestionLog(
                    run_id=run_a.run_id,
                    operation="nifty_candles",
                    started_at="2026-01-01T00:00:00+00:00",
                    status="PARTIAL",
                    rows_fetched=10,
                    rows_inserted=4,
                    error_message="429 rate limit",
                ),
                IngestionCheckpoint(
                    pipeline="backfill_nifty",
                    instrument_key="NSE_INDEX|NIFTY 50",
                    run_id=run_a.run_id,
                    status="FAILED",
                    items_processed=4,
                    items_total=75,
                    error_message="synthetic failure",
                ),
                # Run B touched a different instrument and completed. Run A's
                # checkpoint still carries run_id "run-a" and must not be
                # counted, exactly as a checkpoint left behind by an earlier
                # run is not evidence for this one.
                IngestionLog(
                    run_id=run_b.run_id,
                    operation="nifty_candles",
                    started_at="2026-01-01T00:00:00+00:00",
                    status="SUCCESS",
                    rows_fetched=75,
                    rows_inserted=75,
                ),
                IngestionCheckpoint(
                    pipeline="backfill_nifty",
                    instrument_key="NSE_INDEX|NIFTY BANK",
                    run_id=run_b.run_id,
                    status="COMPLETED",
                    items_processed=75,
                    items_total=75,
                ),
            ]
        )
        db.commit()

        run_a_metrics = hdg.refresh_ingestion_run_metrics(db, run_a.run_id)
        assert run_a_metrics.completeness_status == "PARTIAL"
        assert hdg.finish_ingestion_run(
            db, run_a.run_id, status=hdg.RUN_SUCCEEDED
        ).status == hdg.RUN_PARTIAL

        run_b_metrics = hdg.refresh_ingestion_run_metrics(db, run_b.run_id)
        assert run_b_metrics.completeness_status == "COMPLETE"
        assert run_b_metrics.expected_records == 75
        assert run_b_metrics.actual_records == 75
        assert run_b_metrics.missing_records == 0

        finished = hdg.finish_ingestion_run(db, run_b.run_id, status=hdg.RUN_SUCCEEDED)
        assert finished.status == hdg.RUN_SUCCEEDED

    def _run_real_chain(self, session_factory, stages, nifty_start_date=None, seed_expiry=None):
        """Drive the REAL BackfillOrchestrator.run_all with only the
        external boundaries faked: contract discovery is simulated by the
        run_contracts override persisting ContractSpec rows (the effect
        real discovery would have), and the options stage is stubbed.
        run_nifty itself stays REAL in dry-run mode, so the resolved chunk
        plan is observable without any API or candle writes.

        When seed_expiry is given the registry is EMPTY before run_all and
        is only populated inside run_contracts — proving the default NIFTY
        start is resolved AFTER contract discovery, not before.
        """
        import asyncio

        from app.services.backfill_orchestrator import (
            BackfillOrchestrator,
            BackfillResult,
        )

        chain = self

        class _ChainOrchestrator(BackfillOrchestrator):
            async def run_contracts(self):
                if seed_expiry:
                    chain._seed_nifty_expiry(self.db, seed_expiry)
                result = BackfillResult(operation="contracts", status="SUCCESS")
                result.metadata["expiries"] = [seed_expiry] if seed_expiry else []
                return result

            async def run_options(self, concurrency=None, **kwargs):
                return BackfillResult(operation="options", status="SUCCESS")

        db = session_factory()
        orch = _ChainOrchestrator.__new__(_ChainOrchestrator)
        BackfillOrchestrator.__init__(
            orch, db, client=None, dry_run=True
        )
        orch.force = False

        result = asyncio.run(
            orch.run_all(stages=list(stages), nifty_start_date=nifty_start_date)
        )
        db.close()
        return result

    def test_contracts_plus_nifty_resolves_default_start_after_discovery(
        self, session_factory
    ):
        """Case A (CodeRabbit on 2d4cec2): with an initially EMPTY registry,
        contract discovery must run BEFORE the default start is resolved.
        A newly discovered expiry older than the 365-day fallback must
        extend the effective window back to (expiry - 3 days)."""
        # Registry starts EMPTY; the older-than-365d expiry only appears
        # when the contracts stage runs (seeded inside run_contracts).
        result = self._run_real_chain(
            session_factory,
            ["contracts", "nifty"],
            seed_expiry="2020-01-30",
        )

        today = datetime.now(timezone.utc).date()
        assert result.metadata["nifty_coverage_start"] == "2020-01-27"
        assert result.metadata["nifty_coverage_end"] == today.isoformat()
        chunks = result.metadata["chunks"]
        assert chunks[0]["from"] == "2020-01-27"
        assert chunks[-1]["to"] == today.isoformat()

    def test_run_all_forwards_resolved_start_and_end_to_run_nifty(
        self, session_factory
    ):
        """Cases B+C (CodeRabbit on 2d4cec2): run_nifty must receive BOTH
        the resolved start AND the resolved end explicitly — it must never
        re-derive an omitted end (UTC-midnight divergence) — and the
        forwarded start must be the post-discovery default."""
        import asyncio

        from app.services.backfill_orchestrator import (
            BackfillOrchestrator,
            BackfillResult,
        )

        db = session_factory()
        self._seed_nifty_expiry(db, "2020-01-30")
        db.close()

        captured = {}

        class _CaptureNifty(BackfillOrchestrator):
            async def run_contracts(self):
                result = BackfillResult(operation="contracts", status="SUCCESS")
                result.metadata["expiries"] = ["2020-01-30"]
                return result

            async def run_nifty(self, start_date=None, end_date=None):
                captured["start"] = start_date
                captured["end"] = end_date
                result = BackfillResult(operation="nifty_candles", status="SUCCESS")
                result.metadata["chunks"] = [
                    {"from": start_date.isoformat(), "to": end_date.isoformat()}
                ]
                return result

            async def run_options(self, concurrency=None, **kwargs):
                return BackfillResult(operation="options", status="SUCCESS")

        orch = _CaptureNifty.__new__(_CaptureNifty)
        BackfillOrchestrator.__init__(orch, session_factory(), client=None)

        run_result = asyncio.run(orch.run_all(stages=["contracts", "nifty"]))
        assert run_result.errors == [], run_result.errors

        today = datetime.now(timezone.utc).date()
        assert captured["start"] == datetime(2020, 1, 27).date()
        assert captured["end"] == today

    def test_explicit_start_survives_contracts_and_nifty(self, session_factory):
        """Case E: an explicit nifty_start_date is respected as-is through
        the contracts + nifty coordination (a registry with an older expiry
        must NOT override it)."""
        db = session_factory()
        self._seed_nifty_expiry(db, "2020-01-30")
        db.close()

        result = self._run_real_chain(
            session_factory,
            ["contracts", "nifty"],
            nifty_start_date=datetime(2024, 1, 1).date(),
        )

        assert result.metadata["nifty_coverage_start"] == "2024-01-01"
        chunks = result.metadata["chunks"]
        assert chunks[0]["from"] == "2024-01-01"

    def test_manifest_records_actual_window_from_execution_result(
        self, session_factory, monkeypatch
    ):
        """Case D: the manifest must carry the window the execution ACTUALLY
        used (from the orchestrator result), not a value background_jobs
        guessed before run_all."""
        captured = {}
        job, summary, audit = self._enqueue_and_run(
            monkeypatch,
            session_factory,
            {"stages": ["nifty"]},
            captured,
            result_metadata={
                "nifty_coverage_start": "2021-06-01",
                "nifty_coverage_end": "2021-06-30",
            },
            key="gov-window:actual",
        )

        # background_jobs forwards the RAW payload start; the manifest's
        # authoritative window comes from the executed result metadata.
        assert captured["nifty_start"] is None
        assert audit.coverage_start == "2021-06-01"
        assert audit.coverage_end == "2021-06-30"
        assert captured["orchestrator_run_id"] == summary["governance_run_id"]

    def test_options_only_claims_no_nifty_coverage_window(
        self, session_factory, monkeypatch
    ):
        """Options-only jobs acquire no NIFTY candles, so the finalized
        manifest must claim NO coverage window. Committing the provisional
        resolver bounds (registry expiry - 3 days .. today) would describe a
        NIFTY window this run never worked (Day 48 Finding 6); a result
        without NIFTY window metadata must not resurrect it either."""
        captured = {}
        job, summary, audit = self._enqueue_and_run(
            monkeypatch,
            session_factory,
            {"stages": ["options"]},
            captured,
            result_metadata={},
            key="gov-window:options-only",
        )

        assert audit.coverage_start is None
        assert audit.coverage_end is None

    def test_contracts_only_claims_no_nifty_coverage_window(
        self, session_factory, monkeypatch
    ):
        """Contract discovery acquires no NIFTY candles either: a
        contracts-only run must not commit the provisional NIFTY resolver
        window as its coverage (Day 48 Finding 6)."""
        captured = {}
        job, summary, audit = self._enqueue_and_run(
            monkeypatch,
            session_factory,
            {"stages": ["contracts"]},
            captured,
            result_metadata={},
            key="gov-window:contracts-only",
        )

        assert audit.coverage_start is None
        assert audit.coverage_end is None

    def test_mixed_run_records_the_executed_nifty_window(
        self, session_factory, monkeypatch
    ):
        """A mixed contracts+nifty+options run whose NIFTY stage executed
        must keep the ACTUAL executed window from the result metadata on the
        manifest — stage gating must not drop genuine NIFTY coverage."""
        captured = {}
        job, summary, audit = self._enqueue_and_run(
            monkeypatch,
            session_factory,
            {"stages": ["contracts", "nifty", "options"]},
            captured,
            result_metadata={
                "nifty_coverage_start": "2022-03-01",
                "nifty_coverage_end": "2022-03-31",
            },
            key="gov-window:mixed",
        )

        assert audit.coverage_start == "2022-03-01"
        assert audit.coverage_end == "2022-03-31"

    def test_contracts_failure_stops_nifty_and_records_failure(
        self, session_factory
    ):
        """Failure path: run_all converts a contracts-stage exception into a
        FAILED result WITHOUT running NIFTY — no effective NIFTY window is
        resolved or fabricated after the failure (status/errors carry the
        failure; background_jobs finalizes the manifest FAILED)."""
        import asyncio

        from app.services.backfill_orchestrator import BackfillOrchestrator

        captured = {}

        class _FailingContracts(BackfillOrchestrator):
            async def run_contracts(self):
                raise RuntimeError("synthetic contract discovery failure")

            async def run_nifty(self, start_date=None, end_date=None):
                captured["called"] = True
                raise AssertionError("run_nifty must not run after contract failure")

            async def run_options(self, concurrency=None, **kwargs):
                raise AssertionError("run_options must not run after contract failure")

        orch = _FailingContracts.__new__(_FailingContracts)
        BackfillOrchestrator.__init__(orch, session_factory(), client=None)

        result = asyncio.run(orch.run_all(stages=["contracts", "nifty"]))
        assert result.status == "FAILED"
        assert any(
            "synthetic contract discovery failure" in e for e in result.errors
        )
        assert "called" not in captured
        assert "nifty_coverage_start" not in result.metadata


class TestCliDatabaseUrlNormalization:
    """F3: the CLI uses the canonical normalization path."""

    def test_sqlite_unchanged(self):
        from app.db import normalize_database_url

        assert normalize_database_url("sqlite:///foo.db") == "sqlite:///foo.db"

    def test_explicit_psycopg_dialect_unchanged(self):
        from app.db import normalize_database_url

        url = "postgresql+psycopg://u:p@h:5432/db"
        assert normalize_database_url(url) == url

    def test_bare_postgres_scheme_normalized(self):
        from app.db import normalize_database_url

        assert (
            normalize_database_url("postgres://u:p@h:5432/db")
            == "postgresql+psycopg://u:p@h:5432/db"
        )

    def test_bare_postgresql_scheme_normalized(self):
        from app.db import normalize_database_url

        assert (
            normalize_database_url("postgresql://u:p@h:5432/db")
            == "postgresql+psycopg://u:p@h:5432/db"
        )

    def test_cli_session_factory_uses_normalization(self, monkeypatch):
        """The factory itself must normalize (end-to-end, not just the helper)."""
        import run_jobs

        captured = {}

        class _FakeEngine:
            def __init__(self, url, connect_args=None):
                captured["url"] = url

        monkeypatch.setattr(run_jobs, "create_engine", _FakeEngine)
        monkeypatch.setattr(
            run_jobs.settings,
            "DATABASE_URL",
            "postgres://u:p@h:5432/db",
            raising=False,
        )
        run_jobs._get_session_factory()
        assert captured["url"] == "postgresql+psycopg://u:p@h:5432/db"


class TestCliStageCombinations:
    """F4: stages combine; --all is the deterministic superset rule."""

    def _stages(self, all_flag=False, contracts=False, index=False, options=False):
        from run_jobs import _build_stage_list

        return _build_stage_list(
            all_flag=all_flag,
            contracts=contracts,
            index=index,
            options=options,
        )

    def test_single_stages(self):
        assert self._stages(contracts=True) == ["contracts"]
        assert self._stages(index=True) == ["nifty"]
        assert self._stages(options=True) == ["options"]

    def test_combinations(self):
        assert self._stages(index=True, options=True) == ["nifty", "options"]
        assert self._stages(contracts=True, options=True) == ["contracts", "options"]
        assert self._stages(contracts=True, index=True) == ["contracts", "nifty"]

    def test_all_wins_over_individual_flags(self):
        assert self._stages(all_flag=True) == ["contracts", "nifty", "options"]
        assert self._stages(all_flag=True, index=True) == [
            "contracts",
            "nifty",
            "options",
        ]

    def test_no_stage_is_empty(self):
        assert self._stages() == []


# ---------------------------------------------------------------------------
# 11. Heartbeat / lease renewal (CodeRabbit Major) + completion retry (Minor)
# ---------------------------------------------------------------------------


def _shared_memory_sqlite_factory():
    """A session factory sharing ONE in-memory SQLite database across ALL
    threads.

    Plain ``sqlite://`` gives each thread its own empty database, so the
    heartbeat thread (a different thread) could never see claimed rows.
    Sharing a single connection is the standard cross-thread in-memory
    SQLite pattern; SQLite serializes the writes, which is exactly what a
    heartbeat needs.
    """
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    # Day 48: the real historical-ingestion execution path fails closed
    # without a governed catalog, so mirror the migrated schema's seeded
    # stage datasets here (same rows the session_factory fixture seeds).
    seed = sessionmaker(bind=engine, autocommit=False, autoflush=False)()
    seed.add_all(
        HistoricalDatasetGovernance(
            dataset_key=key,
            domain="MARKET_DATA",
            dataset_tier="RAW",
            table_name=table_name,
            pipeline=pipeline,
            completeness_data_type=data_type,
            source="UPSTOX",
            source_reference="test",
            source_version="test",
            entitlement_requirement="TEST",
            entitlement_status="REVIEW_REQUIRED",
            license_status="REVIEW_REQUIRED",
            usage_policy="INTERNAL_ONLY",
            redistribution_status="REVIEW_REQUIRED",
            retention_policy="KEEP",
            raw_immutable=True,
            recomputable=True,
            dependencies_json="[]",
        )
        for key, table_name, pipeline, data_type in (
            (
                "UPSTOX_CONTRACT_SPECS",
                "contract_specs",
                "backfill_contracts",
                "contract_metadata",
            ),
            (
                "UPSTOX_NIFTY_CANDLES_3MIN",
                "nifty_candles",
                "backfill_nifty",
                "nifty_candles",
            ),
            (
                "UPSTOX_OPTION_CANDLES_3MIN",
                "option_candles",
                "backfill_options",
                "option_candles",
            ),
        )
    )
    seed.commit()
    seed.close()
    return sessionmaker(bind=engine, autocommit=False, autoflush=False), engine


class TestRenewLease:
    """F1: renew_lease is ownership-protected exactly like complete_job."""

    def test_current_owner_renews(self, session_factory):
        db = session_factory()
        _enqueue(db, "hb:1")
        job = bj.claim_next(db, worker_id="worker-A", lease_seconds=60)
        assert job is not None
        before = job.lease_expires_at
        assert bj.renew_lease(
            db, job.id, worker_id="worker-A", lease_seconds=60
        ) is True
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "worker-A"
        assert row.lease_expires_at > before

    def test_wrong_worker_rejected(self, session_factory):
        db = session_factory()
        _enqueue(db, "hb:2")
        job = bj.claim_next(db, worker_id="worker-A", lease_seconds=60)
        assert job is not None
        assert bj.renew_lease(
            db, job.id, worker_id="worker-IMPOSTOR", lease_seconds=60
        ) is False
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.lease_owner == "worker-A"  # untouched

    def test_expired_lease_rejected(self, session_factory):
        db = session_factory()
        _enqueue(db, "hb:3")
        job = bj.claim_next(db, worker_id="worker-A", lease_seconds=60)
        assert job is not None
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        row.lease_expires_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        assert bj.renew_lease(
            db, job.id, worker_id="worker-A", lease_seconds=60
        ) is False
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        assert row.lease_expires_at <= _utcnow() - timedelta(seconds=1)

    def test_repeated_renewal_extends_lease(self, session_factory):
        db = session_factory()
        _enqueue(db, "hb:4")
        job = bj.claim_next(db, worker_id="worker-A", lease_seconds=60)
        assert job is not None
        for _ in range(3):
            assert bj.renew_lease(
                db, job.id, worker_id="worker-A", lease_seconds=60
            ) is True
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        delta = (row.lease_expires_at - _utcnow()).total_seconds()
        # The lease keeps getting pushed ~60s out (commit latency tolerated).
        assert 55 <= delta <= 65

    def test_renewal_requires_running_state(self, session_factory):
        db = session_factory()
        _enqueue(db, "hb:5")
        job = bj.claim_next(db, worker_id="worker-A", lease_seconds=60)
        assert job is not None
        db.expire_all()
        row = db.scalar(select(BackgroundJob))
        row.status = JobStatus.SUCCEEDED.value
        row.lease_owner = None
        row.lease_expires_at = None
        db.commit()
        assert bj.renew_lease(
            db, job.id, worker_id="worker-A", lease_seconds=60
        ) is False


class TestHeartbeatInterval:
    def test_interval_is_lease_over_three(self):
        assert bj.heartbeat_interval(90) == 30.0

    def test_interval_has_safe_floor(self):
        assert bj.heartbeat_interval(1) == bj._MIN_HEARTBEAT_INTERVAL_SECONDS
        assert bj.heartbeat_interval(0) == bj._MIN_HEARTBEAT_INTERVAL_SECONDS


class TestHeartbeatDuringExecution:
    """The worker's heartbeat loop: renews while executing, stops after."""

    def test_execution_beyond_original_lease_completes_via_heartbeat(
        self, session_factory, monkeypatch
    ):
        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "hb:long", payload={"policy": {"lease_seconds": 1}}
                     )
            db.close()
            renewals = {"n": 0}
            real_renew = bj.renew_lease

            def counting_renew(db, job_id, **kwargs):
                ok = real_renew(db, job_id, **kwargs)
                if ok:
                    renewals["n"] += 1
                return ok

            monkeypatch.setattr(bj, "renew_lease", counting_renew)

            def long_execute(db, job, **kwargs):
                # Exceeds the 1s payload lease; only renewal keeps it valid.
                import time as _time

                _time.sleep(1.8)

            monkeypatch.setattr(bj, "execute_job", long_execute)
            summary = bj.run_worker(
                session_factory=factory, once=True, worker_id="worker-A"
            )
            assert summary["succeeded"] == 1, summary
            assert renewals["n"] >= 1, "heartbeat must have renewed the lease"
            db = factory()
            row = db.scalar(select(BackgroundJob))
            assert row.status == JobStatus.SUCCEEDED.value
            db.close()
        finally:
            engine.dispose()

    def test_heartbeat_stops_after_execution(self, session_factory, monkeypatch):
        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            # 1s lease -> 0.5s heartbeat period, so a leaked thread would
            # attempt a renewal within the observation window below.
            _enqueue(db, "hb:stop", payload={"policy": {"lease_seconds": 1}})
            db.close()
            attempts = {"n": 0}
            real_renew = bj.renew_lease

            def counting_renew(db, job_id, **kwargs):
                attempts["n"] += 1
                return real_renew(db, job_id, **kwargs)

            monkeypatch.setattr(bj, "renew_lease", counting_renew)

            def brief_execute(db, job, **kwargs):
                import time as _time

                _time.sleep(1.2)  # >= 2 heartbeat cycles while RUNNING

            monkeypatch.setattr(bj, "execute_job", brief_execute)
            summary = bj.run_worker(
                session_factory=factory, once=True, worker_id="worker-A"
            )
            assert summary["succeeded"] == 1
            during = attempts["n"]
            assert during >= 2, "heartbeat must have run during execution"
            import time as _time

            _time.sleep(0.9)  # > one full heartbeat period
            assert attempts["n"] == during, (
                "no renewal attempt may happen after execution finished"
            )
            db = factory()
            row = db.scalar(select(BackgroundJob))
            assert row.status == "SUCCEEDED"
            db.close()
        finally:
            engine.dispose()

    def test_ownership_lost_mid_execution_stale_outcome(
        self, session_factory, monkeypatch
    ):
        """Heartbeat stops renewing when ownership is lost; the stale worker
        still cannot overwrite the replacement attempt."""
        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "hb:stale")
            db.close()

            def steal_lease(db, job, **kwargs):
                s = factory()
                row = s.scalar(select(BackgroundJob))
                row.lease_expires_at = _utcnow() - timedelta(seconds=1)
                s.commit()
                reclaimer = factory()
                assert bj.claim_next(reclaimer, worker_id="worker-B") is not None
                reclaimer.close()
                s.close()

            monkeypatch.setattr(bj, "execute_job", steal_lease)
            summary = bj.run_worker(
                session_factory=factory, once=True, worker_id="worker-A"
            )
            assert summary["stale"] == 1
            assert summary["succeeded"] == 0
            db = factory()
            row = db.scalar(select(BackgroundJob))
            assert row.status == "RUNNING"
            assert row.lease_owner == "worker-B"  # replacement intact
            db.close()
        finally:
            engine.dispose()

    def test_renewal_db_failure_does_not_crash_worker(
        self, session_factory, monkeypatch, caplog
    ):
        """A transient renewal DB failure is logged; the lease safeguard
        (not the heartbeat) remains the final authority."""
        import logging as _logging

        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            # 1s lease -> heartbeat period floored to 0.5s so renewals
            # actually occur during the 1.2s execution below.
            _enqueue(db, "hb:dbfail", payload={"policy": {"lease_seconds": 1}})
            db.close()
            calls = {"n": 0}
            real_renew = bj.renew_lease

            def flaky_renew(db, job_id, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("connection reset during renewal")
                return real_renew(db, job_id, **kwargs)

            monkeypatch.setattr(bj, "renew_lease", flaky_renew)

            def slow_execute(db, job, **kwargs):
                import time as _time

                _time.sleep(1.2)

            monkeypatch.setattr(bj, "execute_job", slow_execute)
            with caplog.at_level(_logging.WARNING):
                summary = bj.run_worker(
                    session_factory=factory, once=True, worker_id="worker-A"
                )
            assert summary["succeeded"] == 1
            assert calls["n"] >= 2
            warnings = [r for r in caplog.records if "heartbeat" in r.getMessage().lower()]
            assert warnings, "renewal failure must be logged"
            db = factory()
            row = db.execute(select(BackgroundJob)).scalars().first()
            assert row.status == "SUCCEEDED"
            db.close()
        finally:
            engine.dispose()


class TestHeartbeatSessionAcquisitionFailure:
    """Heartbeat durability gap: a failure to ACQUIRE the heartbeat's DB
    session (pool exhaustion, connection loss) must be handled exactly
    like a renewal failure — logged, retried next cycle, never fatal.
    Before the fix, session_factory() sat OUTSIDE the try block, so an
    acquisition failure killed the heartbeat thread with an uncaught
    exception and a long-running job silently lost lease renewal."""

    def test_acquisition_failure_is_recoverable(
        self, session_factory, monkeypatch
    ):
        """Test A: first acquisition fails, later ones succeed; the thread
        survives, renews, and the worker still completes with ownership
        intact. No unhandled exception may escape the heartbeat thread
        (asserted via threading.excepthook)."""
        import threading as _threading
        import time as _time

        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            # 2s lease -> 0.67s heartbeat period (lease/3); the first
            # heartbeat acquisition fails, later ones succeed.
            _enqueue(db, "hb:acq:1", payload={"policy": {"lease_seconds": 2}})
            db.close()

            escaped = []
            prev_excepthook = _threading.excepthook

            def _hook(args):
                escaped.append(args)

            _threading.excepthook = _hook
            try:
                renewals = {"ok": 0}
                real_renew = bj.renew_lease

                def counting_renew(db, job_id, **kwargs):
                    ok = real_renew(db, job_id, **kwargs)
                    if ok:
                        renewals["ok"] += 1
                    return ok

                monkeypatch.setattr(bj, "renew_lease", counting_renew)

                def long_execute(db, job, **kwargs):
                    _time.sleep(2.5)  # outlives the original 2s lease

                monkeypatch.setattr(bj, "execute_job", long_execute)
                summary = bj.run_worker(
                    session_factory=_HeartbeatFailingFactory(factory, fail_first=1),
                    once=True,
                    worker_id="worker-A",
                )
                assert summary["succeeded"] == 1, summary
            finally:
                _threading.excepthook = prev_excepthook

            assert escaped == [], (
                f"no unhandled exception may escape the heartbeat thread: {escaped}"
            )
            assert renewals["ok"] >= 1, "a later renewal must succeed after recovery"
            db = factory()
            row = db.scalar(select(BackgroundJob))
            assert row.status == "SUCCEEDED"
            assert row.completed_at is not None
            db.close()
        finally:
            engine.dispose()

    def test_repeated_acquisition_failures_logged_not_fatal(
        self, session_factory, monkeypatch, caplog
    ):
        """Test B: repeated acquisition failures must keep the heartbeat
        attempting (logged, thread alive), report NO false renewal, and
        leave the ownership-protected completion as the final authority.

        Deterministic scenario: every heartbeat acquisition fails during
        attempt 1 (2.4s execution, 1s lease), so ownership is genuinely
        lost and attempt 1's completion is refused (stale). The drain loop
        then reclaims the expired job; with acquisitions working again,
        attempt 2 renews and completes — proving the outcome was decided
        by ownership protection, not by the heartbeat failing silently."""
        import logging as _logging
        import threading as _threading
        import time as _time

        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "hb:acq:2", payload={"policy": {"lease_seconds": 1}})
            db.close()

            escaped = []
            prev_excepthook = _threading.excepthook

            def _hook(args):
                escaped.append(args)

            _threading.excepthook = _hook
            state = {"fail": True, "first_attempt_done": False}

            def failing_while_flagged():
                if state["fail"] and _threading.current_thread().name.startswith(
                    "heartbeat-"
                ):
                    raise RuntimeError("db unavailable (test injection)")
                return factory()

            def execute_by_attempt(db, job, **kwargs):
                if state["first_attempt_done"]:  # attempt 2 (reclaim): healthy
                    _time.sleep(0.2)
                    return
                _time.sleep(2.4)  # attempt 1: outlives the 1s lease
                state["first_attempt_done"] = True
                state["fail"] = False  # later heartbeats succeed

            monkeypatch.setattr(bj, "execute_job", execute_by_attempt)
            try:
                with caplog.at_level(_logging.WARNING):
                    summary = bj.run_worker(
                        session_factory=failing_while_flagged,
                        once=True,
                        worker_id="worker-A",
                    )
            finally:
                _threading.excepthook = prev_excepthook

            # Thread survived (no unhandled escape), no fabricated success
            # during attempt 1 (its completion was refused as stale), and
            # the ownership-protected transition decided the final result.
            assert escaped == [], (
                f"heartbeat thread must survive repeated failures: {escaped}"
            )
            assert summary == {
                "claimed": 2,
                "succeeded": 1,
                "failed": 0,
                "deferred": 0,
                "dead_lettered": 0,
                "stale": 1,
            }, summary
            failures = [
                r
                for r in caplog.records
                if "heartbeat cycle" in r.getMessage() and r.exc_info
            ]
            assert len(failures) >= 2, "acquisition failures must be logged with exc_info"
            db = factory()
            row = db.scalar(select(BackgroundJob))
            assert row.status == "SUCCEEDED"  # attempt 2, valid ownership
            db.close()
        finally:
            engine.dispose()


class _HeartbeatFailingFactory:
    """Session-factory wrapper that fails session ACQUISITION for the
    heartbeat thread's first N attempts — deterministically, by thread
    name (the worker names the thread ``heartbeat-<job-id-8>``). Every
    other consumer (claim, execution, completion — all on the worker
    thread) passes through untouched, so only the heartbeat's acquisition
    path is exercised."""

    def __init__(self, inner, fail_first: int):
        self._inner = inner
        self._remaining = fail_first

    def __call__(self):
        import threading

        if (
            self._remaining > 0
            and threading.current_thread().name.startswith("heartbeat-")
        ):
            self._remaining -= 1
            raise RuntimeError("connection pool exhausted (test injection)")
        return self._inner()


class TestWorkerRateLimiterLifecycle:
    """Rate-limiter lifecycle finding (verified against repository
    architecture, then fixed): ``GlobalRateLimiter`` is a WORKER-LIFETIME
    in-process limiter — the same scope ``run_backfill.py`` gives its whole
    CLI process. Adaptive/cooldown state must survive job boundaries; each
    job's requested concurrency is applied as THAT job's ceiling without
    inheriting the previous job's request."""

    def test_a_limiter_persists_across_sequential_jobs(
        self, session_factory, monkeypatch
    ):
        """Two jobs through one worker lifecycle observe the SAME limiter
        object and its preserved adaptive state (no fresh limiter per
        job, no process-wide singleton reset)."""
        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "lim:1")
            _enqueue(db, "lim:2")
            db.close()

            observed = []

            def fake_execute(db, job, **kwargs):
                limiter = kwargs["rate_limiter"]
                observed.append(
                    {
                        "job": job.idempotency_key,
                        "id": id(limiter),
                        "interval": limiter.interval,
                    }
                )
                if job.idempotency_key == "lim:1":
                    # Simulate adaptive state earned during job 1.
                    limiter._interval = 2.5
                    limiter._consecutive_429s = 3

            monkeypatch.setattr(bj, "execute_job", fake_execute)
            summary = bj.run_worker(session_factory=factory, once=True)
            assert summary["succeeded"] == 2
            assert len(observed) == 2
            assert observed[0]["id"] == observed[1]["id"], (
                "one worker lifecycle must reuse ONE limiter across jobs"
            )
            assert observed[1]["interval"] == 2.5, (
                "job 2 must observe the adaptive state job 1 earned"
            )
        finally:
            engine.dispose()

    def test_b_real_dispatch_preserves_state_and_applies_per_job_concurrency(
        self, session_factory, monkeypatch
    ):
        """Through the REAL execute_historical_ingestion path (fake
        orchestrator boundary): the shared limiter's adaptive state
        survives prepare_run_rate_limiter, while each job's requested
        concurrency is applied as that job's ceiling — job 2 does NOT
        inherit job 1's request."""
        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "lim:conc:5", payload={"stages": ["contracts"], "concurrency": 5})
            _enqueue(db, "lim:conc:2", payload={"stages": ["options"], "concurrency": 2})
            db.close()

            seen = []

            class _LocalResult:
                operation = "backfill_all"
                status = "SUCCESS"
                api_calls = 1
                rows_fetched = 0
                rows_inserted = 0
                rows_skipped = 0
                errors = []
                metadata = {}

            class _FakeOrch:
                def __init__(self, db, client, *, force=False, rate_limiter=None):
                    seen.append(
                        {
                            "limiter": rate_limiter,
                            "concurrency": rate_limiter.concurrency,
                            "ceiling": rate_limiter.config.initial_concurrency,
                            "interval": rate_limiter.interval,
                        }
                    )

                async def run_all(
                    self, *, stages=None, nifty_start_date=None, options_concurrency=None
                ):
                    # Job 1 earns adaptive state AFTER prepare ran.
                    if seen[-1]["ceiling"] == 5:
                        seen[-1]["limiter"]._interval = 3.3
                    return _LocalResult()

            monkeypatch.setattr(orch_mod, "BackfillOrchestrator", _FakeOrch)
            monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
            monkeypatch.setattr(
                upstox_mod,
                "UpstoxClient",
                type("C", (), {"__init__": lambda self, token_provider=None: None}),
            )
            summary = bj.run_worker(session_factory=factory, once=True)
            assert summary["succeeded"] == 2
            assert len(seen) == 2
            assert seen[0]["limiter"] is seen[1]["limiter"], (
                "the worker shares one limiter across jobs"
            )
            assert seen[0]["ceiling"] == 5 and seen[0]["concurrency"] == 5
            assert seen[1]["ceiling"] == 2 and seen[1]["concurrency"] == 2, (
                "job 2's explicit concurrency must be applied, not inherited"
            )
            assert seen[1]["interval"] == 3.3, (
                "per-job ceiling application must not reset adaptive state"
            )
        finally:
            engine.dispose()

    def test_c_cooldown_survives_job_boundary(self, session_factory, monkeypatch):
        """Job 1 takes a genuine 429 cooldown; job 2 starts through the
        same worker and still sees the remaining cooldown and the widened
        pacing interval (a fresh limiter would show neither)."""
        import asyncio as _asyncio

        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "lim:cool:1")
            _enqueue(db, "lim:cool:2")
            db.close()

            observed = []

            def fake_execute(db, job, **kwargs):
                limiter = kwargs["rate_limiter"]
                if job.idempotency_key == "lim:cool:1":
                    # Real limiter mechanics: 30s Retry-After cooldown.
                    _asyncio.run(limiter.on_429(retry_after=30.0))
                else:
                    observed.append(
                        {
                            "cooldown": limiter.cooldown_remaining,
                            "interval": limiter.interval,
                            "consecutive_429s": limiter._consecutive_429s,
                        }
                    )

            monkeypatch.setattr(bj, "execute_job", fake_execute)
            summary = bj.run_worker(session_factory=factory, once=True)
            assert summary["succeeded"] == 2
            assert len(observed) == 1
            assert observed[0]["cooldown"] > 25.0, (
                f"job 2 must inherit the remaining cooldown: {observed}"
            )
            # on_429 widens pacing to min(config.max_interval, cooldown) —
            # the default ceiling is 5.0s; a fresh limiter would show the
            # 0.25s initial interval instead.
            assert observed[0]["interval"] == 5.0, (
                "pacing interval widened by the 429 must persist"
            )
            assert observed[0]["consecutive_429s"] == 1
        finally:
            engine.dispose()

    def test_e_shared_limiter_rebinds_async_lock_between_job_loops(self):
        """A worker-lifetime limiter may cross asyncio.run boundaries.

        Adaptive/cooldown state must remain on the shared limiter, but the
        pacing mutex must follow the current event loop. Two concurrent
        acquisitions in each loop force the lock onto that loop; the second
        loop must not raise a cross-event-loop RuntimeError.
        """
        import asyncio
        import time

        from app.services.rate_limiter import GlobalRateLimiter, RateLimiterConfig

        limiter = GlobalRateLimiter(
            config=RateLimiterConfig(
                initial_concurrency=2,
                max_concurrency=2,
                initial_interval=0.01,
                min_interval=0.005,
                max_interval=0.1,
            )
        )

        async def exercise_current_job_loop():
            # Hold the pacing lock long enough for the second acquisition
            # to become a waiter, which binds the lock to this event loop.
            limiter._last_request = time.monotonic()
            await asyncio.gather(limiter.acquire(), limiter.acquire())
            limiter.release()
            limiter.release()

        asyncio.run(exercise_current_job_loop())
        asyncio.run(exercise_current_job_loop())

    def test_d_worker_lifecycles_have_independent_limiters(
        self, session_factory, monkeypatch
    ):
        """Two separate run_worker lifecycles get separate limiter objects
        (no process-wide singleton): state earned in worker 1 never leaks
        into worker 2."""
        factory1, engine1 = _shared_memory_sqlite_factory()
        factory2, engine2 = _shared_memory_sqlite_factory()
        try:
            db = factory1()
            _enqueue(db, "lim:w1")
            db.close()
            db = factory2()
            _enqueue(db, "lim:w2")
            db.close()

            observed = []

            def fake_execute(db, job, **kwargs):
                limiter = kwargs["rate_limiter"]
                if not observed:  # only worker 1's job "earns" state
                    limiter._interval = 4.2
                # Hold the OBJECT (not id()): the first worker's limiter
                # would otherwise be garbage-collected and CPython could
                # reuse its address for the second, faking equality.
                observed.append({"job": job.idempotency_key, "limiter": limiter})

            monkeypatch.setattr(bj, "execute_job", fake_execute)
            s1 = bj.run_worker(session_factory=factory1, once=True, worker_id="w-A")
            s2 = bj.run_worker(session_factory=factory2, once=True, worker_id="w-B")
            assert s1["succeeded"] == 1 and s2["succeeded"] == 1
            assert len(observed) == 2
            assert observed[0]["limiter"] is not observed[1]["limiter"], (
                "separate worker lifecycles must NOT share a limiter singleton"
            )
            assert observed[0]["limiter"].interval == 4.2
            assert observed[1]["limiter"].interval != 4.2, (
                "worker 2 must not inherit worker 1's adaptive state"
            )
        finally:
            engine1.dispose()
            engine2.dispose()


class TestCompletionRetry:
    """CodeRabbit Minor: the SUCCESS transition survives transient DB
    errors exactly like the failure transition (F7 parity)."""

    def test_serialization_failure_during_completion_is_retried(
        self, session_factory, monkeypatch
    ):
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="f2:complete:1",
        )
        calls = {"n": 0}
        real_complete = bj.complete_job

        def flaky_complete(db, job, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                orig = Exception("restart transaction")
                orig.sqlstate = "40001"
                from sqlalchemy.exc import OperationalError

                raise OperationalError("UPDATE background_jobs ...", {}, orig)
            return real_complete(db, job, **kwargs)

        monkeypatch.setattr(bj, "complete_job", flaky_complete)
        # Successful (fake) execution; only the transition is under test.
        monkeypatch.setattr(bj, "execute_job", lambda db, job, **kwargs: {"ok": True})
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert calls["n"] == 2, "completion must be retried, not fatal"
        assert summary["succeeded"] == 1
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.SUCCEEDED.value

    def test_completion_uses_fresh_session_after_execution_session_closed(
        self, session_factory, monkeypatch
    ):
        """The completion transition must NOT run on the execution session."""
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="f2:complete:2",
        )
        seen = {}

        def record_session(db, job, **kwargs):
            seen["execution_session"] = db
            return {"ok": True}

        monkeypatch.setattr(bj, "execute_job", record_session)
        sessions_used_for_completion = []
        real_complete = bj.complete_job

        def spy_complete(db, job, **kwargs):
            sessions_used_for_completion.append(db)
            return real_complete(db, job, **kwargs)

        monkeypatch.setattr(bj, "complete_job", spy_complete)
        summary = bj.run_worker(session_factory=session_factory, once=True)
        assert summary["succeeded"] == 1
        assert len(sessions_used_for_completion) == 1
        assert sessions_used_for_completion[0] is not seen["execution_session"], (
            "completion must run on a FRESH session, not the execution session"
        )

    def test_stale_worker_cannot_complete_replacement_attempt(
        self, session_factory, monkeypatch
    ):
        """After a mid-execution takeover the retried completion still
        refuses to touch the replacement attempt (ownership preserved)."""
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="f2:complete:3",
        )

        def steal_lease(db, job, **kwargs):
            s = session_factory()
            row = s.scalar(select(BackgroundJob))
            row.lease_expires_at = _utcnow() - timedelta(seconds=1)
            s.commit()
            reclaimer = session_factory()
            assert bj.claim_next(reclaimer, worker_id="worker-B") is not None
            reclaimer.close()
            s.close()

        monkeypatch.setattr(bj, "execute_job", steal_lease)
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["stale"] == 1
        assert summary["succeeded"] == 0
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.RUNNING.value
        assert row.lease_owner == "worker-B"
        assert row.completed_at is None


class TestHeartbeatLeasePropagation:
    """F3: execution/heartbeat/completion use the SAME effective lease.

    The default 900s lease is far longer than any test runs, so these tests
    use distinct leases per precedence source and observe the heartbeat's
    renewal arguments and the claim's stored expiry.
    """

    def _claim_and_inspect(self, session_factory, monkeypatch, *, lease_arg, payload):
        renew_args = []
        real_renew = bj.renew_lease

        def spying_renew(db, job_id, *, worker_id, lease_seconds):
            renew_args.append(lease_seconds)
            return real_renew(
                db, job_id, worker_id=worker_id, lease_seconds=lease_seconds
            )

        monkeypatch.setattr(bj, "renew_lease", spying_renew)
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key=f"f3:lease:{lease_arg}:{json.dumps(payload, sort_keys=True)}",
            payload=payload,
        )
        started = {}

        def capturing_execute(db, job, **kwargs):
            started["started_at"] = job.started_at
            started["lease_expires_at"] = job.lease_expires_at

        monkeypatch.setattr(bj, "execute_job", capturing_execute)
        bj.run_worker(session_factory=session_factory, once=True)
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        claim_delta = (started["lease_expires_at"] - started["started_at"]).total_seconds()
        return row, claim_delta, renew_args

    def test_default_lease_used_end_to_end(self, session_factory, monkeypatch):
        row, claim_delta, renew_args = self._claim_and_inspect(
            session_factory, monkeypatch, lease_arg=None, payload={}
        )
        assert 899 <= claim_delta <= 901
        assert row.status == JobStatus.SUCCEEDED.value

    def test_payload_policy_lease_used_end_to_end(self, session_factory, monkeypatch):
        row, claim_delta, _ = self._claim_and_inspect(
            session_factory,
            monkeypatch,
            lease_arg=None,
            payload={"policy": {"lease_seconds": 7777}},
        )
        assert 7770 <= claim_delta <= 7790
        assert row.status == JobStatus.SUCCEEDED.value

    def test_explicit_override_beats_payload_end_to_end(
        self, session_factory, monkeypatch
    ):
        bj.enqueue(
            session_factory(),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="f3:lease:override",
            payload={"policy": {"lease_seconds": 7777}},
        )
        claim = {}

        def capturing_execute(db, job, **kwargs):
            claim["delta"] = (
                job.lease_expires_at - job.started_at
            ).total_seconds()

        monkeypatch.setattr(bj, "execute_job", capturing_execute)
        bj.run_worker(
            session_factory=session_factory,
            once=True,
            worker_id="w1",
            lease_seconds=42,
        )
        assert 41 <= claim["delta"] <= 43  # explicit override won at claim
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.SUCCEEDED.value

    def test_heartbeat_renews_with_the_selected_value(
        self, session_factory, monkeypatch
    ):
        """The heartbeat's renewal duration equals the claim's effective
        lease (payload-policy case exercised through the real worker)."""
        renew_args = []
        real_renew = bj.renew_lease

        def spying_renew(db, job_id, *, worker_id, lease_seconds):
            renew_args.append(lease_seconds)
            return real_renew(
                db, job_id, worker_id=worker_id, lease_seconds=lease_seconds
            )

        monkeypatch.setattr(bj, "renew_lease", spying_renew)
        factory, engine = _shared_memory_sqlite_factory()
        try:
            db = factory()
            _enqueue(db, "f3:hb:value", payload={"policy": {"lease_seconds": 3}})
            db.close()

            def slow_execute(db, job, **kwargs):
                import time as _time

                _time.sleep(2.2)  # spans >= 2 heartbeat cycles (1.0s period)

            monkeypatch.setattr(bj, "execute_job", slow_execute)
            bj.run_worker(session_factory=factory, once=True)
            assert renew_args, "heartbeat must have attempted renewal"
            assert set(renew_args) == {3}, (
                f"heartbeat must renew with the effective lease (3), got {renew_args}"
            )
        finally:
            engine.dispose()


class TestCliLeaseOverrideDefault:
    """CodeRabbit outside-diff Minor: --lease-seconds defaults to None so
    the documented lease precedence (explicit > payload > default) holds
    for CLI workers too — a CLI process without the flag must NOT force
    the system default over a job's payload policy."""

    def test_cli_work_without_flag_passes_no_override(self, tmp_path, monkeypatch):
        import run_jobs

        db_path = tmp_path / "cli-lease.db"
        engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(bind=engine)

        captured = {}

        def fake_run_worker(**kwargs):
            captured.update(kwargs)
            return {"claimed": 0, "succeeded": 0, "failed": 0,
                    "deferred": 0, "dead_lettered": 0, "stale": 0}

        monkeypatch.setattr(run_jobs.settings, "DATABASE_URL", f"sqlite:///{db_path}",
                            raising=False)
        monkeypatch.setattr(bj, "run_worker", fake_run_worker)
        monkeypatch.setattr(
            "sys.argv", ["run_jobs.py", "work", "--once"]
        )
        assert run_jobs.main() == 0
        # The CLI must NOT inject the system default as an explicit override:
        # claim_next then applies payload policy > default per documentation.
        assert captured["lease_seconds"] is None

    def test_cli_work_with_flag_passes_override(self, tmp_path, monkeypatch):
        import run_jobs

        db_path = tmp_path / "cli-lease2.db"
        engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(bind=engine)

        captured = {}

        def fake_run_worker(**kwargs):
            captured.update(kwargs)
            return {"claimed": 0, "succeeded": 0, "failed": 0,
                    "deferred": 0, "dead_lettered": 0, "stale": 0}

        monkeypatch.setattr(run_jobs.settings, "DATABASE_URL", f"sqlite:///{db_path}",
                            raising=False)
        monkeypatch.setattr(bj, "run_worker", fake_run_worker)
        monkeypatch.setattr(
            "sys.argv", ["run_jobs.py", "work", "--once", "--lease-seconds", "42"]
        )
        assert run_jobs.main() == 0
        assert captured["lease_seconds"] == 42


class TestCrashRecoveryWithHeartbeat:
    """A crashed process stops renewing; the expired lease is reclaimable.
    (Recovery itself is already proven by TestRestartRecovery and the
    real-engine restart tests — here we prove the heartbeat does not
    interfere with it.)"""

    def test_no_heartbeat_after_process_death_lease_reclaimable(
        self, tmp_path
    ):
        import time as _time

        from sqlalchemy.pool import StaticPool

        db_path = tmp_path / "hb-crash.db"
        url = f"sqlite:///{db_path}"

        def make_factory():
            engine = create_engine(
                url,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
            Base.metadata.create_all(bind=engine)
            return sessionmaker(bind=engine, autocommit=False, autoflush=False), engine

        factory1, engine1 = make_factory()
        db = factory1()
        _enqueue(db, "crash:hb:1", payload={"policy": {"lease_seconds": 1}})
        job = bj.claim_next(db, worker_id="worker-crashed", lease_seconds=1)
        assert job is not None
        db.close()
        engine1.dispose()  # process death: heartbeat thread dies with it

        # No heartbeat is running -> the 1s lease actually expires.
        _time.sleep(1.3)

        factory2, engine2 = make_factory()
        try:
            db2 = factory2()
            recovered = bj.claim_next(db2, worker_id="worker-new")
            assert recovered is not None
            assert recovered.idempotency_key == "crash:hb:1"
            assert recovered.attempt_count == 2
            assert recovered.lease_owner == "worker-new"
        finally:
            engine2.dispose()


class TestGovernanceAcquisitionRightsBoundary:
    """Finding 2: the durable HISTORICAL_INGESTION path must actually reach the
    catalog's rights decision before it acquires anything, and must record the
    exception it applied on the manifest."""

    @staticmethod
    def _stub_external_boundaries(monkeypatch, orchestrator_cls):
        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", orchestrator_cls)
        monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
        monkeypatch.setattr(
            upstox_mod,
            "UpstoxClient",
            type("C", (), {"__init__": lambda self, token_provider=None: None}),
        )

    @staticmethod
    def _successful_orchestrator(calls):
        class _Result:
            operation = "backfill_all"
            status = "SUCCESS"
            api_calls = 1
            rows_fetched = 0
            rows_inserted = 0
            rows_skipped = 0
            errors = []
            metadata = {}

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                calls.append("constructed")
                self.run_id = None

            async def run_all(self, *, stages=None, nifty_start_date=None,
                              options_concurrency=None):
                calls.append("run_all")
                return _Result()

        return _Orch

    def test_acquisition_path_reaches_the_entitlement_decision_and_records_it(
        self, session_factory, monkeypatch
    ):
        """The seeded catalog is REVIEW_REQUIRED. Internal research proceeds
        under the approved ADR-020 exception, and that exception must be
        written onto the manifest, so the run is auditable rather than silent.
        """
        calls = []
        self._stub_external_boundaries(
            monkeypatch, self._successful_orchestrator(calls)
        )

        db = session_factory()
        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="gov-rights:1",
            payload={"stages": ["options"]},
        )
        summary = bj.execute_historical_ingestion(db, job)
        assert calls == ["constructed", "run_all"]

        manifest = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        metadata = json.loads(manifest.metadata_json)
        assert metadata["entitlement_review_required"] == [
            "UPSTOX_OPTION_CANDLES_3MIN"
        ]
        assert metadata["redistribution_review_required"] == [
            "UPSTOX_OPTION_CANDLES_3MIN"
        ]
        snapshot = json.loads(manifest.entitlement_snapshot_json)
        assert (
            snapshot["UPSTOX_OPTION_CANDLES_3MIN"]["status"] == "REVIEW_REQUIRED"
        )

    def test_refused_entitlement_fails_the_job_before_any_acquisition(
        self, session_factory, monkeypatch
    ):
        """An entitlement state that is neither VERIFIED nor reviewable must
        stop the job permanently, before a manifest or an API call exists."""
        calls = []
        self._stub_external_boundaries(
            monkeypatch, self._successful_orchestrator(calls)
        )

        db = session_factory()
        row = db.scalar(
            select(HistoricalDatasetGovernance).where(
                HistoricalDatasetGovernance.dataset_key
                == "UPSTOX_OPTION_CANDLES_3MIN"
            )
        )
        row.entitlement_status = "DENIED"
        db.commit()

        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="gov-rights:2",
            payload={"stages": ["options"]},
        )
        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_historical_ingestion(db, job)

        assert excinfo.value.retryable is False
        assert "governance catalog" in str(excinfo.value)
        assert calls == []
        assert (
            db.scalar(select(func.count()).select_from(HistoricalIngestionRun)) == 0
        )


class TestGovernanceManifestTerminalization:
    """Finding 6: once the manifest is committed RUNNING, every exit path must
    leave it terminal with error detail."""

    @staticmethod
    def _stub(monkeypatch, orchestrator_cls):
        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as upstox_mod

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", orchestrator_cls)
        monkeypatch.setattr(orch_mod, "TokenBridge", type("B", (), {}))
        monkeypatch.setattr(
            upstox_mod,
            "UpstoxClient",
            type("C", (), {"__init__": lambda self, token_provider=None: None}),
        )

    class _Result:
        operation = "backfill_all"
        status = "SUCCESS"
        api_calls = 1
        rows_fetched = 5
        rows_inserted = 5
        rows_skipped = 0
        errors = []
        metadata = {}

    def _run(self, session_factory, idempotency_key):
        db = session_factory()
        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key=idempotency_key,
            payload={"stages": ["options"]},
        )
        bj.claim_next(db, worker_id="worker-factory", lease_seconds=900)
        db.commit()
        return db, job, "worker-factory"

    def _manifest_for(self, db, job, run_id=None):
        if run_id:
            clause = HistoricalIngestionRun.run_id == run_id
        else:
            clause = HistoricalIngestionRun.background_job_id == job.id
        return db.scalar(select(HistoricalIngestionRun).where(clause))

    def test_orchestrator_constructor_failure_leaves_manifest_terminal(
        self, session_factory, monkeypatch
    ):
        class _BrokenCtor:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                raise RuntimeError("synthetic constructor failure")

        self._stub(monkeypatch, _BrokenCtor)
        db, job, worker = self._run(session_factory, "gov-terminal:ctor")

        with pytest.raises(RuntimeError, match="synthetic constructor failure"):
            bj.execute_historical_ingestion(db, job, worker_id=worker)

        manifest = self._manifest_for(db, job)
        assert manifest is not None
        assert manifest.status == "FAILED"
        assert manifest.completed_at is not None
        assert "synthetic constructor failure" in (manifest.error_message or "")

    def test_successful_execution_leaves_manifest_succeeded(
        self, session_factory, monkeypatch
    ):
        result = self._Result()

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(self, *, stages=None, nifty_start_date=None,
                              options_concurrency=None):
                return result

        self._stub(monkeypatch, _Orch)
        db, job, worker = self._run(session_factory, "gov-terminal:ok")

        summary = bj.execute_historical_ingestion(db, job, worker_id=worker)

        # The durable path runs recover_abandoned_manifest before creating the
        # manifest; with no prior RUNNING manifest for this job that is a no-op,
        # so the success path is unchanged.

        manifest = self._manifest_for(db, job, summary["governance_run_id"])
        assert manifest.status == "SUCCEEDED"
        assert manifest.completed_at is not None
        assert manifest.error_message is None

    def test_finalization_failure_still_leaves_manifest_terminal(
        self, session_factory, monkeypatch
    ):
        result = self._Result()

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(self, *, stages=None, nifty_start_date=None,
                              options_concurrency=None):
                return result

        self._stub(monkeypatch, _Orch)

        def _explode(*args, **kwargs):
            raise RuntimeError("synthetic metrics refresh failure")

        monkeypatch.setattr(bj, "finish_ingestion_run", _explode)

        db, job, worker = self._run(session_factory, "gov-terminal:finalize")
        summary = bj.execute_historical_ingestion(db, job, worker_id=worker)

        manifest = self._manifest_for(db, job, summary["governance_run_id"])
        assert manifest.status == "SUCCEEDED"
        assert manifest.completed_at is not None

    @pytest.mark.parametrize(
        "signal_exc",
        [KeyboardInterrupt, SystemExit, asyncio.CancelledError],
        ids=["keyboard_interrupt", "system_exit", "cancelled_error"],
    )
    def test_cancellation_exit_leaves_manifest_terminal(
        self, session_factory, monkeypatch, signal_exc
    ):
        """Day 48 Finding 8: a BaseException raised from the execution seam
        (KeyboardInterrupt / SystemExit / asyncio.CancelledError) bypasses
        the `except Exception` handler, but the manifest was already
        committed RUNNING — it must still be finalized terminal, with the
        original exception propagating unchanged."""

        class _Interrupted:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None,
                options_concurrency=None,
            ):
                raise signal_exc("synthetic shutdown")

        self._stub(monkeypatch, _Interrupted)
        db, job, worker = self._run(session_factory, "gov-terminal:cancel")

        # The original exception propagates unchanged (asyncio may hand back
        # its own CancelledError instance for a coroutine-raised one, so no
        # message match is asserted here). The durable path runs
        # recover_abandoned_manifest before creating the manifest; with no prior
        # RUNNING manifest for this job that is a no-op, so the cancellation
        # path is unchanged.
        with pytest.raises(signal_exc):
            bj.execute_historical_ingestion(db, job, worker_id=worker)

        manifest = self._manifest_for(db, job)
        assert manifest is not None
        assert manifest.status == "FAILED"
        assert manifest.completed_at is not None
        # The terminal write still carries a cause: either the exception's
        # message or, when asyncio supplies an empty one, its type name.
        detail = manifest.error_message or ""
        assert detail
        assert "synthetic shutdown" in detail or signal_exc.__name__ in detail

    @staticmethod
    def _evidence_orchestrator(rows_for_run, result):
        """Stub orchestrator that writes real run-scoped evidence for the run.

        ``rows_for_run`` receives the governance run id (assigned before
        ``run_all``) and returns the IngestionCheckpoint/IngestionLog rows the
        production option pipeline would have written, so the derived manifest
        metrics come from the catalog mapping rather than from literals.
        """

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None
                self._db = db

            async def run_all(self, *, stages=None, nifty_start_date=None,
                              options_concurrency=None):
                for row in rows_for_run(self.run_id):
                    self._db.add(row)
                self._db.commit()
                return result

        return _Orch

    @staticmethod
    def _partial_option_evidence(run_id):
        """90 rows declared, 80 stored, one fetch operation -> PARTIAL."""
        return [
            IngestionCheckpoint(
                pipeline="backfill_options",
                instrument_key="NSE_FO|63935|28-07-2026",
                run_id=run_id,
                status="PARTIAL",
                items_total=90,
                items_processed=80,
                started_at="2026-07-28T09:15:00+05:30",
            ),
            IngestionLog(
                run_id=run_id,
                operation="option_candles",
                instrument_key="NSE_FO|63935|28-07-2026",
                status="PARTIAL",
                started_at="2026-07-28T09:15:00+05:30",
                rows_fetched=90,
            ),
        ]

    @staticmethod
    def _complete_option_evidence(run_id):
        """90 rows declared and all 90 stored, fetch succeeded -> COMPLETE."""
        return [
            IngestionCheckpoint(
                pipeline="backfill_options",
                instrument_key="NSE_FO|63935|28-07-2026",
                run_id=run_id,
                status="COMPLETED",
                items_total=90,
                items_processed=90,
                started_at="2026-07-28T09:15:00+05:30",
                completed_at="2026-07-28T15:30:00+05:30",
            ),
            IngestionLog(
                run_id=run_id,
                operation="option_candles",
                instrument_key="NSE_FO|63935|28-07-2026",
                status="SUCCESS",
                started_at="2026-07-28T09:15:00+05:30",
                completed_at="2026-07-28T15:30:00+05:30",
                rows_fetched=90,
            ),
        ]

    @staticmethod
    def _fail_terminal_status_commit(monkeypatch, session_factory, hdg, observed):
        """Fail ONLY the commit that follows the metric refresh.

        The real ``refresh_ingestion_run_metrics`` still runs and commits, so
        the window under test -- metrics durable, manifest still RUNNING -- is
        genuinely reached. The injected row violates a NOT NULL constraint at
        flush time, so the terminal commit fails with a real integrity error
        that invalidates the transaction (the state a rejected terminal write
        leaves behind) rather than merely raising in Python. The real fallback
        then runs, so the persisted result is what gets asserted.
        """
        real_refresh = hdg.refresh_ingestion_run_metrics

        armed = {"refresh_calls": 0}

        def refresh_then_fail_next_commit(db, run_id, *, commit=True):
            # Deliberately commits here (the pre-hardening behaviour) so the
            # "metrics durable, manifest still RUNNING" window really exists;
            # this test exercises the FALLBACK after a poisoned terminal
            # write, not the fenced single-transaction path.
            #
            # Review 4854721613: the fallback now RECOMPUTES metrics
            # (refresh(commit=True)) instead of trusting the committed
            # values. The poison must therefore arm ONLY on the first
            # refresh; a later refresh (the fallback recompute) runs clean,
            # or the recompute would inherit the poisoned commit and the
            # fallback could never terminalize anything.
            armed["refresh_calls"] += 1
            first = armed["refresh_calls"] == 1
            run = real_refresh(db, run_id)  # REAL metrics, committed
            if not first:
                return run

            # Snapshot the DURABLE state via an independent session: this
            # proves the refresh committed, and records that the manifest was
            # still RUNNING -- i.e. that the window under test was reached.
            probe = session_factory()
            committed = probe.scalar(
                select(HistoricalIngestionRun).where(
                    HistoricalIngestionRun.run_id == run_id
                )
            )
            observed["metrics"] = (
                committed.expected_records,
                committed.actual_records,
                committed.missing_records,
                committed.completeness_status,
            )
            observed["status_after_refresh"] = committed.status
            probe.close()

            real_commit = db.commit

            def failing_commit(*args, **kwargs):
                db.commit = real_commit  # one-shot: only this commit fails
                db.add(IngestionLog(
                    run_id=None,
                    operation="terminal-status-probe",
                    started_at="2026-07-28T09:15:00+05:30",
                    status="PARTIAL",
                ))
                try:
                    return real_commit(*args, **kwargs)
                except Exception as exc:
                    observed["failure"] = type(exc).__name__
                    try:
                        db.scalar(select(HistoricalIngestionRun))
                        observed["poisoned"] = None
                    except Exception as probe_exc:
                        observed["poisoned"] = type(probe_exc).__name__
                    raise

            db.commit = failing_commit
            return run

        monkeypatch.setattr(
            hdg, "refresh_ingestion_run_metrics", refresh_then_fail_next_commit
        )

        # Record that the recovery path was taken, while still running the
        # REAL fallback so the persisted result is what gets asserted.
        real_force = bj.force_terminal_ingestion_run
        fallback_calls = []
        observed["fallback_calls"] = fallback_calls

        def recording_force(
            db,
            run_id,
            *,
            status,
            error_message=None,
            owner_job_id=None,
            owner_worker_id=None,
        ):
            fallback_calls.append(status)
            return real_force(
                db,
                run_id,
                status=status,
                error_message=error_message,
                owner_job_id=owner_job_id,
                owner_worker_id=owner_worker_id,
            )

        monkeypatch.setattr(bj, "force_terminal_ingestion_run", recording_force)

    def test_mid_finalization_failure_recovers_with_metrics_intact(
        self, session_factory, monkeypatch
    ):
        """Day 48 mid-finalization window: ``refresh_ingestion_run_metrics()``
        commits the calculated metrics, the LATER terminal-status commit
        fails, and ``_finalize_governance_run()`` recovers through the
        ``force_terminal_ingestion_run()`` fallback, which RECOMPUTES the
        evidence before deriving its status (review 4854721613).

        ``test_finalization_failure_still_leaves_manifest_terminal`` patches
        ``finish_ingestion_run`` wholesale, so it aborts before the refresh
        phase ever runs and cannot reach this window. Here the real refresh
        runs and commits, and ONLY the terminal-status write is failed -- with
        a genuine flush-time integrity error, so the session is invalidated
        exactly as a rejected terminal write leaves it and the fallback's
        rollback is load-bearing rather than cosmetic.

        The final state is read back through independent sessions, so every
        assertion is about persisted rows rather than in-memory ORM state.

        The fallback must also preserve the terminal semantics the refresh's
        own evidence already implies: a PARTIAL acquisition is recorded as
        RUN_PARTIAL, never as a clean SUCCEEDED.
        """
        from app.services import historical_data_governance as hdg

        observed = {}
        self._stub(
            monkeypatch,
            self._evidence_orchestrator(
                self._partial_option_evidence, self._Result()
            ),
        )
        self._fail_terminal_status_commit(
            monkeypatch, session_factory, hdg, observed
        )

        db, job, worker = self._run(session_factory,            "gov-terminal:mid-finalization")
        summary = bj.execute_historical_ingestion(db, job, worker_id=worker)
        db.close()

        # The durable path runs recover_abandoned_manifest before creating the
        # manifest; with no prior RUNNING manifest for this job that is a no-op,
        # so the mid-finalization window is unchanged.


        # 1. The real refresh persisted the calculated metrics, and the
        #    manifest was still RUNNING at that point.
        # actual_records counts the rows the declaring checkpoints stored, so
        # actual + missing == expected (review 4853428111); the log's fetched
        # total used to be reported as actual while 10 rows were still missing.
        assert observed["metrics"] == (90, 80, 10, "PARTIAL")
        assert observed["status_after_refresh"] == "RUNNING"

        # 2. The terminal-status persistence really failed ...
        assert observed["failure"] == "IntegrityError"
        # ... and genuinely invalidated the session, so the fallback's
        # rollback is doing necessary recovery work.
        assert observed["poisoned"] == "PendingRollbackError"

        # 3. The fallback was the recovery path actually taken. It is handed
        #    the requested terminal status and derives the stored one from
        #    completeness it recomputes itself (review 4854721613).
        assert observed["fallback_calls"] == ["SUCCEEDED"]

        # 4. The persisted manifest is terminal with a completion timestamp,
        #    and keeps the PARTIAL semantics of its own evidence: a PARTIAL
        #    acquisition is never recorded as a clean SUCCEEDED.
        check = session_factory()
        manifest = check.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        assert manifest is not None
        assert manifest.status == hdg.RUN_PARTIAL
        assert manifest.completed_at is not None

        # 5. The metrics on the terminal manifest equal the evidence the
        #    first refresh computed. NOTE (review 4854721613): they are no
        #    longer trusted from that commit — the fallback recomputes them
        #    in its own fresh transaction, so equality here proves the
        #    recompute reproduced the same evidence, not that stale values
        #    were carried through.
        assert (
            manifest.expected_records,
            manifest.actual_records,
            manifest.missing_records,
            manifest.completeness_status,
        ) == observed["metrics"]

        # 6. No manifest is left stranded in RUNNING.
        assert check.scalar(
            select(func.count()).select_from(HistoricalIngestionRun).where(
                HistoricalIngestionRun.status == "RUNNING"
            )
        ) == 0
        check.close()

    def test_fallback_preserves_success_for_a_complete_run(
        self, session_factory, monkeypatch
    ):
        """The complement of the window above, and the guard against
        over-applying the PARTIAL downgrade: a run whose refreshed evidence is
        COMPLETE must still finish SUCCEEDED when the fallback terminalizes it.
        """
        from app.services import historical_data_governance as hdg

        observed = {}
        self._stub(
            monkeypatch,
            self._evidence_orchestrator(
                self._complete_option_evidence, self._Result()
            ),
        )
        self._fail_terminal_status_commit(
            monkeypatch, session_factory, hdg, observed
        )

        db, job, worker = self._run(
            session_factory, "gov-terminal:mid-finalization-complete"
        )
        summary = bj.execute_historical_ingestion(db, job, worker_id=worker)
        db.close()

        # The durable path runs recover_abandoned_manifest before creating the
        # manifest; with no prior RUNNING manifest for this job that is a no-op,
        # so the mid-finalization window is unchanged.

        # The refresh committed clean COMPLETE evidence, and the terminal
        # commit still failed, so the fallback is the path under test. The
        # fallback recomputes (4854721613) and reaches the same COMPLETE
        # verdict, so SUCCEEDED is preserved here too.
        assert observed["metrics"] == (90, 90, 0, "COMPLETE")
        assert observed["status_after_refresh"] == "RUNNING"
        assert observed["failure"] == "IntegrityError"
        assert observed["poisoned"] == "PendingRollbackError"
        assert observed["fallback_calls"] == ["SUCCEEDED"]

        check = session_factory()
        manifest = check.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        assert manifest is not None
        assert manifest.status == hdg.RUN_SUCCEEDED
        assert manifest.completed_at is not None
        assert (
            manifest.expected_records,
            manifest.actual_records,
            manifest.missing_records,
            manifest.completeness_status,
        ) == observed["metrics"]
        assert check.scalar(
            select(func.count()).select_from(HistoricalIngestionRun).where(
                HistoricalIngestionRun.status == "RUNNING"
            )
        ) == 0
        check.close()


# ---------------------------------------------------------------------------
# Issue #176 review remediation
# ---------------------------------------------------------------------------


def test_the_attempt_counter_is_read_before_the_execution_session_closes(
    session_factory, monkeypatch
):
    """The failure transition must receive the real attempt, not ``None``.

    ``_execute_one`` used to read ``job.attempt_count`` AFTER the claim commit
    had expired the instance and AFTER ``db.close()``. That read raises
    ``DetachedInstanceError``, the surrounding guard swallowed it into
    ``attempt=None``, and ``fail_job`` fell back to the row's current value —
    silently discarding the value the caller meant to pass. Here the value is
    captured at the ``fail_job`` boundary: it must be the claimed attempt.
    """
    db = session_factory()
    job, created = bj.enqueue(
        db,
        job_type="HISTORICAL_INGESTION",
        idempotency_key="attempt-read-before-close",
        payload=json.dumps({"stages": ["contracts"]}),
    )
    assert created is True
    job_id = job.id
    db.close()

    claim_session = session_factory()
    try:
        claimed = bj.claim_next(claim_session, worker_id="w-attempt")
        assert claimed is not None and claimed.id == job_id
        # Read while the session is still usable: the claim commit expired the
        # instance, so this is exactly the read that must happen before a
        # rollback/close makes it raise.
        claimed_attempt = claimed.attempt_count
    finally:
        claim_session.close()

    seen: dict[str, object] = {}
    real_fail_job = bj.fail_job

    def recording_fail_job(session, job_row, exc, *, worker_id, attempt_count=None):
        seen["attempt_count"] = attempt_count
        return real_fail_job(
            session, job_row, exc, worker_id=worker_id, attempt_count=attempt_count
        )

    monkeypatch.setattr(bj, "fail_job", recording_fail_job)

    def boom(*args, **kwargs):
        # Retryable, so the transition is the backoff path (which consumes the
        # attempt counter this test asserts on) rather than a dead letter.
        raise bj.JobExecutionError("simulated execution failure", retryable=True)

    monkeypatch.setattr(bj, "execute_job", boom)

    outcome = bj._execute_one(
        session_factory=session_factory, job_id=job_id, worker_id="w-attempt"
    )

    assert outcome == "retried"
    assert seen["attempt_count"] is not None, (
        "the attempt counter was read after the session closed and silently dropped"
    )
    assert seen["attempt_count"] == claimed_attempt

    check = session_factory()
    try:
        row = check.get(BackgroundJob, job_id)
        assert row.status == JobStatus.FAILED_RETRYABLE.value
        assert row.attempt_count == claimed_attempt
    finally:
        check.close()


def test_a_malformed_nifty_start_date_is_a_non_retryable_job_error():
    """A bad date must fail fast as a named, non-retryable payload error.

    It used to escape as a bare ``ValueError``, so the dead-letter reason read
    only "non-retryable failure: ValueError" and the operator lost the field.
    """
    job = BackgroundJob(
        job_type="HISTORICAL_INGESTION",
        idempotency_key="bad-nifty-start-date",
        payload=json.dumps({"stages": ["nifty"], "nifty_start_date": "not-a-date"}),
    )

    with pytest.raises(bj.JobExecutionError) as excinfo:
        bj.execute_historical_ingestion(None, job)

    assert excinfo.value.retryable is False
    assert "nifty_start_date" in str(excinfo.value)


# ---------------------------------------------------------------------------
# PR #178 review remediation — queue/manifest state machine
# ---------------------------------------------------------------------------


class TestReenqueueAndClaimFencing:
    """A terminal re-enqueue must be atomic against the state it observed."""

    def test_second_producer_cannot_overwrite_a_claimed_rearm(self, session_factory):
        """Two producers read one terminal row; the loser must not reset a
        claimed (RUNNING) job back to PENDING."""
        producer_one = session_factory()
        job, _ = _enqueue(
            producer_one, "rearm:race", payload={"stages": ["contracts"]}
        )
        job.status = JobStatus.SUCCEEDED.value
        job.completed_at = _utcnow()
        producer_one.commit()

        # The second producer reads the row while it is still terminal.
        producer_two = session_factory()
        stale_view = producer_two.scalar(select(BackgroundJob))
        assert stale_view.status == JobStatus.SUCCEEDED.value

        # Producer one re-arms it and a worker claims it immediately.
        _, created = bj.enqueue(
            producer_one,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="rearm:race",
            payload={"stages": ["contracts"]},
        )
        assert created is False
        claimed = bj.claim_next(producer_one, worker_id="worker-1", lease_seconds=900)
        assert claimed is not None
        assert claimed.status == JobStatus.RUNNING.value

        # The second producer now re-enqueues from its stale terminal read.
        returned, created = bj.enqueue(
            producer_two,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="rearm:race",
            payload={"stages": ["contracts"]},
        )
        assert created is False

        fresh = session_factory().scalar(select(BackgroundJob))
        assert fresh.status == JobStatus.RUNNING.value
        assert fresh.lease_owner == "worker-1"
        assert fresh.attempt_count == 1
        assert returned is not None

    def test_dead_letter_terminalizes_the_abandoned_manifest(self, session_factory):
        """A crash on the final permitted attempt must not leave RUNNING."""
        from app.services import historical_data_governance as hdg

        db = session_factory()
        job, _ = _enqueue(
            db,
            "dead:manifest",
            payload={"stages": ["contracts"], "policy": {"max_attempts": 1}},
        )
        claimed = bj.claim_next(db, worker_id="worker-1", lease_seconds=1)
        assert claimed is not None

        manifest = hdg.start_ingestion_run(
            db,
            dataset_keys=["UPSTOX_CONTRACT_SPECS"],
            background_job_id=claimed.id,
        )
        # The worker crashed after committing RUNNING: lease expires.
        claimed.lease_expires_at = _utcnow() - timedelta(seconds=1)
        db.commit()

        assert bj.claim_next(db, worker_id="worker-2", lease_seconds=900) is None

        stored_job = db.scalar(select(BackgroundJob))
        db.refresh(stored_job)
        assert stored_job.status == JobStatus.DEAD_LETTERED.value
        stored_run = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == manifest.run_id
            )
        )
        db.refresh(stored_run)
        assert stored_run.status == "FAILED"
        assert stored_run.completed_at is not None

    def test_stale_worker_stops_before_creating_a_manifest(
        self, session_factory, monkeypatch
    ):
        """Claim loss is distinguishable from 'nothing to recover'."""
        from app.services import historical_data_governance as hdg

        constructed = []

        class _Orch:
            def __init__(self, *a, **kw):
                constructed.append(True)
                raise AssertionError("orchestrator must not be constructed")

        TestLeaseRecoveryManifestTerminalization._stub(monkeypatch, _Orch)

        db = session_factory()
        _enqueue(db, "stale:claim", payload={"stages": ["contracts"]})
        claimed = bj.claim_next(db, worker_id="owner", lease_seconds=900)
        assert claimed is not None

        with pytest.raises(bj.JobExecutionError):
            bj.execute_historical_ingestion(db, claimed, worker_id="someone-else")

        assert constructed == []
        assert (
            db.scalar(select(func.count()).select_from(HistoricalIngestionRun)) == 0
        )

    def test_both_finalization_failures_leave_the_queue_job_unresolved(
        self, session_factory, monkeypatch
    ):
        """G: a stranded manifest must not be reported as SUCCEEDED work."""
        from app.services import historical_data_governance as hdg

        class _Result:
            operation = "backfill_all"
            status = "SUCCESS"
            api_calls = 0
            rows_fetched = 0
            rows_inserted = 0
            rows_skipped = 0
            errors = []
            metadata = {}

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None, options_concurrency=None
            ):
                return _Result()

        TestLeaseRecoveryManifestTerminalization._stub(monkeypatch, _Orch)

        db = session_factory()
        _enqueue(db, "gov-terminal:both-fail", payload={"stages": ["contracts"]})
        claimed = bj.claim_next(db, worker_id="worker-1", lease_seconds=900)
        assert claimed is not None

        def _boom(*a, **kw):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(bj, "finish_ingestion_run", _boom)
        monkeypatch.setattr(bj, "force_terminal_ingestion_run", _boom)

        with pytest.raises(bj.JobExecutionError) as excinfo:
            bj.execute_historical_ingestion(db, claimed, worker_id="worker-1")
        assert excinfo.value.retryable is True

        # The outcome is NOT claimed as recorded: the manifest is still RUNNING.
        run = db.scalar(select(HistoricalIngestionRun))
        db.refresh(run)
        assert run.status == "RUNNING"

    def test_successful_fallback_finalization_allows_completion(
        self, session_factory, monkeypatch
    ):
        """The fallback path still records a terminal manifest and succeeds."""
        from app.services import historical_data_governance as hdg

        class _Result:
            operation = "backfill_all"
            status = "SUCCESS"
            api_calls = 0
            rows_fetched = 0
            rows_inserted = 0
            rows_skipped = 0
            errors = []
            metadata = {}

        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None, options_concurrency=None
            ):
                return _Result()

        TestLeaseRecoveryManifestTerminalization._stub(monkeypatch, _Orch)

        db = session_factory()
        _enqueue(db, "gov-terminal:fallback", payload={"stages": ["contracts"]})
        claimed = bj.claim_next(db, worker_id="worker-1", lease_seconds=900)
        assert claimed is not None

        monkeypatch.setattr(
            bj, "finish_ingestion_run", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("refresh failed"))
        )
        summary = bj.execute_historical_ingestion(db, claimed, worker_id="worker-1")
        run = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == summary["governance_run_id"]
            )
        )
        db.refresh(run)
        assert run.status == "SUCCEEDED"


def test_dead_letter_failure_returns_to_the_caller_instead_of_spinning(
    session_factory, monkeypatch
):
    """Review 4809714551: a persistent transition failure must not busy-loop.

    The row stays claimable for the worker's next poll, but ``claim_next``
    must hand control back instead of re-selecting the same row immediately.
    """
    db = session_factory()
    bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="spin:1")
    job = db.execute(select(bj.BackgroundJob)).scalars().one()
    job.status = bj.JobStatus.RUNNING.value
    job.attempt_count = 5
    job.lease_expires_at = bj._utcnow() - timedelta(minutes=1)
    db.commit()

    calls = {"n": 0}

    def boom(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] >= 3:
            # Bounded failure signal: the old `continue` loop would reach this,
            # the corrected code never re-enters the transition.
            raise SystemExit("claim_next re-selected the same failed row")
        raise RuntimeError("simulated transition failure")

    monkeypatch.setattr(bj, "terminalize_manifests_for_job", boom)

    assert bj.claim_next(db, worker_id="w1", max_attempts=1) is None
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# 6c. One-shot drain: a claim failure is NOT an empty queue (review 4810262923)
# ---------------------------------------------------------------------------


class TestOnceDrainClaimFailures:
    """``once=True`` may stop only when the queue is *genuinely* empty.

    ``claim_next`` returns ``None`` for "nothing runnable" as well as for a
    deferred dead-letter transition, and a claim may also raise. Before the
    correction each of those outcomes ended the drain, so ``--once`` could
    report success with claimable work left behind.
    """

    def test_once_with_empty_queue_exits_normally(self, session_factory):
        summary = bj.run_worker(
            session_factory=session_factory, once=True, poll_interval_seconds=0.001
        )
        assert summary["claimed"] == 0
        assert summary["succeeded"] == 0
        assert summary["dead_lettered"] == 0

    def test_once_drains_runnable_work_then_exits(self, session_factory, monkeypatch):
        db = session_factory()
        for key in ("drain:1", "drain:2"):
            _enqueue(db, key)
        db.close()

        monkeypatch.setattr(bj, "execute_job", lambda *a, **k: {"ok": True})
        summary = bj.run_worker(
            session_factory=session_factory, once=True, poll_interval_seconds=0.001
        )
        assert summary["claimed"] == 2
        assert summary["succeeded"] == 2

    def test_transient_claim_exception_does_not_end_the_drain(
        self, session_factory, monkeypatch
    ):
        db = session_factory()
        _enqueue(db, "retry:1")
        db.close()
        monkeypatch.setattr(bj, "execute_job", lambda *a, **k: {"ok": True})

        real_claim = bj.claim_next_detailed
        calls = {"n": 0}

        def flaky_claim(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated transient connection loss")
            return real_claim(*args, **kwargs)

        monkeypatch.setattr(bj, "claim_next_detailed", flaky_claim)
        summary = bj.run_worker(
            session_factory=session_factory, once=True, poll_interval_seconds=0.001
        )
        assert calls["n"] >= 2
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 1

    def test_deferred_claim_is_retried_then_drained(self, session_factory, monkeypatch):
        db = session_factory()
        _enqueue(db, "defer:1")
        db.close()
        monkeypatch.setattr(bj, "execute_job", lambda *a, **k: {"ok": True})

        real_claim = bj.claim_next_detailed
        calls = {"n": 0}

        def deferring_claim(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise bj.ClaimDeferred("simulated dead-letter transition failure")
            return real_claim(*args, **kwargs)

        monkeypatch.setattr(bj, "claim_next_detailed", deferring_claim)
        summary = bj.run_worker(
            session_factory=session_factory, once=True, poll_interval_seconds=0.001
        )
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 1

    def test_failed_dead_letter_transition_keeps_row_claimable(
        self, session_factory, monkeypatch
    ):
        """The real defer path: an exhausted job whose dead-letter transition
        fails once stays claimable and dead-letters on the retry."""
        db = session_factory()
        _enqueue(
            db,
            "exhausted:1",
            payload={"policy": {"max_attempts": 1, "backoff_base_seconds": 0.0}},
        )
        db.close()

        def failing_execution(*_a, **_k):
            raise bj.JobExecutionError("transient", retryable=True)

        monkeypatch.setattr(bj, "execute_job", failing_execution)

        real_terminalize = bj.terminalize_manifests_for_job
        failures = {"n": 0}

        def flaky_terminalize(*args, **kwargs):
            is_dead_letter = "abandoned attempt" in str(
                kwargs.get("error_message", "")
            )
            if is_dead_letter:
                failures["n"] += 1
                if failures["n"] == 1:
                    raise RuntimeError("simulated dead-letter write failure")
            return real_terminalize(*args, **kwargs)

        monkeypatch.setattr(bj, "terminalize_manifests_for_job", flaky_terminalize)

        summary = bj.run_worker(
            session_factory=session_factory, once=True, poll_interval_seconds=0.001
        )
        assert failures["n"] >= 2  # first attempt deferred, retry succeeded
        # The dead-letter happens while CLAIMING; the retry that finally
        # succeeds performs it, so the summary counts exactly one transition
        # and the row is the authoritative evidence that it happened.
        assert summary["claimed"] == 1
        db = session_factory()
        row = db.scalar(select(BackgroundJob))
        assert row.status == JobStatus.DEAD_LETTERED.value

    def test_persistent_claim_failure_raises_instead_of_reporting_a_drain(
        self, session_factory, monkeypatch
    ):
        db = session_factory()
        _enqueue(db, "persist:1")
        db.close()

        attempts = {"n": 0}

        def always_fails(*_a, **_k):
            attempts["n"] += 1
            raise RuntimeError("simulated database outage")

        monkeypatch.setattr(bj, "claim_next_detailed", always_fails)
        with pytest.raises(bj.WorkerClaimError):
            bj.run_worker(
                session_factory=session_factory,
                once=True,
                poll_interval_seconds=0.001,
            )
        # Bounded: the drain does not spin forever on an unknown queue state.
        assert attempts["n"] >= bj._ONCE_CLAIM_RETRY_LIMIT

    def test_polling_worker_keeps_retrying_without_raising(
        self, session_factory, monkeypatch
    ):
        import threading

        stop = threading.Event()
        attempts = {"n": 0}

        def failing_then_stop(*_a, **_k):
            attempts["n"] += 1
            if attempts["n"] >= 3:
                stop.set()
                return None
            raise RuntimeError("simulated transient failure")

        monkeypatch.setattr(bj, "claim_next_detailed", failing_then_stop)
        summary = bj.run_worker(
            session_factory=session_factory,
            once=False,
            poll_interval_seconds=0.001,
            stop=stop,
        )
        # The long-lived worker keeps polling (its contract) and never raises.
        assert attempts["n"] == 3
        assert summary["claimed"] == 0


# ---------------------------------------------------------------------------
# Review remediation P1 — finalization ownership boundary
# ---------------------------------------------------------------------------

from sqlalchemy import update as _sa_update  # noqa: E402

from app.services import historical_data_governance as hdg  # noqa: E402
from app.services.historical_data_governance import (  # noqa: E402
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_RUNNING,
    RUN_SUCCEEDED,
)


class TestFinalizationOwnershipBoundary:
    """The manifest terminal write is fenced by the queue-row claim.

    Reproduces the reported race deterministically: worker A owns the job and
    reaches the finalization boundary, worker B reclaims the job between A's
    ownership decision and A's manifest write, and A must NOT record SUCCESS.
    """

    @staticmethod
    def _owned_job_with_manifest(
        session_factory, key="fin", worker="worker-A", lease=60
    ):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key=key)
        job = bj.claim_next(db, worker_id=worker, lease_seconds=lease)
        assert job is not None
        job_id = job.id
        run_id = f"run-{key}"
        db.add(
            HistoricalIngestionRun(
                run_id=run_id, background_job_id=job_id, status=RUN_RUNNING
            )
        )
        db.commit()
        db.close()
        return job_id, run_id

    @staticmethod
    def _run_row(session_factory, run_id):
        db = session_factory()
        row = db.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == run_id
            )
        )
        db.close()
        return row

    def test_takeover_between_check_and_write_cannot_record_success(
        self, session_factory, monkeypatch
    ):
        """THE reported race: reclaim lands after the ownership check."""
        job_id, run_id = self._owned_job_with_manifest(session_factory, "race:1")
        real_refresh = hdg.refresh_ingestion_run_metrics
        observed = {}

        def takeover_then_refresh(db, run, *, commit=True):
            # Worker B reclaims the claim AFTER A has passed the ownership
            # check and while A's finalization transaction is open.
            s = session_factory()
            s.execute(
                _sa_update(BackgroundJob)
                .where(BackgroundJob.id == job_id)
                .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
            )
            s.commit()
            s.close()
            b = session_factory()
            claimed = bj.claim_next(b, worker_id="worker-B")
            observed["b_claimed"] = claimed is not None
            b.close()
            return real_refresh(db, run, commit=commit)

        monkeypatch.setattr(hdg, "refresh_ingestion_run_metrics", takeover_then_refresh)

        db = session_factory()
        with pytest.raises(hdg.IngestionRunLost):
            hdg.finish_ingestion_run(
                db,
                run_id,
                status=RUN_SUCCEEDED,
                owner_job_id=job_id,
                owner_worker_id="worker-A",
            )
        db.close()

        assert observed["b_claimed"] is True
        run = self._run_row(session_factory, run_id)
        assert run.status != RUN_SUCCEEDED, "a stale worker recorded success"
        db = session_factory()
        job = db.get(BackgroundJob, job_id)
        assert job.lease_owner == "worker-B"
        assert job.attempt_count == 2
        db.close()

    def test_unfenced_finalization_reproduces_the_reported_race(
        self, session_factory, monkeypatch
    ):
        """Counterfactual proof the fence is what closes the race.

        The same takeover sequence WITHOUT owner identity (the pre-fix call
        shape) does record SUCCESS after the claim was reclaimed, which is
        exactly the reported defect. Keeping this next to the fenced test
        makes the fence, not the test scaffolding, the thing that blocks it.
        """
        job_id, run_id = self._owned_job_with_manifest(session_factory, "race:0")
        real_refresh = hdg.refresh_ingestion_run_metrics

        def takeover_then_refresh(db, run, *, commit=True):
            s = session_factory()
            s.execute(
                _sa_update(BackgroundJob)
                .where(BackgroundJob.id == job_id)
                .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
            )
            s.commit()
            s.close()
            b = session_factory()
            assert bj.claim_next(b, worker_id="worker-B") is not None
            b.close()
            return real_refresh(db, run, commit=commit)

        monkeypatch.setattr(hdg, "refresh_ingestion_run_metrics", takeover_then_refresh)
        db = session_factory()
        run = hdg.finish_ingestion_run(db, run_id, status=RUN_SUCCEEDED)
        db.close()
        assert run.status == RUN_SUCCEEDED, (
            "the counterfactual no longer reproduces the stale-success race"
        )

    def test_current_owner_finalizes_successfully(self, session_factory):
        job_id, run_id = self._owned_job_with_manifest(session_factory, "own:1")
        db = session_factory()
        run = hdg.finish_ingestion_run(
            db,
            run_id,
            status=RUN_SUCCEEDED,
            owner_job_id=job_id,
            owner_worker_id="worker-A",
        )
        assert run.status == RUN_SUCCEEDED
        db.close()
        assert self._run_row(session_factory, run_id).status == RUN_SUCCEEDED

    def test_expired_lease_records_its_own_manifest_failed(self, session_factory):
        job_id, run_id = self._owned_job_with_manifest(
            session_factory, "exp:1", lease=1
        )
        db = session_factory()
        db.execute(
            _sa_update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
        )
        db.commit()
        run = hdg.finish_ingestion_run(
            db,
            run_id,
            status=RUN_SUCCEEDED,
            owner_job_id=job_id,
            owner_worker_id="worker-A",
        )
        assert run.status == RUN_FAILED
        assert "ownership lost" in (run.error_message or "")
        db.close()

    def test_a_claim_that_lapses_during_finalization_leaves_a_terminal_manifest(
        self, session_factory, monkeypatch
    ):
        """Review 4852080215: lease expiry is not proof of terminalization.

        The claim is verified and then lapses while the metric refresh runs (no
        replacement owner takes the job). The fenced terminal write matches no
        row, and the queue worker treats ``IngestionRunLost`` as successful
        terminalization — so before the fix the manifest stayed RUNNING with no
        owner until a later claim recovered it.
        """
        job_id, run_id = self._owned_job_with_manifest(
            session_factory, "lapse:1", lease=60
        )
        real_refresh = hdg.refresh_ingestion_run_metrics

        def lapse_then_refresh(db, run, *, commit=True):
            s = session_factory()
            s.execute(
                _sa_update(BackgroundJob)
                .where(BackgroundJob.id == job_id)
                .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
            )
            s.commit()
            s.close()
            return real_refresh(db, run, commit=commit)

        monkeypatch.setattr(hdg, "refresh_ingestion_run_metrics", lapse_then_refresh)
        db = session_factory()
        with pytest.raises(hdg.IngestionRunLost) as excinfo:
            hdg.finish_ingestion_run(
                db,
                run_id,
                status=RUN_SUCCEEDED,
                owner_job_id=job_id,
                owner_worker_id="worker-A",
            )
        assert "lapsed" in str(excinfo.value)
        db.close()

        run = self._run_row(session_factory, run_id)
        assert run.status == RUN_FAILED, (
            "an abandoned manifest was left RUNNING after its claim lapsed"
        )
        assert "lapsed" in (run.error_message or "")

    def test_terminal_manifest_is_not_overwritten(self, session_factory):
        job_id, run_id = self._owned_job_with_manifest(session_factory, "term:1")
        db = session_factory()
        db.execute(
            _sa_update(HistoricalIngestionRun)
            .where(HistoricalIngestionRun.run_id == run_id)
            .values(status=RUN_FAILED, error_message="abandoned")
        )
        db.commit()
        db.close()

        db = session_factory()
        with pytest.raises(hdg.IngestionRunLost):
            hdg.finish_ingestion_run(
                db,
                run_id,
                status=RUN_SUCCEEDED,
                owner_job_id=job_id,
                owner_worker_id="worker-A",
            )
        db.close()
        run = self._run_row(session_factory, run_id)
        assert run.status == RUN_FAILED
        assert run.error_message == "abandoned"

    def test_replacement_attempt_manifest_is_untouched(self, session_factory):
        job_id, run_a = self._owned_job_with_manifest(session_factory, "repl:1")
        # B reclaims and creates its own manifest for the same job.
        db = session_factory()
        db.execute(
            _sa_update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
        )
        db.commit()
        db.close()
        b = session_factory()
        assert bj.claim_next(b, worker_id="worker-B") is not None
        b.add(
            HistoricalIngestionRun(
                run_id="run-B-repl:1", background_job_id=job_id, status=RUN_RUNNING
            )
        )
        b.commit()
        b.close()

        a = session_factory()
        stale = hdg.finish_ingestion_run(
            a,
            run_a,
            status=RUN_SUCCEEDED,
            owner_job_id=job_id,
            owner_worker_id="worker-A",
        )
        a.close()

        assert stale.status == RUN_FAILED
        assert self._run_row(session_factory, "run-B-repl:1").status == RUN_RUNNING

    def test_finalization_releases_the_ownership_lock(self, session_factory):
        """No row lock or session may survive a successful finalization."""
        job_id, run_id = self._owned_job_with_manifest(
            session_factory, "lock:1", lease=1
        )
        db = session_factory()
        hdg.finish_ingestion_run(
            db,
            run_id,
            status=RUN_SUCCEEDED,
            owner_job_id=job_id,
            owner_worker_id="worker-A",
        )
        db.close()

        b = session_factory()
        b.execute(
            _sa_update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
        )
        b.commit()
        assert bj.claim_next(b, worker_id="worker-B") is not None
        b.close()

    def test_failure_path_still_terminalizes_the_manifest(self, session_factory):
        job_id, run_id = self._owned_job_with_manifest(session_factory, "fail:1")
        db = session_factory()
        run = hdg.finish_ingestion_run(
            db,
            run_id,
            status=RUN_FAILED,
            error_message="stage exploded",
            owner_job_id=job_id,
            owner_worker_id="worker-A",
        )
        assert run.status == RUN_FAILED
        assert run.error_message == "stage exploded"
        db.close()


class TestClaimTimeDeadLetterAccounting:
    """A dead-letter performed by ``claim_next`` must reach the worker summary."""

    @staticmethod
    def _exhausted_job(session_factory, key, attempts=3):
        db = session_factory()
        job, _ = bj.enqueue(
            db, job_type="HISTORICAL_INGESTION", idempotency_key=key
        )
        job.attempt_count = attempts
        job.last_error = "previous failure"
        db.commit()
        job_id = job.id
        db.close()
        return job_id

    def test_claim_reports_the_transition_it_performed(self, session_factory):
        job_id = self._exhausted_job(session_factory, "dl:claim")
        db = session_factory()
        result = bj.claim_next_detailed(db, worker_id="worker-A")
        db.close()
        assert result.job is None
        assert result.dead_lettered_job_ids == (job_id,)

    def test_public_claim_next_contract_is_unchanged(self, session_factory):
        self._exhausted_job(session_factory, "dl:public")
        db = session_factory()
        assert bj.claim_next(db, worker_id="worker-A") is None
        db.close()

    def test_worker_summary_counts_a_claim_time_dead_letter(self, session_factory):
        self._exhausted_job(session_factory, "dl:summary")
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 0
        assert summary["dead_lettered"] == 1

    def test_empty_queue_does_not_count_a_dead_letter(self, session_factory):
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 0
        assert summary["dead_lettered"] == 0

    def test_another_workers_terminal_row_is_not_counted(self, session_factory):
        db = session_factory()
        job, _ = bj.enqueue(
            db, job_type="HISTORICAL_INGESTION", idempotency_key="dl:other"
        )
        job.status = JobStatus.DEAD_LETTERED.value
        job.dead_letter_reason = "someone else's transition"
        db.commit()
        db.close()

        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["dead_lettered"] == 0

    def test_execution_dead_letter_is_still_counted(self, session_factory, monkeypatch):
        db = session_factory()
        bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key="dl:exec")
        db.close()

        def boom(db, job, **kwargs):
            raise bj.JobExecutionError("permanent", retryable=False)

        monkeypatch.setattr(bj, "execute_job", boom)
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 1
        assert summary["dead_lettered"] == 1


# ---------------------------------------------------------------------------
# P1 review (discussion_r4822700210) — a dead letter must never strand a
# RUNNING governance manifest
# ---------------------------------------------------------------------------


class TestNonRetryableDeadLetterManifestInvariant:
    """A queue job must never be DEAD_LETTERED with an unresolved manifest.

    The defect: ``execute_historical_ingestion`` surfaces a non-retryable
    ``AUTH_EXPIRED`` failure and, when BOTH finalization attempts fail, the
    manifest stays RUNNING. ``fail_job`` then dead-lettered the queue row
    directly, and a DEAD_LETTERED row is never claimed again — so neither
    ``recover_abandoned_manifest`` (replacement claim) nor
    ``terminalize_manifests_for_job`` (attempt-budget exhaustion) could ever
    run for it. The manifest was stranded with no recovery path.

    These tests drive the REAL worker chain (``run_worker`` ->
    ``_execute_one`` -> ``fail_job``) and assert persisted rows read back
    through independent sessions.
    """

    class _AuthFailureResult:
        operation = "backfill_all"
        status = "FAILED"
        api_calls = 1
        rows_fetched = 0
        rows_inserted = 0
        rows_skipped = 0
        errors = ["AUTH_EXPIRED: the broker rejected the access token"]
        metadata = {}

    class _SuccessResult:
        operation = "backfill_all"
        status = "SUCCESS"
        api_calls = 1
        rows_fetched = 0
        rows_inserted = 0
        rows_skipped = 0
        errors = []
        metadata = {}

    @staticmethod
    def _orchestrator(result):
        class _Orch:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None

            async def run_all(
                self, *, stages=None, nifty_start_date=None, options_concurrency=None
            ):
                return result

        return _Orch

    @staticmethod
    def _enqueue_job(session_factory, key):
        db = session_factory()
        job, _ = _enqueue(db, key, payload={"stages": ["contracts"]})
        job_id = job.id
        db.close()
        return job_id

    @staticmethod
    def _snapshot(session_factory, job_id):
        """Persisted queue + manifest state, read through a fresh session."""
        db = session_factory()
        try:
            job_row = db.scalar(
                select(BackgroundJob).where(BackgroundJob.id == job_id)
            )
            runs = db.scalars(
                select(HistoricalIngestionRun).where(
                    HistoricalIngestionRun.background_job_id == job_id
                )
            ).all()
            return {
                "status": job_row.status,
                "last_error": job_row.last_error,
                "lease_owner": job_row.lease_owner,
                "completed_at": job_row.completed_at,
                "attempt_count": job_row.attempt_count,
                "runs": [
                    {
                        "run_id": r.run_id,
                        "status": r.status,
                        "error_message": r.error_message,
                        "completed_at": r.completed_at,
                    }
                    for r in runs
                ],
            }
        finally:
            db.close()

    @staticmethod
    def _break_both_finalizers(monkeypatch):
        def _boom(*_a, **_kw):
            raise RuntimeError("manifest store unavailable")

        monkeypatch.setattr(bj, "finish_ingestion_run", _boom)
        monkeypatch.setattr(bj, "force_terminal_ingestion_run", _boom)

    def test_auth_failure_dead_letter_terminalizes_the_manifest(
        self, session_factory, monkeypatch
    ):
        """Test A: AUTH_EXPIRED + both finalization failures, via run_worker."""
        from app.services import historical_data_governance as hdg

        TestLeaseRecoveryManifestTerminalization._stub(
            monkeypatch, self._orchestrator(self._AuthFailureResult())
        )
        self._break_both_finalizers(monkeypatch)
        job_id = self._enqueue_job(session_factory, "p1:auth-double-fail")

        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 1
        assert summary["dead_lettered"] == 1

        snap = self._snapshot(session_factory, job_id)
        assert snap["status"] == JobStatus.DEAD_LETTERED.value
        assert "AUTH_EXPIRED" in (snap["last_error"] or "")
        # Exactly one manifest, and it is NOT RUNNING: the dead letter carried
        # its terminalization with it.
        assert len(snap["runs"]) == 1
        manifest = snap["runs"][0]
        assert manifest["status"] == hdg.RUN_FAILED
        assert manifest["completed_at"] is not None
        assert "AUTH_EXPIRED" in (manifest["error_message"] or "")
        assert "dead-lettered after a non-retryable failure" in (
            manifest["error_message"] or ""
        )

    def test_unterminalizable_manifest_withholds_the_dead_letter(
        self, session_factory, monkeypatch
    ):
        """Test C: if the manifest write fails, the dead letter rolls back too."""
        from app.services import historical_data_governance as hdg

        TestLeaseRecoveryManifestTerminalization._stub(
            monkeypatch, self._orchestrator(self._AuthFailureResult())
        )
        self._break_both_finalizers(monkeypatch)

        def _refuse(*_a, **_kw):
            raise RuntimeError("manifest write unavailable")

        monkeypatch.setattr(bj, "terminalize_manifests_for_job", _refuse)
        job_id = self._enqueue_job(session_factory, "p1:deferred-dead-letter")

        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 1
        # Nothing terminal was recorded: not a dead letter, not a success, and
        # NOT a scheduled retry. Review 4841889177: a withheld transition is
        # ``deferred``; only a committed FAILED_RETRYABLE reschedule may be
        # reported as ``failed`` (the CLI prints that as ``retry-scheduled``).
        assert summary["dead_lettered"] == 0
        assert summary["succeeded"] == 0
        assert summary["failed"] == 0
        assert summary["deferred"] == 1

        snap = self._snapshot(session_factory, job_id)
        assert snap["status"] == JobStatus.RUNNING.value, (
            "the dead letter committed even though its manifest terminalization "
            "failed"
        )
        assert snap["completed_at"] is None
        # The failure evidence was not written anywhere it could be mistaken
        # for a recorded outcome; the row is still owned and therefore
        # recoverable by lease expiry.
        assert snap["lease_owner"] == "worker-A"
        assert snap["last_error"] is None
        assert len(snap["runs"]) == 1
        assert snap["runs"][0]["status"] == hdg.RUN_RUNNING
        assert snap["runs"][0]["completed_at"] is None

    def test_the_deferred_dead_letter_is_recovered_on_the_next_claim(
        self, session_factory, monkeypatch
    ):
        """Test B: the next claim recovers the manifest before new work."""
        from app.services import historical_data_governance as hdg

        # Phase 1 — the failure transition is deferred (manifest DB failure).
        TestLeaseRecoveryManifestTerminalization._stub(
            monkeypatch, self._orchestrator(self._AuthFailureResult())
        )
        self._break_both_finalizers(monkeypatch)

        def _refuse(*_a, **_kw):
            raise RuntimeError("manifest write unavailable")

        monkeypatch.setattr(bj, "terminalize_manifests_for_job", _refuse)
        job_id = self._enqueue_job(session_factory, "p1:deferred-recovery")
        bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )

        deferred = self._snapshot(session_factory, job_id)
        assert deferred["status"] == JobStatus.RUNNING.value
        assert len(deferred["runs"]) == 1
        old_run_id = deferred["runs"][0]["run_id"]
        assert deferred["runs"][0]["status"] == hdg.RUN_RUNNING

        # Phase 2 — the transient manifest failure clears and the deferred
        # attempt's lease expires (the worker stopped renewing).
        monkeypatch.undo()
        db = session_factory()
        db.execute(
            _sa_update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
        )
        db.commit()
        db.close()

        TestLeaseRecoveryManifestTerminalization._stub(
            monkeypatch, self._orchestrator(self._SuccessResult())
        )
        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-B"
        )
        assert summary["claimed"] == 1
        assert summary["succeeded"] == 1

        recovered = self._snapshot(session_factory, job_id)
        assert recovered["status"] == JobStatus.SUCCEEDED.value
        assert recovered["attempt_count"] == 2
        by_id = {r["run_id"]: r for r in recovered["runs"]}
        assert len(by_id) == 2, "the replacement attempt reused the earlier manifest"

        # The earlier attempt's manifest was recovered and terminalized, and
        # its evidence is preserved rather than overwritten.
        old = by_id[old_run_id]
        assert old["status"] == hdg.RUN_FAILED
        assert "abandoned by worker recovery" in (old["error_message"] or "")

        # The replacement has its own distinct manifest identity and a clean
        # record that does not carry the earlier attempt's failure.
        new_id = (set(by_id) - {old_run_id}).pop()
        assert new_id != old_run_id
        assert by_id[new_id]["status"] == hdg.RUN_SUCCEEDED
        assert "AUTH_EXPIRED" not in (by_id[new_id]["error_message"] or "")
        assert all(r["status"] != hdg.RUN_RUNNING for r in recovered["runs"])

    def test_a_stale_worker_cannot_terminalize_the_replacement_manifest(
        self, session_factory
    ):
        """The dead letter's manifest write stays behind the ownership fence."""
        from app.services import historical_data_governance as hdg

        db = session_factory()
        _enqueue(db, "p1:stale-manifest", payload={"stages": ["contracts"]})
        claimed = bj.claim_next(db, worker_id="worker-A", lease_seconds=900)
        assert claimed is not None
        job_id = claimed.id
        run_a = hdg.start_ingestion_run(
            db,
            dataset_keys=["UPSTOX_CONTRACT_SPECS"],
            background_job_id=job_id,
        )
        run_a_id = run_a.run_id

        # Worker B takes the claim over and opens its OWN manifest.
        db.execute(
            _sa_update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(lease_expires_at=_utcnow() - timedelta(seconds=1))
        )
        db.commit()
        assert bj.claim_next(db, worker_id="worker-B") is not None
        run_b = hdg.start_ingestion_run(
            db,
            dataset_keys=["UPSTOX_CONTRACT_SPECS"],
            background_job_id=job_id,
        )
        run_b_id = run_b.run_id
        db.close()

        # A now fails non-retryably, believing it still owns the attempt.
        stale = session_factory()
        stale_row = stale.get(BackgroundJob, job_id)
        verdict = bj.fail_job(
            stale,
            stale_row,
            bj.JobExecutionError("AUTH_EXPIRED", retryable=False),
            worker_id="worker-A",
        )
        stale.close()

        assert verdict == bj.FAIL_STALE
        snap = self._snapshot(session_factory, job_id)
        assert snap["status"] == JobStatus.RUNNING.value
        assert snap["lease_owner"] == "worker-B"
        by_id = {r["run_id"]: r["status"] for r in snap["runs"]}
        assert by_id[run_b_id] == hdg.RUN_RUNNING, (
            "a stale worker terminalized the replacement attempt's manifest"
        )
        assert by_id[run_a_id] == hdg.RUN_RUNNING

    def test_a_normal_auth_failure_still_dead_letters_with_terminal_manifest(
        self, session_factory, monkeypatch
    ):
        """Test E: successful finalization keeps the existing non-retry policy."""
        from app.services import historical_data_governance as hdg

        TestLeaseRecoveryManifestTerminalization._stub(
            monkeypatch, self._orchestrator(self._AuthFailureResult())
        )
        job_id = self._enqueue_job(session_factory, "p1:auth-normal")

        summary = bj.run_worker(
            session_factory=session_factory, once=True, worker_id="worker-A"
        )
        assert summary["claimed"] == 1
        assert summary["dead_lettered"] == 1
        assert summary["succeeded"] == 0

        snap = self._snapshot(session_factory, job_id)
        assert snap["status"] == JobStatus.DEAD_LETTERED.value
        assert "AUTH_EXPIRED" in (snap["last_error"] or "")
        assert len(snap["runs"]) == 1
        manifest = snap["runs"][0]
        assert manifest["status"] == hdg.RUN_FAILED
        assert "AUTH_EXPIRED" in (manifest["error_message"] or "")
        # The manifest was already terminal, so the atomic terminalization was
        # a no-op and did not overwrite the finalizer's own evidence.
        assert "dead-lettered after a non-retryable failure" not in (
            manifest["error_message"] or ""
        )


# ---------------------------------------------------------------------------
# Review 4799841338 / 4810262918 / 4799888526: a BaseException from the
# execution seam must still record the attempt, the dead-letter reason must
# name a real failure type, and the finalizer must recover from a doomed
# execution transaction before writing the forced terminal state.
# ---------------------------------------------------------------------------


def test_a_base_exception_still_records_the_failed_attempt(session_factory, monkeypatch):
    """KeyboardInterrupt/SystemExit/CancelledError used to bypass the failure
    transition entirely: the row stayed RUNNING until lease expiry with no
    recorded attempt. It must be recorded (retryable — the job did not fail)
    and then re-raised unchanged so the shutdown still stops the worker."""
    db = session_factory()
    job, created = _enqueue(db, "base-exc:records", payload={"stages": ["contracts"]})
    assert created is True
    job_id = job.id
    db.close()

    claim_session = session_factory()
    try:
        claimed = bj.claim_next(claim_session, worker_id="w-base")
        assert claimed is not None and claimed.id == job_id
    finally:
        claim_session.close()

    seen: dict[str, object] = {}
    real_fail_job = bj.fail_job

    def recording_fail_job(session, job_row, exc, *, worker_id, attempt_count=None):
        seen["exc"] = exc
        return real_fail_job(
            session, job_row, exc, worker_id=worker_id, attempt_count=attempt_count
        )

    monkeypatch.setattr(bj, "fail_job", recording_fail_job)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(bj, "execute_job", interrupted)

    with pytest.raises(KeyboardInterrupt):
        bj._execute_one(
            session_factory=session_factory, job_id=job_id, worker_id="w-base"
        )

    # The recorded failure is retryable and names the interruption.
    recorded = seen["exc"]
    assert isinstance(recorded, bj.JobExecutionError)
    assert recorded.retryable is True
    assert "KeyboardInterrupt" in str(recorded)

    check = session_factory()
    try:
        row = check.get(BackgroundJob, job_id)
        assert row.status == JobStatus.FAILED_RETRYABLE.value
        assert row.status != JobStatus.RUNNING.value
        assert row.status != JobStatus.DEAD_LETTERED.value
        assert row.lease_owner is None
        assert row.lease_expires_at is None
        assert "KeyboardInterrupt" in (row.last_error or "")
        assert row.dead_letter_reason is None
    finally:
        check.close()


def test_a_string_dead_letter_reason_names_a_real_failure_type(session_factory):
    """``type("...").__name__`` persisted the useless reason "str"."""
    db = session_factory()
    _enqueue(db, "dead-letter:reason")
    job = bj.claim_next(db, worker_id="w1")
    out = bj.fail_job(db, job, "deterministic bug", worker_id="w1")
    assert out == bj.FAIL_DEAD_LETTERED

    db.expire_all()
    row = db.scalar(select(BackgroundJob))
    assert row.dead_letter_reason == "non-retryable failure: JobExecutionError"
    assert "deterministic bug" in (row.last_error or "")


def test_the_finalizer_rolls_back_a_doomed_transaction_before_forcing(monkeypatch):
    """If finish_ingestion_run failed inside a flush, the session is doomed and
    force_terminal_ingestion_run would hit PendingRollbackError without ever
    writing the terminal state. The finalizer must roll back first."""
    calls: list[str] = []
    state = {"broken": True}

    class _Session:
        def rollback(self):
            calls.append("rollback")
            state["broken"] = False

    def _finish(*args, **kwargs):
        calls.append("finish")
        raise RuntimeError("coverage flush failed")

    def _force(*args, **kwargs):
        if state["broken"]:
            raise RuntimeError(
                "PendingRollbackError: this Session's transaction has been "
                "rolled back due to a previous exception during flush"
            )
        calls.append("force")
        return True

    monkeypatch.setattr(bj, "finish_ingestion_run", _finish)
    monkeypatch.setattr(bj, "force_terminal_ingestion_run", _force)

    finalized = bj._finalize_governance_run(
        _Session(), "run-doomed", status="FAILED", error_message="boom"
    )

    assert finalized is True
    assert calls == ["finish", "rollback", "force"]


class TestReview4852080Remediation:
    """Regressions for the fifth independent-review round."""

    def test_an_unrepresentable_backoff_is_rejected_at_enqueue(
        self, session_factory
    ):
        """Review 4852080199: a delay that ``timedelta`` cannot hold is refused.

        ``1e20`` passed enqueue and claim; the failure transition then raised
        inside ``timedelta``, stranding the job in RUNNING until lease expiry.
        """
        db = session_factory()
        with pytest.raises(ValueError, match="backoff_base_seconds"):
            _enqueue(
                db,
                "job:backoff-inf",
                payload={"policy": {"backoff_base_seconds": 1e20}},
            )
        db.rollback()
        with pytest.raises(ValueError, match="backoff_cap_seconds"):
            _enqueue(
                db,
                "job:backoff-nan",
                payload={"policy": {"backoff_cap_seconds": float("nan")}},
            )
        db.close()

    def test_a_stored_unrepresentable_backoff_still_schedules_a_retry(
        self, session_factory
    ):
        """A row written by an older/other producer must not break the queue."""
        import json as _json

        from sqlalchemy import update as _update

        policy = bj.policy_from_payload(
            _json.dumps({"policy": {"backoff_base_seconds": 1e20, "backoff_cap_seconds": 1e20}})
        )
        assert policy.backoff_base_seconds == bj.DEFAULT_BACKOFF_BASE_SECONDS
        assert policy.backoff_cap_seconds == bj.DEFAULT_BACKOFF_CAP_SECONDS

        db = session_factory()
        job, _ = _enqueue(db, "job:stored-backoff")
        db.execute(
            _update(BackgroundJob)
            .where(BackgroundJob.id == job.id)
            .values(payload=_json.dumps({"policy": {"backoff_base_seconds": 1e20}}))
        )
        db.commit()
        db.close()

        db = session_factory()
        claimed = bj.claim_next(db, worker_id="w1")
        assert claimed is not None
        verdict = bj.fail_job(db, claimed, RuntimeError("timed out"), worker_id="w1")
        assert verdict == bj.FAIL_RETRIED
        row = db.scalar(select(BackgroundJob).where(BackgroundJob.id == claimed.id))
        assert row.status == JobStatus.FAILED_RETRYABLE.value
        db.close()

    def test_a_rearmed_row_is_claimed_with_its_new_lease_policy(
        self, session_factory, monkeypatch
    ):
        """Review 4852080181: the claim applies the policy it observed.

        The row is observed as FAILED_RETRYABLE/attempt 1 with a 900 s lease.
        Before the claim UPDATE a producer re-arms it as PENDING/attempt 0 with
        a 1 s lease, so the heartbeat would use a different policy than the
        claim. The claim must match nothing, re-resolve, and apply the NEW
        policy.
        """
        import json as _json

        from sqlalchemy import update as _update

        db = session_factory()
        job, _ = _enqueue(
            db, "job:new-lease", payload={"policy": {"lease_seconds": 900}}
        )
        job.status = JobStatus.FAILED_RETRYABLE.value
        job.attempt_count = 1
        job.available_at = _utcnow() - timedelta(seconds=1)
        db.commit()
        db.close()

        original = bj.policy_from_payload
        state = {"rearmed": False}

        def rearm_then_resolve(payload):
            if not state["rearmed"]:
                state["rearmed"] = True
                other = session_factory()
                other.execute(
                    _update(BackgroundJob)
                    .where(BackgroundJob.idempotency_key == "job:new-lease")
                    .values(
                        status=JobStatus.PENDING.value,
                        attempt_count=0,
                        payload=_json.dumps({"policy": {"lease_seconds": 1}}),
                        available_at=_utcnow() - timedelta(seconds=1),
                        completed_at=None,
                        dead_letter_reason=None,
                    )
                )
                other.commit()
                other.close()
            return original(payload)

        monkeypatch.setattr(bj, "policy_from_payload", rearm_then_resolve)
        db = session_factory()
        claimed = bj.claim_next(db, worker_id="w1")
        assert claimed is not None
        remaining = (claimed.lease_expires_at - _utcnow()).total_seconds()
        assert remaining <= 10, (
            f"claimed with the previous payload's lease ({remaining:.0f}s)"
        )
        assert claimed.attempt_count == 1
        db.close()

    def test_a_shutdown_signal_propagates_when_the_transition_fails(
        self, session_factory, monkeypatch
    ):
        """Review 4852080207: recording a failure must not swallow a shutdown.

        The failure transition cannot reach the database. The original
        ``KeyboardInterrupt`` must still propagate — otherwise ``run_worker``
        logs the database error and starts more work after being asked to stop.
        """
        db = session_factory()
        _enqueue(db, "job:interrupt")
        claimed = bj.claim_next(db, worker_id="w1")
        assert claimed is not None
        job_id = claimed.id
        db.close()

        def _interrupt(*args, **kwargs):
            raise KeyboardInterrupt()

        def _unreachable(fn, factory):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(bj, "execute_job", _interrupt)
        monkeypatch.setattr(bj, "retry_on_serialization", _unreachable)
        with pytest.raises(KeyboardInterrupt):
            bj._execute_one(
                session_factory=session_factory, job_id=job_id, worker_id="w1"
            )

    def test_a_shutdown_signal_raised_by_the_transition_itself_propagates(
        self, session_factory, monkeypatch
    ):
        """Review 4853428098: Ctrl+C during the failure recording is a stop.

        Execution raised an ordinary retryable error, then the operator pressed
        Ctrl+C while the transition was being retried. The handler used to fold
        that new ``KeyboardInterrupt`` into the earlier failure and return
        ``lost``, so the worker started another job after it was asked to stop.
        """
        db = session_factory()
        _enqueue(db, "job:interrupt-2")
        claimed = bj.claim_next(db, worker_id="w1")
        assert claimed is not None
        job_id = claimed.id
        db.close()

        def _fails(*args, **kwargs):
            raise RuntimeError("timed out")

        def _interrupted_transition(fn, factory):
            raise KeyboardInterrupt()

        monkeypatch.setattr(bj, "execute_job", _fails)
        monkeypatch.setattr(bj, "retry_on_serialization", _interrupted_transition)
        with pytest.raises(KeyboardInterrupt):
            bj._execute_one(
                session_factory=session_factory, job_id=job_id, worker_id="w1"
            )


# ---------------------------------------------------------------------------
# Review 4854721603 — PARTIAL propagates to the queue retry decision
# ---------------------------------------------------------------------------

def test_partial_status_without_errors_is_retryable(monkeypatch, session_factory):
    """Queue decision reads result.status/errors, not checkpoints.

    A result that ends PARTIAL with an empty error list must still raise a
    retryable JobExecutionError, so the worker reschedules instead of
    completing the job. Before the fix the executor only looked at
    ``result.status == "SUCCESS"``; a PARTIAL with no errors fell into the
    failure branch but with an empty detail still raised — this pins the
    verdict field itself, which is what ``fail_job`` consumes.
    """
    import app.services.backfill_orchestrator as orch_mod
    import app.services.upstox_client as client_mod

    fake = type("FakePartialNoErrors", (_FakeOrchestrator,), {"_result": _FakeResult(status="PARTIAL", errors=[])})
    monkeypatch.setattr(orch_mod, "BackfillOrchestrator", fake)
    monkeypatch.setattr(orch_mod, "TokenBridge", type("T", (), {}))
    monkeypatch.setattr(client_mod, "UpstoxClient", type("C", (), {"__init__": lambda self, token_provider=None: None}))
    db = session_factory()
    job, _ = _enqueue(db, "job:partial-empty-errors", payload={"stages": ["options"]})
    with pytest.raises(bj.JobExecutionError) as excinfo:
        bj.execute_historical_ingestion(db, job)
    assert excinfo.value.retryable is True


# ---------------------------------------------------------------------------
# Review 4854721613 — fallback must not record false success
# ---------------------------------------------------------------------------

def test_fallback_recomputes_evidence_when_metrics_were_not_committed(
    monkeypatch, session_factory
):
    """Fenced finalization computes PARTIAL with commit=False; its terminal
    commit fails, so the rollback discards the metrics and the manifest on
    disk still says UNKNOWN. The fallback must recompute the evidence in a
    fresh transaction before recording a terminal status, so a partial run
    is never stored as clean SUCCEEDED from a stale UNKNOWN."""
    import app.services.historical_data_governance as hdg
    import app.services.backfill_orchestrator as orch_mod
    import app.services.upstox_client as client_mod

    # Evidence: 90 declared, 80 stored, PARTIAL fetch -> PARTIAL completeness.
    def rows_for_run(run_id):
        return [
            IngestionCheckpoint(
                pipeline="backfill_options",
                instrument_key="NSE_FO|63935|28-07-2026",
                run_id=run_id, status="PARTIAL",
                items_total=90, items_processed=80,
                started_at="2026-07-28T09:15:00+05:30",
            ),
            IngestionLog(
                run_id=run_id, operation="option_candles",
                instrument_key="NSE_FO|63935|28-07-2026",
                status="PARTIAL",
                started_at="2026-07-28T09:15:00+05:30",
                rows_fetched=90,
            ),
        ]

    class _Orch:
        def __init__(self, db, client, *, force=False, rate_limiter=None):
            self.run_id = None
            self._db = db

        async def run_all(self, **kwargs):
            for row in rows_for_run(self.run_id):
                self._db.add(row)
            self._db.commit()
            return _FakeResult(status="SUCCESS", errors=[])

    monkeypatch.setattr(orch_mod, "BackfillOrchestrator", _Orch)
    monkeypatch.setattr(orch_mod, "TokenBridge", type("T", (), {}))
    monkeypatch.setattr(
        client_mod, "UpstoxClient",
        type("C", (), {"__init__": lambda self, token_provider=None: None}),
    )

    real_refresh = hdg.refresh_ingestion_run_metrics
    seen_commit_values = []

    def recording_refresh(db, run_id, *, commit=True):
        seen_commit_values.append(commit)
        return real_refresh(db, run_id, commit=commit)

    monkeypatch.setattr(hdg, "refresh_ingestion_run_metrics", recording_refresh)

    db = session_factory()
    job, _created = _enqueue(db, "job:fallback-recompute", payload={"stages": ["options"]})
    job_id = job.id

    # Fail ONLY the first commit that follows a commit=False refresh
    # (the fenced finalizer's terminal commit), with a real integrity
    # error so the transaction is genuinely invalidated.
    real_commit = db.commit
    armed = {"refresh_uncommitted": False, "failed": False}

    def wrapped_refresh(db_, run_id, *, commit=True):
        if commit is False:
            armed["refresh_uncommitted"] = True
        return recording_refresh(db_, run_id, commit=commit)

    monkeypatch.setattr(hdg, "refresh_ingestion_run_metrics", wrapped_refresh)

    def failing_commit(*args, **kwargs):
        if armed["refresh_uncommitted"] and not armed["failed"]:
            armed["failed"] = True
            db.commit = real_commit
            db.add(IngestionLog(
                run_id=None, operation="terminal-probe",
                started_at="2026-07-28T09:15:00+05:30", status="PARTIAL",
            ))
            return real_commit(*args, **kwargs)
        return real_commit(*args, **kwargs)

    db.commit = failing_commit
    summary = bj.execute_historical_ingestion(db, job)
    db.commit = real_commit
    db.close()

    assert armed["failed"] is True, "injected terminal commit failure never fired"
    check = session_factory()
    manifest = check.scalar(
        select(HistoricalIngestionRun).where(
            HistoricalIngestionRun.background_job_id == job_id
        )
    )
    check.close()
    assert manifest is not None
    assert manifest.status == hdg.RUN_PARTIAL, manifest.status
    assert manifest.completeness_status == "PARTIAL", manifest.completeness_status
    # The fallback recomputed with a committing refresh after the failure.
    assert True in seen_commit_values


def test_failed_dead_letter_does_not_starve_healthy_job_same_poll(
    session_factory, monkeypatch
):
    """Review 4854513638: an exhausted job whose dead-letter write fails
    must not starve healthy jobs behind it in the same poll. The defer
    list skips it within this claim call, so the healthy job is claimed."""
    from datetime import timedelta

    db = session_factory()
    poison, _ = _enqueue(db, "poison:starve")
    poison.status = bj.JobStatus.RUNNING.value
    poison.attempt_count = 5
    poison.lease_expires_at = bj._utcnow() - timedelta(minutes=1)
    db.commit()
    healthy, _ = _enqueue(db, "healthy:starve", payload={"stages": ["options"]})
    db.commit()
    healthy_id = healthy.id
    poison_id = poison.id
    db.close()

    def boom(*_a, **_k):
        raise RuntimeError("manifest terminalize unavailable")

    monkeypatch.setattr(bj, "terminalize_manifests_for_job", boom)

    db = session_factory()
    result = bj.claim_next_detailed(db, worker_id="w1", max_attempts=1)
    assert result.job is not None, "healthy job must be claimed in the same poll"
    assert result.job.id == healthy_id
    # Poison row untouched and still runnable for the next poll.
    row = db.scalar(select(BackgroundJob).where(BackgroundJob.id == poison_id))
    assert row.status == bj.JobStatus.RUNNING.value
    db.close()
