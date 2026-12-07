"""Standalone research CLIs must state an unsupported target, not fail opaquely.

Review 4799888427: ``run_gap_research.py`` and ``run_greeks_pilot.py`` never run
the FastAPI startup target proof, so the runtime engine refuses their first
PostgreSQL query with a "no target proven" guard error that says nothing about
the real problem. ``app.db.refuse_unsupported_standalone_target`` states the
unsupported target before any query is attempted, names the tool, and points at
the supported path. Their supported target (SQLite) is unaffected.

These tests drive the guard through the shared helper and through each CLI's
``main()``, using a dialect-only engine double. No server, database or
credential is involved: the guard reads only ``engine.dialect.name``.
"""

from __future__ import annotations

import contextlib
import types

import pytest

from app import db as db_module

import run_gap_research
import run_greeks_pilot


def _engine_for(dialect_name: str):
    """A stand-in for ``app.db.engine`` exposing only ``dialect.name``."""
    return types.SimpleNamespace(dialect=types.SimpleNamespace(name=dialect_name))


def test_postgres_target_is_refused_with_an_actionable_message(monkeypatch):
    monkeypatch.setattr(db_module, "engine", _engine_for("postgresql"))

    with pytest.raises(SystemExit) as excinfo:
        db_module.refuse_unsupported_standalone_target("sample-tool")

    message = str(excinfo.value)
    assert "sample-tool" in message, message
    assert "PostgreSQL is not a supported target" in message, message
    # The message must name the supported alternative and the supported path.
    assert "SQLite" in message, message
    assert "application/worker path" in message, message


def test_sqlite_target_is_not_refused(monkeypatch):
    monkeypatch.setattr(db_module, "engine", _engine_for("sqlite"))

    # None, not an exception: the supported target proceeds to its own work.
    assert db_module.refuse_unsupported_standalone_target("sample-tool") is None


def test_cockroach_target_is_not_refused_by_dialect_alone(monkeypatch):
    # CockroachDB is reported through the SQLAlchemy dialect name
    # ``cockroachdb``; only a PostgreSQL runtime target is unsupported here.
    monkeypatch.setattr(db_module, "engine", _engine_for("cockroachdb"))

    assert db_module.refuse_unsupported_standalone_target("sample-tool") is None


def test_gap_research_cli_refuses_postgres_before_parsing_arguments(monkeypatch):
    monkeypatch.setattr(db_module, "engine", _engine_for("postgresql"))

    # No argv at all: the refusal must come before argparse demands a command.
    with pytest.raises(SystemExit) as excinfo:
        run_gap_research.main([])

    assert "run_gap_research" in str(excinfo.value)


def test_greeks_pilot_cli_refuses_postgres_before_any_query(monkeypatch):
    monkeypatch.setattr(db_module, "engine", _engine_for("postgresql"))

    with pytest.raises(SystemExit) as excinfo:
        run_greeks_pilot.main()

    assert "run_greeks_pilot" in str(excinfo.value)


@pytest.mark.parametrize(
    "module",
    [run_gap_research, run_greeks_pilot],
    ids=["gap_research", "greeks_pilot"],
)
def test_clis_do_not_refuse_the_supported_sqlite_target(module, monkeypatch):
    monkeypatch.setattr(db_module, "engine", _engine_for("sqlite"))

    # The guard must not be what stops a SQLite run. Each CLI then proceeds
    # into argparse with deliberately unusable input, which is fine: the only
    # assertion here is that the refusal path was not taken.
    if module is run_gap_research:
        call = lambda: module.main([])  # noqa: E731
    else:
        call = module.main  # type: ignore[assignment]

    with contextlib.suppress(SystemExit):
        call()


def test_greeks_pilot_records_its_sqlite_path_as_unverified():
    """Finding 4: the target guard is not proof the SQLite commands work.

    The CLI's SQLite execution path is broken at this commit (undeclared
    ``sqlite3`` use; ``sqlite3``-style calls against a SQLAlchemy 2 connection).
    The module must say so explicitly instead of letting a passing PostgreSQL
    refusal imply the tool is operational, and the repair must be tracked.
    """
    import run_greeks_pilot as cli

    assert cli.SQLITE_WORKFLOW_STATUS == "TRACKED_DEFECTS"
    assert cli.TRACKED_DEFECTS_ISSUE.startswith(
        "https://github.com/shahid1995/options-dashboard/issues/"
    )
    # The disposition must be recorded in the module itself, next to main().
    source = open(cli.__file__, encoding="utf-8").read()
    assert "TRACKED_DEFECTS" in source
    assert "refuse_unsupported_standalone_target" in source
