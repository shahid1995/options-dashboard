"""The shared ``sn145_*`` cleanup script must stay inside its safety boundaries.

``scripts/drop_sn145_leftovers.py`` replaced the cleanup heredoc that each
PostgreSQL workflow used to carry, so these tests lock in the boundaries the
workflow comment claims. Everything is driven through a recording connection
double: no database, server or credential is involved.

The regressions this module exists for: the prefix filter must stay
``sn145\\_%`` (an escaped underscore, so ``sn145x`` is not a match), identifiers
read from the catalog must be quoted as one identifier instead of interpolated,
one refused object must not skip the rest, a cleanup failure must never fail the
job or print the connection string, and cleanup must converge over bounded
passes instead of trusting one snapshot — a resource created after the first
query, or a role that could only be dropped once its database was gone, is
still removed.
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
    """A psycopg connection double that records SQL and never reaches a server.

    ``appear_after_first_query`` simulates a fixture that is still tearing down:
    the named resources only show up in the catalog on the second pass.
    ``stuck_databases`` / ``stuck_roles`` cannot be dropped at all.
    """

    def __init__(
        self,
        databases=(),
        roles=(),
        fail_on=None,
        appear_after_first_query=(),
        stuck_databases=(),
        stuck_roles=(),
    ):
        self._databases = list(databases)
        self._roles = list(roles)
        self.fail_on = fail_on
        self._appear = list(appear_after_first_query)
        self._stuck_databases = set(stuck_databases)
        self._stuck_roles = set(stuck_roles)
        self._queried_databases = 0
        self.statements = []

    def execute(self, statement, params=None):
        text = statement if isinstance(statement, str) else statement.as_string(None)
        self.statements.append((text, params))
        if text == cleanup.DATABASES_SQL:
            self._queried_databases += 1
            if self._queried_databases == 2 and self._appear:
                for kind, name in self._appear:
                    target = self._databases if kind == "database" else self._roles
                    if name not in target:
                        target.append(name)
                self._appear = []
            return _Cursor((name,) for name in self._databases)
        if text == cleanup.ROLES_SQL:
            return _Cursor((name,) for name in self._roles)
        if self.fail_on is not None and self.fail_on in text:
            raise RuntimeError("injected cleanup failure")
        if text.startswith("DROP DATABASE"):
            name = self._identifier(text)
            if name in self._stuck_databases:
                raise RuntimeError("database is still in use")
            if name in self._databases:
                self._databases.remove(name)
            return _Cursor(())
        if text.startswith("DROP ROLE"):
            name = self._identifier(text)
            if name in self._stuck_roles:
                raise RuntimeError("role is still referenced")
            if name in self._roles:
                self._roles.remove(name)
            return _Cursor(())
        return _Cursor(())

    @staticmethod
    def _identifier(text: str) -> str:
        if '"' not in text:
            return ""
        # Everything between the first and last quote, with doubled quotes
        # collapsed: that is the one identifier the driver emitted.
        return text.split('"', 1)[1].rsplit('"', 1)[0].replace('""', '"')

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_only_names_under_the_disposable_prefix_are_selected():
    """Both catalog queries must keep the escaped ``sn145_`` LIKE filter."""
    conn = _RecordingConnection(
        databases=["sn145_run_a"], roles=["sn145_run_a_migrator"]
    )

    result = cleanup.drop_leftovers(conn)

    assert (result.databases, result.roles, result.failures) == (1, 1, 0)
    assert result.remaining == []

    selects = [
        text
        for text, _params in conn.statements
        if "pg_database" in text or "pg_roles" in text
    ]
    assert selects[0] == cleanup.DATABASES_SQL
    assert cleanup.ROLES_SQL in selects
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

    result = cleanup.drop_leftovers(conn)

    assert (result.databases, result.roles, result.failures) == (1, 1, 0)

    drops = [
        text
        for text, _params in conn.statements
        if text.startswith("DROP DATABASE") or text.startswith("DROP ROLE")
    ]
    assert drops[0] == (
        'DROP DATABASE IF EXISTS "sn145_x""; DROP ROLE postgres; --" WITH (FORCE)'
    )
    assert drops[1] == 'DROP ROLE IF EXISTS "sn145_x""; DROP ROLE postgres; --"'


def test_database_drops_force_the_drop_after_terminating_backends():
    """The drop must close the reconnect window the termination opens.

    A session that reconnects between ``pg_terminate_backend`` and ``DROP
    DATABASE`` made the drop fail with "being accessed by other users", and
    because a role cannot be dropped while its database exists, the roles were
    left behind too. ``WITH (FORCE)`` (PostgreSQL 16) is what the fixture's own
    ``drop()`` uses for the same reason.
    """
    conn = _RecordingConnection(databases=["sn145_run_a"])

    result = cleanup.drop_leftovers(conn)

    assert (result.databases, result.failures) == (1, 0)
    drops = [text for text, _params in conn.statements if text.startswith("DROP DATABASE")]
    assert drops == ['DROP DATABASE IF EXISTS "sn145_run_a" WITH (FORCE)']
    # The termination stays a bound-parameter statement, and runs first.
    ordered = [text for text, _params in conn.statements if "pg_terminate_backend" in text]
    assert ordered == [cleanup.TERMINATE_BACKENDS_SQL]
    first_drop = min(
        index
        for index, (text, _params) in enumerate(conn.statements)
        if text.startswith("DROP DATABASE")
    )
    terminate_index = next(
        index
        for index, (text, _params) in enumerate(conn.statements)
        if "pg_terminate_backend" in text
    )
    assert terminate_index < first_drop


def test_one_refused_drop_does_not_skip_the_remaining_objects():
    """A refused database drop must not leave its roles behind."""
    conn = _RecordingConnection(
        databases=["sn145_a", "sn145_b"],
        roles=["sn145_a_migrator", "sn145_b_migrator"],
        stuck_databases=["sn145_a", "sn145_b"],
    )

    result = cleanup.drop_leftovers(conn)

    assert (result.databases, result.roles) == (0, 2)
    # One failure per object, not one per retry.
    assert result.failures == 2
    assert sorted(result.remaining) == ["database sn145_a", "database sn145_b"]
    drops = [
        text
        for text, _params in conn.statements
        if text.startswith("DROP DATABASE") or text.startswith("DROP ROLE")
    ]
    # Both databases were attempted (and retried on the next pass) and both
    # roles were attempted regardless.
    attempted = [text.split('"')[1] for text in drops if text.startswith("DROP")]
    assert {"sn145_a", "sn145_b", "sn145_a_migrator", "sn145_b_migrator"} <= set(
        attempted
    )
    assert sum(text.startswith("DROP ROLE") for text in drops) == 2


def test_a_resource_created_after_the_first_snapshot_is_still_dropped():
    """The snapshot is not trusted: a later pass re-queries the catalog."""
    conn = _RecordingConnection(
        databases=["sn145_first"],
        roles=[],
        appear_after_first_query=[("database", "sn145_late"), ("role", "sn145_late_migrator")],
    )

    result = cleanup.drop_leftovers(conn)

    assert (result.databases, result.roles, result.failures) == (2, 1, 0)
    assert result.remaining == []
    assert conn._databases == []
    assert conn._roles == []


def test_a_role_blocked_on_the_first_attempt_is_dropped_on_the_next_pass():
    """A role still referenced by a live database is retried, then dropped."""
    conn = _RecordingConnection(
        databases=["sn145_a"], roles=["sn145_a_migrator"]
    )
    observed: list[str] = []
    original = conn.execute

    def execute(statement, params=None):
        text = statement if isinstance(statement, str) else statement.as_string(None)
        if text.startswith("DROP ROLE") and not observed:
            observed.append("blocked")
            raise RuntimeError("role is still referenced by a grant")
        if text.startswith("DROP ROLE"):
            observed.append("unblocked")
        return original(statement, params)

    conn.execute = execute

    result = cleanup.drop_leftovers(conn)

    assert observed == ["blocked", "unblocked"]
    assert (result.databases, result.roles, result.failures) == (1, 1, 0)
    assert result.remaining == []


def test_a_permanently_stuck_object_is_bounded_and_reported():
    """Cleanup never loops forever and never hides what is left behind."""
    conn = _RecordingConnection(
        databases=["sn145_a"],
        roles=["sn145_a_migrator"],
        stuck_databases=["sn145_a"],
        stuck_roles=["sn145_a_migrator"],
    )

    result = cleanup.drop_leftovers(conn)

    attempts = [
        text for text, _params in conn.statements if text.startswith("DROP DATABASE")
    ]
    assert 1 <= len(attempts) <= cleanup.MAX_PASSES
    assert result.failures == 2
    assert sorted(result.remaining) == [
        "database sn145_a",
        "role sn145_a_migrator",
    ]


def test_a_pass_that_drops_nothing_ends_the_loop_immediately():
    """No progress means a retry would repeat the same failing statements."""
    conn = _RecordingConnection(
        databases=["sn145_a"], stuck_databases=["sn145_a"]
    )

    cleanup.drop_leftovers(conn)

    attempts = [
        text for text, _params in conn.statements if text.startswith("DROP DATABASE")
    ]
    assert len(attempts) == 1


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


def test_main_reports_the_objects_it_could_not_drop(monkeypatch, capsys):
    """A non-converging cleanup is visible in the job log, but still exits 0."""
    conn = _RecordingConnection(
        databases=["sn145_a"], stuck_databases=["sn145_a"]
    )
    monkeypatch.setenv(cleanup.ADMIN_ENV, "postgresql://postgres@127.0.0.1:5432/postgres")
    monkeypatch.setattr(cleanup.psycopg, "connect", lambda *_a, **_k: conn)

    assert cleanup.main() == 0

    printed = capsys.readouterr().out
    assert "still present after cleanup: database sn145_a" in printed
    assert "1 failed" in printed
    assert "127.0.0.1" not in printed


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
