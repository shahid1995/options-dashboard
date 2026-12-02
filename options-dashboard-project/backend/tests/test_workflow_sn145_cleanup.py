"""The shared ``sn145_*`` cleanup script must stay inside its safety boundaries.

``scripts/drop_sn145_leftovers.py`` replaced the cleanup heredoc that each
PostgreSQL workflow used to carry, so these tests lock in the boundaries the
workflow comment claims. Everything is driven through a recording connection
double: no database, server or credential is involved.

The regressions this module exists for: the prefix filter must stay
``sn145\\_%`` (an escaped underscore, so ``sn145x`` is not a match), identifiers
read from the catalog must be quoted as one identifier instead of interpolated,
one refused object must not skip the rest, and a cleanup failure must never
fail the job or print the connection string.
"""

from __future__ import annotations

import importlib.util
import pathlib

SCRIPT_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "scripts"
    / "drop_sn145_leftovers.py"
)


def _load_cleanup():
    spec = importlib.util.spec_from_file_location(
        "drop_sn145_leftovers_under_test", SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cleanup = _load_cleanup()


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)


class _RecordingConnection:
    """A psycopg connection double that records SQL and never reaches a server."""

    def __init__(self, databases=(), roles=(), fail_on=None):
        self._databases = list(databases)
        self._roles = list(roles)
        self.fail_on = fail_on
        self.statements = []

    def execute(self, statement, params=None):
        text = statement if isinstance(statement, str) else statement.as_string(None)
        self.statements.append((text, params))
        if self.fail_on is not None and self.fail_on in text:
            raise RuntimeError("injected cleanup failure")
        if text == cleanup.DATABASES_SQL:
            return _Cursor((name,) for name in self._databases)
        if text == cleanup.ROLES_SQL:
            return _Cursor((name,) for name in self._roles)
        return _Cursor(())

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_only_names_under_the_disposable_prefix_are_selected():
    """Both catalog queries must keep the escaped ``sn145_`` LIKE filter."""
    conn = _RecordingConnection(
        databases=["sn145_run_a"], roles=["sn145_run_a_migrator"]
    )

    assert cleanup.drop_leftovers(conn) == (1, 1, 0)

    selects = [
        text
        for text, _params in conn.statements
        if "pg_database" in text or "pg_roles" in text
    ]
    assert selects == [cleanup.DATABASES_SQL, cleanup.ROLES_SQL]
    for statement in selects:
        # ``\_`` is an escaped underscore: ``sn145x_db`` must never match.
        assert "LIKE 'sn145\\_%'" in statement
        assert "LIKE 'sn145_%'" not in statement

    # The database whose backends are terminated is identified by a bind
    # parameter, not by interpolating the name into the statement text.
    terminations = [
        (text, params)
        for text, params in conn.statements
        if "pg_terminate_backend" in text
    ]
    assert terminations == [(cleanup.TERMINATE_BACKENDS_SQL, ("sn145_run_a",))]


def test_catalog_identifiers_are_quoted_as_one_identifier():
    """A name containing a quote must still be exactly one identifier."""
    hostile = 'sn145_x"; DROP ROLE postgres; --'
    conn = _RecordingConnection(databases=[hostile], roles=[hostile])

    assert cleanup.drop_leftovers(conn) == (1, 1, 0)

    drops = [
        text
        for text, _params in conn.statements
        if text.startswith("DROP DATABASE") or text.startswith("DROP ROLE")
    ]
    assert drops == [
        'DROP DATABASE IF EXISTS "sn145_x""; DROP ROLE postgres; --"',
        'DROP ROLE IF EXISTS "sn145_x""; DROP ROLE postgres; --"',
    ]


def test_one_refused_drop_does_not_skip_the_remaining_objects():
    """A refused database drop must not leave its roles behind."""
    conn = _RecordingConnection(
        databases=["sn145_a", "sn145_b"],
        roles=["sn145_a_migrator", "sn145_b_migrator"],
        fail_on="DROP DATABASE",
    )

    dropped_databases, dropped_roles, failures = cleanup.drop_leftovers(conn)

    assert (dropped_databases, dropped_roles, failures) == (0, 2, 2)
    drops = [
        text
        for text, _params in conn.statements
        if text.startswith("DROP DATABASE") or text.startswith("DROP ROLE")
    ]
    # Both databases were attempted and both roles were attempted regardless.
    assert sum(text.startswith("DROP DATABASE") for text in drops) == 2
    assert sum(text.startswith("DROP ROLE") for text in drops) == 2


def test_main_never_fails_the_job_or_prints_the_connection_string(monkeypatch, capsys):
    """Cleanup is best effort: an unreachable server is reported, not raised."""
    secret = "cl3anup-s3cret-pw"

    def unreachable(_url, **_kwargs):
        raise cleanup.psycopg.OperationalError(
            f"connection to server failed for postgresql://postgres:{secret}@127.0.0.1:1/postgres"
        )

    monkeypatch.setenv(cleanup.ADMIN_ENV, f"postgresql://postgres:{secret}@127.0.0.1:1/postgres")
    monkeypatch.setattr(cleanup.psycopg, "connect", unreachable)

    assert cleanup.main() == 0

    printed = capsys.readouterr().out
    assert "cleanup skipped: OperationalError" in printed
    assert secret not in printed
    assert "postgresql://" not in printed


def test_main_is_skipped_without_an_admin_url(monkeypatch, capsys):
    """No URL means no connection attempt at all."""
    attempts = []
    monkeypatch.delenv(cleanup.ADMIN_ENV, raising=False)
    monkeypatch.setattr(
        cleanup.psycopg, "connect", lambda *args, **kwargs: attempts.append(args)
    )

    assert cleanup.main() == 0

    assert attempts == []
    assert f"cleanup skipped: {cleanup.ADMIN_ENV} is not set" in capsys.readouterr().out
