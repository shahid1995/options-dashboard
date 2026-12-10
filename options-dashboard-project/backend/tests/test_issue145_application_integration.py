"""Issue #145 — ADR-017/018 application integration tests (PostgreSQL 16.16).

These tests run the REAL application path: ``app.db.init_db``, the guarded
``app.migrate`` CLI, ``alembic/env.py`` on a caller-supplied protected
connection, the startup backfill under the migration identity, and the
bootstrap/barrier/protocol lifecycle. They require a disposable PostgreSQL
16.16 server:

    ISSUE145_PG_ADMIN_URL=postgresql://postgres@127.0.0.1:5432/postgres

Every test provisions its own database and its own uniquely named
owner/migrator/application roles, so runs never collide and no real database
is touched. Without the environment variable the module is skipped.
"""

from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import re
import subprocess
import sys
import textwrap
import time
import traceback

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from app import _migration_lease as lease_mod
from app import db as db_module
from app._migration_lease import (
    EXPECTED_PROTOCOL_VERSION,
    LeaseError,
    MigrationLease,
    bootstrap_lease,
    read_protocol_info,
)
from app.config import settings
from tests import issue145_pg_support as support

pytestmark = pytest.mark.skipif(
    support.admin_url() is None,
    reason=f"{support.ADMIN_ENV} is not configured (disposable PostgreSQL 16.16)",
)

logger = logging.getLogger("issue145.integration")


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _apply_settings(monkeypatch, prov: support.Provisioned) -> None:
    from sqlalchemy import create_engine

    # init_db() consults the runtime engine only for its dialect; give it the
    # real PostgreSQL runtime identity instead of the hermetic SQLite engine.
    monkeypatch.setattr(
        db_module,
        "engine",
        create_engine(db_module.normalize_database_url(prov.app_url)),
    )
    monkeypatch.setattr(settings, "DATABASE_URL", prov.app_url)
    monkeypatch.setattr(settings, "STRIKENOVA_MIGRATION_DATABASE_URL", prov.migrator_url)
    monkeypatch.setattr(settings, "STRIKENOVA_OWNER_ROLE", prov.owner_role)
    monkeypatch.setattr(settings, "STRIKENOVA_MIGRATOR_ROLE", prov.migrator_role)
    monkeypatch.setattr(settings, "STRIKENOVA_RUNTIME_ROLE", prov.app_role)
    monkeypatch.setattr(settings, "MIGRATION_LEASE_TTL_SECONDS", 300.0)
    monkeypatch.setattr(settings, "MIGRATION_LEASE_WAIT_SECONDS", 180.0)
    monkeypatch.setattr(settings, "MIGRATION_LEASE_LOCK_TIMEOUT_MS", 5000)


@pytest.fixture
def pg(monkeypatch):
    prov = support.provision()
    _apply_settings(monkeypatch, prov)
    try:
        yield prov
    finally:
        support.drop(prov)


@pytest.fixture
def pg_topology_a(monkeypatch):
    """Topology A: the migrator owns what Alembic creates (ADR §8.3).

    Independently provisioned: no owner role exists at all, no membership row
    is created, and the runtime default privileges are attached to the role
    that actually creates the objects (the migrator). Blanking the setting in
    a Topology B fixture would not demonstrate this contract.
    """
    prov = support.provision(topology=support.TOPOLOGY_A)
    _apply_settings(monkeypatch, prov)
    if settings.STRIKENOVA_OWNER_ROLE:
        raise AssertionError("Topology A must not configure an owner role")
    try:
        yield prov
    finally:
        support.drop(prov)


@pytest.fixture
def pg_ready(pg, monkeypatch):
    """A bootstrapped database whose Alembic chain has run under the lease."""
    _bootstrap(pg)
    db_module._run_alembic_migrations()
    support.grant_backfill_privileges(pg)
    return pg


@pytest.fixture
def pg_ready_a(pg_topology_a):
    """Topology A after the guarded chain, without the Topology B grants.

    The §8.3 Topology A restrictions are applied by the guarded migration
    itself, so nothing here may re-grant anything: the fixture is the exact
    privilege state the production startup leaves behind for the backfill.
    """
    _bootstrap(pg_topology_a)
    db_module._run_alembic_migrations()
    return pg_topology_a


def _engine(prov: support.Provisioned):
    return db_module._migration_engine()


def _bootstrap(prov: support.Provisioned, **kwargs):
    engine = _engine(prov)
    try:
        return bootstrap_lease(engine, **kwargs)
    finally:
        engine.dispose()


def _info(prov: support.Provisioned):
    engine = _engine(prov)
    try:
        return read_protocol_info(engine)
    finally:
        engine.dispose()


def run_python(prov: support.Provisioned, code: str, *, timeout: int = 240, **env):
    overrides = {"STRIKENOVA_OWNER_ROLE": settings.STRIKENOVA_OWNER_ROLE}
    overrides.update(env)
    full_env = prov.env(**overrides)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.getcwd(),
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_module(prov: support.Provisioned, args: list[str], *, timeout: int = 240, **env):
    overrides = {"STRIKENOVA_OWNER_ROLE": settings.STRIKENOVA_OWNER_ROLE}
    overrides.update(env)
    full_env = prov.env(**overrides)
    full_env["PYTHONPATH"] = os.getcwd()
    return subprocess.run(
        [sys.executable, "-m", *args],
        cwd=os.getcwd(),
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _admin(prov: support.Provisioned, autocommit: bool = True):
    return psycopg.connect(prov.admin_database_url, autocommit=autocommit)


def _exposure_counts(prov: support.Provisioned) -> dict[str, int]:
    with psycopg.connect(prov.migrator_url) as conn:
        rows = conn.execute(
            "SELECT user_id, count(*) FROM public.strategy_leg_exposures GROUP BY 1"
        ).fetchall()
    return {user: int(count) for user, count in rows}


def _lease_row(prov: support.Provisioned):
    with psycopg.connect(prov.migrator_url) as conn:
        return conn.execute(
            "SELECT owner_token_hash IS NULL AS unowned, generation, protocol_version, "
            "expires_at FROM migration_internal.migration_lease"
        ).fetchone()


def _assert_sqlstate(exc: pytest.ExceptionInfo, state: str) -> None:
    if not isinstance(exc.value, LeaseError):
        raise AssertionError(f"expected LeaseError, got {type(exc.value)!r}")
    if exc.value.sqlstate != state:
        raise AssertionError(f"expected SQLSTATE {state}, got {exc.value.sqlstate}: {exc.value}")


def _psycopg_sqlstate(exc) -> str | None:
    return getattr(exc, "sqlstate", None)


# ---------------------------------------------------------------------------
# Migration CLI and guarded DDL
# ---------------------------------------------------------------------------


def test_cli_upgrade_head_runs_guarded(pg):
    _bootstrap(pg)
    result = run_module(pg, ["app.migrate", "upgrade", "head"])
    if result.returncode != 0:
        raise AssertionError(f"guarded upgrade failed: {result.stderr[-3000:]}")
    # The success line is deliberately path-neutral (the SQLite path has no
    # distributed lease), so it proves nothing about leasing. The lease's use is
    # proved below from database state: the row is released, generation 1 and
    # protocol 1.
    if "migration upgrade head: OK" not in result.stdout:
        raise AssertionError(f"unexpected CLI output: {result.stdout}")
    if "lease acquired" in result.stdout:
        raise AssertionError(
            "the SQLite-safe success line must not claim a distributed lease"
        )
    with psycopg.connect(pg.admin_database_url) as conn:
        revision = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    if revision is None:
        raise AssertionError("alembic_version was not created")
    unowned, generation, protocol, _ = _lease_row(pg)
    if not unowned or generation != 1 or protocol != 1:
        raise AssertionError(
            f"lease row after upgrade was unowned={unowned} generation={generation} "
            f"protocol={protocol}"
        )


def test_bare_alembic_upgrade_fails_closed(pg_ready):
    result = run_module(pg_ready, ["alembic", "upgrade", "head"])
    if result.returncode == 0:
        raise AssertionError("bare 'alembic upgrade head' must fail closed on PostgreSQL")
    combined = result.stdout + result.stderr
    if "refusing to run Alembic against PostgreSQL" not in combined:
        raise AssertionError(f"wrong refusal: {combined[-2000:]}")


def test_missing_and_equal_migration_identity_fail_closed(pg, monkeypatch):
    _bootstrap(pg)
    monkeypatch.setattr(settings, "STRIKENOVA_MIGRATION_DATABASE_URL", None)
    with pytest.raises(LeaseError) as exc:
        db_module._run_alembic_migrations()
    _assert_sqlstate(exc, "45004")

    monkeypatch.setattr(settings, "STRIKENOVA_MIGRATION_DATABASE_URL", pg.app_url)
    with pytest.raises(LeaseError) as exc:
        db_module._run_alembic_migrations()
    _assert_sqlstate(exc, "45004")


def test_lease_and_ddl_share_one_physical_connection(pg, monkeypatch):
    _bootstrap(pg)
    pids: set[int] = set()
    original = MigrationLease.enter

    def recording_enter(self, conn):
        pids.add(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar())
        return original(self, conn)

    monkeypatch.setattr(MigrationLease, "enter", recording_enter)

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", pg.migrator_url)
    db_module._run_guarded_migrations(cfg, command, logger)
    ddl_pid = cfg.attributes.get("migration_connection_pid")
    if ddl_pid is None:
        raise AssertionError("env.py did not record the migration connection pid")
    if pids != {ddl_pid}:
        raise AssertionError(
            f"lease enters ran on {pids}, DDL ran on {ddl_pid}: not one connection"
        )


# ---------------------------------------------------------------------------
# Concurrent startup and the protected per-user backfill
# ---------------------------------------------------------------------------


def _concurrent_startups(pg) -> None:
    worker = "from app.db import init_db; init_db()"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker],
            cwd=os.getcwd(),
            env=pg.env(STRIKENOVA_OWNER_ROLE=settings.STRIKENOVA_OWNER_ROLE),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    results = [proc.communicate(timeout=300) for proc in procs]
    for proc, (stdout, stderr) in zip(procs, results):
        if proc.returncode != 0:
            raise AssertionError(
                f"startup worker failed rc={proc.returncode}: {(stdout + stderr)[-3000:]}"
            )
        if "23505" in stdout + stderr:
            raise AssertionError("startup workers reported SQLSTATE 23505 (duplicate key)")


def test_two_concurrent_startups_serialize_and_backfill_exactly_once(pg_topology_a):
    pg = pg_topology_a
    _bootstrap(pg)

    # 1. Two simultaneous cold starts race the whole Alembic chain.
    _concurrent_startups(pg)
    with psycopg.connect(pg.admin_database_url) as conn:
        heads = conn.execute("SELECT count(*) FROM alembic_version").fetchone()[0]
        tables = conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public'").fetchone()[0]
    if heads != 1:
        raise AssertionError(f"expected exactly one alembic_version row, got {heads}")
    if tables < 50:
        raise AssertionError(f"the chain did not create the schema ({tables} tables)")
    unowned, generation, _, _ = _lease_row(pg)
    if not unowned or generation != 2:
        raise AssertionError(
            f"lease after two cold starts: unowned={unowned} generation={generation}"
        )

    # 2. Legacy data exists; two more concurrent startups (Alembic already at
    #    head) must serialize the protected backfill and never duplicate rows.
    with psycopg.connect(pg.admin_database_url) as conn:
        owner = conn.execute(
            "SELECT c.relowner::regrole::text FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relname='positions'"
        ).fetchone()[0]
        memberships = conn.execute(
            "SELECT count(*) FROM pg_auth_members WHERE member = "
            "(SELECT oid FROM pg_roles WHERE rolname = %s)",
            (pg.migrator_role,),
        ).fetchone()[0]
        owner_roles = conn.execute(
            "SELECT count(*) FROM pg_roles WHERE rolname = %s",
            (pg.owner_role or "__topology_a_has_no_owner__",),
        ).fetchone()[0]
    if owner != pg.migrator_role:
        raise AssertionError(f"Topology A expected migrator ownership, got {owner}")
    if memberships != 0:
        raise AssertionError(
            f"Topology A must have no role membership, found {memberships}"
        )
    if owner_roles != 0:
        raise AssertionError("Topology A must not create a separate owner role")
    support.seed_legacy_users(pg.admin_database_url, users=3)
    _concurrent_startups(pg)
    counts = _exposure_counts(pg)
    if counts != {f"issue145-user-{u}": 1 for u in (1, 2, 3)}:
        raise AssertionError(f"unexpected exposure ledger after concurrent start: {counts}")
    unowned, generation, _, _ = _lease_row(pg)
    if not unowned or generation != 4:
        raise AssertionError(
            f"lease after four acquisitions: unowned={unowned} generation={generation}"
        )

    # 3. A later startup with Alembic at head still performs the protected
    #    backfill for newly legacy data and creates no duplicates.
    support.seed_legacy_users(pg.admin_database_url, users=1, start_user=4)
    result = run_python(pg, "from app.db import init_db; init_db()")
    if result.returncode != 0:
        raise AssertionError(f"second startup failed: {result.stderr[-2000:]}")
    counts = _exposure_counts(pg)
    if counts != {f"issue145-user-{u}": 1 for u in (1, 2, 3, 4)}:
        raise AssertionError(f"backfill at head was not idempotent/exact: {counts}")


def _guard_lock_granted(observer, backend_pid: int) -> bool:
    """True only when *backend_pid* holds the exact migration-guard lock.

    PostgreSQL stores the one-bigint advisory-lock form in ``pg_locks`` as
    ``classid`` = the high 32 bits, ``objid`` = the low 32 bits (both unsigned)
    and ``objsubid = 1``; the two-integer form uses ``objsubid = 2``. Counting
    every granted advisory lock of a backend (the earlier probe) accepts any
    unrelated advisory lock as evidence, so the components are derived from the
    very expression the lease uses (``lease_mod.GUARD_SQL``) and compared
    exactly.
    """
    key = observer.execute(f"SELECT {lease_mod.GUARD_SQL}").fetchone()[0]
    classid = (key >> 32) & 0xFFFFFFFF
    objid = key & 0xFFFFFFFF
    row = observer.execute(
        "SELECT count(*) FROM pg_locks "
        " WHERE pid = %s AND locktype = 'advisory' AND objsubid = 1 "
        "   AND granted "
        "   AND classid::bigint = %s AND objid::bigint = %s",
        (backend_pid, classid, objid),
    ).fetchone()
    return bool(row and row[0])


def _observe_lease_lock(
    prov: support.Provisioned, backend_pid: int | None = None
) -> tuple[bool, bool, bool]:
    """Prove from a second session that the lease row lock is really held.

    A relation-OID entry in ``pg_locks`` is only the ACCESS SHARE lock taken by
    the observing SELECT itself, so it cannot show row-level locking. Asking an
    independent session for the same row with ``FOR UPDATE NOWAIT`` can: the
    lock is held by the protected transaction exactly when that attempt is
    refused with ``lock_not_available`` (SQLSTATE 55P03). The advisory migration
    guard is probed the same way, with ``pg_try_advisory_xact_lock``, and when
    ``backend_pid`` is given the guard lock must also be listed as granted for
    *that* backend under the exact guard key, so the lock is proven to belong to
    the session under test rather than to some other activity in the database.
    """
    with psycopg.connect(prov.migrator_url) as observer:
        owned_row = observer.execute(
            "SELECT owner_token_hash IS NOT NULL "
            "  FROM migration_internal.migration_lease "
            " WHERE lease_name = 'migration-lease'"
        ).fetchone()
        guard_row = observer.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended("
            "'strikenova:migration_internal:migration_guard', 0))"
        ).fetchone()
        guard_owner = None
        if backend_pid is not None:
            guard_owner = _guard_lock_granted(observer, backend_pid)
        observer.rollback()
        row_locked = False
        try:
            observer.execute(
                "SELECT 1 FROM migration_internal.migration_lease "
                " WHERE lease_name = 'migration-lease' FOR UPDATE NOWAIT"
            ).fetchone()
        except psycopg.errors.LockNotAvailable:
            row_locked = True
        observer.rollback()
    owned = bool(owned_row and owned_row[0])
    guard_locked = not bool(guard_row and guard_row[0])
    if backend_pid is not None and not guard_owner:
        # The guard is held, but not by the connection running this step under
        # the exact migration-guard key.
        guard_locked = False
    return (owned, row_locked, guard_locked)


class _StatementTrace:
    """SQL statement buckets keyed by the physical connection that ran them.

    SQLAlchemy fires ``begin``/``commit``/``rollback`` for the connection whose
    DBAPI transaction opens or ends, and ``before_cursor_execute`` for the
    connection executing the statement, so keying buckets by the DBAPI
    connection keeps two interleaved transactions apart: a statement from
    another physical connection has no bucket to land in. A pooled connection
    that begins another transaction starts a fresh bucket and therefore cannot
    inherit a previous transaction's statements. The callbacks issue no SQL, so
    they cannot reorder what they observe.

    ``commit`` and ``rollback`` are recorded as distinct outcomes. Both end the
    DBAPI transaction, but only a commit persists the statements in the bucket,
    so a trace that could not tell them apart would accept a rolled-back
    backfill that startup reported as successful.
    """

    def __init__(self) -> None:
        self.transactions: list[dict] = []
        self._active: dict[int, dict] = {}

    @staticmethod
    def _dbapi(conn):  # noqa: ANN001 - SQLAlchemy event argument
        return conn.connection.dbapi_connection

    def _opened(self, conn):  # noqa: ANN001 - SQLAlchemy event argument
        dbapi = self._dbapi(conn)
        bucket = {
            "connection": id(dbapi),
            # Holding the connection keeps its id from being reused by a later
            # object, so an association can never be silently reassigned.
            "connection_ref": dbapi,
            "statements": [],
            # One of ``"commit"``/``"rollback"`` once the transaction ends.
            "ended": None,
        }
        self.transactions.append(bucket)
        self._active[bucket["connection"]] = bucket

    def _ended(self, conn, outcome: str) -> None:  # noqa: ANN001 - event argument
        bucket = self._active.pop(id(self._dbapi(conn)), None)
        if bucket is not None:
            bucket["ended"] = outcome

    def _committed(self, conn):  # noqa: ANN001 - SQLAlchemy event argument
        self._ended(conn, "commit")

    def _rolled_back(self, conn):  # noqa: ANN001 - SQLAlchemy event argument
        self._ended(conn, "rollback")

    def _executed(
        self, conn, cursor, statement, parameters, context, executemany
    ):  # noqa: ANN001 - SQLAlchemy event arguments
        dbapi = self._dbapi(conn)
        key = id(dbapi)
        bucket = self._active.get(key)
        if bucket is None:
            bucket = {
                "connection": key,
                "connection_ref": dbapi,
                "statements": [],
                "ended": None,
            }
            self.transactions.append(bucket)
            self._active[key] = bucket
        bucket["statements"].append(
            {"sql": statement, "connection": key, "parameters": parameters}
        )

    def raw(self, conn, statement: str) -> None:  # noqa: ANN001 - connection
        """Record SQL executed on the DBAPI cursor, which SQLAlchemy cannot see.

        ``_exec_sql`` sends statements through ``conn.connection.cursor()``, so
        ``before_cursor_execute`` never fires for them. Without this recorder a
        raw ``SET``/``SAVEPOINT``/DDL statement could run before
        ``MigrationLease.enter`` and the trace would never have seen it, so the
        ordering contract below would be proven over an incomplete statement
        list. The SQL text is recorded, the parameters never are: they can hold
        the owner token.
        """
        dbapi = self._dbapi(conn)
        key = id(dbapi)
        bucket = self._active.get(key)
        if bucket is None:
            bucket = {
                "connection": key,
                "connection_ref": dbapi,
                "statements": [],
                "ended": None,
            }
            self.transactions.append(bucket)
            self._active[key] = bucket
        bucket["statements"].append(
            {"sql": statement, "connection": key, "parameters": None}
        )

    def instrument(self, engine_) -> None:  # noqa: ANN001 - SQLAlchemy engine
        from sqlalchemy import event

        event.listen(engine_, "begin", self._opened)
        event.listen(engine_, "before_cursor_execute", self._executed)
        event.listen(engine_, "commit", self._committed)
        event.listen(engine_, "rollback", self._rolled_back)


def _describe(statement: dict) -> dict:
    """A statement summary that is safe to print in an assertion message.

    ``lease_enter_v1`` binds the raw owner token, so a statement's parameter
    dictionary is a credential and must never reach pytest output, a CI log or
    an uploaded artifact. Statement identity, order and the connection id stay,
    because those are what makes a failing trace diagnosable.
    """
    return {"sql": statement["sql"], "connection": statement["connection"]}


def _assert_lease_enter_is_first_statement(
    transactions: list[dict], *, users: list[str]
) -> None:
    """Prove MigrationLease.enter() is the first SQL of every protected transaction.

    ``transactions`` holds one bucket per DBAPI-level transaction on the
    connections the trace observed, in execution order, each with the
    statements (and the connection that ran them) inside it. A transaction that
    enters the lease must open with that entry: any statement executed before
    it - including an unrelated SELECT that a wrapper might add - would sit at
    index 0 and fail here. Every bucket is also required to be single-
    connection, so a statement from another physical connection can never be
    credited to this transaction.

    The second ``lease_enter_v1`` must be the last captured SQL statement in
    the transaction before commit - no diagnostic or wrapper SQL may follow it -
    and the transaction must end with a commit: a bucket that ended in a
    rollback has persisted nothing, however correct its statement order looked.

    Failure messages never include a statement's parameters (see
    :func:`_describe`): the lease token is bound there.
    """
    lease_transactions = [
        tx
        for tx in transactions
        if any("lease_enter_v1" in statement["sql"] for statement in tx["statements"])
    ]
    # One DDL transaction (its enter pair) plus one transaction per user.
    if len(lease_transactions) != 1 + len(users):
        raise AssertionError(
            "expected the DDL transaction and one transaction per user to enter "
            f"the lease, got {len(lease_transactions)}: "
            f"{[[_describe(s) for s in tx['statements'][:2]] for tx in lease_transactions]}"
        )
    traced_users: list[str] = []
    for index, tx in enumerate(lease_transactions):
        statements = tx["statements"]
        connections = {statement["connection"] for statement in statements}
        if connections != {tx["connection"]}:
            raise AssertionError(
                "statements from another physical connection were attributed to "
                f"this transaction: {connections} vs {tx['connection']}"
            )
        enters = [
            position
            for position, statement in enumerate(statements)
            if "lease_enter_v1" in statement["sql"]
        ]
        if enters[0] != 0:
            raise AssertionError(
                "a protected transaction executed SQL before "
                f"MigrationLease.enter(): {statements[0]['sql']!r}"
            )
        if len(enters) != 2:
            raise AssertionError(
                "every protected transaction must enter the lease at its start "
                f"and again before commit, got {len(enters)} entries: "
                f"{[s['sql'][:60] for s in statements]}"
            )
        # The second lease_enter_v1 must be the last SQL statement in the transaction
        second_enter_pos = enters[1]
        if second_enter_pos != len(statements) - 1:
            raise AssertionError(
                f"the second MigrationLease.enter() must be the last SQL "
                f"statement in the transaction before commit, got position {second_enter_pos} "
                f"of {len(statements) - 1} possible, last statement: {statements[second_enter_pos + 1 if second_enter_pos + 1 < len(statements) else second_enter_pos]['sql']!r}"
            )
        between = statements[enters[0] + 1 : enters[1]]
        if not between:
            raise AssertionError(
                "nothing ran between the two lease entries, so the pre-commit "
                f"entry is not protecting completed work: {[s['sql'][:60] for s in statements]}"
            )
        if index == 0:
            # The first protected transaction is the guarded migration/DDL one.
            if tx.get("ended") != "commit":
                raise AssertionError(
                    "the guarded DDL transaction ended with "
                    f"{tx.get('ended')!r} instead of a commit"
                )
            continue
        # Parameters stay internal: they carry the lease token. Only their text
        # is compared, never rendered into an error.
        rendered = " ".join(
            f"{statement['sql']} {statement['parameters']!r}" for statement in between
        )
        owners = [user for user in users if user in rendered]
        if len(owners) != 1:
            raise AssertionError(
                "the backfill between the two lease entries is not attributable "
                f"to exactly one user: {owners} in "
                f"{' '.join(s['sql'] for s in between)[:400]}"
            )
        if not any(
            "strategy_leg_exposures" in statement["sql"] for statement in between
        ):
            raise AssertionError(
                f"{owners[0]}: the completed backfill does not sit between the two "
                "lease entries"
            )
        traced_users.append(owners[0])
        if tx.get("ended") != "commit":
            raise AssertionError(
                f"{owners[0]}: the protected backfill transaction ended with "
                f"{tx.get('ended')!r} instead of a commit, so its rows were "
                "rolled back even though startup returned successfully"
            )
    if sorted(traced_users) != sorted(users) or len(set(traced_users)) != len(users):
        raise AssertionError(
            f"expected one protected transaction per user {users}, got {traced_users}"
        )


def _assert_protected_backfill_trace(
    events: list[dict], *, migrator_role: str, users: list[str]
) -> None:
    """Prove the ADR §7.2–§7.3 order from one ordered event trace.

    The trace must read exactly: the DDL transaction's two lease entries, then
    one ``enter`` → ``backfill`` → ``enter`` triple per user. Grouping is by
    *position*, never by transaction id, so moving an entry across a backfill
    (or starting a user transaction with backfill work) changes the sequence
    and fails here even when every recorded id would still agree.
    """
    labels = [event["event"] for event in events]
    ddl, per_user = events[:2], events[2:]
    if [event["event"] for event in ddl] != ["enter", "enter"]:
        raise AssertionError(
            f"the DDL transaction must open with its two lease entries: {labels}"
        )
    if len(per_user) % 3:
        raise AssertionError(
            f"every user must contribute one enter/backfill/enter triple: {labels}"
        )
    triples = [per_user[index : index + 3] for index in range(0, len(per_user), 3)]
    expected = ["enter", "enter"] + ["enter", "backfill", "enter"] * len(triples)
    if labels != expected:
        raise AssertionError(
            f"the protected order is not enter -> backfill -> pre-commit enter: {labels}"
        )
    if len(triples) != len(users):
        raise AssertionError(
            f"expected {len(users)} protected user transactions, got {len(triples)}"
        )

    ddl_txids = {event["txid"] for event in ddl}
    if len(ddl_txids) != 1:
        raise AssertionError(f"the DDL enter pair spans transactions: {ddl_txids}")
    traced_users: list[str] = []
    per_user_txids: set[int] = set()
    for triple in triples:
        user = triple[1]["user"]
        traced_users.append(user)
        txids = {event["txid"] for event in triple}
        if len(txids) != 1:
            raise AssertionError(
                f"{user}: both entries and the backfill must share one "
                f"transaction, got {txids}"
            )
        if txids & ddl_txids:
            raise AssertionError(f"{user} ran inside the DDL transaction")
        per_user_txids |= txids
    if sorted(traced_users) != sorted(users) or len(set(traced_users)) != len(users):
        raise AssertionError(
            f"expected one protected transaction per user {users}, got {traced_users}"
        )
    if len(per_user_txids) != len(triples):
        raise AssertionError(f"different users shared one transaction: {per_user_txids}")

    for event in events:
        if event["current_user"] != migrator_role:
            raise AssertionError(
                f"{event['event']} for {event['user']} ran as "
                f"{event['current_user']}, not {migrator_role}"
            )
        if not event["lease_owned"]:
            raise AssertionError(
                f"{event['event']} for {event['user']}: the lease row is unowned"
            )
        if not event["lease_row_locked"]:
            raise AssertionError(
                f"{event['event']} for {event['user']}: an independent session "
                "could take the lease row lock, so it was not held"
            )
        if not event["lease_guard_locked"]:
            raise AssertionError(
                f"{event['event']} for {event['user']}: the advisory migration "
                "guard was not held"
            )


def test_backfill_uses_migrator_identity_and_per_user_transactions(pg_ready, monkeypatch):
    users = [f"issue145-user-{index}" for index in (1, 2, 3)]
    support.seed_legacy_users(pg_ready.admin_database_url, users=3)

    import app.services.leg_exposure as leg

    # ---- B1: capture every SQL statement per physical connection -----------
    #
    # Each bucket belongs to one DBAPI transaction on one connection, so an
    # unrelated statement placed ahead of MigrationLease.enter() becomes index 0
    # of its bucket and fails below, while a statement from another connection
    # can never be attributed to this transaction.
    trace = _StatementTrace()

    # The lease, the DDL and the backfill all run on the dedicated migration
    # engine that _migration_engine() builds per call, so every engine it
    # returns is instrumented before use.
    real_migration_engine = db_module._migration_engine

    def traced_migration_engine():
        engine_ = real_migration_engine()
        trace.instrument(engine_)
        return engine_

    monkeypatch.setattr(db_module, "_migration_engine", traced_migration_engine)

    real_exec_sql = lease_mod._exec_sql

    def traced_exec_sql(conn, statement):  # noqa: ANN001 - SQLAlchemy connection
        # SQLAlchemy's before_cursor_execute does not fire for the DBAPI-cursor
        # path _exec_sql uses. Route those statements through the same trace so
        # none of them can execute before MigrationLease.enter unobserved.
        trace.raw(conn, statement)
        return real_exec_sql(conn, statement)

    monkeypatch.setattr(lease_mod, "_exec_sql", traced_exec_sql)

    # ---- one ordered trace of every lease-protected step -------------------
    events: list[dict] = []

    # Snapshot per physical DBAPI connection, captured once after the first
    # lease entry and replayed by the pre-commit entry.
    snapshots: dict[int, tuple[str, int, int]] = {}

    def record(
        executor,
        *,
        event: str,
        user: str | None,
        snapshot: tuple[str, int, int] | None = None,
    ) -> tuple[str, int, int]:
        """Append one event; issue SQL only when no snapshot is supplied.

        The snapshot is captured right after the first ``MigrationLease.enter``
        and cached per connection. The second entry replays it instead of
        querying again, so the pre-commit ``lease_enter_v1`` remains the last
        SQL statement the protected connection executes before COMMIT.
        """
        if snapshot is None:
            row = executor.execute(
                db_module.text("SELECT current_user, txid_current(), pg_backend_pid()")
            ).one()
            snapshot = (row[0], int(row[1]), int(row[2]))
        current_user, txid, backend_pid = snapshot
        owned, row_locked, guard_locked = _observe_lease_lock(
            pg_ready, backend_pid=backend_pid
        )
        events.append(
            {
                "event": event,
                "user": user,
                "current_user": current_user,
                "txid": txid,
                "lease_owned": owned,
                "lease_row_locked": row_locked,
                "lease_guard_locked": guard_locked,
                # Retained so the trace helper keeps one simple invariant: the
                # lease is owned and locked, proven from a second session.
                "lease_locks": int(owned and row_locked and guard_locked),
            }
        )
        return snapshot

    real_backfill = leg.backfill_exposures

    def traced_backfill(db, user_id):
        created = real_backfill(db, user_id)
        record(db, event="backfill", user=user_id)
        return created

    monkeypatch.setattr(leg, "backfill_exposures", traced_backfill)
    real_enter = MigrationLease.enter

    def traced_enter(self, conn):
        # The real entry runs first: the wrapper must not slip a statement in
        # ahead of the first-statement-of-the-transaction contract proven here.
        state = real_enter(self, conn)
        key = id(conn.connection.dbapi_connection)
        cached = snapshots.pop(key, None)
        if cached is None:
            # First entry: capture the transaction snapshot with SQL, then keep
            # it for the pre-commit entry.
            snapshots[key] = record(conn, event="enter", user=None)
        else:
            # Second (pre-commit) entry: append from the cached snapshot only.
            # No SQL may follow on the protected connection before COMMIT.
            record(conn, event="enter", user=None, snapshot=cached)
        return state

    monkeypatch.setattr(MigrationLease, "enter", traced_enter)

    db_module.init_db()

    # Independent connection: only a real COMMIT makes the per-user rows
    # visible outside the migration engine's own sessions.
    persisted = _exposure_counts(pg_ready)
    if persisted != {user: 1 for user in users}:
        raise AssertionError(
            "the per-user backfill did not persist exactly one exposure row per "
            f"seeded user: {persisted}"
        )

    labels = [event["event"] for event in events]
    # 2 entries for the DDL transaction + 2 for each of 3 user transactions,
    # and exactly one completed backfill per user: unchanged requirements.
    if labels.count("enter") != 8:
        raise AssertionError(
            f"expected 8 enter calls (DDL pair + 2 per user), got {labels}"
        )
    if labels.count("backfill") != 3:
        raise AssertionError(f"expected 3 completed user backfills, got {labels}")

    _assert_protected_backfill_trace(
        events, migrator_role=pg_ready.migrator_role, users=users
    )
    _assert_lease_enter_is_first_statement(trace.transactions, users=users)

    # Control: with no protected transaction open, the same probe reports the
    # row and guard as free, so the True values above are discriminating.
    _, row_locked_after, guard_locked_after = _observe_lease_lock(pg_ready)
    if row_locked_after or guard_locked_after:
        raise AssertionError(
            "the lease-lock probe reports a lock outside a protected "
            "transaction, so it cannot prove anything inside one"
        )




def _synthetic_lease_trace(
    *,
    ddl_ended: str | None = "commit",
    user_ended: str | None = "commit",
    token: str = "lease-token-sentinel",
) -> list[dict]:
    """Two trace buckets shaped like one guarded startup: DDL and one user."""

    def enter(connection: int) -> dict:
        return {
            "sql": "SELECT migration_internal.migration_lease_enter_v1(%s, %s, %s)",
            "connection": connection,
            # The raw owner token really is bound here; nothing may print it.
            "parameters": ("issue145-user-1", token, 300),
        }

    return [
        {
            "connection": 1,
            "connection_ref": object(),
            "ended": ddl_ended,
            "statements": [
                enter(1),
                {
                    "sql": "CREATE TABLE public.strategy_leg_exposures (id serial)",
                    "connection": 1,
                    "parameters": None,
                },
                enter(1),
            ],
        },
        {
            "connection": 2,
            "connection_ref": object(),
            "ended": user_ended,
            "statements": [
                enter(2),
                {
                    "sql": (
                        "INSERT INTO public.strategy_leg_exposures (user_id) "
                        "VALUES (%s)"
                    ),
                    "connection": 2,
                    "parameters": ("issue145-user-1",),
                },
                enter(2),
            ],
        },
    ]


def test_protected_backfill_transaction_must_commit_not_roll_back():
    """A rolled-back per-user transaction must fail the trace assertion.

    Startup returning successfully is not evidence: the trace has to show that
    the protected backfill transaction actually committed, otherwise the rows
    it appeared to write were discarded.
    """
    users = ["issue145-user-1"]
    _assert_lease_enter_is_first_statement(_synthetic_lease_trace(), users=users)

    with pytest.raises(AssertionError) as exc:
        _assert_lease_enter_is_first_statement(
            _synthetic_lease_trace(user_ended="rollback"), users=users
        )
    message = str(exc.value)
    assert "issue145-user-1" in message
    assert "ended with 'rollback'" in message
    assert "commit" in message

    for ended in ("rollback", None):
        with pytest.raises(AssertionError) as exc:
            _assert_lease_enter_is_first_statement(
                _synthetic_lease_trace(ddl_ended=ended), users=users
            )
        assert "guarded DDL transaction" in str(exc.value)
        assert "instead of a commit" in str(exc.value)


def test_raw_dbapi_sql_before_the_lease_entry_fails_the_trace():
    """SQL that SQLAlchemy cannot see still makes the trace fail.

    ``_exec_sql`` runs statements on the DBAPI cursor, so
    ``before_cursor_execute`` never fires for them and only
    ``_StatementTrace.raw`` records them. This control proves the recorder
    really feeds the ordering contract: a raw ``SET`` ahead of
    ``MigrationLease.enter`` is refused, while the same bucket without it
    passes, so the check is discriminating rather than always-raising.
    """

    class _Dbapi:
        pass

    class _Conn:
        def __init__(self):
            self.connection = type("Wrapper", (), {"dbapi_connection": _Dbapi()})()

    def _transactions(*statements: str) -> list[dict]:
        conn = _Conn()
        trace = _StatementTrace()
        trace._opened(conn)
        for statement in statements:
            trace.raw(conn, statement)
        trace._committed(conn)
        return trace.transactions

    enter_sql = "SELECT migration_internal.migration_lease_enter_v1(%s, %s, %s, %s)"
    work_sql = "INSERT INTO users (email) VALUES (%s)"
    _assert_lease_enter_is_first_statement(
        _transactions(enter_sql, work_sql, enter_sql), users=[]
    )

    with pytest.raises(AssertionError) as exc:
        _assert_lease_enter_is_first_statement(
            _transactions(
                "SET lock_timeout = '5000'", enter_sql, work_sql, enter_sql
            ),
            users=[],
        )
    assert "SET lock_timeout" in str(exc.value)


def test_lease_token_never_appears_in_trace_failure_diagnostics():
    """Failure messages keep the SQL but never the bound lease token."""
    token = "sentinel-lease-token-5f3a1c"
    failures = []

    # Wrong number of protected transactions: dumps every bucket summary.
    with pytest.raises(AssertionError) as exc:
        _assert_lease_enter_is_first_statement(
            _synthetic_lease_trace(token=token), users=["a", "b"]
        )
    failures.append(exc.value)

    # Unattributable backfill: renders the statements between the entries.
    with pytest.raises(AssertionError) as exc:
        _assert_lease_enter_is_first_statement(
            _synthetic_lease_trace(token=token), users=["someone-else"]
        )
    failures.append(exc.value)

    # Rolled-back transaction: names the user and the outcome.
    with pytest.raises(AssertionError) as exc:
        _assert_lease_enter_is_first_statement(
            _synthetic_lease_trace(token=token, user_ended="rollback"),
            users=["issue145-user-1"],
        )
    failures.append(exc.value)

    assert len(failures) == 3
    for failure in failures:
        rendered = "".join(
            traceback.format_exception(type(failure), failure, failure.__traceback__)
        )
        assert token not in rendered
        assert token not in str(failure)
    # The redaction must not cost the diagnostic value it exists to protect.
    assert "migration_lease_enter_v1" in str(failures[0])
    assert "strategy_leg_exposures" in str(failures[1])


def test_statement_trace_keeps_interleaved_connections_separate(pg):
    """The trace associates statements with their own connection transaction."""
    from sqlalchemy import create_engine, text

    trace = _StatementTrace()
    url = db_module.normalize_database_url(pg.migrator_url)
    first = create_engine(url)
    second = create_engine(url)
    trace.instrument(first)
    trace.instrument(second)
    try:
        with first.connect() as a:
            a.execute(text("SELECT 'first-a'"))
            with second.connect() as b:
                b.execute(text("SELECT 'second-a'"))
                a.execute(text("SELECT 'first-b'"))
                a.commit()
                b.execute(text("SELECT 'second-b'"))
                b.commit()
            # The pooled connection is reused: a new transaction must get a new
            # bucket instead of appending to the committed one.
            a.execute(text("SELECT 'first-after-commit'"))
            a.commit()
    finally:
        first.dispose()
        second.dispose()

    def composed(bucket):
        return " ".join(statement["sql"] for statement in bucket["statements"])

    buckets = trace.transactions
    if len(buckets) != 3:
        raise AssertionError(
            "expected three transactions (two interleaved, one after commit), "
            f"got {[composed(bucket) for bucket in buckets]}"
        )
    for bucket in buckets:
        connections = {statement["connection"] for statement in bucket["statements"]}
        if connections != {bucket["connection"]}:
            raise AssertionError(
                "a bucket mixed statements from several physical connections: "
                f"{connections} vs {bucket['connection']}"
            )
    first_bucket, second_bucket, reused_bucket = buckets
    if "first-a" not in composed(first_bucket) or "first-b" not in composed(
        first_bucket
    ):
        raise AssertionError(f"the first connection lost its statements: {composed(first_bucket)}")
    if "second-" in composed(first_bucket):
        raise AssertionError(
            f"another connection's statement leaked into the first transaction: {composed(first_bucket)}"
        )
    if "second-a" not in composed(second_bucket) or "second-b" not in composed(
        second_bucket
    ):
        raise AssertionError(
            f"the second connection lost its statements: {composed(second_bucket)}"
        )
    if "first-" in composed(second_bucket):
        raise AssertionError(
            f"another connection's statement leaked into the second transaction: {composed(second_bucket)}"
        )
    if composed(reused_bucket).strip() != "SELECT 'first-after-commit'":
        raise AssertionError(
            "a reused connection inherited its previous transaction's bucket: "
            f"{composed(reused_bucket)}"
        )
    if reused_bucket["connection"] != first_bucket["connection"]:
        raise AssertionError(
            "the post-commit transaction did not run on the same pooled connection, "
            "so the reuse case was not exercised"
        )


def test_guard_lock_check_requires_the_exact_migration_guard_key(pg):
    """An unrelated advisory lock must not satisfy the guard-ownership probe."""
    unrelated = psycopg.connect(pg.migrator_url)
    holder = psycopg.connect(pg.migrator_url)
    observer = psycopg.connect(pg.migrator_url)
    try:
        unrelated_pid = unrelated.execute("SELECT pg_backend_pid()").fetchone()[0]
        unrelated.execute(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended('issue145:unrelated-advisory-lock', 0))"
        )
        # Control: the weaker "any granted advisory lock" count the earlier
        # probe used is satisfied by this unrelated lock ...
        naive = observer.execute(
            "SELECT count(*) FROM pg_locks "
            " WHERE pid = %s AND locktype = 'advisory' AND granted",
            (unrelated_pid,),
        ).fetchone()[0]
        if not naive:
            raise AssertionError(
                "control failed: the unrelated advisory lock is not visible in pg_locks"
            )
        # ... so only exact-key attribution can tell the difference.
        if _guard_lock_granted(observer, unrelated_pid):
            raise AssertionError(
                "an unrelated advisory lock satisfied the migration-guard check"
            )
        # Positive control: a session holding the exact guard key is detected.
        holder_pid = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
        holder.execute(f"SELECT pg_advisory_xact_lock({lease_mod.GUARD_SQL})")
        if not _guard_lock_granted(observer, holder_pid):
            raise AssertionError(
                "the exact migration-guard advisory lock was not detected"
            )
    finally:
        for connection in (unrelated, holder, observer):
            connection.close()


def test_backfill_failure_rolls_back_user_and_releases_lease(pg_ready, monkeypatch):
    support.seed_legacy_users(pg_ready.admin_database_url, users=3)

    import app.services.leg_exposure as leg

    real_backfill = leg.backfill_exposures
    work: dict[str, int] = {}

    def failing(db, user_id):
        created = real_backfill(db, user_id)
        if user_id.endswith("-2"):
            # Prove user 2 really wrote inside its own transaction before the
            # exception, so "its writes rolled back" is a meaningful assertion
            # rather than a transaction that never did anything.
            work["rows"] = int(
                db.execute(
                    db_module.text(
                        "SELECT count(*) FROM strategy_leg_exposures "
                        "WHERE user_id = :u"
                    ),
                    {"u": user_id},
                ).scalar()
            )
            raise RuntimeError("injected backfill failure")
        return created

    monkeypatch.setattr(leg, "backfill_exposures", failing)
    with pytest.raises(RuntimeError, match="injected backfill failure"):
        db_module.init_db()

    if work.get("rows") != 1:
        raise AssertionError(
            f"user 2 performed no real backfill work before the failure: {work}"
        )
    counts = _exposure_counts(pg_ready)
    if counts != {"issue145-user-1": 1}:
        raise AssertionError(f"expected only user 1 committed, got {counts}")
    unowned, _, _, _ = _lease_row(pg_ready)
    if not unowned:
        raise AssertionError("the lease was not released after the injected failure")

    monkeypatch.setattr(leg, "backfill_exposures", real_backfill)
    db_module.init_db()
    counts = _exposure_counts(pg_ready)
    if counts != {f"issue145-user-{u}": 1 for u in (1, 2, 3)}:
        raise AssertionError(f"recovery was not idempotent/exact: {counts}")


def test_killed_backfill_worker_recovers_after_expiry(pg, monkeypatch, tmp_path):
    # A short TTL is only a valid configuration when the per-user statement
    # timeout is below it (the cross-field rule enforced by Settings).
    monkeypatch.setattr(settings, "MIGRATION_LEASE_TTL_SECONDS", 3.0)
    monkeypatch.setattr(settings, "MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS", 2500)
    _bootstrap(pg)
    db_module._run_alembic_migrations()
    support.grant_backfill_privileges(pg)
    support.seed_legacy_users(pg.admin_database_url, users=3)

    marker = tmp_path / "paused"
    worker = tmp_path / "worker.py"
    worker.write_text(
        textwrap.dedent(
            f"""
            import pathlib, time
            import app.services.leg_exposure as leg
            real = leg.backfill_exposures
            marker = pathlib.Path({str(marker)!r})
            def slow(db, user_id):
                if user_id == "issue145-user-2":
                    marker.write_text("paused")
                    time.sleep(120)
                return real(db, user_id)
            leg.backfill_exposures = slow
            from app.db import init_db
            init_db()
            """
        )
    )

    proc = subprocess.Popen(
        [sys.executable, str(worker)],
        cwd=os.getcwd(),
        env=pg.env(
            MIGRATION_LEASE_TTL_SECONDS="3",
            MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS="2500",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 90
        while not marker.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"worker exited before pausing: {out + err}")
            time.sleep(0.1)
        if not marker.exists():
            raise AssertionError("worker never reached the second user")
        proc.kill()  # SIGKILL: no cleanup runs, the server releases the lock
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()

    counts = _exposure_counts(pg)
    if counts != {"issue145-user-1": 1}:
        raise AssertionError(f"expected only user 1 committed before the kill, got {counts}")
    unowned, _, _, expires_at = _lease_row(pg)
    if unowned:
        raise AssertionError("the lease should still be owned by the killed worker")

    time.sleep(3.5)  # let the database-clock expiry pass
    result = run_python(pg, "from app.db import init_db; init_db()")
    if result.returncode != 0:
        raise AssertionError(f"recovery startup failed: {result.stderr[-3000:]}")
    counts = _exposure_counts(pg)
    if counts != {f"issue145-user-{u}": 1 for u in (1, 2, 3)}:
        raise AssertionError(f"recovery produced duplicates or missing rows: {counts}")


# ---------------------------------------------------------------------------
# Barrier and protocol lifecycle
# ---------------------------------------------------------------------------


def test_barrier_close_reports_live_owner_and_blocks_admission(pg):
    _bootstrap(pg)
    db_module._run_alembic_migrations()
    engine = _engine(pg)
    try:
        owner = MigrationLease(engine)
        owner.acquire()
        holder = engine.connect()
        tx = holder.begin()
        owner.enter(holder)  # holds the lease row lock for this transaction

        report = bootstrap_lease(engine, mode="close_barrier")
        if report.get("lease_row_lock") != "held":
            raise AssertionError(f"expected a held lease row lock, got {report}")

        owner.enter(holder)  # an admitted owner keeps working (barrier ignored)
        tx.commit()
        holder.close()

        # The row lock is free now, so admission reaches the barrier check and
        # fails fast with 45004 (no retry budget consumed).
        newcomer = MigrationLease(engine, wait_seconds=2)
        with pytest.raises(LeaseError) as exc:
            newcomer.acquire()
        _assert_sqlstate(exc, "45004")

        owner.release()

        reopened = bootstrap_lease(engine, mode="verify")
        if reopened.get("installed") != "verified":
            raise AssertionError(f"verify mode did not reopen: {reopened}")
        second = MigrationLease(engine)
        second.acquire()
        second.release()
    finally:
        engine.dispose()


def test_barrier_close_keeps_the_lease_row_lock_until_the_barrier_is_closed(
    pg, monkeypatch
):
    """Closing the barrier must not hand the lease row back mid-window.

    ``close_barrier`` exists to stop admission, and its probe takes the lease
    row with ``FOR UPDATE NOWAIT``. PostgreSQL releases the locks acquired after
    a savepoint when it rolls back to that savepoint
    (https://www.postgresql.org/docs/16/sql-rollback-to.html), so rolling back
    to the probe's savepoint after a *successful* probe would free the row
    before the barrier UPDATE commits, and a worker could acquire or enter in
    that window. The success path therefore releases the savepoint instead.

    The barrier transaction is paused right after that statement. A second
    connection must still be unable to take the lease row there; with the old
    unconditional ``ROLLBACK TO SAVEPOINT`` this probe succeeded.
    """
    import threading

    _bootstrap(pg)
    db_module._run_alembic_migrations()

    reached = threading.Event()
    resume = threading.Event()
    original_exec_sql = lease_mod._exec_sql
    paused_on: list[str] = []

    def _pausing_exec_sql(conn, statement, *args, **kwargs):
        result = original_exec_sql(conn, statement, *args, **kwargs)
        normalized = " ".join(statement.split()).upper()
        if normalized in (
            "RELEASE SAVEPOINT CLOSE_PROBE",
            "ROLLBACK TO SAVEPOINT CLOSE_PROBE",
        ):
            paused_on.append(normalized)
            reached.set()
            if not resume.wait(timeout=60):
                raise AssertionError("the test never resumed the barrier close")
        return result

    monkeypatch.setattr(lease_mod, "_exec_sql", _pausing_exec_sql)

    engine = _engine(pg)
    outcome: dict = {}

    def _close_barrier():
        try:
            outcome["report"] = bootstrap_lease(engine, mode="close_barrier")
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            outcome["error"] = exc

    worker = threading.Thread(target=_close_barrier, daemon=True)
    try:
        worker.start()
        if not reached.wait(timeout=60):
            raise AssertionError("the barrier close never reached its probe")
        # The barrier transaction is open and the probe already won the row. A
        # newcomer taking the row here is the defect: it is exactly what
        # ``lease_acquire_v1`` needs before it can admit a worker.
        with psycopg.connect(pg.migrator_url, autocommit=True) as intruder:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                intruder.execute(
                    "SELECT 1 FROM migration_internal.migration_lease "
                    "WHERE lease_name = 'migration-lease' FOR UPDATE NOWAIT"
                )
    finally:
        resume.set()
        worker.join(timeout=60)

    try:
        if worker.is_alive():
            raise AssertionError("the barrier close never finished")
        if "error" in outcome:
            raise AssertionError(f"close_barrier failed: {outcome['error']!r}")
        report = outcome.get("report") or {}
        if report.get("lease_row_lock") != "free":
            raise AssertionError(f"the probe did not win the row: {report!r}")
        if paused_on != ["RELEASE SAVEPOINT CLOSE_PROBE"]:
            raise AssertionError(
                "the successful probe released its savepoint by rolling back, "
                f"which would free the lease row: {paused_on!r}"
            )
        info = read_protocol_info(engine)
        if info.barrier_state != "closed":
            raise AssertionError(f"the barrier did not close: {info!r}")
    finally:
        engine.dispose()


def test_verification_refuses_an_extra_overload_of_a_protected_function(pg):
    """An extra overload cannot hide behind the legitimate signature.

    The extra ``lease_enter_v1(text, integer)`` is owned by the migrator and has
    its ``PUBLIC`` execute privilege revoked, so the ACL verifier accepts it:
    the refusal has to come from the function-signature check. With the earlier
    name-keyed mapping one of the two rows silently replaced the other, and
    verification could validate the real function while ignoring this one.
    """
    _bootstrap(pg)

    def _verify():
        engine = _engine(pg)
        try:
            return bootstrap_lease(engine, mode="verify")
        finally:
            engine.dispose()

    if _verify().get("installed") != "verified":
        raise AssertionError("the legitimate installation did not verify")

    with psycopg.connect(pg.migrator_url, autocommit=True) as conn:
        conn.execute(
            "CREATE FUNCTION migration_internal.lease_enter_v1(text, integer) "
            "RETURNS boolean LANGUAGE sql AS 'SELECT false'"
        )
        conn.execute(
            "REVOKE ALL ON FUNCTION "
            "migration_internal.lease_enter_v1(text, integer) FROM PUBLIC"
        )

    with pytest.raises(LeaseError) as exc:
        _verify()
    message = str(exc.value)
    if "unexpected overload" not in message:
        raise AssertionError(
            f"an extra overload of a protected function was accepted: {message}"
        )
    if "text, integer" not in message:
        raise AssertionError(
            f"the refusal did not name the unexpected signature: {message}"
        )

    with psycopg.connect(pg.migrator_url, autocommit=True) as conn:
        conn.execute(
            "DROP FUNCTION migration_internal.lease_enter_v1(text, integer)"
        )
    if _verify().get("installed") != "verified":
        raise AssertionError(
            "the original installation stopped verifying once the overload was "
            "removed"
        )


def test_verify_refuses_version_mismatch_without_repair(pg):
    _bootstrap(pg)
    before = _info(pg)
    bootstrap_lease(_engine(pg), mode="verify")  # returns nothing to prove after dispose
    after = _info(pg)
    if (after.installed_version, after.barrier_state) != (1, "open"):
        raise AssertionError(f"verify changed state: {before} -> {after}")

    engine = _engine(pg)
    try:
        with pytest.raises(LeaseError) as exc:
            bootstrap_lease(
                engine,
                mode="verify",
                expected_version=2,
                supported_min=1,
                supported_max=2,
            )
        _assert_sqlstate(exc, "45006")
    finally:
        engine.dispose()
    unchanged = _info(pg)
    if (
        unchanged.installed_version,
        unchanged.min_supported_version,
        unchanged.max_supported_version,
        unchanged.barrier_state,
    ) != (1, 1, 1, "open"):
        raise AssertionError(f"a refused verify changed the control row: {unchanged}")


def test_protocol_upgrade_downgrade_and_refusals(pg):
    _bootstrap(pg)
    engine = _engine(pg)
    try:
        # Simulated protocol-2 binary: same SQL objects, version 2 constants.
        report = bootstrap_lease(
            engine,
            mode="upgrade",
            upgrade_to=2,
            expected_version=2,
            supported_min=1,
            supported_max=2,
            authorized_sources=(1,),
        )
        if report.get("installed_version") != 2:
            raise AssertionError(f"upgrade did not move the version: {report}")

        stale = MigrationLease(engine, protocol=1)
        with pytest.raises(LeaseError) as exc:
            stale.acquire()
        _assert_sqlstate(exc, "45006")

        with pytest.raises(LeaseError) as exc:
            bootstrap_lease(
                engine,
                mode="upgrade",
                upgrade_to=1,
                expected_version=1,
                supported_min=2,
                supported_max=2,
                authorized_sources=(2,),
            )
        _assert_sqlstate(exc, "45006")  # downgrade refused

        with pytest.raises(LeaseError) as exc:
            bootstrap_lease(
                engine,
                mode="verify",
                expected_version=1,
                supported_min=1,
                supported_max=2,
            )
        _assert_sqlstate(exc, "45006")  # an older binary refuses to run
    finally:
        engine.dispose()

    with psycopg.connect(pg.admin_database_url) as conn:
        row = conn.execute(
            "SELECT installed_version, min_supported_version, max_supported_version, "
            "barrier_state, bootstrap_state FROM migration_internal.lease_protocol"
        ).fetchone()
        mirror = conn.execute(
            "SELECT protocol_version FROM migration_internal.migration_lease"
        ).fetchone()[0]
    if row != (2, 1, 2, "open", "ready") or mirror != 2:
        raise AssertionError(f"unexpected control state after refusals: {row}, mirror={mirror}")


def test_upgrade_cancellation_changes_nothing(pg):
    _bootstrap(pg)
    engine = _engine(pg)
    try:
        conn = engine.connect()
        tx = conn.begin()
        lease_mod._verify_or_upgrade(
            conn,
            mode="upgrade",
            upgrade_to=2,
            expected_version=2,
            supported_min=1,
            supported_max=2,
            authorized_sources=(1,),
            migrator_role=pg.migrator_role,
            runtime_role=pg.app_role,
        )
        tx.rollback()  # cancellation before COMMIT
        conn.close()
    finally:
        engine.dispose()

    info = _info(pg)
    if (info.installed_version, info.min_supported_version, info.max_supported_version) != (1, 1, 1):
        raise AssertionError(f"a cancelled upgrade half-applied: {info}")
    if info.barrier_state != "open" or info.bootstrap_state != "ready":
        raise AssertionError(f"a cancelled upgrade left the wrong barrier state: {info}")


def test_enter_refuses_an_unready_protocol(pg):
    _bootstrap(pg)
    with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE migration_internal.lease_protocol SET bootstrap_state='installing'"
        )
    engine = _engine(pg)
    try:
        lease = MigrationLease(engine)
        with pytest.raises(LeaseError) as exc:
            lease.acquire()
        _assert_sqlstate(exc, "45005")
    finally:
        engine.dispose()
    with psycopg.connect(pg.admin_database_url) as conn:
        row = conn.execute(
            "SELECT owner_token_hash, expires_at, generation "
            "FROM migration_internal.migration_lease"
        ).fetchone()
        conn.execute(
            "UPDATE migration_internal.lease_protocol SET bootstrap_state='ready'"
        )
        conn.commit()
    if row != (None, None, 0):
        raise AssertionError(f"the refused admission wrote the lease row: {row}")


# ---------------------------------------------------------------------------
# Lease protocol mechanics
# ---------------------------------------------------------------------------


def test_invalid_ttl_and_lock_timeout_are_refused(pg_ready):
    with psycopg.connect(pg_ready.migrator_url) as conn:
        for ttl, lock_timeout in ((0, 1000), (-1, 1000), ("'NaN'", 1000), (1, 0), (1, -5)):
            with pytest.raises(psycopg.Error) as exc:
                conn.execute(
                    "SELECT * FROM migration_internal.lease_acquire_v1(1, "
                    "repeat('a', 40), %s, %s)" % (ttl, lock_timeout)
                )
            if _psycopg_sqlstate(exc.value) != "45004":
                raise AssertionError(
                    f"ttl={ttl} lock_timeout={lock_timeout} gave "
                    f"{_psycopg_sqlstate(exc.value)}"
                )
            conn.rollback()


def test_expired_lease_takeover_and_superseded_entry(pg_ready):
    engine = _engine(pg_ready)
    try:
        first = MigrationLease(engine, ttl_seconds=1)
        first.acquire()
        time.sleep(1.3)

        second = MigrationLease(engine, wait_seconds=10)
        second.acquire()  # takes over the expired lease

        conn = engine.connect()
        try:
            with pytest.raises(LeaseError) as exc:
                first.enter(conn)
            _assert_sqlstate(exc, "45001")  # superseded owner
        finally:
            conn.rollback()
            conn.close()
        second.release()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Privilege boundary (ADR-018)
# ---------------------------------------------------------------------------


def test_runtime_identity_has_zero_access_to_migration_infrastructure(pg_ready):
    with psycopg.connect(pg_ready.app_url) as conn:
        attempts = [
            "SELECT count(*) FROM migration_internal.migration_lease",
            "SELECT migration_internal.lease_protocol_info_v1()",
            "SELECT migration_internal.lease_release_v1(1, repeat('a', 40))",
            f"SET ROLE {pg_ready.owner_role}",
        ]
        for statement in attempts:
            with pytest.raises(psycopg.Error) as exc:
                conn.execute(statement)
            if _psycopg_sqlstate(exc.value) != "42501":
                raise AssertionError(
                    f"{statement!r} gave {_psycopg_sqlstate(exc.value)}, expected 42501"
                )
            conn.rollback()

    with psycopg.connect(pg_ready.admin_database_url) as conn:
        usage = conn.execute(
            "SELECT has_schema_privilege(%s, 'migration_internal', 'USAGE')",
            (pg_ready.app_role,),
        ).fetchone()[0]
        table_privs = conn.execute(
            "SELECT c.relname, p.priv, has_table_privilege(%s, c.oid, p.priv) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE')) AS p(priv) "
            "WHERE n.nspname='migration_internal' AND c.relkind='r'",
            (pg_ready.app_role,),
        ).fetchall()
        functions = conn.execute(
            "SELECT p.proname, has_function_privilege(%s, p.oid, 'EXECUTE') "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname='migration_internal'",
            (pg_ready.app_role,),
        ).fetchall()
        reach = conn.execute(
            "WITH RECURSIVE reach(roleid, member_id, depth) AS ("
            "  SELECT m.roleid, m.member, 1 FROM pg_auth_members m "
            "   WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = %s)"
            "  UNION ALL SELECT m.roleid, m.member, r.depth + 1 "
            "   FROM pg_auth_members m JOIN reach r ON m.member = r.roleid WHERE r.depth < 10)"
            " SELECT count(*) FROM reach",
            (pg_ready.app_role,),
        ).fetchone()[0]
        public_entries = conn.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
            "WHERE n.nspname='migration_internal' AND a.grantee = 0"
        ).fetchone()[0] + conn.execute(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            "WHERE n.nspname='migration_internal' AND a.grantee = 0"
        ).fetchone()[0]
        schema_public_entries = conn.execute(
            "SELECT count(*) FROM pg_namespace n CROSS JOIN LATERAL "
            "aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a "
            "WHERE n.nspname='migration_internal' AND a.grantee = 0"
        ).fetchone()[0]
        schema_effective = conn.execute(
            "SELECT has_schema_privilege(%s, 'migration_internal', 'USAGE'), "
            "       has_schema_privilege(%s, 'migration_internal', 'CREATE')",
            (pg_ready.app_role, pg_ready.app_role),
        ).fetchone()

    if usage:
        raise AssertionError("the runtime role has USAGE on migration_internal")
    if any(row[2] for row in table_privs):
        raise AssertionError(f"the runtime role has table privileges: {table_privs}")
    if any(row[1] for row in functions):
        raise AssertionError(f"the runtime role can execute lease functions: {functions}")
    if reach != 0:
        raise AssertionError(f"the runtime role reaches {reach} role(s) transitively")
    if public_entries != 0:
        raise AssertionError(f"PUBLIC holds {public_entries} grant(s) on migration_internal")
    if schema_public_entries != 0:
        raise AssertionError(
            f"PUBLIC holds {schema_public_entries} schema grant(s) on migration_internal"
        )
    if schema_effective != (False, False):
        raise AssertionError(
            f"runtime effective schema privileges are {schema_effective}, expected none"
        )


def test_migrator_minimum_privileges_and_owner_window(pg_ready):
    with psycopg.connect(pg_ready.migrator_url) as conn:
        matrix = conn.execute(
            "SELECT c.relname, p.priv, has_table_privilege(current_user, c.oid, p.priv) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE')) AS p(priv) "
            "WHERE n.nspname='public' "
            "AND c.relname IN ('positions','paper_orders','strategy_leg_exposures')"
        ).fetchall()
        expected = {
            ("positions", "SELECT"): True,
            ("positions", "INSERT"): False,
            ("positions", "UPDATE"): False,
            ("positions", "DELETE"): False,
            ("paper_orders", "SELECT"): True,
            ("paper_orders", "INSERT"): False,
            ("paper_orders", "UPDATE"): False,
            ("paper_orders", "DELETE"): False,
            ("strategy_leg_exposures", "SELECT"): True,
            ("strategy_leg_exposures", "INSERT"): True,
            ("strategy_leg_exposures", "UPDATE"): False,
            ("strategy_leg_exposures", "DELETE"): False,
        }
        for table, privilege, effective in matrix:
            if expected[(table, privilege)] != effective:
                raise AssertionError(
                    f"migrator {privilege} on {table} = {effective}, "
                    f"expected {expected[(table, privilege)]}"
                )
        seq_usage, seq_select = conn.execute(
            "SELECT has_sequence_privilege(current_user, "
            "  pg_get_serial_sequence('public.strategy_leg_exposures','id'), 'USAGE'), "
            "has_sequence_privilege(current_user, "
            "  pg_get_serial_sequence('public.strategy_leg_exposures','id'), 'SELECT')"
        ).fetchone()
        if not seq_usage or seq_select:
            raise AssertionError(f"sequence privileges usage={seq_usage} select={seq_select}")

        with pytest.raises(psycopg.Error) as exc:
            conn.execute("UPDATE public.positions SET status='closed'")
        if _psycopg_sqlstate(exc.value) != "42501":
            raise AssertionError("the migrator must not UPDATE positions")
        conn.rollback()

        conn.execute(f"SET ROLE {pg_ready.owner_role}")
        effective = conn.execute("SELECT current_user").fetchone()[0]
        if effective != pg_ready.owner_role:
            raise AssertionError(f"SET ROLE took effect as {effective}")
        conn.execute("CREATE TABLE public._issue145_ddl_probe (id integer)")
        conn.commit()
        with pytest.raises(psycopg.Error) as exc:
            conn.execute("SELECT migration_internal.lease_protocol_info_v1()")
        if _psycopg_sqlstate(exc.value) != "42501":
            raise AssertionError("the owner window must not execute lease functions")
        conn.rollback()
        if conn.execute("SELECT current_user").fetchone()[0] != pg_ready.owner_role:
            raise AssertionError("the elevated window ended before the DDL cleanup")
        conn.execute("DROP TABLE public._issue145_ddl_probe")
        conn.execute("RESET ROLE")
        if conn.execute("SELECT current_user").fetchone()[0] != pg_ready.migrator_role:
            raise AssertionError("RESET ROLE did not restore the migrator identity")
        conn.commit()


def test_topology_a_creator_objects_are_runtime_usable(pg_topology_a):
    """Topology A: the migrator creates, the runtime consumes, DDL is denied."""
    pg = pg_topology_a
    _bootstrap(pg)
    db_module._run_alembic_migrations()

    with psycopg.connect(pg.migrator_url) as conn:
        conn.execute(
            "CREATE TABLE public._topology_a_probe ("
            "id bigserial PRIMARY KEY, value text NOT NULL)"
        )
        conn.commit()
        owner = conn.execute(
            "SELECT tableowner FROM pg_tables "
            "WHERE schemaname='public' AND tablename='_topology_a_probe'"
        ).fetchone()[0]
        chain_owner = conn.execute(
            "SELECT tableowner FROM pg_tables "
            "WHERE schemaname='public' AND tablename='positions'"
        ).fetchone()[0]
    if owner != pg.migrator_role or chain_owner != pg.migrator_role:
        raise AssertionError(
            f"Topology A owners: probe={owner} positions={chain_owner}, "
            f"expected {pg.migrator_role}"
        )

    with psycopg.connect(pg.app_url) as conn:
        conn.execute("INSERT INTO public._topology_a_probe (value) VALUES ('a'), ('b')")
        count = conn.execute("SELECT count(*) FROM public._topology_a_probe").fetchone()[0]
        conn.execute("UPDATE public._topology_a_probe SET value = value || '!'")
        conn.execute("DELETE FROM public._topology_a_probe WHERE id = 1")
        conn.commit()
        if count != 2:
            raise AssertionError(f"runtime could not read the creator's table ({count})")
        for statement in (
            "ALTER TABLE public._topology_a_probe ADD COLUMN extra integer",
            "DROP TABLE public._topology_a_probe",
            "TRUNCATE public._topology_a_probe",
            "CREATE TABLE public._runtime_ddl_probe (id integer)",
            "SELECT count(*) FROM migration_internal.migration_lease",
        ):
            with pytest.raises(psycopg.Error) as exc:
                conn.execute(statement)
            if _psycopg_sqlstate(exc.value) != "42501":
                raise AssertionError(
                    f"{statement!r} gave {_psycopg_sqlstate(exc.value)}, expected 42501"
                )
            conn.rollback()

    with psycopg.connect(pg.admin_database_url) as conn:
        sequence_usage = conn.execute(
            "SELECT has_sequence_privilege(%s, "
            "  pg_get_serial_sequence('public._topology_a_probe','id'), 'USAGE')",
            (pg.app_role,),
        ).fetchone()[0]
        truncate = conn.execute(
            "SELECT has_table_privilege(%s, 'public._topology_a_probe', 'TRUNCATE')",
            (pg.app_role,),
        ).fetchone()[0]
        create_on_public = conn.execute(
            "SELECT has_schema_privilege(%s, 'public', 'CREATE')", (pg.app_role,)
        ).fetchone()[0]
        # The exposure id sequence is the one `_TOPOLOGY_A_RESTRICTED_SEQUENCES`
        # narrows: the migrator keeps USAGE (so its INSERT can call nextval)
        # and the runtime identity gets USAGE from the scoped default ACL, not
        # SELECT/UPDATE. Both halves are asserted here because the restriction
        # exists to bound the migrator, not to starve either identity.
        exposure_sequence = conn.execute(
            "SELECT pg_get_serial_sequence('public.strategy_leg_exposures','id')"
        ).fetchone()[0]
        runtime_sequence = conn.execute(
            "SELECT has_sequence_privilege(%s, %s, 'USAGE'), "
            "  has_sequence_privilege(%s, %s, 'SELECT'), "
            "  has_sequence_privilege(%s, %s, 'UPDATE')",
            (pg.app_role, exposure_sequence) * 3,
        ).fetchone()
        conn.execute("DROP TABLE public._topology_a_probe")
        conn.commit()
    if not sequence_usage or truncate or create_on_public:
        raise AssertionError(
            f"Topology A runtime privileges: sequence_usage={sequence_usage} "
            f"truncate={truncate} create_on_public={create_on_public}"
        )
    if runtime_sequence != (True, False, False):
        raise AssertionError(
            "Topology A runtime exposure-sequence privileges are "
            f"{runtime_sequence}, expected (USAGE=True, SELECT=False, UPDATE=False)"
        )


def _migrator_privilege_matrix(prov: support.Provisioned) -> dict:
    """Effective table/sequence privileges of the migration identity."""
    with psycopg.connect(prov.migrator_url) as conn:
        rows = conn.execute(
            "SELECT c.relname, p.priv, has_table_privilege(current_user, c.oid, p.priv) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE'),"
            "('TRUNCATE')) AS p(priv) "
            "WHERE n.nspname = 'public' "
            "AND c.relname IN ('positions','paper_orders','strategy_leg_exposures')"
        ).fetchall()
        sequence = conn.execute(
            "SELECT pg_get_serial_sequence('public.strategy_leg_exposures','id')"
        ).fetchone()[0]
        sequence_usage, sequence_select = conn.execute(
            "SELECT has_sequence_privilege(current_user, %s, 'USAGE'), "
            "has_sequence_privilege(current_user, %s, 'SELECT')",
            (sequence, sequence),
        ).fetchone()
    matrix = {(table, privilege): bool(effective) for table, privilege, effective in rows}
    matrix[("sequence", "USAGE")] = bool(sequence_usage)
    matrix[("sequence", "SELECT")] = bool(sequence_select)
    return matrix


def test_topology_a_restricted_privilege_matrix(pg_ready_a):
    """ADR §8.3 Topology A: the owner's ordinary privileges are revoked.

    The migrator owns these objects, yet PostgreSQL 16 applies the revokes to
    the owner's own ACL, so the effective matrix is the §8.2 minimum and the
    denied statements fail ``42501`` for the owner itself.
    """
    expected = {
        ("positions", "SELECT"): True,
        ("positions", "INSERT"): False,
        ("positions", "UPDATE"): False,
        ("positions", "DELETE"): False,
        ("positions", "TRUNCATE"): False,
        ("paper_orders", "SELECT"): True,
        ("paper_orders", "INSERT"): False,
        ("paper_orders", "UPDATE"): False,
        ("paper_orders", "DELETE"): False,
        ("paper_orders", "TRUNCATE"): False,
        ("strategy_leg_exposures", "SELECT"): True,
        ("strategy_leg_exposures", "INSERT"): True,
        ("strategy_leg_exposures", "UPDATE"): False,
        ("strategy_leg_exposures", "DELETE"): False,
        ("strategy_leg_exposures", "TRUNCATE"): False,
        ("sequence", "USAGE"): True,
        ("sequence", "SELECT"): False,
    }
    matrix = _migrator_privilege_matrix(pg_ready_a)
    for key, wanted in expected.items():
        if matrix.get(key) is not wanted:
            raise AssertionError(
                f"Topology A migrator privilege {key} = {matrix.get(key)}, expected {wanted}"
            )

    with psycopg.connect(pg_ready_a.migrator_url) as conn:
        # The allowed reads really work for the owning migrator.
        conn.execute("SELECT count(*) FROM public.positions").fetchone()
        conn.execute("SELECT count(*) FROM public.paper_orders").fetchone()
        conn.execute("SELECT count(*) FROM public.strategy_leg_exposures").fetchone()
        conn.rollback()
        denied = (
            "INSERT INTO public.positions SELECT * FROM public.positions",
            "UPDATE public.positions SET status = 'closed'",
            "DELETE FROM public.positions",
            "TRUNCATE public.positions",
            "INSERT INTO public.paper_orders SELECT * FROM public.paper_orders",
            "UPDATE public.paper_orders SET status = 'FILLED'",
            "DELETE FROM public.paper_orders",
            "TRUNCATE public.paper_orders",
            "UPDATE public.strategy_leg_exposures SET order_id = order_id",
            "DELETE FROM public.strategy_leg_exposures",
            "TRUNCATE public.strategy_leg_exposures",
            "SELECT last_value FROM public.strategy_leg_exposures_id_seq",
        )
        for statement in denied:
            with pytest.raises(psycopg.Error) as exc:
                conn.execute(statement)
            state = _psycopg_sqlstate(exc.value)
            if state != "42501":
                raise AssertionError(f"{statement!r} gave {state}, expected 42501")
            conn.rollback()
        # USAGE alone authorizes nextval, which INSERT … RETURNING id needs.
        conn.execute("SELECT nextval('public.strategy_leg_exposures_id_seq')").fetchone()
        conn.rollback()


def test_topology_a_restricted_backfill_completes(pg_ready_a):
    """The real startup backfill succeeds under the restricted owner."""
    support.seed_legacy_users(pg_ready_a.admin_database_url, users=3)

    # init_db() re-runs the guarded chain (the restrictions are re-applied) and
    # then the protected per-user backfill as the same restricted identity.
    db_module.init_db()
    counts = _exposure_counts(pg_ready_a)
    if counts != {f"issue145-user-{u}": 1 for u in (1, 2, 3)}:
        raise AssertionError(f"unexpected exposure ledger after backfill: {counts}")

    support.seed_legacy_users(pg_ready_a.admin_database_url, users=1, start_user=4)
    db_module.init_db()
    counts = _exposure_counts(pg_ready_a)
    if counts != {f"issue145-user-{u}": 1 for u in (1, 2, 3, 4)}:
        raise AssertionError(f"later upgrade changed the backfill result: {counts}")

    # A subsequent upgrade must not silently restore the owner's privileges.
    matrix = _migrator_privilege_matrix(pg_ready_a)
    for key in (
        ("positions", "INSERT"),
        ("positions", "UPDATE"),
        ("positions", "DELETE"),
        ("positions", "TRUNCATE"),
        ("paper_orders", "INSERT"),
        ("strategy_leg_exposures", "UPDATE"),
        ("strategy_leg_exposures", "DELETE"),
        ("sequence", "SELECT"),
    ):
        if matrix.get(key) is not False:
            raise AssertionError(
                f"after a later upgrade the migrator regained {key} "
                f"({matrix.get(key)})"
            )
    if matrix.get(("strategy_leg_exposures", "INSERT")) is not True:
        raise AssertionError("the backfill lost INSERT on strategy_leg_exposures")


def test_topology_b_owner_role_shape_and_default_privileges(pg_ready):
    """Topology B: NOLOGIN owner, SET-only membership, creator-scoped defaults."""
    with psycopg.connect(pg_ready.admin_database_url) as conn:
        role = conn.execute(
            "SELECT rolcanlogin, rolsuper, rolcreaterole, rolcreatedb "
            "FROM pg_roles WHERE rolname = %s",
            (pg_ready.owner_role,),
        ).fetchone()
        membership = conn.execute(
            "SELECT inherit_option, set_option, admin_option FROM pg_auth_members "
            "WHERE roleid = (SELECT oid FROM pg_roles WHERE rolname = %s) "
            "  AND member = (SELECT oid FROM pg_roles WHERE rolname = %s)",
            (pg_ready.owner_role, pg_ready.migrator_role),
        ).fetchone()
        creator = conn.execute(
            "SELECT tableowner FROM pg_tables "
            "WHERE schemaname='public' AND tablename='positions'"
        ).fetchone()[0]
        defaults = conn.execute(
            "SELECT d.defaclnamespace::regnamespace::text, d.defaclobjtype, "
            "       a.grantee::regrole::text, a.privilege_type "
            "FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
            "WHERE d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = %s)",
            (pg_ready.owner_role,),
        ).fetchall()
        migrator_defaults = conn.execute(
            "SELECT count(*) FROM pg_default_acl WHERE defaclrole = "
            "(SELECT oid FROM pg_roles WHERE rolname = %s)",
            (pg_ready.migrator_role,),
        ).fetchone()[0]

    if role != (False, False, False, False):
        raise AssertionError(f"owner role attributes are {role}, expected NOLOGIN-only")
    if membership != (False, True, False):
        raise AssertionError(
            f"owner membership is {membership}, expected INHERIT FALSE, SET TRUE, ADMIN FALSE"
        )
    if creator != pg_ready.owner_role:
        raise AssertionError(f"application objects are owned by {creator}")
    if migrator_defaults != 0:
        raise AssertionError("Topology B must not attach default privileges to the migrator")
    if not defaults or {row[0] for row in defaults} != {"public"}:
        raise AssertionError(f"default privileges are not public-scoped: {defaults}")
    if any(row[2] != pg_ready.app_role for row in defaults):
        raise AssertionError(f"default privileges grant to the wrong role: {defaults}")

    # The owner's tables are usable by the runtime identity with DML only.
    with psycopg.connect(pg_ready.migrator_url) as conn:
        conn.execute(f"SET ROLE {pg_ready.owner_role}")
        conn.execute(
            "CREATE TABLE public._topology_b_probe ("
            "id bigserial PRIMARY KEY, value text NOT NULL)"
        )
        conn.execute("RESET ROLE")
        conn.commit()
    try:
        with psycopg.connect(pg_ready.app_url) as conn:
            conn.execute("INSERT INTO public._topology_b_probe (value) VALUES ('x')")
            total = conn.execute("SELECT count(*) FROM public._topology_b_probe").fetchone()[0]
            conn.commit()
            if total != 1:
                raise AssertionError("runtime cannot use an owner-created table")
            for statement in (
                "ALTER TABLE public._topology_b_probe ADD COLUMN extra integer",
                "DROP TABLE public._topology_b_probe",
                f"SET ROLE {pg_ready.owner_role}",
            ):
                with pytest.raises(psycopg.Error) as exc:
                    conn.execute(statement)
                if _psycopg_sqlstate(exc.value) != "42501":
                    raise AssertionError(
                        f"{statement!r} gave {_psycopg_sqlstate(exc.value)}, expected 42501"
                    )
                conn.rollback()
    finally:
        with psycopg.connect(pg_ready.admin_database_url) as conn:
            conn.execute("DROP TABLE IF EXISTS public._topology_b_probe")
            conn.commit()


# ---------------------------------------------------------------------------
# Schema ACL positive and negative controls (ADR §9.3)
# ---------------------------------------------------------------------------


def _verify_refusal(pg: support.Provisioned) -> str:
    """Run the verify mode and return the refusal message (asserting 45004)."""
    engine = _engine(pg)
    try:
        with pytest.raises(LeaseError) as exc:
            bootstrap_lease(engine, mode="verify")
        _assert_sqlstate(exc, "45004")
        return str(exc.value)
    finally:
        engine.dispose()


def _assert_verified(pg: support.Provisioned) -> None:
    report = _bootstrap(pg, mode="verify")
    if report.get("installed") != "verified":
        raise AssertionError(f"verification did not pass on a valid install: {report}")


def test_schema_acl_verification_positive_and_negative_controls(pg):
    _bootstrap(pg)
    _assert_verified(pg)

    # 1. PUBLIC USAGE on migration_internal must fail verification.
    with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
        conn.execute("GRANT USAGE ON SCHEMA migration_internal TO PUBLIC")
    try:
        message = _verify_refusal(pg)
        if "USAGE" not in message or "PUBLIC" not in message:
            raise AssertionError(f"PUBLIC USAGE refusal was not reported: {message}")
    finally:
        with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
            conn.execute("REVOKE USAGE ON SCHEMA migration_internal FROM PUBLIC")
    _assert_verified(pg)

    # 2. PUBLIC CREATE on migration_internal must fail verification.
    with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
        conn.execute("GRANT CREATE ON SCHEMA migration_internal TO PUBLIC")
    try:
        message = _verify_refusal(pg)
        if "CREATE" not in message or "PUBLIC" not in message:
            raise AssertionError(f"PUBLIC CREATE refusal was not reported: {message}")
    finally:
        with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
            conn.execute("REVOKE CREATE ON SCHEMA migration_internal FROM PUBLIC")

    # 3. Runtime USAGE on migration_internal must fail verification.
    with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
        conn.execute(f"GRANT USAGE ON SCHEMA migration_internal TO {pg.app_role}")
    try:
        message = _verify_refusal(pg)
        if pg.app_role not in message:
            raise AssertionError(f"runtime USAGE refusal was not reported: {message}")
    finally:
        with psycopg.connect(pg.admin_database_url, autocommit=True) as conn:
            conn.execute(f"REVOKE USAGE ON SCHEMA migration_internal FROM {pg.app_role}")

    # 4. Restored state verifies again and the control row is unchanged.
    _assert_verified(pg)
    with psycopg.connect(pg.admin_database_url) as conn:
        schema_acl = conn.execute(
            "SELECT nspacl::text FROM pg_namespace WHERE nspname='migration_internal'"
        ).fetchone()[0]
        public_entries = conn.execute(
            "SELECT count(*) FROM pg_namespace n CROSS JOIN LATERAL "
            "aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a "
            "WHERE n.nspname='migration_internal' AND a.grantee = 0"
        ).fetchone()[0]
        runtime_schema_privs = conn.execute(
            "SELECT has_schema_privilege(%s, 'migration_internal', 'USAGE'), "
            "       has_schema_privilege(%s, 'migration_internal', 'CREATE')",
            (pg.app_role, pg.app_role),
        ).fetchone()
    if public_entries != 0:
        raise AssertionError(f"PUBLIC still holds schema grants: {schema_acl}")
    if runtime_schema_privs != (False, False):
        raise AssertionError(f"runtime schema privileges are {runtime_schema_privs}")


# ---------------------------------------------------------------------------
# Bootstrap concurrency
# ---------------------------------------------------------------------------


def test_concurrent_first_installation_is_idempotent(pg):
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "app.migrate", "bootstrap-lease"],
            cwd=os.getcwd(),
            env=pg.env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    results = [(proc, proc.communicate(timeout=300)) for proc in procs]
    for proc, (out, err) in results:
        if proc.returncode != 0 and "55P03" not in err:
            raise AssertionError(f"bootstrap failed: {(out + err)[-3000:]}")
    with psycopg.connect(pg.admin_database_url) as conn:
        schemas = conn.execute(
            "SELECT count(*) FROM pg_namespace WHERE nspname='migration_internal'"
        ).fetchone()[0]
        protocols = conn.execute(
            "SELECT count(*) FROM migration_internal.lease_protocol"
        ).fetchone()[0]
        leases = conn.execute(
            "SELECT count(*) FROM migration_internal.migration_lease"
        ).fetchone()[0]
        functions = conn.execute(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE n.nspname='migration_internal'"
        ).fetchone()[0]
    if (schemas, protocols, leases, functions) != (1, 1, 1, 4):
        raise AssertionError(
            f"concurrent install produced schemas={schemas} protocols={protocols} "
            f"leases={leases} functions={functions}"
        )


# ---------------------------------------------------------------------------
# Measured per-user backfill timing (drives the TTL and statement timeout)
# ---------------------------------------------------------------------------


def test_measure_per_user_backfill_timing(pg_ready, monkeypatch, capsys):
    users, positions_per_user = 50, 2
    support.seed_legacy_users(
        pg_ready.admin_database_url, users=users, positions_per_user=positions_per_user
    )

    import app.services.leg_exposure as leg

    durations: list[float] = []
    real = leg.backfill_exposures

    def timed(db, user_id):
        started = time.perf_counter()
        try:
            return real(db, user_id)
        finally:
            durations.append(time.perf_counter() - started)

    monkeypatch.setattr(leg, "backfill_exposures", timed)
    engine = _engine(pg_ready)
    try:
        lease = MigrationLease(engine)
        lease.acquire()
        db_module.run_startup_backfill(db_module.MigrationWork(engine=engine, lease=lease))
        lease.release()
    finally:
        engine.dispose()

    durations.sort()
    p50 = durations[len(durations) // 2]
    p99 = durations[min(len(durations) - 1, int(len(durations) * 0.99))]
    ttl = settings.MIGRATION_LEASE_TTL_SECONDS
    summary = (
        f"per-user backfill over {len(durations)} users: "
        f"p50={p50 * 1000:.1f}ms p99={p99 * 1000:.1f}ms max={durations[-1] * 1000:.1f}ms "
        f"ttl={ttl:.0f}s statement_timeout="
        f"{settings.MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS}ms"
    )
    print(summary)
    with capsys.disabled():
        print(summary)
    if p99 * 4 >= ttl:
        raise AssertionError(f"TTL {ttl}s is not safely above the measured per-user p99: {summary}")
    counts = _exposure_counts(pg_ready)
    if set(counts.values()) != {positions_per_user}:
        raise AssertionError(f"timing run wrote the wrong ledger: {counts}")


# ---------------------------------------------------------------------------
# ADR §8.3 application privilege verifier (positive and negative controls)
# ---------------------------------------------------------------------------


def _application_check_connection(prov: support.Provisioned):
    """SQLAlchemy connection for the read-only verifier, as production uses."""
    from sqlalchemy import create_engine

    return create_engine(db_module.normalize_database_url(prov.migrator_url))


def _verify_application_matrix(prov: support.Provisioned) -> None:
    """Run the read-only verifier the enforcement path runs."""
    engine = _application_check_connection(prov)
    try:
        with engine.connect() as conn:
            lease_mod.verify_application_privileges(
                conn,
                migrator_role=prov.migrator_role,
                runtime_role=prov.app_role,
                owner_role=prov.owner_role or None,
            )
    finally:
        engine.dispose()


def _expect_application_refusal(prov: support.Provisioned, fragment: str) -> str:
    engine = _application_check_connection(prov)
    try:
        with engine.connect() as conn, pytest.raises(LeaseError) as exc:
            lease_mod.verify_application_privileges(
                conn,
                migrator_role=prov.migrator_role,
                runtime_role=prov.app_role,
                owner_role=prov.owner_role or None,
            )
    finally:
        engine.dispose()
    _assert_sqlstate(exc, "45004")
    message = str(exc.value)
    if fragment not in message:
        raise AssertionError(f"expected {fragment!r} in the refusal, got: {message}")
    return message


def _admin_exec(prov: support.Provisioned, statement: str) -> None:
    with _admin(prov) as conn:
        conn.execute(statement)


def test_application_privilege_verifier_accepts_topology_a(pg_ready_a):
    _verify_application_matrix(pg_ready_a)


def test_application_privilege_verifier_accepts_topology_b(pg_ready):
    _verify_application_matrix(pg_ready)


def test_verifier_refuses_migrator_superuser(pg_ready_a):
    _admin_exec(pg_ready_a, f"ALTER ROLE {pg_ready_a.migrator_role} SUPERUSER")
    _expect_application_refusal(pg_ready_a, "is a superuser")


def test_verifier_refuses_excessive_migrator_update(pg_ready_a):
    _admin_exec(
        pg_ready_a,
        f"GRANT UPDATE ON TABLE public.positions TO {pg_ready_a.migrator_role}",
    )
    _expect_application_refusal(
        pg_ready_a, "migrator UPDATE on public.positions is True"
    )


def test_verifier_refuses_excessive_sequence_select(pg_ready_a):
    _admin_exec(
        pg_ready_a,
        "GRANT SELECT ON SEQUENCE public.strategy_leg_exposures_id_seq "
        f"TO {pg_ready_a.migrator_role}",
    )
    _expect_application_refusal(
        pg_ready_a, "has SELECT on the exposure id sequence"
    )


def test_verifier_refuses_extra_membership_elevation_path(pg_ready_a):
    _admin_exec(
        pg_ready_a,
        f"GRANT {pg_ready_a.migrator_role} TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a, f"runtime role {pg_ready_a.app_role} is a member"
    )


def test_verifier_refuses_runtime_migration_internal_access(pg_ready_a):
    _admin_exec(
        pg_ready_a,
        f"GRANT USAGE ON SCHEMA migration_internal TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a, f"runtime role {pg_ready_a.app_role} effectively has USAGE"
    )


def test_verifier_refuses_missing_runtime_default_privileges(pg_ready_a):
    _admin_exec(
        pg_ready_a,
        "ALTER DEFAULT PRIVILEGES FOR ROLE "
        f"{pg_ready_a.migrator_role} IN SCHEMA public REVOKE DELETE ON TABLES "
        f"FROM {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a, "missing runtime table privileges ['DELETE']"
    )


def test_verifier_refuses_runtime_default_truncate(pg_ready_a):
    """A future application table must not inherit runtime TRUNCATE."""
    _admin_exec(
        pg_ready_a,
        "ALTER DEFAULT PRIVILEGES FOR ROLE "
        f"{pg_ready_a.migrator_role} IN SCHEMA public GRANT TRUNCATE ON TABLES "
        f"TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a, "excess table privileges ['TRUNCATE']"
    )


def test_verifier_refuses_runtime_default_references_and_trigger(pg_ready_a):
    """Future tables must not inherit REFERENCES or TRIGGER either."""
    for privilege in ("REFERENCES", "TRIGGER"):
        _admin_exec(
            pg_ready_a,
            "ALTER DEFAULT PRIVILEGES FOR ROLE "
            f"{pg_ready_a.migrator_role} IN SCHEMA public GRANT {privilege} "
            f"ON TABLES TO {pg_ready_a.app_role}",
        )
    message = _expect_application_refusal(
        pg_ready_a, "excess table privileges ['REFERENCES', 'TRIGGER']"
    )
    if "REFERENCES" not in message or "TRIGGER" not in message:
        raise AssertionError(f"both overgrants must be named: {message}")


def test_verifier_refuses_runtime_default_sequence_select(pg_ready_a):
    """A future sequence must not inherit runtime SELECT (last_value)."""
    _admin_exec(
        pg_ready_a,
        "ALTER DEFAULT PRIVILEGES FOR ROLE "
        f"{pg_ready_a.migrator_role} IN SCHEMA public GRANT SELECT ON SEQUENCES "
        f"TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a, "excess sequence privileges ['SELECT']"
    )


def test_verifier_refuses_runtime_default_sequence_update(pg_ready_a):
    """A future sequence must not inherit runtime UPDATE (setval)."""
    _admin_exec(
        pg_ready_a,
        "ALTER DEFAULT PRIVILEGES FOR ROLE "
        f"{pg_ready_a.migrator_role} IN SCHEMA public GRANT UPDATE ON SEQUENCES "
        f"TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a, "excess sequence privileges ['UPDATE']"
    )


def test_verifier_refuses_runtime_sequence_select_on_the_exposure_sequence(
    pg_ready_a,
):
    """The existing exposure sequence is USAGE-only for the runtime too."""
    _admin_exec(
        pg_ready_a,
        "GRANT SELECT ON SEQUENCE public.strategy_leg_exposures_id_seq "
        f"TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a,
        f"{pg_ready_a.app_role} has SELECT on the exposure id sequence",
    )


def test_verifier_refuses_topology_b_inheriting_membership(pg_ready):
    _admin_exec(
        pg_ready,
        f"GRANT {pg_ready.owner_role} TO {pg_ready.migrator_role} "
        "WITH INHERIT TRUE, SET TRUE, ADMIN FALSE",
    )
    _expect_application_refusal(pg_ready, "INHERIT TRUE")


def test_verifier_refuses_topology_b_login_owner(pg_ready):
    _admin_exec(pg_ready, f"ALTER ROLE {pg_ready.owner_role} LOGIN")
    _expect_application_refusal(pg_ready, "Topology B requires NOLOGIN")


def test_verifier_refuses_runtime_membership_of_owner(pg_ready):
    _admin_exec(
        pg_ready,
        f"GRANT {pg_ready.owner_role} TO {pg_ready.app_role}",
    )
    _expect_application_refusal(
        pg_ready, f"runtime role {pg_ready.app_role} is a member of {pg_ready.owner_role}"
    )


def test_verifier_refuses_runtime_create_on_public(pg_ready_a):
    _admin_exec(
        pg_ready_a, f"GRANT CREATE ON SCHEMA public TO {pg_ready_a.app_role}"
    )
    _expect_application_refusal(
        pg_ready_a,
        f"runtime role {pg_ready_a.app_role} effectively has CREATE on schema public",
    )


def test_verifier_refuses_runtime_createdb(pg_ready_a):
    _admin_exec(pg_ready_a, f"ALTER ROLE {pg_ready_a.app_role} CREATEDB")
    _expect_application_refusal(
        pg_ready_a, f"runtime identity {pg_ready_a.app_role} has CREATEDB"
    )


def test_verifier_refuses_runtime_createrole(pg_ready_a):
    _admin_exec(pg_ready_a, f"ALTER ROLE {pg_ready_a.app_role} CREATEROLE")
    _expect_application_refusal(
        pg_ready_a, f"runtime identity {pg_ready_a.app_role} has CREATEROLE"
    )


def test_verifier_refuses_runtime_bypassrls(pg_ready_a):
    _admin_exec(pg_ready_a, f"ALTER ROLE {pg_ready_a.app_role} BYPASSRLS")
    _expect_application_refusal(
        pg_ready_a, f"runtime identity {pg_ready_a.app_role} has BYPASSRLS"
    )


def test_verifier_refuses_runtime_sequence_update(pg_ready_a):
    _admin_exec(
        pg_ready_a,
        "GRANT UPDATE ON SEQUENCE public.strategy_leg_exposures_id_seq "
        f"TO {pg_ready_a.app_role}",
    )
    _expect_application_refusal(
        pg_ready_a,
        f"{pg_ready_a.app_role} has UPDATE on the exposure id sequence",
    )


def test_verifier_refuses_runtime_membership_of_any_role(pg_ready_a):
    """A membership outside migrator/owner is still an unreviewed path."""
    _admin_exec(
        pg_ready_a, f"GRANT pg_read_all_data TO {pg_ready_a.app_role}"
    )
    _expect_application_refusal(
        pg_ready_a,
        f"runtime role {pg_ready_a.app_role} is a member of pg_read_all_data",
    )


def test_verifier_refuses_transitive_migration_schema_access(pg_ready_a):
    """Access reached only through an intermediate role is still caught."""
    bridge = f"{pg_ready_a.app_role}_bridge"
    _admin_exec(pg_ready_a, f"CREATE ROLE {bridge} NOLOGIN")
    _admin_exec(
        pg_ready_a, f"GRANT USAGE ON SCHEMA migration_internal TO {bridge}"
    )
    _admin_exec(pg_ready_a, f"GRANT {bridge} TO {pg_ready_a.app_role}")
    try:
        _expect_application_refusal(
            pg_ready_a,
            f"runtime role {pg_ready_a.app_role} effectively has USAGE on migration_internal",
        )
    finally:
        _admin_exec(
            pg_ready_a, f"REVOKE USAGE ON SCHEMA migration_internal FROM {bridge}"
        )
        _admin_exec(pg_ready_a, f"DROP ROLE {bridge}")


def test_verifier_refuses_owner_membership_of_migrator(pg_ready):
    """PostgreSQL refuses the direct cycle; the verifier still states the rule.

    ``GRANT migrator TO owner`` cannot exist while ``migrator`` is a member of
    ``owner``: PostgreSQL rejects circular membership. The verifier's
    ``pg_has_role(owner, migrator, 'MEMBER')`` check is therefore
    defence-in-depth against a produced/imported state, and the constructible
    equivalent — owner reachable into migration privileges through an
    intermediate role — is the test below it.
    """
    import psycopg

    with _admin(pg_ready) as conn, pytest.raises(psycopg.Error) as exc:
        conn.execute(
            f"GRANT {pg_ready.migrator_role} TO {pg_ready.owner_role}"
        )
    assert "is a member of" in str(exc.value)
    _verify_application_matrix(pg_ready)


def test_verifier_refuses_owner_membership_path(pg_ready):
    """An intermediate role is enough to give the owner unintended access."""
    bridge = f"{pg_ready.owner_role}_bridge"
    _admin_exec(pg_ready, f"CREATE ROLE {bridge} NOLOGIN")
    _admin_exec(
        pg_ready, f"GRANT USAGE ON SCHEMA migration_internal TO {bridge}"
    )
    _admin_exec(pg_ready, f"GRANT {bridge} TO {pg_ready.owner_role}")
    try:
        _expect_application_refusal(
            pg_ready,
            f"owner role {pg_ready.owner_role} is a member of {bridge}",
        )
    finally:
        _admin_exec(
            pg_ready, f"REVOKE USAGE ON SCHEMA migration_internal FROM {bridge}"
        )
        _admin_exec(pg_ready, f"DROP ROLE {bridge}")


def test_verifier_refuses_owner_membership_of_unintended_role(pg_ready):
    _admin_exec(pg_ready, f"GRANT pg_read_all_data TO {pg_ready.owner_role}")
    _expect_application_refusal(
        pg_ready,
        f"owner role {pg_ready.owner_role} is a member of pg_read_all_data",
    )


def test_verifier_refuses_owner_createrole(pg_ready):
    _admin_exec(pg_ready, f"ALTER ROLE {pg_ready.owner_role} CREATEROLE")
    _expect_application_refusal(
        pg_ready, f"owner role {pg_ready.owner_role} has CREATEROLE"
    )


def test_verifier_refuses_owner_createdb(pg_ready):
    _admin_exec(pg_ready, f"ALTER ROLE {pg_ready.owner_role} CREATEDB")
    _expect_application_refusal(
        pg_ready, f"owner role {pg_ready.owner_role} has CREATEDB"
    )


def test_verifier_refuses_owner_migration_internal_access(pg_ready):
    _admin_exec(
        pg_ready,
        f"GRANT USAGE ON SCHEMA migration_internal TO {pg_ready.owner_role}",
    )
    _expect_application_refusal(
        pg_ready,
        f"owner role {pg_ready.owner_role} effectively has USAGE on migration_internal",
    )


def test_bad_privilege_matrix_aborts_the_guarded_upgrade(pg_topology_a):
    """An invalid identity is refused by the real path, before any lease work."""
    _bootstrap(pg_topology_a)
    db_module._run_alembic_migrations()
    # An accidental table grant is corrected by the §8.3 revokes that every
    # upgrade re-applies, so it cannot demonstrate enforcement. A superuser
    # attribute is not something the DDL path repairs, it makes the effective
    # matrix unprovable, and the connection-identity guard refuses it before
    # the lease is acquired — the refusal moved earlier on purpose.
    _admin_exec(
        pg_topology_a, f"ALTER ROLE {pg_topology_a.migrator_role} SUPERUSER"
    )
    result = support.run_cli(pg_topology_a, "upgrade", "head")
    if result.returncode == 0:
        raise AssertionError(
            "a bad application privilege matrix must abort the guarded upgrade"
        )
    output = result.stdout + result.stderr
    if "45004" not in output or "has SUPERUSER" not in output:
        raise AssertionError(f"unexpected refusal output: {output[-2000:]}")


# ---------------------------------------------------------------------------
# Cluster identity: deterministic system_identifier evidence
# ---------------------------------------------------------------------------


def test_both_identities_read_one_cluster_system_identifier(pg_ready_a):
    """Deterministic identity needs no superuser: both roles read the same id."""
    from sqlalchemy import create_engine

    migrator = create_engine(db_module.normalize_database_url(pg_ready_a.migrator_url))
    runtime = create_engine(db_module.normalize_database_url(pg_ready_a.app_url))
    try:
        with migrator.connect() as conn:
            migration_identity = db_module._logical_target_identity(conn)
        with runtime.connect() as conn:
            runtime_identity = db_module._logical_target_identity(conn)
    finally:
        migrator.dispose()
        runtime.dispose()

    if not migration_identity[2] or not runtime_identity[2]:
        raise AssertionError(
            "both identities must read pg_control_system().system_identifier on "
            f"stock PostgreSQL 16; got {migration_identity[2]!r} and "
            f"{runtime_identity[2]!r}"
        )
    assert migration_identity == runtime_identity
    if len(migration_identity) != len(db_module._TARGET_IDENTITY_FIELDS):
        raise AssertionError(
            "the identity must contain exactly "
            f"{db_module._TARGET_IDENTITY_FIELDS}, got {migration_identity!r}"
        )


def test_guarded_upgrade_refuses_runtime_public_create(pg_topology_a):
    """The real startup path refuses to commit an invalid runtime schema grant."""
    _bootstrap(pg_topology_a)
    db_module._run_alembic_migrations()
    _admin_exec(
        pg_topology_a,
        f"GRANT CREATE ON SCHEMA public TO {pg_topology_a.app_role}",
    )
    result = support.run_cli(pg_topology_a, "upgrade", "head")
    if result.returncode == 0:
        raise AssertionError(
            "a runtime CREATE on public must abort the guarded upgrade"
        )
    output = result.stdout + result.stderr
    if "45004" not in output or "application privilege verification failed" not in output:
        raise AssertionError(f"unexpected refusal output: {output[-2000:]}")


def test_logical_target_verification_uses_the_cluster_identifier(pg_ready_a):
    """The real guarded path publishes a restart-stable proven identity."""
    from sqlalchemy import create_engine

    engine = db_module._migration_engine()
    try:
        published = db_module._RUNTIME_TARGET_SIGNATURE[0]
        probe = create_engine(db_module.normalize_database_url(pg_ready_a.app_url))
        try:
            with probe.connect() as conn:
                live = db_module._logical_target_identity(conn)
                conn.rollback()
        finally:
            probe.dispose()
    finally:
        engine.dispose()
    if published is None:
        raise AssertionError("startup preflight did not publish a runtime identity")
    if not published[2]:
        raise AssertionError(
            f"the published identity carries no cluster identifier: {published!r}"
        )
    if published != live:
        raise AssertionError(
            "the published runtime identity does not match the live target: "
            f"{published!r} != {live!r}"
        )


def test_logical_target_refuses_a_different_cluster_identifier(
    pg_ready_a, monkeypatch
):
    from sqlalchemy import create_engine

    values = iter(["7710572404024957629", "7710894975794810555"])
    monkeypatch.setattr(
        db_module, "_cluster_system_identifier", lambda conn: next(values)
    )
    engine = create_engine(db_module.normalize_database_url(pg_ready_a.migrator_url))
    try:
        with pytest.raises(LeaseError) as exc:
            db_module._verify_logical_target(engine)
    finally:
        engine.dispose()
    _assert_sqlstate(exc, "45004")
    assert "cluster identifiers" in str(exc.value)


class _SqlstateError(Exception):
    """Minimal DBAPI error carrying the SQLSTATE the verifier inspects."""

    def __init__(self, sqlstate: str):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class _FailingConnection:
    """Connection whose identity query always raises a chosen SQLSTATE."""

    def __init__(self, sqlstate: str):
        self._sqlstate = sqlstate

    def exec_driver_sql(self, statement):
        from sqlalchemy.exc import DBAPIError

        raise DBAPIError(
            statement, {}, _SqlstateError(self._sqlstate), connection_invalidated=False
        )


def test_unreadable_cluster_identifier_is_refused_with_the_remedy():
    """42501 (revoked) and 42883 (absent) refuse instead of degrading."""
    for state in ("42501", "42883"):
        with pytest.raises(LeaseError) as exc:
            db_module._cluster_system_identifier(_FailingConnection(state))
        _assert_sqlstate(exc, "45004")
        message = str(exc.value)
        if state not in message:
            raise AssertionError(f"the refusal must name SQLSTATE {state}: {message}")
        if "grant EXECUTE on pg_control_system()" not in message:
            raise AssertionError(
                f"the refusal must name the one grant that restores it: {message}"
            )


def test_cluster_identifier_unexpected_error_fails_closed():
    """A connection failure must never be read as "the function is unavailable"."""
    with pytest.raises(LeaseError) as exc:
        db_module._cluster_system_identifier(_FailingConnection("08006"))
    _assert_sqlstate(exc, "45004")
    message = str(exc.value)
    if "08006" not in message or "refusing to prove the target" not in message:
        raise AssertionError(f"unexpected refusal message: {message}")


def test_logical_target_refuses_when_the_identifier_is_revoked(pg_ready_a):
    """The real documented revocation refuses instead of proving weakly.

    Postmaster start time is not identity: after a restart the weaker
    fingerprint would either reject the real target or accept another one, so
    an unreadable ``system_identifier`` fails closed with the exact grant.
    """
    from sqlalchemy import create_engine

    saved = db_module._RUNTIME_TARGET_SIGNATURE[0]
    _admin_exec(
        pg_ready_a,
        "REVOKE EXECUTE ON FUNCTION pg_control_system() FROM PUBLIC",
    )
    try:
        probe = create_engine(
            db_module.normalize_database_url(pg_ready_a.migrator_url)
        )
        try:
            with probe.connect() as conn:
                with pytest.raises(LeaseError) as exc:
                    db_module._cluster_system_identifier(conn)
        finally:
            probe.dispose()
        _assert_sqlstate(exc, "45004")
        if "grant EXECUTE on pg_control_system()" not in str(exc.value):
            raise AssertionError(f"unexpected refusal: {exc.value}")

        engine = create_engine(
            db_module.normalize_database_url(pg_ready_a.migrator_url)
        )
        try:
            with pytest.raises(LeaseError) as exc:
                db_module._verify_logical_target(engine)
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        if "system_identifier" not in str(exc.value):
            raise AssertionError(f"unexpected refusal: {exc.value}")
        if db_module._RUNTIME_TARGET_SIGNATURE[0] is not saved:
            raise AssertionError(
                "a failed re-proof must leave the previously proven reference "
                "in place (fail closed) instead of disabling the runtime "
                "target check"
            )
    finally:
        _admin_exec(
            pg_ready_a,
            "GRANT EXECUTE ON FUNCTION pg_control_system() TO PUBLIC",
        )
        db_module._RUNTIME_TARGET_SIGNATURE[0] = saved


def test_failed_reproof_keeps_the_previous_reference_and_a_retry_republishes(
    pg_ready_a, monkeypatch
):
    """A failed re-proof must not disarm the runtime guard in the same process.

    ``_RUNTIME_TARGET_SIGNATURE`` is the reference the runtime engine's connect
    listener compares every new connection against. It used to be cleared
    before the re-proof, so an exception in either preflight connection left it
    empty and a same-process retry then opened runtime connections with no
    target comparison at all. It is now published only after a fully
    successful proof, so the previous proven reference stays armed and the
    retry republishes it.
    """
    from sqlalchemy import create_engine

    proven_engine = db_module._migration_engine()
    proven_engine.dispose()
    proven = db_module._RUNTIME_TARGET_SIGNATURE[0]
    if proven is None:
        raise AssertionError("the guarded preflight did not publish a reference")

    values = iter(["7710572404024957629", "7710894975794810555"])
    monkeypatch.setattr(
        db_module, "_cluster_system_identifier", lambda conn: next(values)
    )
    failing = create_engine(db_module.normalize_database_url(pg_ready_a.migrator_url))
    try:
        with pytest.raises(LeaseError) as exc:
            db_module._verify_logical_target(failing)
    finally:
        failing.dispose()
    _assert_sqlstate(exc, "45004")
    if db_module._RUNTIME_TARGET_SIGNATURE[0] is not proven:
        raise AssertionError(
            "a failed re-proof must keep the previously proven reference armed, "
            f"got {db_module._RUNTIME_TARGET_SIGNATURE[0]!r}"
        )

    monkeypatch.undo()
    retried = db_module._migration_engine()
    try:
        republished = db_module._RUNTIME_TARGET_SIGNATURE[0]
    finally:
        retried.dispose()
    if republished is None:
        raise AssertionError("the same-process retry did not publish a reference")
    if republished != proven:
        raise AssertionError(
            f"the retry proved a different target: {republished!r} != {proven!r}"
        )


def test_logical_target_refuses_an_empty_cluster_identifier(
    pg_ready_a, monkeypatch
):
    """Even a reader that yields nothing must not become an accepted target."""
    from sqlalchemy import create_engine

    monkeypatch.setattr(db_module, "_cluster_system_identifier", lambda conn: None)
    engine = create_engine(db_module.normalize_database_url(pg_ready_a.migrator_url))
    try:
        with pytest.raises(LeaseError) as exc:
            db_module._verify_logical_target(engine)
    finally:
        engine.dispose()
    _assert_sqlstate(exc, "45004")
    if "cannot be identified across a restart" not in str(exc.value):
        raise AssertionError(f"unexpected refusal: {exc.value}")


# ---------------------------------------------------------------------------
# Deterministic two-process startup contention (PostgreSQL-observed)
# ---------------------------------------------------------------------------


def _with_application_name(url: str, name: str) -> str:
    from sqlalchemy.engine import make_url

    return (
        make_url(url)
        .update_query_dict({"application_name": name})
        .render_as_string(hide_password=False)
    )


def _startup_env(prov: support.Provisioned, name: str) -> dict[str, str]:
    return prov.env(
        STRIKENOVA_OWNER_ROLE=settings.STRIKENOVA_OWNER_ROLE,
        DATABASE_URL=_with_application_name(prov.app_url, name),
        STRIKENOVA_MIGRATION_DATABASE_URL=_with_application_name(
            prov.migrator_url, name
        ),
    )


def _activity(conn, name: str):
    return conn.execute(
        "SELECT pid, state, wait_event_type, wait_event, query "
        "FROM pg_stat_activity WHERE application_name = %s",
        (name,),
    ).fetchone()


def _wait_for(conn, predicate, *, deadline: float, description: str):
    while time.monotonic() < deadline:
        row = predicate()
        if row:
            return row
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {description}")


def _guard_key(conn) -> int:
    """The unsigned 64-bit key ``pg_advisory_xact_lock`` is given.

    ``pg_locks`` renders a 64-bit advisory key as an unsigned ``(classid << 32)
    | objid`` pair, while ``hashtextextended`` returns a signed bigint, so the
    expected value is folded into the same unsigned range.
    """
    key = conn.execute(
        "SELECT hashtextextended("
        "'strikenova:migration_internal:migration_guard', 0)"
    ).fetchone()[0]
    return key % (1 << 64)


def _advisory_granted(conn, pid: int, key: int, *, granted: bool) -> int:
    return conn.execute(
        "SELECT count(*) FROM pg_locks l WHERE l.pid = %s "
        "AND l.locktype = 'advisory' AND l.granted = %s "
        "AND (l.classid::bigint::numeric * 4294967296) "
        "+ l.objid::bigint::numeric = %s",
        (pid, granted, key),
    ).fetchone()[0]


def test_two_process_startup_serializes_the_per_user_backfill(pg_topology_a):
    """Deterministic overlap INSIDE the first protected per-user backfill.

    Worker A is paused by a database trigger on ``strategy_leg_exposures``
    that waits on an advisory lock held by this test. By the time it blocks, A
    has entered its first per-user transaction (``lease_enter_v1`` has taken
    the transaction advisory guard and the lease row lock) and performed real
    work (the INSERT that fired the trigger). Worker B is then observed by
    PostgreSQL waiting on the *admission* guard with no lease row lock, which
    is what proves the backfill is serialized, not merely the DDL. Releasing
    the lock proves B proceeds only after A releases ownership.

    The previous revision blocked A in its DDL transaction, which let A finish
    the whole backfill before B arrived: a regression that released the lease
    before the backfill would still have passed.
    """
    pg = pg_topology_a
    _bootstrap(pg)
    db_module._run_alembic_migrations()
    support.seed_legacy_users(pg.admin_database_url, users=2)

    worker = "from app.db import init_db; init_db()"
    env = _startup_env(pg, "sn145_worker_a")
    env_b = _startup_env(pg, "sn145_worker_b")
    procs: list[subprocess.Popen] = []
    blocker = psycopg.connect(pg.admin_database_url, autocommit=True)
    try:
        with psycopg.connect(pg.admin_database_url, autocommit=True) as setup:
            key = setup.execute(
                "SELECT hashtextextended("
                "'strikenova:issue145:backfill_pause', 0)"
            ).fetchone()[0]
            setup.execute(
                "CREATE OR REPLACE FUNCTION public._issue145_pause_insert() "
                "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "PERFORM pg_advisory_xact_lock(hashtextextended("
                "'strikenova:issue145:backfill_pause', 0)); "
                "RETURN NEW; END $$"
            )
            setup.execute(
                "CREATE TRIGGER _issue145_pause_trigger BEFORE INSERT ON "
                "public.strategy_leg_exposures FOR EACH ROW EXECUTE FUNCTION "
                "public._issue145_pause_insert()"
            )
        unsigned_pause = key % (1 << 64)
        blocker.execute("SELECT pg_advisory_lock(%s)", (key,))

        a = subprocess.Popen(
            [sys.executable, "-c", worker],
            cwd=os.getcwd(),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        procs.append(a)
        deadline = time.monotonic() + 90
        with psycopg.connect(pg.admin_database_url, autocommit=True) as observer:
            guardian = _guard_key(observer)

            # A is paused in the INSERT inside its first per-user transaction.
            row_a = _wait_for(
                observer,
                lambda: (
                    row
                    if (row := _activity(observer, "sn145_worker_a"))
                    and row[2] == "Lock"
                    and _advisory_granted(
                        observer, row[0], unsigned_pause, granted=False
                    )
                    else None
                ),
                deadline=deadline,
                description="worker A to pause inside its first backfill insert",
            )
            pid_a = row_a[0]
            if not _advisory_granted(observer, pid_a, guardian, granted=True):
                raise AssertionError(
                    "worker A does not hold the admission guard while paused in "
                    "the backfill"
                )
            hold = observer.execute(
                "SELECT count(*) FROM pg_locks l WHERE l.pid = %s "
                "AND l.relation = 'migration_internal.migration_lease'::regclass "
                "AND l.granted",
                (pid_a,),
            ).fetchone()[0]
            if not hold:
                raise AssertionError(
                    "worker A does not own the lease row while paused in the "
                    "protected backfill"
                )

            # A granted row-level lock is not a pg_locks row, so prove the
            # lock by trying to take it: an observer transaction must get
            # SQLSTATE 55P03 on the exact lease row while A owns it.
            probe = psycopg.connect(pg.admin_database_url)
            try:
                with pytest.raises(psycopg.errors.LockNotAvailable) as probe_exc:
                    probe.execute(
                        "SELECT 1 FROM migration_internal.migration_lease "
                        "WHERE lease_name = 'migration-lease' FOR UPDATE NOWAIT"
                    ).fetchone()
                if probe_exc.value.sqlstate != "55P03":
                    raise AssertionError(
                        "the row-lock probe failed with SQLSTATE "
                        f"{probe_exc.value.sqlstate}, expected 55P03"
                    )
            finally:
                probe.rollback()
                probe.close()

            b = subprocess.Popen(
                [sys.executable, "-c", worker],
                cwd=os.getcwd(),
                env=env_b,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append(b)

            row_b = _wait_for(
                observer,
                lambda: (
                    row
                    if (row := _activity(observer, "sn145_worker_b"))
                    and _advisory_granted(observer, row[0], guardian, granted=False)
                    else None
                ),
                deadline=deadline,
                description="worker B to wait for lease admission",
            )
            pid_b = row_b[0]
            row_locks_b = observer.execute(
                "SELECT count(*) FROM pg_locks l WHERE l.pid = %s "
                "AND l.relation = 'migration_internal.migration_lease'::regclass",
                (pid_b,),
            ).fetchone()[0]
            if row_locks_b:
                raise AssertionError(
                    "worker B reached the lease row before worker A released it"
                )
            if a.poll() is not None:
                raise AssertionError(
                    "worker A finished while it was supposed to be paused in the "
                    "backfill"
                )
            still_owned = observer.execute(
                "SELECT count(*) FROM pg_locks l WHERE l.pid = %s "
                "AND l.relation = 'migration_internal.migration_lease'::regclass "
                "AND l.granted",
                (pid_a,),
            ).fetchone()[0]
            if not still_owned:
                raise AssertionError(
                    "worker A lost the lease while worker B was waiting"
                )

        # Resume A. Only now may B be admitted and finish.
        blocker.execute("SELECT pg_advisory_unlock(%s)", (key,))

        for proc in procs:
            stdout, stderr = proc.communicate(timeout=240)
            output = stdout + stderr
            if proc.returncode != 0:
                raise AssertionError(
                    f"startup worker failed rc={proc.returncode}: {output[-2000:]}"
                )
            if "23505" in output:
                raise AssertionError("startup workers reported SQLSTATE 23505")

        # Negative control: once A (and B) released the lease, the same exact
        # row probe must succeed rather than raise 55P03.
        after = psycopg.connect(pg.admin_database_url)
        try:
            after.execute(
                "SELECT 1 FROM migration_internal.migration_lease "
                "WHERE lease_name = 'migration-lease' FOR UPDATE NOWAIT"
            ).fetchone()
        finally:
            after.rollback()
            after.close()

        counts = _exposure_counts(pg)
        if counts != {f"issue145-user-{u}": 1 for u in (1, 2)}:
            raise AssertionError(f"unexpected exposure ledger after contention: {counts}")
        unowned, _, _, _ = _lease_row(pg)
        if not unowned:
            raise AssertionError("the lease was left owned after both workers exited")
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=30)
        try:
            blocker.execute("SELECT pg_advisory_unlock_all()")
        except Exception:  # noqa: BLE001 - cleanup must not mask the result
            pass
        blocker.close()
        try:
            with psycopg.connect(pg.admin_database_url, autocommit=True) as cleanup:
                cleanup.execute(
                    "DROP TRIGGER IF EXISTS _issue145_pause_trigger "
                    "ON public.strategy_leg_exposures"
                )
                cleanup.execute(
                    "DROP FUNCTION IF EXISTS public._issue145_pause_insert()"
                )
        except Exception:  # noqa: BLE001 - the disposable database is dropped too
            pass


# ---------------------------------------------------------------------------
# Actual connection identity (ADR-018 §8.1): the session, not just the URL
# ---------------------------------------------------------------------------


def _login_url(prov: support.Provisioned, role: str, password: str) -> str:
    from sqlalchemy.engine import make_url

    return make_url(prov.admin_url).set(
        username=role, password=password, database=prov.database
    ).render_as_string(hide_password=False)


def _create_login(prov: support.Provisioned, suffix: str) -> tuple[str, str]:
    """Create an ordinary LOGIN role in the disposable server; return its URL."""
    import secrets

    role = f"{prov.prefix}_{suffix}"
    password = secrets.token_hex(16)
    _admin_exec(prov, f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    return role, _login_url(prov, role, password)


def _startup_state(prov: support.Provisioned) -> dict:
    """Lease ownership/generation, schema version and application data.

    Read over the disposable admin connection: the Topology B migrator is not
    granted ``alembic_version``, and the observation itself must not depend on
    the privileges under test.
    """
    with _admin(prov) as conn:
        version = conn.execute(
            "SELECT version_num FROM public.alembic_version"
        ).fetchone()
        positions = conn.execute("SELECT count(*) FROM public.positions").fetchone()[0]
    return {
        "lease": _lease_row(prov),
        "alembic_version": version[0] if version else None,
        "positions": int(positions),
        "exposures": _exposure_counts(prov),
    }


def _assert_startup_refused(
    prov: support.Provisioned, migration_url: str, *fragments: str
) -> str:
    """Run the real startup path with a wrong migration login and prove no work."""
    before = _startup_state(prov)
    result = run_module(
        prov,
        ["app.migrate", "upgrade", "head"],
        STRIKENOVA_MIGRATION_DATABASE_URL=migration_url,
    )
    output = result.stdout + result.stderr
    if result.returncode == 0:
        raise AssertionError(f"startup must refuse the wrong identity: {output[-2000:]}")
    if "45004" not in output:
        raise AssertionError(f"expected SQLSTATE 45004 in the refusal: {output[-2000:]}")
    for fragment in fragments:
        if fragment not in output:
            raise AssertionError(
                f"expected {fragment!r} in the refusal output: {output[-2000:]}"
            )
    after = _startup_state(prov)
    if after != before:
        raise AssertionError(f"a refused startup changed state: {before} -> {after}")
    return output


def test_startup_refuses_the_superuser_login_before_any_work(pg_ready):
    """The admin/superuser login is not the configured migrator."""
    _assert_startup_refused(
        pg_ready,
        pg_ready.admin_database_url,
        "not the configured migration identity",
    )


def test_startup_refuses_an_unrelated_login_before_any_work(pg_ready):
    role, url = _create_login(pg_ready, "outsider")
    try:
        _assert_startup_refused(
            pg_ready, url, "not the configured migration identity"
        )
    finally:
        _admin_exec(pg_ready, f"DROP ROLE IF EXISTS {role}")


def test_startup_refuses_a_login_holding_migrator_membership(pg_ready):
    """Membership must not let another login pass as the migrator."""
    from sqlalchemy import create_engine

    role, url = _create_login(pg_ready, "member")
    _admin_exec(
        pg_ready,
        f"GRANT {pg_ready.migrator_role} TO {role} WITH INHERIT TRUE, SET TRUE",
    )
    try:
        _assert_startup_refused(
            pg_ready, url, "not the configured migration identity"
        )
        # The membership does not help even when the login elevates itself:
        # session_user still names the unapproved login, so the session check
        # refuses before any statement of the migration path can run.
        engine = create_engine(db_module.normalize_database_url(url))
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql(f"SET ROLE {pg_ready.migrator_role}")
                with pytest.raises(LeaseError) as exc:
                    db_module._assert_migration_session_identity(
                        conn, stage="the membership test connection"
                    )
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        message = str(exc.value)
        if "session_user" not in message or role not in message:
            raise AssertionError(f"unexpected identity refusal: {message}")
    finally:
        _admin_exec(pg_ready, f"REVOKE {pg_ready.migrator_role} FROM {role}")
        _admin_exec(pg_ready, f"DROP ROLE IF EXISTS {role}")


def test_startup_refuses_a_superuser_migration_role(pg_ready):
    """A URL naming the migrator is still refused if that role is a superuser."""
    _admin_exec(pg_ready, f"ALTER ROLE {pg_ready.migrator_role} SUPERUSER")
    _assert_startup_refused(pg_ready, pg_ready.migrator_url, "has SUPERUSER")


def test_session_identity_accepts_the_migrator_connection(pg_ready_a):
    engine = _application_check_connection(pg_ready_a)
    try:
        with engine.connect() as conn:
            db_module._assert_migration_session_identity(
                conn, stage="the positive control connection"
            )
    finally:
        engine.dispose()


def test_verifier_refuses_a_non_login_migration_identity(pg_ready):
    role = f"{pg_ready.prefix}_nologin"
    _admin_exec(pg_ready, f"CREATE ROLE {role} NOLOGIN")
    try:
        engine = _application_check_connection(pg_ready)
        try:
            with engine.connect() as conn, pytest.raises(LeaseError) as exc:
                lease_mod.verify_application_privileges(
                    conn,
                    migrator_role=role,
                    runtime_role=pg_ready.app_role,
                    owner_role=None,
                )
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        if "is not a LOGIN role" not in str(exc.value):
            raise AssertionError(f"unexpected refusal: {exc.value}")
    finally:
        _admin_exec(pg_ready, f"DROP ROLE IF EXISTS {role}")


def test_verifier_refuses_unexpected_incoming_migrator_membership(pg_ready_a):
    """Topology A: no second role may inherit or assume the migrator."""
    role, _ = _create_login(pg_ready_a, "inheritor")
    _admin_exec(pg_ready_a, f"GRANT {pg_ready_a.migrator_role} TO {role}")
    try:
        _expect_application_refusal(
            pg_ready_a,
            f"roles ['{role}'] are members of the migration identity "
            f"{pg_ready_a.migrator_role}",
        )
    finally:
        _admin_exec(pg_ready_a, f"REVOKE {pg_ready_a.migrator_role} FROM {role}")
        _admin_exec(pg_ready_a, f"DROP ROLE IF EXISTS {role}")


def test_verifier_refuses_unexpected_incoming_owner_membership(pg_ready):
    """Topology B: the migrator is the owner role's only approved member."""
    role, _ = _create_login(pg_ready, "co_owner")
    _admin_exec(pg_ready, f"GRANT {pg_ready.owner_role} TO {role}")
    try:
        _expect_application_refusal(
            pg_ready,
            f"roles ['{role}'] are members of the owner role {pg_ready.owner_role}",
        )
    finally:
        _admin_exec(pg_ready, f"REVOKE {pg_ready.owner_role} FROM {role}")
        _admin_exec(pg_ready, f"DROP ROLE IF EXISTS {role}")


# ---------------------------------------------------------------------------
# Neon bootstrap membership (ADR-017/018 amendment, 2026-12-03)
# ---------------------------------------------------------------------------
#
# Neon's provisioning identity holds an ADMIN-only, non-inheriting,
# non-settable membership in every role it creates, granted by the project
# superuser. Those rows cannot be revoked from inside the project, so the
# verifier accepts exactly that shape and nothing else -- exact grantor, exact
# grantee, exact target role and exact options.
#
# The production literals (``cloud_admin`` / ``strikenova_prod_owner``) are
# asserted by the DB-free contract test in ``test_migration_serialization``.
# Here the exception's two names are pointed at roles this disposable cluster
# really has -- the admin login as grantor, a uniquely named NOLOGIN role as
# grantee -- so the accepted and refused paths run through ``pg_auth_members``
# rather than a stub, and no test depends on a role the cluster already has.

def _ensure_loginless_role(prov: support.Provisioned, role: str) -> None:
    """Create ``role`` (NOLOGIN) once in the disposable cluster.

    The role name is interpolated through psycopg's identifier composition,
    never as a SQL literal, so a generated name can never change the statement.
    """
    with _admin(prov) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchone()
        if not exists:
            conn.execute(
                psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(
                    psycopg.sql.Identifier(role)
                )
            )


def _drop_loginless_role(prov: support.Provisioned, role: str) -> None:
    with _admin(prov) as conn:
        conn.execute(
            psycopg.sql.SQL("DROP ROLE IF EXISTS {}").format(
                psycopg.sql.Identifier(role)
            )
        )


@pytest.fixture
def neon_bootstrap(monkeypatch):
    """Point the exception at a real grantor and grantee in this cluster.

    Every role the fixture creates is tracked and dropped again at teardown,
    whether or not the test's own cleanup ran (``_bootstrap_rows`` already
    drops the grantee, so the teardown drop is ``IF EXISTS`` and safe on the
    already-removed path). No test role survives a failing assertion.
    """

    created: list[tuple[support.Provisioned, str]] = []

    def configure(prov: support.Provisioned) -> str:
        with _admin(prov) as conn:
            grantor = conn.execute("SELECT current_user").fetchone()[0]
        member = f"{prov.prefix}_neon_provisioner"
        _ensure_loginless_role(prov, member)
        created.append((prov, member))
        monkeypatch.setattr(lease_mod, "NEON_BOOTSTRAP_GRANTOR", grantor)
        monkeypatch.setattr(lease_mod, "NEON_BOOTSTRAP_GRANTEE", member)
        return member

    yield configure

    for prov, role in created:
        _drop_loginless_role(prov, role)


@contextlib.contextmanager
def _bootstrap_rows(
    prov: support.Provisioned,
    member: str,
    targets,
    *,
    admin: bool = True,
    inherit: bool = False,
    set_role: bool = False,
):
    """Create real bootstrap rows, then remove every trace of them."""
    try:
        for target in targets:
            _admin_exec(
                prov,
                f"GRANT {target} TO {member} "
                f"WITH INHERIT {'TRUE' if inherit else 'FALSE'}, "
                f"SET {'TRUE' if set_role else 'FALSE'}, "
                f"ADMIN {'TRUE' if admin else 'FALSE'}",
            )
        yield
    finally:
        with _admin(prov) as conn:
            rows = conn.execute(
                "SELECT target.rolname, grantor.rolname FROM pg_auth_members m "
                "JOIN pg_roles target ON target.oid = m.roleid "
                "JOIN pg_roles grantor ON grantor.oid = m.grantor "
                "WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = %s)",
                (member,),
            ).fetchall()
        for target, row_grantor in rows:
            _admin_exec(
                prov, f"REVOKE {target} FROM {member} GRANTED BY {row_grantor}"
            )
        _drop_loginless_role(prov, member)


def test_verifier_accepts_the_neon_bootstrap_memberships(pg_ready, neon_bootstrap):
    """Topology B accepts the three exact provisioning rows, matrix unchanged."""
    member = neon_bootstrap(pg_ready)
    _verify_application_matrix(pg_ready)
    with _bootstrap_rows(
        pg_ready,
        member,
        [pg_ready.owner_role, pg_ready.migrator_role, pg_ready.app_role],
    ):
        _verify_application_matrix(pg_ready)


def test_verifier_accepts_the_neon_bootstrap_memberships_in_topology_a(
    pg_ready_a, neon_bootstrap
):
    """Topology A accepts the same rows on the roles it actually has."""
    member = neon_bootstrap(pg_ready_a)
    with _bootstrap_rows(
        pg_ready_a, member, [pg_ready_a.migrator_role, pg_ready_a.app_role]
    ):
        _verify_application_matrix(pg_ready_a)


def test_verifier_refuses_a_bootstrap_row_from_an_unknown_grantor(
    pg_ready, neon_bootstrap, monkeypatch
):
    """Only ``cloud_admin`` -- the project superuser -- may be the grantor."""
    member = neon_bootstrap(pg_ready)
    monkeypatch.setattr(
        lease_mod, "NEON_BOOTSTRAP_GRANTOR", f"{pg_ready.prefix}_elsewhere"
    )
    with _bootstrap_rows(pg_ready, member, [pg_ready.migrator_role]):
        _expect_application_refusal(pg_ready, "is not the accepted shape")


def test_verifier_refuses_a_bootstrap_row_for_an_unknown_grantee(
    pg_ready, neon_bootstrap
):
    """A different non-login grantee is an ordinary unexpected member."""
    neon_bootstrap(pg_ready)
    other = f"{pg_ready.prefix}_neon_other"
    _ensure_loginless_role(pg_ready, other)
    try:
        with _bootstrap_rows(pg_ready, other, [pg_ready.migrator_role]):
            _expect_application_refusal(
                pg_ready,
                f"roles ['{other}'] are members of the migration identity "
                f"{pg_ready.migrator_role}",
            )
    finally:
        _drop_loginless_role(pg_ready, other)


def test_verifier_refuses_a_bootstrap_membership_of_an_unapproved_role(
    pg_ready, neon_bootstrap
):
    """A provisioning row on a role outside the topology still refuses."""
    member = neon_bootstrap(pg_ready)
    unrelated = f"{pg_ready.prefix}_neon_unrelated"
    _ensure_loginless_role(pg_ready, unrelated)
    try:
        with _bootstrap_rows(pg_ready, member, [unrelated]):
            _expect_application_refusal(
                pg_ready,
                f"provisioning identity {member} is a member of {unrelated}",
            )
    finally:
        _drop_loginless_role(pg_ready, unrelated)


def test_verifier_refuses_an_unapproved_provisioning_target_in_topology_a(
    pg_ready_a, neon_bootstrap
):
    """Topology A: the provisioning identity may not hold any other role.

    OCR suggested the exact Neon bootstrap shape could be accepted on an
    arbitrary role because ``_is_neon_bootstrap_membership`` only pins grantor,
    grantee and options. The outgoing-membership check must catch it: here the
    provisioning identity is granted an unrelated role (outside the active
    topology) with exactly ``ADMIN TRUE, SET FALSE, INHERIT FALSE``, and the
    real verifier must fail closed with 45004 naming that target.
    """
    member = neon_bootstrap(pg_ready_a)
    unrelated = f"{pg_ready_a.prefix}_neon_unrelated_a"
    _ensure_loginless_role(pg_ready_a, unrelated)
    try:
        with _bootstrap_rows(pg_ready_a, member, [unrelated]):
            _expect_application_refusal(
                pg_ready_a,
                f"provisioning identity {member} is a member of {unrelated}",
            )
    finally:
        _drop_loginless_role(pg_ready_a, unrelated)


@pytest.mark.parametrize(
    "options, option_name",
    [
        ({"admin": False}, "ADMIN FALSE"),
        ({"set_role": True}, "SET TRUE"),
        ({"inherit": True}, "INHERIT TRUE"),
    ],
)
def test_verifier_refuses_bootstrap_rows_with_unexpected_options(
    pg_ready, neon_bootstrap, options, option_name
):
    """ADMIN TRUE, SET FALSE and INHERIT FALSE are all mandatory."""
    member = neon_bootstrap(pg_ready)
    with _bootstrap_rows(pg_ready, member, [pg_ready.migrator_role], **options):
        message = _expect_application_refusal(
            pg_ready, "is not the accepted shape"
        )
    if option_name not in message:
        raise AssertionError(f"expected {option_name} in the refusal: {message}")


def test_verifier_refuses_an_extra_incoming_member_beside_the_bootstrap_rows(
    pg_ready, neon_bootstrap
):
    """The exception does not make the owner role open to other members."""
    member = neon_bootstrap(pg_ready)
    role, _ = _create_login(pg_ready, "neon_outsider")
    try:
        with _bootstrap_rows(
            pg_ready,
            member,
            [pg_ready.owner_role, pg_ready.migrator_role, pg_ready.app_role],
        ):
            _admin_exec(pg_ready, f"GRANT {pg_ready.owner_role} TO {role}")
            try:
                _expect_application_refusal(
                    pg_ready,
                    f"roles ['{role}'] are members of the owner role "
                    f"{pg_ready.owner_role}",
                )
            finally:
                _admin_exec(
                    pg_ready, f"REVOKE {pg_ready.owner_role} FROM {role}"
                )
    finally:
        _drop_loginless_role(pg_ready, role)


def test_verifier_refuses_a_login_granted_the_runtime_role(pg_ready):
    """No role may inherit or assume the runtime identity either."""
    role, _ = _create_login(pg_ready, "runtime_holder")
    try:
        _admin_exec(pg_ready, f"GRANT {pg_ready.app_role} TO {role}")
        _expect_application_refusal(
            pg_ready,
            f"roles ['{role}'] are members of the runtime role {pg_ready.app_role}",
        )
    finally:
        _admin_exec(pg_ready, f"REVOKE {pg_ready.app_role} FROM {role}")
        _drop_loginless_role(pg_ready, role)


def test_verifier_refuses_a_duplicated_migrator_owner_membership(pg_ready):
    """A second row for the same pair, from another grantor, is refused."""
    second = f"{pg_ready.prefix}_second_grantor"
    _ensure_loginless_role(pg_ready, second)
    _admin_exec(
        pg_ready,
        f"GRANT {pg_ready.owner_role} TO {second} "
        "WITH INHERIT FALSE, SET FALSE, ADMIN TRUE",
    )
    try:
        _admin_exec(
            pg_ready,
            f"GRANT {pg_ready.owner_role} TO {pg_ready.migrator_role} "
            "WITH INHERIT FALSE, SET TRUE, ADMIN FALSE "
            f"GRANTED BY {second}",
        )
        try:
            _expect_application_refusal(
                pg_ready, "Topology B requires exactly one membership"
            )
        finally:
            _admin_exec(
                pg_ready,
                f"REVOKE {pg_ready.owner_role} FROM {pg_ready.migrator_role} "
                f"GRANTED BY {second}",
            )
    finally:
        _admin_exec(pg_ready, f"REVOKE {pg_ready.owner_role} FROM {second}")
        _drop_loginless_role(pg_ready, second)


def test_verifier_refuses_a_missing_migrator_owner_membership(pg_ready):
    """The required SET-only membership must actually be present."""
    _admin_exec(
        pg_ready,
        f"REVOKE {pg_ready.owner_role} FROM {pg_ready.migrator_role}",
    )
    _expect_application_refusal(
        pg_ready, "Topology B requires exactly one membership"
    )


# ---------------------------------------------------------------------------
# Column-level privilege bypass (ADR §8.3 table matrix is not the whole ACL)
# ---------------------------------------------------------------------------


def test_verifier_refuses_column_level_migrator_update_topology_b(pg_ready):
    _admin_exec(
        pg_ready,
        f"GRANT UPDATE (status) ON TABLE public.positions TO {pg_ready.migrator_role}",
    )
    try:
        _expect_application_refusal(
            pg_ready,
            "column-level UPDATE on public.positions.status",
        )
    finally:
        _admin_exec(
            pg_ready,
            f"REVOKE UPDATE (status) ON TABLE public.positions "
            f"FROM {pg_ready.migrator_role}",
        )


def test_verifier_refuses_column_level_migrator_references_topology_b(pg_ready):
    _admin_exec(
        pg_ready,
        f"GRANT REFERENCES (status) ON TABLE public.positions "
        f"TO {pg_ready.migrator_role}",
    )
    try:
        _expect_application_refusal(
            pg_ready,
            "column-level REFERENCES on public.positions.status",
        )
    finally:
        _admin_exec(
            pg_ready,
            f"REVOKE REFERENCES (status) ON TABLE public.positions "
            f"FROM {pg_ready.migrator_role}",
        )


def test_verifier_refuses_column_level_migrator_update_topology_a(pg_ready_a):
    """Topology A's owner-only restriction is also checked per column."""
    _admin_exec(
        pg_ready_a,
        f"GRANT UPDATE (status) ON TABLE public.positions "
        f"TO {pg_ready_a.migrator_role}",
    )
    try:
        _expect_application_refusal(
            pg_ready_a,
            "column-level UPDATE on public.positions.status",
        )
    finally:
        _admin_exec(
            pg_ready_a,
            f"REVOKE UPDATE (status) ON TABLE public.positions "
            f"FROM {pg_ready_a.migrator_role}",
        )


def test_column_level_update_aborts_the_guarded_upgrade(pg):
    """A column-level bypass cannot reach a commit through the startup path.

    Topology B's guarded upgrade installs its four grants but never an UPDATE
    grant, so a column-level UPDATE survives the topology step and the
    in-transaction verifier must abort the whole migration.
    """
    _bootstrap(pg)
    db_module._run_alembic_migrations()
    _admin_exec(
        pg,
        f"GRANT UPDATE (status) ON TABLE public.positions TO {pg.migrator_role}",
    )
    try:
        with pytest.raises(LeaseError) as exc:
            db_module._run_alembic_migrations()
        _assert_sqlstate(exc, "45004")
        if "column-level UPDATE" not in str(exc.value):
            raise AssertionError(f"unexpected refusal: {exc.value}")
        unowned, generation, _, _ = _lease_row(pg)
        if not unowned or generation != 2:
            raise AssertionError(
                "the aborted migration left the lease owned or did not "
                f"release the acquisition (unowned={unowned} generation={generation})"
            )
    finally:
        _admin_exec(
            pg,
            f"REVOKE UPDATE (status) ON TABLE public.positions "
            f"FROM {pg.migrator_role}",
        )


# ---------------------------------------------------------------------------
# Protocol mirror consistency (lease row vs control row)
# ---------------------------------------------------------------------------


def test_verify_refuses_an_inconsistent_protocol_mirror_without_repair(pg_ready):
    """A version-2 lease row under a version-1 control row must fail closed.

    Both rows are individually valid, but ``lease_acquire_v1`` compares them,
    so the next admission would fail 45006. Verification must catch the pair
    and roll back without changing either row.
    """
    with psycopg.connect(pg_ready.admin_database_url) as conn:
        control_before = conn.execute(
            "SELECT installed_version, min_supported_version, "
            "max_supported_version, barrier_state, bootstrap_state "
            "FROM migration_internal.lease_protocol"
        ).fetchone()
        lease_before = conn.execute(
            "SELECT protocol_version, owner_token_hash, generation "
            "FROM migration_internal.migration_lease"
        ).fetchone()
        conn.execute(
            "UPDATE migration_internal.migration_lease SET protocol_version = 2"
        )
        conn.commit()
    try:
        message = _verify_refusal(pg_ready)
        if "does not match the installed protocol" not in message:
            raise AssertionError(f"unexpected refusal: {message}")
        with psycopg.connect(pg_ready.admin_database_url) as conn:
            control_after = conn.execute(
                "SELECT installed_version, min_supported_version, "
                "max_supported_version, barrier_state, bootstrap_state "
                "FROM migration_internal.lease_protocol"
            ).fetchone()
            lease_after = conn.execute(
                "SELECT protocol_version, owner_token_hash, generation "
                "FROM migration_internal.migration_lease"
            ).fetchone()
        if control_after != control_before:
            raise AssertionError(
                f"verification changed the control row: {control_before} -> "
                f"{control_after}"
            )
        if lease_after[0] != 2 or lease_after[1:] != lease_before[1:]:
            raise AssertionError(
                "verification silently repaired the mismatched lease row: "
                f"{lease_after}"
            )
    finally:
        _admin_exec(
            pg_ready,
            "UPDATE migration_internal.migration_lease SET protocol_version = 1",
        )


# ---------------------------------------------------------------------------
# Runtime identity is read from the connection, not from the URL
# ---------------------------------------------------------------------------


def test_runtime_engine_refuses_a_query_parameter_identity_override(pg_ready):
    """A URL that authenticates as the migrator cannot pass as the runtime.

    SQLAlchemy/psycopg merges ``?user=`` into the connect arguments, so the
    URL's authority username is not the principal that actually logs in.
    """
    from sqlalchemy.engine import make_url

    url = (
        make_url(pg_ready.app_url)
        .set(password=pg_ready.migrator_password)
        .update_query_dict({"user": pg_ready.migrator_role})
        .render_as_string(hide_password=False)
    )
    engine = db_module._create_runtime_engine(db_module.normalize_database_url(url))
    try:
        with pytest.raises(LeaseError) as exc:
            with engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
    finally:
        engine.dispose()
    _assert_sqlstate(exc, "45004")
    message = str(exc.value)
    if pg_ready.migrator_role not in message:
        raise AssertionError(f"unexpected refusal: {message}")
    if "runtime identity" not in message:
        raise AssertionError(f"unexpected refusal: {message}")
    if pg_ready.migrator_password in message:
        raise AssertionError("the refusal leaked a password")


def test_verified_runtime_role_comes_from_the_live_session(pg_ready):
    """The verifier uses the authenticated principal, and it is the app role."""
    if db_module._verified_runtime_role() != pg_ready.app_role:
        raise AssertionError("the verified runtime role is not the app role")


# ---------------------------------------------------------------------------
# ConfigParser interpolation: URL-encoded credentials on the guarded path
# ---------------------------------------------------------------------------


def test_guarded_upgrade_accepts_url_encoded_credentials(pg_ready, monkeypatch):
    """A password containing ``%40`` must not be interpreted by ConfigParser.

    The guarded PostgreSQL path supplies a live connection to ``env.py``, so
    the credential-bearing URL is never passed to ``set_main_option``. Before
    the correction, ``%40`` raised an interpolation error before the lease.
    """
    from sqlalchemy.engine import make_url

    password = "a@b%40c"
    _admin_exec(
        pg_ready,
        f"ALTER ROLE {pg_ready.migrator_role} PASSWORD '{password}'",
    )
    url = (
        make_url(pg_ready.migrator_url)
        .set(password=password)
        .render_as_string(hide_password=False)
    )
    if "%" not in url:
        raise AssertionError("the test URL did not encode the special characters")
    if make_url(url).password != password:
        raise AssertionError("the URL round-trip changed the password")
    monkeypatch.setattr(settings, "STRIKENOVA_MIGRATION_DATABASE_URL", url)
    try:
        db_module._run_alembic_migrations()
    finally:
        # Restore the fixture's password: the helper connections (and the
        # fixture teardown) still use ``migrator_url``. A real deployment does
        # not rotate the login as part of a migration; this only isolates the
        # interpolation test.
        _admin_exec(
            pg_ready,
            f"ALTER ROLE {pg_ready.migrator_role} "
            f"PASSWORD '{pg_ready.migrator_password}'",
        )
    unowned, _, _, _ = _lease_row(pg_ready)
    if not unowned:
        raise AssertionError("the lease was not released after the guarded upgrade")


def test_new_migration_connection_must_reach_the_proven_database(pg_ready_a):
    """A later connection to another database is rejected before any statement.

    The guard records the preflight signature and re-reads it on every new
    migration connection. Pointing the same guard at a database other than the
    one it proved must fail closed, which is the failover/substitution case.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    other = support.provision(topology=support.TOPOLOGY_A)
    try:
        other_engine = create_engine(
            db_module.normalize_database_url(other.migrator_url),
            poolclass=NullPool,
        )
        try:
            with other_engine.connect() as conn:
                other_signature = db_module._logical_target_identity(conn)
                conn.rollback()
        finally:
            other_engine.dispose()
        if other_signature[0] == pg_ready_a.database:
            raise AssertionError("the substitution test did not use another database")

        holder = [other_signature]
        engine = create_engine(
            db_module.normalize_database_url(pg_ready_a.migrator_url),
            poolclass=NullPool,
        )
        db_module._install_migration_identity_guard(engine, holder)
        try:
            with pytest.raises(LeaseError) as exc:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        message = str(exc.value)
        if "does not reach the same PostgreSQL cluster/database" not in message:
            raise AssertionError(f"unexpected refusal: {message}")
    finally:
        support.drop(other)


def test_new_runtime_connection_must_reach_the_proven_target(pg_ready):
    """A correctly authenticated runtime connection to another target is refused.

    The runtime listener now compares every new connection with the signature
    startup preflight proved. Tampering only the expected signature exercises
    the deterministic rejection a provider failover to another cluster would
    produce, without needing a second cluster.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    migrator = create_engine(
        db_module.normalize_database_url(pg_ready.migrator_url), poolclass=NullPool
    )
    try:
        with migrator.connect() as conn:
            actual = db_module._logical_target_identity(conn)
            conn.rollback()
    finally:
        migrator.dispose()

    saved = db_module._RUNTIME_TARGET_SIGNATURE[0]
    try:
        db_module._RUNTIME_TARGET_SIGNATURE[0] = (
            actual[0],
            actual[1],
            "different-cluster-identifier",
        )
        engine = db_module._create_runtime_engine(
            db_module.normalize_database_url(pg_ready.app_url)
        )
        try:
            with pytest.raises(LeaseError) as exc:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        message = str(exc.value)
        if "unproven target" not in message:
            raise AssertionError(f"unexpected refusal: {message}")
        if pg_ready.app_password in message:
            raise AssertionError("the runtime target refusal leaked a password")

        # Positive control: the proven signature accepts the same connection.
        db_module._RUNTIME_TARGET_SIGNATURE[0] = actual
        engine = db_module._create_runtime_engine(
            db_module.normalize_database_url(pg_ready.app_url)
        )
        try:
            with engine.connect() as conn:
                if conn.exec_driver_sql("SELECT 1").scalar() != 1:
                    raise AssertionError("the proven runtime connection did not work")
        finally:
            engine.dispose()
    finally:
        db_module._RUNTIME_TARGET_SIGNATURE[0] = saved


def test_runtime_target_holder_flip_after_capture_is_refused(pg_ready, monkeypatch):
    """A holder flip after the snapshot is captured must still be refused.

    The guard reads the proven signature into a local ``expected`` and then
    observes the new connection. If the comparison re-read the shared holder
    instead, a failover that updated it between those two steps would compare
    the new target with itself and accept an unproven target. Here the flip
    happens inside the observation, so only the captured snapshot can refuse
    it; the steady-holder control proves the same connection otherwise works.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    migrator = create_engine(
        db_module.normalize_database_url(pg_ready.migrator_url), poolclass=NullPool
    )
    try:
        with migrator.connect() as conn:
            actual = db_module._logical_target_identity(conn)
            conn.rollback()
    finally:
        migrator.dispose()

    other = ("another_database", actual[1], "another-cluster-identifier")
    saved_holder = db_module._RUNTIME_TARGET_SIGNATURE[0]
    saved_identity = db_module._dbapi_logical_identity
    flipped: list[bool] = []

    def _flip_after_capture(cursor):  # noqa: ANN001 - DBAPI cursor
        # The provider failover lands after the snapshot: this connection now
        # reads the other target, and the shared holder is updated to it.
        flipped.append(True)
        db_module._RUNTIME_TARGET_SIGNATURE[0] = other
        return other

    try:
        db_module._RUNTIME_TARGET_SIGNATURE[0] = actual
        monkeypatch.setattr(db_module, "_dbapi_logical_identity", _flip_after_capture)
        engine = db_module._create_runtime_engine(
            db_module.normalize_database_url(pg_ready.app_url)
        )
        try:
            with pytest.raises(LeaseError) as exc:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        if not flipped:
            raise AssertionError("the holder was never flipped after the capture")
        if db_module._RUNTIME_TARGET_SIGNATURE[0] != other:
            raise AssertionError("the holder did not change during observation")
        message = str(exc.value)
        if "unproven target" not in message:
            raise AssertionError(f"unexpected refusal: {message}")
        if "another_database" not in message:
            raise AssertionError("the refusal did not name the observed target")
        if pg_ready.app_password in message:
            raise AssertionError("the runtime target refusal leaked a password")

        # Positive control: the same connection is accepted while the holder
        # keeps the value that was captured at the start of the connection.
        monkeypatch.setattr(db_module, "_dbapi_logical_identity", saved_identity)
        db_module._RUNTIME_TARGET_SIGNATURE[0] = actual
        engine = db_module._create_runtime_engine(
            db_module.normalize_database_url(pg_ready.app_url)
        )
        try:
            with engine.connect() as conn:
                if conn.exec_driver_sql("SELECT 1").scalar() != 1:
                    raise AssertionError("the proven runtime connection did not work")
        finally:
            engine.dispose()
    finally:
        db_module._RUNTIME_TARGET_SIGNATURE[0] = saved_holder


def test_target_signature_is_timezone_independent(pg_ready):
    """Two sessions with different TimeZone settings agree on the target.

    The identity itself must be timezone-independent, and the diagnostic
    postmaster epoch must also agree: it is compared in reports, never as
    identity.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    engine = create_engine(
        db_module.normalize_database_url(pg_ready.migrator_url), poolclass=NullPool
    )
    try:
        with engine.connect() as utc, engine.connect() as kolkata:
            utc.exec_driver_sql("SET TIME ZONE 'UTC'")
            kolkata.exec_driver_sql("SET TIME ZONE 'Asia/Kolkata'")
            first = db_module._logical_target_identity(utc)
            second = db_module._logical_target_identity(kolkata)
            first_started = db_module._postmaster_start_epoch_us(utc)
            second_started = db_module._postmaster_start_epoch_us(kolkata)
            utc.rollback()
            kolkata.rollback()
    finally:
        engine.dispose()
    if first != second:
        raise AssertionError(
            "the target identity depends on the session time zone: "
            f"{first!r} != {second!r}"
        )
    if first_started != second_started:
        raise AssertionError(
            "the postmaster start diagnostic depends on the session time zone: "
            f"{first_started!r} != {second_started!r}"
        )
    if not str(first_started).lstrip("-").isdigit():
        raise AssertionError(
            "the postmaster start time is not canonical epoch microseconds: "
            f"{first_started!r}"
        )
    if first_started in first:
        raise AssertionError(
            "the postmaster start time must not be part of the target identity: "
            f"{first!r} contains {first_started!r}"
        )


def test_effective_public_create_is_refused(pg_ready):
    """Inherited PUBLIC CREATE on public must fail the runtime matrix check."""
    _admin_exec(pg_ready, "GRANT CREATE ON SCHEMA public TO PUBLIC")
    try:
        _expect_application_refusal(pg_ready, "CREATE on schema public")
    finally:
        _admin_exec(pg_ready, "REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    # The refusal is gone once the inherited PUBLIC grant is removed.
    _verify_application_matrix(pg_ready)


# ---------------------------------------------------------------------------
# Runtime target guard lifecycle
#
# The published target is only ever replaced by a fully proven value. It is
# never emptied while a target is re-proven, so an ordinary runtime connection
# opened during the re-proof window is still compared with the last trusted
# target instead of observing an empty holder and skipping the comparison.
# Only the dedicated, unpooled proof connection is exempt from that comparison.
# ---------------------------------------------------------------------------

import threading  # noqa: E402 - grouped with the tests that use it


def _live_target_signature(prov: support.Provisioned):
    from sqlalchemy import create_engine

    engine = create_engine(db_module.normalize_database_url(prov.migrator_url))
    try:
        with engine.connect() as conn:
            signature = db_module._logical_target_identity(conn)
            conn.rollback()
    finally:
        engine.dispose()
    return signature


def _runtime_url(prov: support.Provisioned) -> str:
    return db_module.normalize_database_url(prov.app_url)


def test_unproven_target_refuses_an_ordinary_runtime_connection(pg_ready):
    """An absent signature is not permission to skip the target comparison."""
    saved = db_module._RUNTIME_TARGET_SIGNATURE[0]
    db_module._RUNTIME_TARGET_SIGNATURE[0] = None
    try:
        engine = db_module._create_runtime_engine(_runtime_url(pg_ready))
        try:
            with pytest.raises(LeaseError) as exc:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        message = str(exc.value)
        if "no PostgreSQL cluster/database target has been proven" not in message:
            raise AssertionError(f"unexpected refusal: {message}")
        if pg_ready.app_password in message:
            raise AssertionError("the refusal leaked a password")
    finally:
        db_module._RUNTIME_TARGET_SIGNATURE[0] = saved


def test_ordinary_runtime_connection_during_reproof_uses_the_last_trusted_target(
    pg_ready, monkeypatch
):
    """The re-proof window must not disarm the guard for ordinary connections.

    The proof is paused after it has observed both connections and before it
    publishes anything (``_postmaster_start_epoch_us`` is read once per proof
    connection: call 1 is the migration connection, call 2 is the proof
    connection, and both precede the publish). While it is paused the published
    target is still the last trusted value, so an ordinary runtime connection
    opened in that window must still be compared with it and refused. The proof
    then completes and publishes the newly proven target.
    """
    from sqlalchemy import create_engine

    live = _live_target_signature(pg_ready)
    stale = (live[0], live[1], "stale-cluster-identifier")
    saved = db_module._RUNTIME_TARGET_SIGNATURE[0]
    real_started = db_module._postmaster_start_epoch_us
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _paused_started(conn):
        calls.append(len(calls) + 1)
        if len(calls) == 2:
            entered.set()
            if not release.wait(60):
                raise AssertionError("the proof was never released")
        return real_started(conn)

    db_module._RUNTIME_TARGET_SIGNATURE[0] = stale
    monkeypatch.setattr(db_module, "_postmaster_start_epoch_us", _paused_started)
    proof_engine = create_engine(
        db_module.normalize_database_url(pg_ready.migrator_url)
    )
    failures: list[BaseException] = []

    def _run_proof():
        try:
            db_module._verify_logical_target(proof_engine)
        except BaseException as exc:  # noqa: BLE001 - reported below
            failures.append(exc)

    worker = threading.Thread(target=_run_proof, name="target-reproof")
    worker.start()
    try:
        if not entered.wait(60):
            raise AssertionError("the proof never reached its runtime observation")
        # Still the last trusted (stale) target while the proof is running.
        if db_module._RUNTIME_TARGET_SIGNATURE[0] is not stale:
            raise AssertionError(
                "the re-proof published a target before the proof finished: "
                f"{db_module._RUNTIME_TARGET_SIGNATURE[0]!r}"
            )
        engine = db_module._create_runtime_engine(_runtime_url(pg_ready))
        try:
            with pytest.raises(LeaseError) as exc:
                with engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
        finally:
            engine.dispose()
        _assert_sqlstate(exc, "45004")
        if "unproven target" not in str(exc.value):
            raise AssertionError(
                "the ordinary connection was not compared with the last trusted "
                f"target: {exc.value}"
            )
        # Two proof observations happened: the migration connection and the
        # proof connection (the barrier paused on the second one).
        if calls[:2] != [1, 2]:
            raise AssertionError(
                f"the barrier did not pause inside the proof after its second "
                f"observation: {calls} (failures: {failures!r})"
            )
    finally:
        release.set()
        worker.join(60)
        proof_engine.dispose()
        # Read the published value before restoring the fixture's reference, so
        # the assertion below sees what the proof published.
        published_after = db_module._RUNTIME_TARGET_SIGNATURE[0]
        db_module._RUNTIME_TARGET_SIGNATURE[0] = saved

    if failures:
        raise AssertionError(f"the re-proof failed: {failures!r}")
    if published_after is stale:
        raise AssertionError("the successful re-proof did not publish a new target")
    if published_after != live:
        raise AssertionError(
            "the re-proof published a target other than its own observation: "
            f"{published_after!r} != {live!r}"
        )


def test_target_proof_connections_must_be_unpooled(pg_ready):
    """The bypass cannot be attached to a pooled engine."""
    with pytest.raises(ValueError, match="NullPool"):
        db_module._create_runtime_engine(
            _runtime_url(pg_ready), target_proof_connection=True
        )


def test_an_older_proof_cannot_overwrite_a_newer_published_target(pg_ready):
    """A slow, older proof may succeed but must not move the target backwards."""
    from sqlalchemy import create_engine

    live = _live_target_signature(pg_ready)
    saved_signature = db_module._RUNTIME_TARGET_SIGNATURE[0]
    with db_module._RUNTIME_TARGET_STATE_LOCK:
        saved_sequence = db_module._RUNTIME_TARGET_PROOF_SEQUENCE[0]
        db_module._RUNTIME_TARGET_PROOF_SEQUENCE[0] = 7
    runtime_url = _runtime_url(pg_ready)
    expected_database = db_module._parse_migration_target(
        runtime_url, label="DATABASE_URL"
    ).database
    engine = create_engine(db_module.normalize_database_url(pg_ready.migrator_url))
    try:
        db_module._prove_logical_target_runtime_identity(
            runtime_url, engine, expected_database, None, 6
        )
        if db_module._RUNTIME_TARGET_SIGNATURE[0] is not saved_signature:
            raise AssertionError(
                "a superseded proof overwrote the published target: "
                f"{db_module._RUNTIME_TARGET_SIGNATURE[0]!r}"
            )
        db_module._prove_logical_target_runtime_identity(
            runtime_url, engine, expected_database, None, 7
        )
        if db_module._RUNTIME_TARGET_SIGNATURE[0] != live:
            raise AssertionError(
                "the newest proof did not publish its observation: "
                f"{db_module._RUNTIME_TARGET_SIGNATURE[0]!r} != {live!r}"
            )
    finally:
        engine.dispose()
        with db_module._RUNTIME_TARGET_STATE_LOCK:
            db_module._RUNTIME_TARGET_SIGNATURE[0] = saved_signature
            db_module._RUNTIME_TARGET_PROOF_SEQUENCE[0] = saved_sequence


# ---------------------------------------------------------------------------
# Verifier correctness: table-scoped constraints and a missing runtime role
# ---------------------------------------------------------------------------


def _verify_installation(conn, *, runtime_role: str) -> None:
    lease_mod.verify_installation(
        conn,
        migrator_role=(settings.STRIKENOVA_MIGRATOR_ROLE or "").strip(),
        runtime_role=runtime_role,
        expected_version=EXPECTED_PROTOCOL_VERSION,
    )


def test_verifier_refuses_a_constraint_moved_to_the_other_table(pg_ready):
    """A same-named constraint on the other table must not mask a missing one.

    Constraint names are unique per relation, not per schema, so a verifier
    that filtered by ``connamespace`` alone would accept this installation.
    """
    engine = _engine(pg_ready)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql(
                "ALTER TABLE migration_internal.migration_lease "
                "DROP CONSTRAINT migration_lease_singleton_ck"
            )
            conn.exec_driver_sql(
                "ALTER TABLE migration_internal.lease_protocol "
                "ADD CONSTRAINT migration_lease_singleton_ck CHECK (true)"
            )
            with pytest.raises(LeaseError) as exc:
                _verify_installation(
                    conn, runtime_role=settings.STRIKENOVA_RUNTIME_ROLE
                )
            conn.rollback()
    finally:
        engine.dispose()
    _assert_sqlstate(exc, "45004")
    message = str(exc.value)
    wanted = "migration_lease missing constraints ['migration_lease_singleton_ck']"
    if wanted not in message:
        raise AssertionError(f"the verifier did not refuse the moved constraint: {message}")

    # The rollback restored the real installation, so it now verifies cleanly.
    engine = _engine(pg_ready)
    try:
        with engine.connect() as conn:
            _verify_installation(conn, runtime_role=settings.STRIKENOVA_RUNTIME_ROLE)
            conn.rollback()
    finally:
        engine.dispose()


def test_verifier_reports_a_missing_runtime_role_as_a_lease_error(pg_ready):
    """A nonexistent runtime role is a verifier problem, not a raw DBAPI error."""
    engine = _engine(pg_ready)
    try:
        with engine.connect() as conn:
            with pytest.raises(LeaseError) as exc:
                _verify_installation(conn, runtime_role="sn145_absent_runtime_role")
            conn.rollback()
    finally:
        engine.dispose()
    _assert_sqlstate(exc, "45004")
    message = str(exc.value)
    if "sn145_absent_runtime_role" not in message or "does not exist" not in message:
        raise AssertionError(f"unexpected verifier refusal: {message}")


def test_topology_b_backfill_grants_follow_a_renamed_sequence(pg_ready):
    """The Topology B grant resolves the serial sequence from the catalog."""
    renamed = "sn145_renamed_exposures_seq"
    decoy = "sn145_decoy_sequence"
    _admin_exec(
        pg_ready,
        f"ALTER SEQUENCE public.strategy_leg_exposures_id_seq RENAME TO {renamed}",
    )
    _admin_exec(pg_ready, f"CREATE SEQUENCE public.{decoy}")
    try:
        support.grant_backfill_privileges(pg_ready)
        with _admin(pg_ready) as conn:
            granted = conn.execute(
                "SELECT has_sequence_privilege(%s, %s, 'USAGE')",
                (pg_ready.migrator_role, f"public.{renamed}"),
            ).fetchone()[0]
            decoy_granted = conn.execute(
                "SELECT has_sequence_privilege(%s, %s, 'USAGE')",
                (pg_ready.migrator_role, f"public.{decoy}"),
            ).fetchone()[0]
        if granted is not True:
            raise AssertionError("the renamed sequence did not receive USAGE")
        if decoy_granted is not False:
            raise AssertionError("the grant spilled onto an unrelated sequence")
    finally:
        _admin_exec(pg_ready, f"DROP SEQUENCE public.{decoy}")
        _admin_exec(
            pg_ready,
            f"ALTER SEQUENCE public.{renamed} RENAME TO strategy_leg_exposures_id_seq",
        )


def test_topology_b_guarded_grant_follows_a_renamed_sequence(pg_ready):
    """The guarded upgrade grants on the sequence the catalog names.

    ``apply_migrator_backfill_grants`` is the real migration path (the owner
    window of ``_run_guarded_migrations``), and it used to name
    ``public."strategy_leg_exposures_id_seq"`` literally. Revoking the grant and
    renaming the sequence first makes the assertion behavioural: the privilege
    comes back only if the statement resolved the renamed object.
    """
    renamed = "sn145_guarded_renamed_seq"
    _admin_exec(
        pg_ready,
        "ALTER SEQUENCE public.strategy_leg_exposures_id_seq "
        f"RENAME TO {renamed}",
    )
    try:
        _admin_exec(
            pg_ready,
            f"REVOKE ALL ON SEQUENCE public.{renamed} FROM {pg_ready.migrator_role}",
        )
        with _admin(pg_ready) as admin:
            before = admin.execute(
                "SELECT has_sequence_privilege(%s, %s, 'USAGE')",
                (pg_ready.migrator_role, f"public.{renamed}"),
            ).fetchone()[0]
        if before is not False:
            raise AssertionError("the sequence grant could not be reset")

        # The chain is at head, so this run is exactly the guarded DDL window:
        # owner grants, then the §8.3 verification that requires the migrator's
        # USAGE on the exposure sequence.
        db_module._run_alembic_migrations()

        with _admin(pg_ready) as admin:
            after = admin.execute(
                "SELECT has_sequence_privilege(%s, %s, 'USAGE')",
                (pg_ready.migrator_role, f"public.{renamed}"),
            ).fetchone()[0]
        if after is not True:
            raise AssertionError(
                "the guarded grant did not target the renamed sequence"
            )
    finally:
        _admin_exec(
            pg_ready,
            f"ALTER SEQUENCE public.{renamed} RENAME TO strategy_leg_exposures_id_seq",
        )


def test_verification_fails_closed_when_an_application_table_is_missing(
    pg_ready,
):
    """A missing table still aborts the migration, even though its rows of the
    matrix are skipped: ``_application_ownership`` records the missing relation
    and the verifier raises."""
    _admin_exec(pg_ready, "DROP TABLE public.paper_orders")

    message = _expect_application_refusal(pg_ready, "paper_orders is missing")
    if "ADR §8.3 application privilege verification failed" not in message:
        raise AssertionError(f"unexpected refusal shape: {message}")


def _load_cleanup_script():
    import importlib.util

    path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "scripts"
        / "drop_sn145_leftovers.py"
    )
    spec = importlib.util.spec_from_file_location(
        "drop_sn145_leftovers_real", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cleanup_forces_the_drop_of_a_connected_disposable_database():
    """A live session must not keep an ``sn145_*`` database alive.

    This is the real PostgreSQL 16.16 form of the reconnect race: the database
    has an open client when the cleanup runs, so a plain ``DROP DATABASE``
    would fail with "being accessed by other users".
    """
    from psycopg import sql

    cleanup = _load_cleanup_script()
    admin_url = support.admin_url()
    if admin_url is None:  # pragma: no cover - guarded by pytestmark
        raise AssertionError("the disposable admin URL is required")
    name = f"sn145_force_{os.urandom(4).hex()}"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    intruder = psycopg.connect(support._replace_database(admin_url, name), autocommit=True)
    try:
        intruder.execute("SELECT 1")
        with psycopg.connect(admin_url, autocommit=True) as admin:
            result = cleanup.drop_leftovers(admin)
            remaining = admin.execute(
                "SELECT count(*) FROM pg_database WHERE datname = %s", (name,)
            ).fetchone()[0]
    finally:
        intruder.close()
    if remaining != 0:
        raise AssertionError(f"{name} survived the forced cleanup")
    if f"database {name}" in result.remaining:
        raise AssertionError(f"cleanup reported {name} as still present")


# ---------------------------------------------------------------------------
# Review remediation P1 on real PostgreSQL 16.16: the finalization boundary
# ---------------------------------------------------------------------------

def _session_factory_for(prov):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(db_module.normalize_database_url(prov.app_url))
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _claimed_job_with_manifest(prov, worker: str = "worker-A"):
    """A claimed queue job plus this attempt's RUNNING governance manifest."""
    import uuid

    from app.models import HistoricalIngestionRun
    from app.services import background_jobs as bj

    engine, Session = _session_factory_for(prov)
    db = Session()
    try:
        job, _ = bj.enqueue(
            db,
            job_type="HISTORICAL_INGESTION",
            idempotency_key=f"pg-finalize-{uuid.uuid4().hex}",
        )
        claimed = bj.claim_next(db, worker_id=worker, lease_seconds=300)
        assert claimed is not None
        job_id = claimed.id
        run_id = f"pgrun{uuid.uuid4().hex[:24]}"
        db.add(
            HistoricalIngestionRun(
                run_id=run_id, background_job_id=job_id, status="RUNNING"
            )
        )
        db.commit()
    finally:
        db.close()
    return engine, Session, job_id, run_id



def _wait_for_blocked_backend(engine, description, timeout=10.0, *, backend_pid=None):
    """Wait until a backend is blocked on a row lock (review 4853428138).

    Observes PostgreSQL itself (``pg_stat_activity.wait_event_type =
    'Lock'``) instead of inferring the block from a thread still being
    alive after a fixed sleep — a thread can be alive for many reasons
    (slow start, scheduling) without ever having reached the lock.

    Every poll must observe FRESH activity. PostgreSQL keeps the
    statistics snapshot of a transaction fixed until the transaction ends
    or ``pg_stat_clear_snapshot()`` is called: polling one connection
    inside one transaction can therefore keep returning a snapshot taken
    before the takeover backend started waiting and never see it block
    (proven on PostgreSQL 16.16 with a holder/waiter pair: a pre-waiter
    poll returned 0 forever, and ``pg_stat_clear_snapshot()`` returned 1
    on the next poll; an explicit commit between polls did the same).
    The snapshot is cleared before each poll, and each poll runs in its
    own short transaction, so no poll can reuse a stale snapshot.

    ``backend_pid`` scopes the observation to the actual takeover
    backend; without it, any lock wait in this database counts. The
    observer and both workers connect as the same application role, so
    the takeover backend's ``wait_event_type`` is visible without any
    extra monitoring grant.
    """
    import time

    from sqlalchemy import text

    deadline = time.monotonic() + timeout
    if backend_pid is not None:
        statement = (
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE wait_event_type = 'Lock' AND state <> 'idle' "
            "AND datname = current_database() AND pid = :pid"
        )
        params = {"pid": backend_pid}
    else:
        statement = (
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE wait_event_type = 'Lock' AND state <> 'idle' "
            "AND datname = current_database()"
        )
        params = {}
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            conn.execute(text("SELECT pg_stat_clear_snapshot()"))
            count = conn.execute(text(statement), params).scalar()
            conn.commit()
        if count and count >= 1:
            return True
        time.sleep(0.05)
    raise AssertionError(
        f"no backend observed blocked on a lock ({description}): "
        "the takeover write was never queued behind the holder"
    )


def _record_thread_errors(store, key):
    """Capture a worker-thread exception for the main thread to re-raise.

    A thread that dies with an exception otherwise only prints to stderr;
    the test then asserts on a missing outcome key and reports a cause
    that hides the real failure. Recording the exception keeps the
    original failure visible and first.
    """
    def _wrap(fn):
        def _run():
            try:
                fn()
            except BaseException as exc:  # noqa: BLE001 - re-raised in main thread
                store[key] = exc
        return _run
    return _wrap

def test_finalization_holds_the_queue_row_until_the_manifest_commits(pg_ready):
    """PG 16.16: SELECT ... FOR UPDATE closes the reclaim window.

    While worker A is inside the manifest finalization transaction, a takeover
    write against the same queue row (the UPDATE a reclaiming worker issues)
    must BLOCK on A's row lock rather than land between A's ownership check and
    A's terminal manifest write. Only after A's commit — manifest terminal — may
    it proceed.

    The takeover is issued as an explicit write, not through ``claim_next``:
    ``claim_next`` first selects a runnable candidate WITHOUT a lock, and A's
    lease is still valid here, so it would correctly find nothing to do and
    never touch the locked row. The write is what the lock has to stop.
    """
    import threading

    from sqlalchemy import select, text

    from app.models import BackgroundJob, HistoricalIngestionRun
    from app.services import historical_data_governance as hdg

    engine, Session, job_id, run_id = _claimed_job_with_manifest(pg_ready)

    locked = threading.Event()
    release = threading.Event()
    real_refresh = hdg.refresh_ingestion_run_metrics
    outcome = {}
    takeover = {}
    errors = {}
    record = _record_thread_errors(errors, "thread")

    def gated_refresh(db, run, *, commit=True):
        locked.set()
        if not release.wait(60):  # pragma: no cover - deadlock guard
            raise AssertionError("test did not release the finalization gate")
        return real_refresh(db, run, commit=commit)

    @record
    def finalize():
        db = Session()
        try:
            outcome["run"] = hdg.finish_ingestion_run(
                db,
                run_id,
                status="SUCCEEDED",
                owner_job_id=job_id,
                owner_worker_id="worker-A",
            )
        finally:
            db.close()

    checked_in = threading.Event()

    @record
    def steal():
        db = Session()
        try:
            takeover["pid"] = db.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            checked_in.set()
            db.execute(
                text(
                    "UPDATE background_jobs SET lease_owner = :owner WHERE id = :jid"
                ),
                {"owner": "worker-B", "jid": job_id},
            )
            db.commit()
            takeover["done"] = True
        finally:
            db.close()

    hdg.refresh_ingestion_run_metrics = gated_refresh
    finisher = threading.Thread(target=finalize, daemon=True)
    thief = None
    try:
        finisher.start()
        assert locked.wait(60), "finalization never reached the manifest write"

        thief = threading.Thread(target=steal, daemon=True)
        thief.start()
        # Review 4853428138: prove the block in PostgreSQL, not by thread
        # liveness after a sleep. Scope the observation to the thief's own
        # backend once it has checked in its pid, so an unrelated lock wait
        # cannot pass this test.
        assert checked_in.wait(10), "takeover thread never connected"
        _wait_for_blocked_backend(
            engine,
            "takeover write behind finalization row lock",
            timeout=10.0,
            backend_pid=takeover["pid"],
        )
        assert thief.is_alive(), (
            "takeover thread finished before the gate released: the write "
            "was not held by the ownership row lock"
        )
    finally:
        # Unconditional cleanup: the gate opens on every path, both threads
        # are joined before the engine is disposed, and a worker exception
        # is re-raised here instead of being lost in a thread.
        release.set()
        finisher.join(timeout=60)
        if thief is not None:
            thief.join(timeout=60)
        hdg.refresh_ingestion_run_metrics = real_refresh
        assert not finisher.is_alive(), "finalizer thread survived test cleanup"
        assert thief is None or not thief.is_alive(), (
            "takeover thread survived test cleanup"
        )
        if "thread" in errors:
            raise errors["thread"]

    assert outcome["run"].status == "SUCCEEDED"
    assert takeover.get("done") is True

    check = Session()
    try:
        manifest = check.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == run_id
            )
        )
        job = check.get(BackgroundJob, job_id)
        assert manifest.status == "SUCCEEDED"
        assert job.lease_owner == "worker-B"  # took over only AFTER the commit
        assert job.attempt_count == 1  # A's attempt was never re-issued
    finally:
        check.close()
        engine.dispose()


def test_a_reclaimed_claim_cannot_record_success(pg_ready):
    """PG 16.16: after a real takeover, A's finalization cannot write SUCCESS.

    The takeover happens BEFORE finalization, so A arrives with an expired
    claim: it may record its OWN manifest FAILED, while B's replacement manifest
    stays untouched (still RUNNING).
    """
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select, update

    from app.models import BackgroundJob, HistoricalIngestionRun
    from app.services import background_jobs as bj
    from app.services import historical_data_governance as hdg

    engine, Session, job_id, run_a = _claimed_job_with_manifest(pg_ready)

    db = Session()
    try:
        db.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(
                lease_expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(seconds=1)
            )
        )
        db.commit()
    finally:
        db.close()

    db = Session()
    try:
        claimed_b = bj.claim_next(db, worker_id="worker-B")
        assert claimed_b is not None and claimed_b.attempt_count == 2
        run_b = "pgrunreplacement" + run_a[-8:]
        db.add(
            HistoricalIngestionRun(
                run_id=run_b, background_job_id=job_id, status="RUNNING"
            )
        )
        db.commit()
    finally:
        db.close()

    db = Session()
    try:
        stale = hdg.finish_ingestion_run(
            db,
            run_a,
            status="SUCCEEDED",
            owner_job_id=job_id,
            owner_worker_id="worker-A",
        )
    finally:
        db.close()

    assert stale.status == "FAILED"
    assert "ownership lost" in (stale.error_message or "")

    check = Session()
    try:
        replacement = check.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == run_b
            )
        )
        assert replacement.status == "RUNNING"
    finally:
        check.close()
        engine.dispose()


def test_the_dead_letter_holds_the_queue_row_until_its_manifest_is_terminal(
    pg_ready,
):
    """PG 16.16: the dead letter and its manifest write are ONE transaction.

    P1 ``discussion_r4822700210``: a non-retryable failure used to dead-letter
    the queue row on its own, leaving the attempt's manifest RUNNING with no
    worker able to finalize it. The fix performs both writes in one
    transaction, and the queue row's ``UPDATE`` lock covers the manifest write:
    a takeover write against the same row must BLOCK until the manifest is
    terminal, so the two terminal states cannot be separated.
    """
    import threading

    from sqlalchemy import select, text

    from app.models import BackgroundJob, HistoricalIngestionRun
    from app.services import background_jobs as bj

    engine, Session, job_id, run_id = _claimed_job_with_manifest(pg_ready)

    locked = threading.Event()
    release = threading.Event()
    real_terminalize = bj.terminalize_manifests_for_job
    outcome = {}
    takeover = {}
    errors = {}
    record = _record_thread_errors(errors, "thread")

    def gated_terminalize(db, background_job_id, *, error_message, now=None):
        locked.set()
        if not release.wait(60):  # pragma: no cover - deadlock guard
            raise AssertionError("test did not release the dead-letter gate")
        return real_terminalize(
            db, background_job_id, error_message=error_message, now=now
        )

    @record
    def dead_letter() -> None:
        db = Session()
        try:
            row = db.get(BackgroundJob, job_id)
            outcome["verdict"] = bj.fail_job(
                db,
                row,
                bj.JobExecutionError(
                    "historical ingestion ended with status FAILED: AUTH_EXPIRED",
                    retryable=False,
                ),
                worker_id="worker-A",
            )
        finally:
            db.close()

    checked_in = threading.Event()

    @record
    def steal() -> None:
        db = Session()
        try:
            takeover["pid"] = db.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            checked_in.set()
            db.execute(
                text(
                    "UPDATE background_jobs SET lease_owner = :owner WHERE id = :jid"
                ),
                {"owner": "worker-B", "jid": job_id},
            )
            db.commit()
            takeover["done"] = True
        finally:
            db.close()

    bj.terminalize_manifests_for_job = gated_terminalize
    dead_letterer = threading.Thread(target=dead_letter, daemon=True)
    thief = None
    try:
        dead_letterer.start()
        assert locked.wait(60), "the dead letter never reached its manifest write"

        thief = threading.Thread(target=steal, daemon=True)
        thief.start()
        # Review 4853428152: same observation fix as 4853428138 — fresh
        # statistics snapshot per poll, scoped to the thief's own backend.
        assert checked_in.wait(10), "takeover thread never connected"
        _wait_for_blocked_backend(
            engine,
            "takeover write behind dead-letter row lock",
            timeout=10.0,
            backend_pid=takeover["pid"],
        )
        assert thief.is_alive(), (
            "takeover thread finished before the gate released: the write "
            "was not held by the queue row lock"
        )
    finally:
        # Unconditional cleanup: the gate opens on every path, both threads
        # are joined before the engine is disposed, and a worker exception
        # is re-raised here instead of being lost in a thread.
        release.set()
        dead_letterer.join(timeout=60)
        if thief is not None:
            thief.join(timeout=60)
        bj.terminalize_manifests_for_job = real_terminalize
        assert not dead_letterer.is_alive(), "dead-letter thread survived test cleanup"
        assert thief is None or not thief.is_alive(), (
            "takeover thread survived test cleanup"
        )
        if "thread" in errors:
            raise errors["thread"]

    assert outcome["verdict"] == bj.FAIL_DEAD_LETTERED
    assert takeover.get("done") is True

    check = Session()
    try:
        job = check.get(BackgroundJob, job_id)
        manifest = check.scalar(
            select(HistoricalIngestionRun).where(
                HistoricalIngestionRun.run_id == run_id
            )
        )
        assert job.status == "DEAD_LETTERED"
        assert job.completed_at is not None
        # The manifest reached its terminal state with the queue row, and the
        # dead letter's own evidence is on it.
        assert manifest.status == "FAILED"
        assert manifest.completed_at is not None
        assert "AUTH_EXPIRED" in (manifest.error_message or "")
        assert "dead-lettered after a non-retryable failure" in (
            manifest.error_message or ""
        )
    finally:
        check.close()
        engine.dispose()
