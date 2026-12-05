"""PR #107 review: alembic/env.py must resolve its URL through the shared
migration resolver (``app.db.resolve_migration_database_url``), preserving

    explicit sqlalchemy.url
        > STRIKENOVA_MIGRATION_DATABASE_URL
        > DATABASE_URL
        > SQLite fallback

end-to-end through ``alembic/env.py::_resolve_database_url()``.

Hermetic: the real env.py file is executed under an OFFLINE alembic
EnvironmentContext (as_sql=True, empty migration fn), so no connection is
ever opened and no real migration runs. The URL env.py resolves is captured
at the ``MigrationContext.configure`` seam — the exact call env.py's
``context.configure(url=...)`` reaches. Delegation is proven with a spy
resolver; precedence is proven end-to-end through the real resolver. The
tests re-implement neither precedence nor normalization.
"""
from __future__ import annotations

import io
import os
import runpy
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from alembic.config import Config
from alembic.runtime import migration as alembic_migration
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[1]
ENV_PY = BACKEND_DIR / "alembic" / "env.py"


def _env_cfg(sqlalchemy_url: str | None) -> Config:
    """A minimal Config pointing at the real alembic/ directory."""
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    if sqlalchemy_url is not None:
        cfg.set_main_option("sqlalchemy.url", sqlalchemy_url)
    return cfg


def _exec_env_py_offline(cfg, settings_obj, spy=None) -> str:
    """Execute the real alembic/env.py under an offline EnvironmentContext.

    Returns the URL env.py passed to ``context.configure()`` (captured at
    MigrationContext.configure). The proxy is installed before execution so
    env.py's module-level tail (``run_migrations_offline()``) runs inside
    the fake environment; the spy, when given, replaces app.db's shared
    resolver so delegation is observable.
    """
    script = ScriptDirectory.from_config(cfg)
    # as_sql=True == offline mode (alembic's is_offline_mode() reads
    # context_opts["as_sql"]). The empty fn mirrors what the alembic CLI
    # supplies: run_migrations() iterates zero steps, so no migration SQL
    # is generated or executed.
    env_ctx = EnvironmentContext(cfg, script, fn=lambda rev, ctx: [], as_sql=True)

    real_configure = alembic_migration.MigrationContext.configure  # cls-bound
    captured: dict = {}

    def capturing_configure(*args, **kwargs):
        captured["url"] = kwargs.get("url")
        return real_configure(*args, **kwargs)

    with env_ctx:  # installs the alembic.context proxy
        patches = [patch("app.db.settings", settings_obj)]
        if spy is not None:
            patches.append(
                patch(
                    "app.db.resolve_migration_database_url",
                    side_effect=spy,
                )
            )
        else:
            patches.append(patch.dict(os.environ, {}))
        try:
            with patches[0], patches[1]:
                buf = io.StringIO()
                with redirect_stdout(buf), patch.object(
                    alembic_migration.MigrationContext,
                    "configure",
                    capturing_configure,
                ):
                    runpy.run_path(str(ENV_PY), run_name="alembic_env_under_test")
        finally:
            pass
    if "url" not in captured:
        raise AssertionError("env.py never called context.configure()")
    return captured["url"]


class _RecordingEngine:
    """A connectable that records ``connect``/``dispose`` instead of leaking."""

    def __init__(self, url: str) -> None:
        self._engine = create_engine(url)
        self.connected = 0
        self.disposed = 0

    @property
    def dialect(self):
        # env.py now validates the target dialect BEFORE ``connect()`` (an
        # unleased/unsupported engine must be refused without checking a
        # connection out), so the stand-in has to expose the engine's dialect
        # like a real Engine does.
        return self._engine.dialect

    def connect(self):
        self.connected += 1
        return self._engine.connect()

    def dispose(self) -> None:
        self.disposed += 1
        self._engine.dispose()


def _exec_env_py_online(cfg, connectable, migration_fn=None) -> None:
    """Execute the real env.py in online mode against ``connectable``.

    ``env.py`` builds its engine with ``from sqlalchemy import
    engine_from_config``, resolved at the module's own import time, so patching
    that attribute is what makes the engine this run "created" observable
    without touching a real endpoint.
    """
    script = ScriptDirectory.from_config(cfg)
    env_ctx = EnvironmentContext(
        cfg, script, fn=migration_fn or (lambda *_args: []), as_sql=False
    )
    with env_ctx, patch("sqlalchemy.engine_from_config", lambda *a, **k: connectable):
        runpy.run_path(str(ENV_PY), run_name="alembic_env_online_under_test")


class TestEnvPyDelegatesToSharedResolver:
    @pytest.fixture(autouse=True)
    def _no_alembic_env_vars(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("STRIKENOVA_MIGRATION_DATABASE_URL", raising=False)

    def test_env_py_offline_mode_runs_and_delegates(self):
        from app.config import Settings

        calls = []

        def spy(explicit_url=None):
            calls.append(explicit_url)
            return "sqlite:///C:/tmp/resolved_ver107.db"

        s = Settings(
            DATABASE_URL="postgresql://runtime:pw@h:26257/app",
            STRIKENOVA_MIGRATION_DATABASE_URL="postgresql://migrator:pw@h:26257/app",
        )
        cfg = _env_cfg("driver://user:pw@h/db")
        url = _exec_env_py_offline(cfg, s, spy=spy)
        if not calls:
            raise AssertionError(
                "env.py did not call the shared migration resolver"
            )
        if calls[0] != "driver://user:pw@h/db":
            raise AssertionError(
                "env.py must pass the ini sqlalchemy.url to the shared "
                f"resolver, got explicit={calls[0]!r}"
            )
        if url != "sqlite:///C:/tmp/resolved_ver107.db":
            raise AssertionError(
                f"env.py must use the shared resolver's return value, got {url}"
            )

    def test_env_py_placeholder_ini_falls_through_to_migration_url(self):
        from app.config import Settings

        # Offline (--sql) rendering is only supported for SQLite (a PostgreSQL
        # DDL render must go through the ADR-017 lease), so this precedence
        # proof uses the supported dialect; the refusal itself is covered by
        # test_env_py_refuses_offline_postgres_rendering below.
        s = Settings(
            DATABASE_URL="postgresql://runtime:pw@h:26257/app",
            STRIKENOVA_MIGRATION_DATABASE_URL="sqlite:///C:/tmp/migrated_ver107.db",
        )
        cfg = _env_cfg("  driver://placeholder  ")  # placeholder -> unset
        url = _exec_env_py_offline(cfg, s)
        if url != "sqlite:///C:/tmp/migrated_ver107.db":
            raise AssertionError(
                f"expected migration identity through env.py, got {url}"
            )

    def test_env_py_explicit_ini_url_beats_everything(self):
        from app.config import Settings

        s = Settings(
            DATABASE_URL="postgresql://runtime:pw@h:26257/app",
            STRIKENOVA_MIGRATION_DATABASE_URL="sqlite:///C:/tmp/migrated_ver107.db",
        )
        cfg = _env_cfg("sqlite:///C:/tmp/explicit_ver107.db")
        url = _exec_env_py_offline(cfg, s)
        if url != "sqlite:///C:/tmp/explicit_ver107.db":
            raise AssertionError(
                f"expected explicit ini URL to win through env.py, got {url}"
            )

    def test_env_py_refuses_offline_postgres_rendering(self):
        """--sql against PostgreSQL must not emit DDL outside the lease."""
        from app.config import Settings

        s = Settings(
            DATABASE_URL="postgresql://runtime:pw@h:26257/app",
            STRIKENOVA_MIGRATION_DATABASE_URL="postgresql://migrator:pw@h:26257/app",
        )
        cfg = _env_cfg("  driver://placeholder  ")
        with pytest.raises(RuntimeError, match="offline"):
            _exec_env_py_offline(cfg, s)


class _UnusedConnectable:
    """Fails the test if env.py builds an engine it was never asked for."""

    def connect(self):  # pragma: no cover - only reached on a regression
        raise AssertionError("env.py built its own engine")

    def dispose(self):  # pragma: no cover - only reached on a regression
        raise AssertionError("env.py built its own engine")


class TestLocallyCreatedEngineIsDisposed:
    """A ``NullPool`` engine still owns a dialect and DBAPI resources.

    ``with connectable.connect()`` closes the connection, but when
    ``run_migrations_online`` built the engine itself nothing disposed it, so
    the resources survived until garbage collection (and, for a file-backed
    SQLite database, so could the handle). The disposal has to happen on the
    failure path too, or a failed migration leaks the engine as well.
    """

    @pytest.fixture(autouse=True)
    def _no_url_env_vars(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.delenv("STRIKENOVA_MIGRATION_DATABASE_URL", raising=False)

    @pytest.mark.parametrize("failure", [None, "migration"])
    def test_env_py_disposes_the_engine_it_created(self, tmp_path, failure):
        url = f"sqlite:///{tmp_path / 'engine.db'}"
        engine = _RecordingEngine(url)
        cfg = _env_cfg(url)
        ran: list[bool] = []

        def migration_fn(*_args):
            ran.append(True)
            if failure == "migration":
                raise RuntimeError("simulated migration failure")
            return []

        if failure is None:
            _exec_env_py_online(cfg, engine, migration_fn)
        else:
            with pytest.raises(RuntimeError, match="simulated migration failure"):
                _exec_env_py_online(cfg, engine, migration_fn)

        assert ran == [True], "the migration did not run, so disposal is untested"
        assert engine.connected == 1
        assert engine.disposed == 1, "a locally created engine must be disposed"

    def test_env_py_leaves_a_caller_supplied_connectable_alone(self, tmp_path):
        """A caller's engine is caller-owned: disposing it would break its pool."""
        url = f"sqlite:///{tmp_path / 'caller.db'}"
        engine = _RecordingEngine(url)
        cfg = _env_cfg(url)
        cfg.attributes["connectable"] = engine

        _exec_env_py_online(cfg, _UnusedConnectable())

        assert engine.connected == 1
        assert engine.disposed == 0, "a caller-supplied engine is not ours to dispose"
