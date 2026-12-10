"""Alembic environment configuration for StrikeNova.

This env.py supports:
1. CLI-driven migrations (alembic upgrade head)
2. Programmatic migrations during application startup
3. In-memory SQLite test databases via Config.attributes['connectable']
4. SQLite and PostgreSQL dialects without applying SQLite-specific batch
   behavior to PostgreSQL migrations.
"""

from __future__ import annotations

import logging
import os
import sys

from alembic import context
from sqlalchemy import engine_from_config, pool

# Add backend/ to sys.path so app.* imports resolve.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Import all models so Base.metadata knows about every table.
from app.db import Base, resolve_migration_database_url  # noqa: E402
from app import models  # noqa: E402, F401
from app.identity import User, UserSession, BrokerConnection, BrokerToken  # noqa: E402, F401

config = context.config

# Keep Alembic logging isolated so pytest/caplog behavior is unaffected.
logging.getLogger("alembic").setLevel(logging.INFO)
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

target_metadata = Base.metadata


def _resolve_database_url() -> str:
    """Resolve the database URL used by Alembic.

    Delegates to :func:`app.db.resolve_migration_database_url` so a
    standalone CLI invocation (``alembic upgrade head``) resolves its
    identity exactly like application-startup migrations (ADR-016/PR #107
    review). Precedence:

    1. ``sqlalchemy.url`` supplied by the caller/CLI configuration
       (highest-priority, intentional operator override)
    2. ``STRIKENOVA_MIGRATION_DATABASE_URL`` (dedicated migration identity)
    3. ``DATABASE_URL`` (runtime identity; historical single-identity
       behavior)
    4. backend/paper_journal.db SQLite fallback

    Without this, a manual CLI run could silently migrate under the
    DML-only runtime identity and create future tables that lack the
    runtime default privileges (ADR-018).
    """
    config_url = config.get_main_option("sqlalchemy.url")
    return resolve_migration_database_url(config_url)


def _render_as_batch(url: str) -> bool:
    """Use Alembic batch mode only for SQLite schema operations."""
    return url.startswith("sqlite")


def run_migrations_offline() -> None:
    """Run migrations in offline mode using the resolved dialect.

    SQLite rendering stays available (local/CLI use). PostgreSQL DDL is
    REFUSED here: ``--sql`` would print the whole DDL chain without a lease
    or identity check, and an operator could pipe it straight into ``psql``,
    contradicting the contract that PostgreSQL schema changes only happen
    through ``python -m app.migrate upgrade head`` under the ADR-017 lease.
    """
    _clear_run_diagnostics()
    url = _resolve_database_url()
    if not _render_as_batch(url):
        raise RuntimeError(
            "refusing offline (--sql) Alembic rendering for a non-SQLite "
            "target: PostgreSQL DDL must run under the ADR-017 lease via "
            "'python -m app.migrate upgrade head'"
        )
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=_render_as_batch(url),
    )

    with context.begin_transaction():
        context.run_migrations()


def _clear_run_diagnostics() -> None:
    """Forget diagnostics an earlier run on this ``Config`` left behind.

    ``Config`` is reusable (a retried startup, ``alembic upgrade`` called twice
    in one process, an acceptance test that reuses its config), and
    ``config.attributes`` lives as long as the config does. A PostgreSQL run
    records ``migration_connection_pid`` there, so without clearing it a later
    run — including one against SQLite, which never records a pid — would
    appear to carry the *previous* run's pid. Dropping it at every run boundary
    means the attribute exists only when this run wrote it.
    """
    config.attributes.pop("migration_connection_pid", None)


#: Migration targets the guarded path supports. PostgreSQL carries the ADR-017
#: lease; SQLite is the local/test path (single process, nothing to arbitrate).
SUPPORTED_MIGRATION_DIALECTS = ("postgresql", "sqlite")


def _require_supported_dialect(dialect_name: str, lease_guard) -> None:
    """Refuse a target the guarded migration path cannot support.

    PostgreSQL is the only networked migration target and always requires the
    ADR-017 lease. SQLite keeps the historical single-process path. Every other
    dialect is refused **by name** instead of being treated as PostgreSQL: a
    bare ``dialect.name != "sqlite"`` predicate made any third dialect look
    like PostgreSQL, so it could be blocked with a misleading "against
    PostgreSQL" message while the PostgreSQL-only ``pg_backend_pid()``
    diagnostic was still eligible to run against it. CockroachDB is retired as
    a migration target (ADR-019), and no other dialect has a migration path.
    """
    if dialect_name == "postgresql":
        if lease_guard is None:
            # No test-only opt-in: every PostgreSQL schema is built through
            # ``python -m app.migrate upgrade head`` (ADR-017 §13), and no test
            # may re-enable an unleased DDL path.
            raise RuntimeError(
                "refusing to run Alembic against PostgreSQL without the ADR-017 "
                "migration lease: use 'python -m app.migrate upgrade head'"
            )
        return
    if dialect_name == "sqlite":
        return
    raise RuntimeError(
        f"refusing to run Alembic against unsupported dialect {dialect_name!r}: "
        f"supported migration targets are {SUPPORTED_MIGRATION_DIALECTS} "
        "(postgresql under the ADR-017 lease; sqlite for local/test)"
    )


def _run_on_connection(connection, lease_guard) -> None:
    """Configure the migration context on an existing Connection and run.

    When the caller supplies a Connection that is already inside a transaction
    (the ADR-017 DDL transaction), Alembic must not open or commit its own:
    exactly one COMMIT exists on that connection and it belongs to the caller
    (ADR §13.1–§13.2).
    """
    dialect = connection.dialect.name
    _require_supported_dialect(dialect, lease_guard)

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
    )

    # Diagnostic only: lets the acceptance tests prove that the lease and the
    # DDL share one physical connection (ADR §13.1). It is never identity or
    # authorization evidence, and ``_clear_run_diagnostics`` removes it at the
    # start of every run so a reused Config cannot report a stale pid.
    if dialect == "postgresql":
        config.attributes["migration_connection_pid"] = connection.exec_driver_sql(
            "SELECT pg_backend_pid()"
        ).scalar()

    if connection.in_transaction():
        context.run_migrations()
    else:
        with context.begin_transaction():
            context.run_migrations()


def _clear_run_inputs() -> None:
    """Consume the caller-supplied run inputs so a reused Config cannot reuse them.

    ``config.attributes`` live as long as the ``Config`` does. A ``connection``
    left behind after a successful run would route the next
    ``command.upgrade`` on the same Config through a Connection the caller has
    already closed. Popping both inputs once a run has consumed them makes
    that accident fail loudly (the next run resolves a URL, and on PostgreSQL
    refuses without a lease) instead of reviving a dead connection. Ownership
    is unchanged: the caller still opens, commits and closes what it passed.
    """
    config.attributes.pop("connection", None)
    config.attributes.pop("lease_guard", None)


def run_migrations_online() -> None:
    """Run migrations online using the supplied connection or a new engine."""
    _clear_run_diagnostics()
    lease_guard = config.attributes.get("lease_guard")
    connection = config.attributes.get("connection")
    if connection is not None:
        try:
            _run_on_connection(connection, lease_guard)
        finally:
            _clear_run_inputs()
        return

    connectable = config.attributes.get("connectable")
    # An engine built here is owned here and must be disposed even when
    # opening its connection or running the migrations raises. A caller's
    # ``connectable`` stays caller-owned: disposing it would tear down a pool
    # (or an in-memory SQLite database) the caller is still using.
    owned_engine = None
    if connectable is None:
        url = _resolve_database_url()
        configuration = config.get_section(config.config_ini_section, {})
        configuration["sqlalchemy.url"] = url

        if url.startswith("sqlite"):
            connectable = engine_from_config(
                configuration,
                prefix="sqlalchemy.",
                connect_args={"check_same_thread": False},
                poolclass=pool.NullPool,
            )
        else:
            connectable = engine_from_config(
                configuration,
                prefix="sqlalchemy.",
                poolclass=pool.NullPool,
            )
        owned_engine = connectable

    try:
        # Validate the dialect BEFORE a connection is checked out. The guard in
        # ``_run_on_connection`` still runs, but it can only fire once
        # ``connect()`` has already opened a physical connection — for a
        # caller-supplied engine that means an unleased or unsupported target
        # would still consume a pooled connection before being refused.
        _require_supported_dialect(connectable.dialect.name, lease_guard)
        with connectable.connect() as opened:
            _run_on_connection(opened, lease_guard)
    finally:
        _clear_run_inputs()
        if owned_engine is not None:
            owned_engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
