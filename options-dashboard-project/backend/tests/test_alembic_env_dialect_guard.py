"""Issue #176 review — alembic/env.py must refuse unsupported dialects by name.

Two defects were reported against the guard in ``alembic/env.py``:

1. ``is_postgres`` was ``dialect.name != "sqlite"``, so a third dialect
   (CockroachDB, retired as a migration target by ADR-019) was treated as
   PostgreSQL: it was refused with a misleading "against PostgreSQL" message,
   and the PostgreSQL-only ``SELECT pg_backend_pid()`` diagnostic remained
   eligible to run against it.
2. With a caller-supplied ``connectable``, the guard fired only inside
   ``_run_on_connection`` — i.e. after ``connectable.connect()`` had already
   checked a physical connection out of the caller's pool.

These tests execute the real ``alembic/env.py`` (offline context, no
connection, no migration SQL) and then exercise its guard functions directly,
so they pin the messages and the ordering rather than a re-implementation.
"""

from __future__ import annotations

import runpy
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory

from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
ENV_PY = BACKEND_DIR / "alembic" / "env.py"


def _load_env_module(attributes: dict | None = None) -> dict:
    """Execute the real env.py in offline mode and return its namespace.

    Offline mode configures the context from a URL only, so nothing connects
    and no migration runs; the module's functions are all defined by then.
    """
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "sqlite://")
    for key, value in (attributes or {}).items():
        cfg.attributes[key] = value
    script = ScriptDirectory.from_config(cfg)
    env_ctx = EnvironmentContext(cfg, script, fn=lambda *_args: [], as_sql=True)
    with env_ctx:
        return runpy.run_path(str(ENV_PY), run_name="alembic_env_dialect_under_test")


class _FakeConnection:
    """Records any SQL a migration run tries to issue."""

    def __init__(self, dialect_name: str) -> None:
        self.dialect = SimpleNamespace(name=dialect_name)
        self.executed: list[str] = []

    def exec_driver_sql(self, statement):
        self.executed.append(statement)
        raise AssertionError(f"SQL must not be issued on {self.dialect.name}: {statement}")


class _ConnectSpy:
    """A connectable that counts connections; must never be asked for one."""

    def __init__(self, dialect_name: str) -> None:
        self.dialect = SimpleNamespace(name=dialect_name)
        self.connected = 0
        self.disposed = 0

    def connect(self):
        self.connected += 1
        raise AssertionError("connect() ran before the dialect guard refused")

    def dispose(self):  # pragma: no cover - caller-owned, never disposed here
        self.disposed += 1


def test_an_unsupported_dialect_is_refused_by_name():
    env = _load_env_module()
    with pytest.raises(RuntimeError) as excinfo:
        env["_require_supported_dialect"]("cockroachdb", None)
    message = str(excinfo.value)
    assert "unsupported dialect 'cockroachdb'" in message
    # The old predicate produced this misleading message instead.
    assert "against PostgreSQL" not in message


def test_postgresql_still_requires_the_lease():
    env = _load_env_module()
    with pytest.raises(RuntimeError) as excinfo:
        env["_require_supported_dialect"]("postgresql", None)
    assert "ADR-017" in str(excinfo.value)


def test_sqlite_needs_no_lease():
    env = _load_env_module()
    env["_require_supported_dialect"]("sqlite", None)  # must not raise


def test_an_unsupported_dialect_never_reaches_the_pg_backend_pid_diagnostic():
    env = _load_env_module()
    connection = _FakeConnection("cockroachdb")
    with pytest.raises(RuntimeError):
        env["_run_on_connection"](connection, None)
    assert connection.executed == []


def test_a_caller_supplied_connectable_is_refused_before_it_connects():
    """The fail-closed check must precede ``connectable.connect()``."""
    spy = _ConnectSpy("cockroachdb")
    env = _load_env_module({"connectable": spy})
    with pytest.raises(RuntimeError) as excinfo:
        env["run_migrations_online"]()
    assert "unsupported dialect" in str(excinfo.value)
    assert spy.connected == 0


def _run_env_online(attributes: dict) -> Config:
    """Execute the real env.py in ONLINE mode with the caller's attributes.

    The migration function is empty, so no revision SQL runs; the run itself
    (configure on the supplied connection, then consume the inputs) is real.
    """
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    for key, value in attributes.items():
        cfg.attributes[key] = value
    script = ScriptDirectory.from_config(cfg)
    env_ctx = EnvironmentContext(cfg, script, fn=lambda *_args: [], as_sql=False)
    with env_ctx:
        runpy.run_path(str(ENV_PY), run_name="alembic_env_dialect_online")
    return cfg


def test_a_consumed_connection_is_forgotten_by_a_reused_config():
    """A second run on the same Config must not reuse the first run's connection.

    ``Config.attributes`` outlive a run, so a ``connection`` left behind would
    route the next ``command.upgrade`` through a Connection the caller already
    closed. The run consumes both inputs.
    """
    engine = create_engine("sqlite://")
    connection = engine.connect()
    try:
        cfg = _run_env_online(
            {"connection": connection, "lease_guard": object()}
        )
    finally:
        connection.close()
        engine.dispose()

    assert "connection" not in cfg.attributes
    assert "lease_guard" not in cfg.attributes
