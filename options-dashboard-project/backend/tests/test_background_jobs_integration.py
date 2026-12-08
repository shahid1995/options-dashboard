"""Day 47 — real-database integration tests for the durable job queue.

Runs only when real disposable databases are configured:

* ``TEST_DATABASE_URL`` — PostgreSQL 18 (psycopg 3 dialect)
* ``TEST_COCKROACHDB_URL`` — CockroachDB (psycopg dialect)

Proves on real engines what in-memory SQLite cannot:

* **Concurrent claim exclusivity** — many threads racing ``claim_next``
  produce exactly one claim per job attempt (no double ownership, no
  lost jobs), including under CockroachDB serializable contention.
* **Enqueue race** — concurrent duplicate enqueues collapse onto ONE row
  through the real unique constraint.
* **Restart recovery** — a worker "process" (engine) is disposed with a
  claimed job outstanding; a new engine recovers it after lease expiry.
* **Migration chain** — the full Alembic chain from an empty database
  creates ``background_jobs`` with every contract column and a live
  unique constraint, and the service works against the MIGRATED schema.

The job table is created through ``Base.metadata.create_all`` for the
queue-semantics tests (fast); the migration-chain tests verify the
authoritative Alembic path separately on scratch databases.
"""

from __future__ import annotations

import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from app.db import Base, normalize_database_url
from app.models import BackgroundJob, HistoricalDatasetGovernance, HistoricalIngestionRun
from app.services import background_jobs as bj


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _required_url(env_var: str, prefix: str, description: str) -> str:
    raw = os.getenv(env_var)
    if not raw:
        pytest.skip(f"{env_var} is not configured ({description})")
    url = normalize_database_url(raw)
    if not url.startswith(prefix):
        pytest.fail(f"{env_var} must resolve to the {prefix} dialect, got {url.split('://')[0]}://")
    return url


def _pg_url() -> str:
    return _required_url(
        "TEST_DATABASE_URL", "postgresql+psycopg://", "real disposable PostgreSQL"
    )


def _crdb_url() -> str:
    return _required_url(
        "TEST_COCKROACHDB_URL", "cockroachdb+psycopg://", "real disposable CockroachDB"
    )


def _cleanup(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM background_jobs"))


class _RealQueueBase:
    """Shared helpers for real-database queue tests."""

    def make_stack(self, url: str):
        engine = create_engine(url, pool_pre_ping=True)
        Base.metadata.create_all(bind=engine)
        return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def run_concurrent_claim_test(self, url: str, *, workers: int, rounds: int, jobs: int) -> None:
        engine, factory = self.make_stack(url)
        try:
            db = factory()
            keys = [f"{engine.dialect.name}:job:{i}" for i in range(jobs)]
            for key in keys:
                bj.enqueue(
                    db, job_type="HISTORICAL_INGESTION", idempotency_key=key
                )
            db.close()

            from app.utils.retry import retry_on_serialization

            claims: list[str] = []
            claims_lock = threading.Lock()

            def worker(wid: int) -> None:
                for _ in range(rounds):
                    session = factory()

                    def _claim(s):
                        claimed = bj.claim_next(s, worker_id=f"{engine.dialect.name}-w-{wid}")
                        return claimed.idempotency_key if claimed is not None else None

                    try:
                        key = retry_on_serialization(_claim, factory)
                        if key is not None:
                            with claims_lock:
                                claims.append(key)
                    finally:
                        session.close()

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            # Every job claimed EXACTLY once: no double ownership, no losses.
            assert len(claims) == len(set(claims)), (
                f"a job attempt was claimed more than once: {sorted(claims)}"
            )
            assert set(claims) == set(keys)
            db = factory()
            rows = db.execute(select(BackgroundJob)).scalars().all()
            assert all(
                row.status == "RUNNING" and row.attempt_count == 1 for row in rows
            )
            owners = {row.lease_owner for row in rows}
            assert None not in owners
            db.close()
        finally:
            _cleanup(engine)
            engine.dispose()

    def run_enqueue_race_test(self, url: str, *, threads: int) -> None:
        from app.utils.retry import retry_on_serialization

        engine, factory = self.make_stack(url)
        try:
            barrier = threading.Barrier(threads)
            ids: list[str] = []
            ids_lock = threading.Lock()

            def enqueue_same_key() -> None:
                barrier.wait()  # maximize the collision window
                session = factory()

                def _enqueue(s):
                    job, _created = bj.enqueue(
                        s,
                        job_type="HISTORICAL_INGESTION",
                        idempotency_key=f"{engine.dialect.name}:race:1",
                    )
                    return job.id

                try:
                    # Producer-side transactions follow the repository's
                    # documented convention: the caller wraps the operation
                    # with the CRDB serialization retry (same as claims).
                    job_id = retry_on_serialization(_enqueue, factory)
                    with ids_lock:
                        ids.append(job_id)
                finally:
                    session.close()

            workers = [threading.Thread(target=enqueue_same_key) for _ in range(threads)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

            assert len(set(ids)) == 1, f"racing enqueues produced different rows: {ids}"
            db = factory()
            total = db.scalar(select(func.count(BackgroundJob.id)))
            assert total == 1
            db.close()
        finally:
            _cleanup(engine)
            engine.dispose()

    def run_heartbeat_long_job_test(self, url: str) -> None:
        """CodeRabbit Major on a real engine: a job whose execution outlives
        its lease still completes because the worker's heartbeat keeps
        renewing the lease on separate sessions/transactions."""
        import time as _time

        engine, factory = self.make_stack(url)
        try:
            key = f"{engine.dialect.name}:heartbeat:long"
            db = factory()
            bj.enqueue(
                db,
                job_type="HISTORICAL_INGESTION",
                idempotency_key=key,
                payload={"policy": {"lease_seconds": 2}},
            )
            db.close()

            s1 = factory()
            claimed = bj.claim_next(s1, worker_id="worker-A", lease_seconds=2)
            job_id = claimed.id
            s1.close()

            # The worker's heartbeat: independent sessions, ownership-checked
            # renewal every ~0.6s while "execution" runs below.
            stop = threading.Event()
            renewed = {"ok": 0, "rejected": 0}

            def heartbeat():
                while not stop.wait(0.6):
                    s = factory()
                    try:
                        if bj.renew_lease(
                            s, job_id, worker_id="worker-A", lease_seconds=2
                        ):
                            renewed["ok"] += 1
                        else:
                            renewed["rejected"] += 1
                            return
                    finally:
                        s.close()

            hb = threading.Thread(target=heartbeat, daemon=True)
            hb.start()
            try:
                _time.sleep(3.5)  # well beyond the 2s lease
            finally:
                stop.set()
                hb.join(timeout=5)

            assert renewed["ok"] >= 2, f"heartbeat must have renewed: {renewed}"
            assert renewed["rejected"] == 0, f"renewal must never fail here: {renewed}"

            # The STILL-VALID lease lets the original owner complete.
            s2 = factory()
            row = s2.get(BackgroundJob, job_id)
            assert row.status == "RUNNING"
            completed = bj.complete_job(s2, row, worker_id="worker-A")
            s2.close()
            assert completed is True

            s3 = factory()
            final = s3.get(BackgroundJob, job_id)
            final_status = final.status
            final_owner = final.lease_owner
            s3.close()
            assert final_status == "SUCCEEDED"
            assert final_owner is None
        finally:
            _cleanup(engine)
            engine.dispose()

    def run_owner_without_heartbeat_is_locked_out_test(self, url: str) -> None:
        """Crash-recovery counterpart: with NO heartbeat the lease expires
        and even the original owner can neither renew nor complete — the
        row waits (untouched) for the next claim."""
        import time as _time

        engine, factory = self.make_stack(url)
        try:
            key = f"{engine.dialect.name}:heartbeat:norenew"
            db = factory()
            bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key=key)
            db.close()

            s1 = factory()
            claimed = bj.claim_next(s1, worker_id="worker-A", lease_seconds=2)
            job_id = claimed.id
            s1.close()

            _time.sleep(2.3)  # lease expires; nobody renews

            s2 = factory()
            row = s2.get(BackgroundJob, job_id)
            assert (
                bj.renew_lease(s2, job_id, worker_id="worker-A", lease_seconds=2)
                is False
            )
            assert bj.complete_job(s2, row, worker_id="worker-A") is False
            outcome = bj.fail_job(
                s2,
                row,
                bj.JobExecutionError("late failure", retryable=True),
                worker_id="worker-A",
            )
            s2.close()
            assert outcome == bj.FAIL_STALE

            s3 = factory()
            final = s3.get(BackgroundJob, job_id)
            final_status = final.status
            final_owner = final.lease_owner
            final_attempts = final.attempt_count
            s3.close()
            assert final_status == "RUNNING"
            assert final_owner == "worker-A"
            assert final_attempts == 1
        finally:
            _cleanup(engine)
            engine.dispose()

    def run_stale_heartbeat_owner_cannot_touch_replacement_test(self, url: str) -> None:
        """After a takeover, the stale worker's renew/complete/fail are all
        rejected and the replacement attempt stays intact."""
        import time as _time

        engine, factory = self.make_stack(url)
        try:
            key = f"{engine.dialect.name}:heartbeat:switch"
            db = factory()
            bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key=key)
            db.close()

            s1 = factory()
            claimed = bj.claim_next(s1, worker_id="worker-A", lease_seconds=2)
            job_id = claimed.id
            s1.close()

            _time.sleep(2.3)  # A's lease expires (crashed-worker scenario)

            # Worker B reclaims the expired attempt.
            s2 = factory()
            b_job = bj.claim_next(s2, worker_id="worker-B", lease_seconds=60)
            assert b_job.id == job_id
            b_attempts = b_job.attempt_count
            s2.close()
            assert b_attempts == 2

            # Stale A comes back: renewal, completion, failure ALL rejected.
            s3 = factory()
            stale_row = s3.get(BackgroundJob, job_id)
            assert (
                bj.renew_lease(s3, job_id, worker_id="worker-A", lease_seconds=2)
                is False
            )
            assert bj.complete_job(s3, stale_row, worker_id="worker-A") is False
            outcome = bj.fail_job(
                s3,
                stale_row,
                bj.JobExecutionError("stale failure", retryable=True),
                worker_id="worker-A",
            )
            s3.close()
            assert outcome == bj.FAIL_STALE

            s4 = factory()
            final = s4.get(BackgroundJob, job_id)
            final_status = final.status
            final_owner = final.lease_owner
            final_attempts = final.attempt_count
            final_last_error = final.last_error
            s4.close()
            assert final_status == "RUNNING"
            assert final_owner == "worker-B"
            assert final_attempts == 2
            assert final_last_error is None  # stale worker wrote nothing
        finally:
            _cleanup(engine)
            engine.dispose()

    def run_restart_recovery_test(self, url: str) -> None:
        key = f"{engine_key(url)}:crash:1"

        # "Process 1": enqueue, claim, then die with the lease outstanding.
        engine1, factory1 = self.make_stack(url)
        try:
            db = factory1()
            bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key=key)
            # The crash scenario REQUIRES a successful claim: assert it.
            assert bj.claim_next(db, worker_id="w-crashed", lease_seconds=30) is not None
            db.close()
            # Backdate the lease deterministically (the crashed worker will
            # never renew it), then hard-kill the "process".
            db2 = factory1()
            row = db2.scalar(
                select(BackgroundJob).where(BackgroundJob.idempotency_key == key)
            )
            row.lease_expires_at = _utcnow() - timedelta(seconds=1)
            db2.commit()
            db2.close()
        finally:
            engine1.dispose()  # process 1 terminated

        # "Process 2": a brand-new engine/session recovers the orphan.
        engine2, factory2 = self.make_stack(url)
        try:
            session = factory2()
            recovered = bj.claim_next(session, worker_id="w-new")
            # Read attributes while the session is open (instances detach on close).
            recovered_key = recovered.idempotency_key
            recovered_attempts = recovered.attempt_count
            recovered_owner = recovered.lease_owner
            session.close()
            assert recovered_key == key
            assert recovered_attempts == 2  # crash attempt + recovery attempt
            assert recovered_owner == "w-new"
            session = factory2()
            row = session.scalar(
                select(BackgroundJob).where(BackgroundJob.idempotency_key == key)
            )
            assert row.status == "RUNNING"
            assert row.lease_owner == "w-new"
            session.close()
        finally:
            _cleanup(engine2)
            engine2.dispose()


def engine_key(url: str) -> str:
    return "pg" if url.startswith("postgresql") else "crdb"


# ---------------------------------------------------------------------------
# Dedicated queue databases.
#
# The queue-semantics tests create ALL ORM tables via create_all, which
# would pollute the shared rehearsal targets (``rehearsal`` on CockroachDB,
# ``strikenova_test`` on PostgreSQL) and break the migration-rehearsal
# suites' chain-from-empty assumption. Day 47 therefore runs against its
# OWN disposable databases, created from and dropped after the session.
# ---------------------------------------------------------------------------

PG_QUEUE_DB = "strikenova_jobs_queue"
CRDB_QUEUE_DB = "jobs_queue_test"


@pytest.fixture(scope="session")
def pg_queue_url():
    base = _pg_url()
    _create_scratch(base, "postgresql", PG_QUEUE_DB)
    yield _scratch_url(base, PG_QUEUE_DB)
    _drop_scratch(base, "postgresql", PG_QUEUE_DB)


@pytest.fixture(scope="session")
def crdb_queue_url():
    base = _crdb_url()
    _create_scratch(base, "cockroachdb", CRDB_QUEUE_DB)
    yield _scratch_url(base, CRDB_QUEUE_DB)
    _drop_scratch(base, "cockroachdb", CRDB_QUEUE_DB)


class TestStaleWorkerRealDatabase(_RealQueueBase):
    """F1/F10 on real engines: lease-takeover ownership protection under
    genuine concurrent transactions (SQLite cannot prove row-level races)."""

    def _run_stale_worker_test(self, url: str) -> None:
        engine, factory = self.make_stack(url)
        try:
            db = factory()
            bj.enqueue(db, job_type="HISTORICAL_INGESTION", idempotency_key=f"{engine.dialect.name}:stale:1")
            db.close()

            # Worker A claims on engine 1, then its lease "expires".
            e1, f1 = self.make_stack(url)
            s1 = f1()
            claimed = bj.claim_next(s1, worker_id="worker-A", lease_seconds=30)
            job_id = claimed.id
            s1.close()
            e1.dispose()  # worker A's process dies mid-execution

            s_fix = factory()
            row = s_fix.get(BackgroundJob, job_id)
            row.lease_expires_at = _utcnow() - timedelta(seconds=1)
            s_fix.commit()
            s_fix.close()

            # Worker B reclaims on a fresh engine (attempt 2).
            e2, f2 = self.make_stack(url)
            s2 = f2()
            b_job = bj.claim_next(s2, worker_id="worker-B")
            b_job_id = b_job.id
            b_attempts = b_job.attempt_count
            s2.close()
            assert b_job_id == job_id and b_attempts == 2

            # Stale worker A returns on a NEW engine and tries to complete.
            e3, f3 = self.make_stack(url)
            s3 = f3()
            stale_row = s3.get(BackgroundJob, job_id)
            completed = bj.complete_job(s3, stale_row, worker_id="worker-A")
            s3.close()
            e3.dispose()
            assert completed is False

            # B's RUNNING attempt is intact on the shared engine.
            s4 = factory()
            final = s4.get(BackgroundJob, job_id)
            final_status = final.status
            final_owner = final.lease_owner
            final_attempts = final.attempt_count
            s4.close()
            assert final_status == "RUNNING"
            assert final_owner == "worker-B"
            assert final_attempts == 2
            e2.dispose()
        finally:
            _cleanup(engine)
            engine.dispose()

    def test_stale_worker_cannot_complete_after_takeover_postgres(self, pg_queue_url):
        self._run_stale_worker_test(pg_queue_url)

    def test_stale_worker_cannot_complete_after_takeover_cockroachdb(
        self, crdb_queue_url
    ):
        self._run_stale_worker_test(crdb_queue_url)


class TestStatusAggregationRealDatabase(_RealQueueBase):
    """F2: the CLI status aggregation must be valid SQL on PG and CRDB."""

    def _run_status_aggregation(self, url: str) -> None:
        engine, factory = self.make_stack(url)
        try:
            from sqlalchemy import func as _func

            db = factory()
            for i, status in enumerate(
                ["PENDING", "PENDING", "FAILED_RETRYABLE", "SUCCEEDED"]
            ):
                job = BackgroundJob(
                    id=str(uuid.uuid4()),
                    job_type="HISTORICAL_INGESTION",
                    idempotency_key=f"{engine.dialect.name}:agg:{i}",
                    payload="{}",
                    status=status,
                    attempt_count=0,
                    available_at=_utcnow(),
                    created_at=_utcnow(),
                    updated_at=_utcnow(),
                )
                db.add(job)
            db.commit()
            # The exact aggregation the CLI uses (must GROUP BY).
            counts = dict(
                db.execute(
                    select(BackgroundJob.status, _func.count(BackgroundJob.id)).group_by(
                        BackgroundJob.status
                    )
                ).all()
            )
            db.close()
            assert counts["PENDING"] == 2
            assert counts["FAILED_RETRYABLE"] == 1
            assert counts["SUCCEEDED"] == 1
        finally:
            _cleanup(engine)
            engine.dispose()

    def test_status_aggregation_valid_on_postgres(self, pg_queue_url):
        self._run_status_aggregation(pg_queue_url)

    def test_status_aggregation_valid_on_cockroachdb(self, crdb_queue_url):
        self._run_status_aggregation(crdb_queue_url)


class TestPostgresDurableQueue(_RealQueueBase):
    def test_concurrent_claims_are_exactly_once(self, pg_queue_url):
        self.run_concurrent_claim_test(pg_queue_url, workers=8, rounds=4, jobs=12)

    def test_concurrent_duplicate_enqueue_collapses_to_one_row(self, pg_queue_url):
        self.run_enqueue_race_test(pg_queue_url, threads=6)

    def test_worker_crash_is_recovered_after_restart(self, pg_queue_url):
        self.run_restart_recovery_test(pg_queue_url)

    def test_heartbeat_keeps_long_job_claimable_only_by_owner(self, pg_queue_url):
        self.run_heartbeat_long_job_test(pg_queue_url)

    def test_owner_without_heartbeat_is_locked_out_after_expiry(self, pg_queue_url):
        self.run_owner_without_heartbeat_is_locked_out_test(pg_queue_url)

    def test_stale_heartbeat_owner_cannot_touch_replacement(self, pg_queue_url):
        self.run_stale_heartbeat_owner_cannot_touch_replacement_test(pg_queue_url)

    def test_real_orchestrator_boundary_fails_closed_without_credentials(
        self, pg_queue_url
    ):
        """Vertical slice: the WORKER drives the REAL BackfillOrchestrator
        through the application service boundary (never a subprocess).

        Without stored broker credentials the orchestrator fails closed at
        the authentication boundary (zero API calls) and the job lands in
        the inspectable dead-letter state as NON-retryable — the exact
        semantics an unattended worker must have.
        """
        from app.services.backfill_orchestrator import TokenBridge

        if TokenBridge().get_token() is not None:
            pytest.skip(
                "a real Upstox token is stored on this machine; refusing to "
                "exercise the real ingestion boundary in a test"
            )
        url = pg_queue_url
        engine, factory = self.make_stack(url)
        try:
            db = factory()
            bj.enqueue(
                db,
                job_type="HISTORICAL_INGESTION",
                idempotency_key="pg:real-boundary:1",
                payload={"stages": ["contracts"]},
            )
            db.close()
            summary = bj.run_worker(session_factory=factory, once=True)
            assert summary["claimed"] == 1
            assert summary["dead_lettered"] == 1
            db = factory()
            row = db.scalar(
                select(BackgroundJob).where(
                    BackgroundJob.idempotency_key == "pg:real-boundary:1"
                )
            )
            assert row.status == "DEAD_LETTERED"
            assert "non-retryable" in (row.dead_letter_reason or "")
            assert row.last_error  # inspectable failure evidence
            db.close()
        finally:
            _cleanup(engine)
            engine.dispose()


# ---------------------------------------------------------------------------
# Review 4839602740: a coverage-commit flush failure must not bypass
# governance finalization, and must not let a stale worker touch a
# replacement attempt's manifest.
#
# The failure is provoked at the DATABASE rather than with a mock: a
# ``BEFORE UPDATE`` trigger on ``historical_ingestion_runs`` raises SQLSTATE
# 40001 when the coverage UPDATE writes the sentinel window. That is a real
# retryable PostgreSQL transaction failure inside ``Session.commit()``'s
# flush, so the session really does require a rollback — the exact condition
# under which an expired ORM attribute read used to raise
# ``PendingRollbackError`` in ``finally`` before the manifest was terminalized.
# ---------------------------------------------------------------------------

COVERAGE_FAIL_SENTINEL = "1999-12-31"


def _governance_catalog() -> list[dict]:
    """The catalog rows ``authorize_ingestion``/``start_ingestion_run`` read."""
    return [
        {
            "dataset_key": "UPSTOX_OPTION_CANDLES_3MIN",
            "domain": "MARKET_DATA",
            "dataset_tier": "RAW",
            "table_name": "option_candles",
            "pipeline": "backfill_options",
            "completeness_data_type": "option_candles",
            "source": "UPSTOX",
            "source_reference": "test",
            "source_version": "test",
            "entitlement_requirement": "TEST",
            "entitlement_status": "REVIEW_REQUIRED",
            "license_status": "REVIEW_REQUIRED",
            "usage_policy": "INTERNAL_ONLY",
            "redistribution_status": "REVIEW_REQUIRED",
            "retention_policy": "KEEP",
            "raw_immutable": True,
            "recomputable": True,
            "dependencies_json": "[]",
        },
        {
            "dataset_key": "UPSTOX_NIFTY_CANDLES_3MIN",
            "domain": "MARKET_DATA",
            "dataset_tier": "RAW",
            "table_name": "nifty_candles",
            "pipeline": "backfill_nifty",
            "completeness_data_type": "nifty_candles",
            "source": "UPSTOX",
            "source_reference": "test",
            "source_version": "test",
            "entitlement_requirement": "TEST",
            "entitlement_status": "REVIEW_REQUIRED",
            "license_status": "REVIEW_REQUIRED",
            "usage_policy": "INTERNAL_ONLY",
            "redistribution_status": "REVIEW_REQUIRED",
            "retention_policy": "KEEP",
            "raw_immutable": True,
            "recomputable": True,
            "dependencies_json": "[]",
        },
        {
            "dataset_key": "UPSTOX_CONTRACT_SPECS",
            "domain": "MARKET_DATA",
            "dataset_tier": "RAW",
            "table_name": "contract_specs",
            "pipeline": "backfill_contracts",
            "completeness_data_type": "contract_metadata",
            "source": "UPSTOX",
            "source_reference": "test",
            "source_version": "test",
            "entitlement_requirement": "TEST",
            "entitlement_status": "REVIEW_REQUIRED",
            "license_status": "REVIEW_REQUIRED",
            "usage_policy": "INTERNAL_ONLY",
            "redistribution_status": "REVIEW_REQUIRED",
            "retention_policy": "KEEP",
            "raw_immutable": True,
            "recomputable": True,
            "dependencies_json": "[]",
        },
    ]


class TestCoverageFlushFailureRealDatabase(_RealQueueBase):
    def _seed_catalog(self, factory) -> None:
        db = factory()
        try:
            present = set(db.scalars(select(HistoricalDatasetGovernance.dataset_key)))
            for spec in _governance_catalog():
                if spec["dataset_key"] not in present:
                    db.add(HistoricalDatasetGovernance(**spec))
            db.commit()
        finally:
            db.close()

    def _install_coverage_failure_trigger(self, engine) -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE OR REPLACE FUNCTION bj_fail_coverage_update() "
                    "RETURNS trigger LANGUAGE plpgsql AS $fn$ "
                    "BEGIN "
                    "    IF NEW.coverage_end = TG_ARGV[0] THEN "
                    "        RAISE EXCEPTION 'simulated serialization failure on "
                    "coverage update' USING ERRCODE = '40001'; "
                    "    END IF; "
                    "    RETURN NEW; "
                    "END; $fn$"
                )
            )
            conn.execute(
                text(
                    "DROP TRIGGER IF EXISTS bj_fail_coverage_update_trg "
                    "ON historical_ingestion_runs"
                )
            )
            conn.execute(
                text(
                    "CREATE TRIGGER bj_fail_coverage_update_trg "
                    "BEFORE UPDATE ON historical_ingestion_runs "
                    "FOR EACH ROW EXECUTE FUNCTION "
                    f"bj_fail_coverage_update('{COVERAGE_FAIL_SENTINEL}')"
                )
            )

    def _drop_coverage_failure_trigger(self, engine) -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DROP TRIGGER IF EXISTS bj_fail_coverage_update_trg "
                    "ON historical_ingestion_runs"
                )
            )
            conn.execute(
                text("DROP FUNCTION IF EXISTS bj_fail_coverage_update()")
            )

    def _cleanup_all(self, engine) -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM historical_ingestion_runs"))
            conn.execute(text("DELETE FROM background_jobs"))

    def _patch_orchestrator(self, monkeypatch, on_run=None) -> None:
        import app.services.backfill_orchestrator as orch_mod
        import app.services.upstox_client as client_mod

        class _FakeTokenBridge:
            def get_token(self):
                return "fake-token"

        class _FakeClient:
            def __init__(self, token_provider=None):
                self.token_provider = token_provider

        class _FakeResult:
            operation = "backfill_nifty"
            status = "SUCCESS"
            api_calls = 1
            rows_fetched = 1
            rows_inserted = 1
            rows_skipped = 0
            errors: list[str] = []
            # The executed window the orchestrator reports; the sentinel is
            # what the trigger rejects, so the coverage commit fails.
            metadata = {
                "nifty_coverage_start": "2024-01-01",
                "nifty_coverage_end": COVERAGE_FAIL_SENTINEL,
            }

        class _FakeOrchestrator:
            def __init__(self, db, client, *, force=False, rate_limiter=None):
                self.run_id = None
                self.force = force
                self.rate_limiter = rate_limiter

            async def run_all(
                self, *, stages=None, nifty_start_date=None, options_concurrency=None
            ):
                if on_run is not None:
                    on_run()
                return _FakeResult()

        monkeypatch.setattr(orch_mod, "BackfillOrchestrator", _FakeOrchestrator)
        monkeypatch.setattr(orch_mod, "TokenBridge", _FakeTokenBridge)
        monkeypatch.setattr(client_mod, "UpstoxClient", _FakeClient)

    def _enqueue_and_claim(self, factory, key: str, *, worker_id: str, lease_seconds=None):
        db = factory()
        try:
            bj.enqueue(
                db,
                job_type="HISTORICAL_INGESTION",
                idempotency_key=key,
                payload={"stages": ["nifty"]},
            )
            claimed = bj.claim_next(
                db, worker_id=worker_id, lease_seconds=lease_seconds
            )
            assert claimed is not None
            return claimed.id
        finally:
            db.close()

    def _manifest(self, factory, job_id: str):
        db = factory()
        try:
            return db.scalar(
                select(HistoricalIngestionRun)
                .where(HistoricalIngestionRun.background_job_id == job_id)
                .order_by(HistoricalIngestionRun.id)
            )
        finally:
            db.close()

    def test_coverage_commit_failure_terminalizes_manifest_and_preserves_claim(
        self, pg_queue_url, monkeypatch
    ):
        """The exact reported scenario, on a real engine.

        A coverage-commit flush failure must surface as the ORIGINAL database
        error and still leave the manifest terminal on the same exit path,
        without the finalization bookkeeping raising ``PendingRollbackError``
        and without disturbing the worker's live claim.
        """
        from sqlalchemy.exc import DBAPIError

        engine, factory = self.make_stack(pg_queue_url)
        try:
            self._seed_catalog(factory)
            self._install_coverage_failure_trigger(engine)
            job_id = self._enqueue_and_claim(
                factory, "pg:coverage-flush:direct", worker_id="w-coverage"
            )
            self._patch_orchestrator(monkeypatch)

            db = factory()
            try:
                job = db.get(BackgroundJob, job_id)
                with pytest.raises(DBAPIError) as excinfo:
                    bj.execute_historical_ingestion(
                        db, job, worker_id="w-coverage"
                    )
            finally:
                db.close()

            # The original coverage failure propagates unchanged: the
            # finalization must never replace it with its own bookkeeping
            # error (the old code raised PendingRollbackError here).
            assert getattr(excinfo.value.orig, "sqlstate", None) == "40001", (
                excinfo.value
            )
            assert "PendingRollbackError" not in repr(excinfo.value)

            run = self._manifest(factory, job_id)
            assert run is not None
            assert run.status == "FAILED"
            assert run.completed_at is not None
            assert "simulated serialization failure" in (run.error_message or "")
            # The rejected coverage window was rolled back, not persisted as
            # if the run had covered it.
            assert run.coverage_end != COVERAGE_FAIL_SENTINEL

            check = factory()
            try:
                row = check.get(BackgroundJob, job_id)
                assert row.status == "RUNNING"
                assert row.lease_owner == "w-coverage"
                assert row.attempt_count == 1
            finally:
                check.close()
        finally:
            self._drop_coverage_failure_trigger(engine)
            self._cleanup_all(engine)
            engine.dispose()

    def test_coverage_commit_failure_is_retryable_and_the_retry_succeeds(
        self, pg_queue_url, monkeypatch
    ):
        """Retryable failure semantics: the queue reschedules, the failed
        manifest stays terminal, and the retried attempt owns its own
        manifest."""
        engine, factory = self.make_stack(pg_queue_url)
        try:
            self._seed_catalog(factory)
            self._install_coverage_failure_trigger(engine)
            job_id = self._enqueue_and_claim(
                factory, "pg:coverage-flush:retry", worker_id="w-first"
            )
            self._patch_orchestrator(monkeypatch)

            outcome = bj._execute_one(
                session_factory=factory, job_id=job_id, worker_id="w-first"
            )
            assert outcome == "retried"

            check = factory()
            try:
                row = check.get(BackgroundJob, job_id)
                assert row.status == "FAILED_RETRYABLE"
                assert row.lease_owner is None
                assert row.attempt_count == 1
                assert row.available_at > _utcnow()
                assert "serialization" in (row.last_error or "").lower()
            finally:
                check.close()

            failed_run = self._manifest(factory, job_id)
            assert failed_run is not None
            assert failed_run.status == "FAILED"

            # Clear the DB fault and let the rescheduled attempt run.
            self._drop_coverage_failure_trigger(engine)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE background_jobs SET available_at = "
                        "(now() AT TIME ZONE 'UTC') WHERE id = :id"
                    ),
                    {"id": job_id},
                )
            other = factory()
            try:
                claimed = bj.claim_next(other, worker_id="w-second")
                assert claimed is not None and claimed.id == job_id
            finally:
                other.close()

            assert (
                bj._execute_one(
                    session_factory=factory, job_id=job_id, worker_id="w-second"
                )
                == "succeeded"
            )

            final = factory()
            try:
                row = final.get(BackgroundJob, job_id)
                assert row.status == "SUCCEEDED"
                runs = list(
                    final.scalars(
                        select(HistoricalIngestionRun)
                        .where(HistoricalIngestionRun.background_job_id == job_id)
                        .order_by(HistoricalIngestionRun.id)
                    )
                )
                # One manifest per attempt, each with its own terminal state:
                # the retry never rewrote the failed attempt's record.
                assert [run.status for run in runs] == ["FAILED", "SUCCEEDED"]
                assert runs[0].completed_at is not None
                assert runs[1].completed_at is not None
            finally:
                final.close()
        finally:
            self._drop_coverage_failure_trigger(engine)
            self._cleanup_all(engine)
            engine.dispose()

    def test_coverage_commit_failure_after_ownership_loss_only_terminalizes_own_manifest(
        self, pg_queue_url, monkeypatch
    ):
        """A stale worker that hits the same flush failure may only record its
        OWN manifest as failed: the replacement worker's claim is untouched."""
        from sqlalchemy.exc import DBAPIError

        engine, factory = self.make_stack(pg_queue_url)
        try:
            self._seed_catalog(factory)
            self._install_coverage_failure_trigger(engine)
            job_id = self._enqueue_and_claim(
                factory, "pg:coverage-flush:stale", worker_id="w-old"
            )

            def _reclaimed_by_replacement() -> None:
                # The replacement attempt takes the row while the old worker
                # is still executing (its lease is no longer the live claim).
                other = factory()
                try:
                    other.execute(
                        text(
                            "UPDATE background_jobs SET lease_owner = 'w-new', "
                            "lease_expires_at = (now() AT TIME ZONE 'UTC') "
                            "+ interval '15 minutes', "
                            "attempt_count = attempt_count + 1 "
                            "WHERE id = :id"
                        ),
                        {"id": job_id},
                    )
                    other.commit()
                finally:
                    other.close()

            self._patch_orchestrator(monkeypatch, on_run=_reclaimed_by_replacement)

            db = factory()
            try:
                job = db.get(BackgroundJob, job_id)
                with pytest.raises(DBAPIError):
                    bj.execute_historical_ingestion(db, job, worker_id="w-old")
            finally:
                db.close()

            run = self._manifest(factory, job_id)
            assert run is not None
            assert run.status == "FAILED"
            assert "ownership lost" in (run.error_message or "")

            check = factory()
            try:
                row = check.get(BackgroundJob, job_id)
                assert row.status == "RUNNING"
                assert row.lease_owner == "w-new"
                assert row.attempt_count == 2
            finally:
                check.close()
        finally:
            self._drop_coverage_failure_trigger(engine)
            self._cleanup_all(engine)
            engine.dispose()


class TestCockroachDBDurableQueue(_RealQueueBase):
    def test_concurrent_claims_are_exactly_once_under_serializable_contention(
        self, crdb_queue_url
    ):
        self.run_concurrent_claim_test(crdb_queue_url, workers=10, rounds=5, jobs=15)

    def test_concurrent_duplicate_enqueue_collapses_to_one_row(self, crdb_queue_url):
        self.run_enqueue_race_test(crdb_queue_url, threads=6)

    def test_worker_crash_is_recovered_after_restart(self, crdb_queue_url):
        self.run_restart_recovery_test(crdb_queue_url)

    def test_heartbeat_keeps_long_job_claimable_only_by_owner(
        self, crdb_queue_url
    ):
        self.run_heartbeat_long_job_test(crdb_queue_url)

    def test_owner_without_heartbeat_is_locked_out_after_expiry(
        self, crdb_queue_url
    ):
        self.run_owner_without_heartbeat_is_locked_out_test(crdb_queue_url)

    def test_stale_heartbeat_owner_cannot_touch_replacement(
        self, crdb_queue_url
    ):
        self.run_stale_heartbeat_owner_cannot_touch_replacement_test(
            crdb_queue_url
        )


# ---------------------------------------------------------------------------
# CodeRabbit Minor on a real engine: SUCCESS-transition serialization retry.
# ---------------------------------------------------------------------------


class TestCompletionSerializationRetryReal(_RealQueueBase):
    def _run_completion_retry(self, url: str) -> None:
        import time as _time

        from sqlalchemy.exc import OperationalError

        from app.utils.retry import retry_on_serialization

        engine, factory = self.make_stack(url)
        try:
            key = f"{engine.dialect.name}:complete:retry"
            db = factory()
            bj.enqueue(
                db,
                job_type="HISTORICAL_INGESTION",
                idempotency_key=key,
                payload={"policy": {"lease_seconds": 2}},
            )
            db.close()

            s1 = factory()
            claimed = bj.claim_next(s1, worker_id="worker-A", lease_seconds=2)
            job_id = claimed.id
            s1.close()

            # "Execution" outlives the 2s lease; a heartbeat on separate
            # sessions (exactly what the worker does) keeps the lease valid.
            stop = threading.Event()
            renewed = {"ok": 0}

            def heartbeat():
                while not stop.wait(0.5):
                    s = factory()
                    try:
                        if bj.renew_lease(
                            s, job_id, worker_id="worker-A", lease_seconds=2
                        ):
                            renewed["ok"] += 1
                        else:
                            return
                    finally:
                        s.close()

            hb = threading.Thread(target=heartbeat, daemon=True)
            hb.start()
            try:
                _time.sleep(3.0)
            finally:
                stop.set()
                hb.join(timeout=5)
            assert renewed["ok"] >= 2, renewed

            # A 40001 hits the FIRST completion attempt; the repository's
            # serialization retry re-runs the idempotent state transition on
            # a fresh session and it lands. Only the transition retries —
            # never the (already finished) execution work.
            calls = {"n": 0}
            real_complete = bj.complete_job

            def flaky_complete(session, job, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    orig = Exception("restart transaction")
                    orig.sqlstate = "40001"
                    raise OperationalError(
                        "UPDATE background_jobs ...", {}, orig
                    )
                return real_complete(session, job, **kwargs)

            def _complete_transition(session):
                fresh = session.get(BackgroundJob, job_id)
                assert fresh is not None
                return flaky_complete(session, fresh, worker_id="worker-A")

            owned = retry_on_serialization(_complete_transition, factory)
            assert owned is True
            assert calls["n"] == 2

            s3 = factory()
            final = s3.get(BackgroundJob, job_id)
            final_status = final.status
            s3.close()
            assert final_status == "SUCCEEDED"
        finally:
            _cleanup(engine)
            engine.dispose()

    def test_completion_serialization_retry_cockroachdb(self, crdb_queue_url):
        self._run_completion_retry(crdb_queue_url)


# ---------------------------------------------------------------------------
# Alembic migration chain (authoritative schema path) on scratch databases
# ---------------------------------------------------------------------------


def _scratch_url(url: str, scratch_db: str) -> str:
    """Point a database URL at a different database (keep host/auth/query)."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    # urlunsplit adds the '?' itself; do not prepend one manually.
    return urlunsplit((parts.scheme, parts.netloc, f"/{scratch_db}", parts.query, ""))


def _bootstrap_db(dialect: str) -> str:
    """Maintenance database used to create/drop scratch databases."""
    return "postgres" if dialect == "postgresql" else "defaultdb"


# Strict SQL identifier whitelist: letters/digits/underscores only, must not
# start with a digit, bounded length (PostgreSQL/CRDB limit is 63). Every
# name interpolated into CREATE/DROP DATABASE DDL MUST pass this first —
# database identifiers cannot be bind parameters, so validation + quoting
# is the safety boundary (test-only infrastructure, but explicitly safe).
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _validate_identifier(name: str) -> str:
    if not _SAFE_IDENTIFIER.match(name):
        raise ValueError(
            f"unsafe database identifier rejected: {name!r} "
            "(must match [A-Za-z_][A-Za-z0-9_]{0,62})"
        )
    return name


def _create_scratch(url: str, dialect: str, scratch_db: str) -> None:
    """Recreate the scratch database so the chain starts from truly empty."""
    _validate_identifier(scratch_db)
    bootstrap = _scratch_url(url, _bootstrap_db(dialect))
    engine = create_engine(bootstrap, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_db}"'))
            conn.execute(text(f'CREATE DATABASE "{scratch_db}"'))
    finally:
        engine.dispose()


def _drop_scratch(url: str, dialect: str, scratch_db: str) -> None:
    _validate_identifier(scratch_db)
    bootstrap = _scratch_url(url, _bootstrap_db(dialect))
    engine = create_engine(bootstrap, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_db}"'))
    finally:
        engine.dispose()


@pytest.mark.skipif(
    not os.getenv("ISSUE145_PG_ADMIN_URL"),
    reason=(
        "ISSUE145_PG_ADMIN_URL must point at a disposable PostgreSQL 16.16 "
        "server so the ADR-017 migration lease can be provisioned"
    ),
)
def test_alembic_chain_creates_working_background_jobs():
    """The authoritative schema path, on a disposable LEASED database.

    CodeRabbit #4799888626: this test used to create an empty database by hand
    and call ``command.upgrade(cfg, "head")`` directly. ``alembic/env.py``
    refuses a PostgreSQL connection that did not arrive through the ADR-017
    lease, so the guard rejected the call before any schema assertion ran.

    The schema is now built the only supported way:
    ``tests/issue145_pg_support`` provisions a disposable database in
    **Topology A** (ADR §8.3) — no separate owner role, so the migration
    identity owns the database and the objects it creates — plus a separate
    runtime login, and applies the full chain through
    ``python -m app.migrate upgrade head`` under the lease.

    The queue is then exercised as the RUNTIME identity — the identity a
    worker uses in production — so this also proves the migrated table is
    actually usable inside the runtime grant boundary, and that the runtime
    identity still cannot create schema objects of its own. CockroachDB is not
    parametrized here: it is a retired migration target (ADR-019) and the
    guarded path refuses it by name.
    """
    from tests import issue145_pg_support as support

    prov = support.provision_schema_ready(topology=support.TOPOLOGY_A)
    engine = create_engine(normalize_database_url(prov.app_url), pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'background_jobs'"
                    )
                )
            }
        expected = {
            "id",
            "job_type",
            "idempotency_key",
            "payload",
            "user_scope",
            "status",
            "attempt_count",
            "available_at",
            "lease_owner",
            "lease_expires_at",
            "started_at",
            "completed_at",
            "last_error",
            "dead_letter_reason",
            "created_at",
            "updated_at",
        }
        missing = expected - columns
        assert not missing, f"migration is missing columns: {sorted(missing)}"

        # The service works against the MIGRATED schema (no create_all here).
        factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
        db = factory()
        job, created = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key="mig:runtime:1",
        )
        assert created is True
        claimed = bj.claim_next(db, worker_id="migration-check")
        assert claimed is not None
        assert bj.complete_job(db, claimed, worker_id="migration-check") is True
        db.close()

        # The idempotency unique constraint is REAL on this engine.
        db = factory()
        duplicate = BackgroundJob(
            id=str(uuid.uuid4()),
            job_type="HISTORICAL_INGESTION",
            idempotency_key="mig:runtime:1",
            payload="{}",
            status="PENDING",
            attempt_count=0,
            available_at=_utcnow(),
            created_at=_utcnow(),
            updated_at=_utcnow(),
        )
        db.add(duplicate)
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            db.commit()
        db.close()

        # Negative path: the runtime identity that just used the migrated
        # table must NOT be able to create schema objects. A fixture that ran
        # this test as a superuser would hide exactly that boundary, so the
        # refusal is asserted here rather than assumed.
        from sqlalchemy.exc import ProgrammingError

        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(ProgrammingError) as denied:
                conn.execute(text("CREATE TABLE runtime_must_not_migrate (id int)"))
            trans.rollback()
        assert denied.value.orig.sqlstate == "42501", denied.value
    finally:
        engine.dispose()
        # The harness drops the disposable database and every role it created,
        # so nothing survives this test (successful or failed).
        support.drop(prov)
