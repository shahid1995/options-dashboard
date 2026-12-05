"""Drop the disposable ``sn145_*`` databases and roles a test run left behind.

Every PostgreSQL CI job that provisions disposable databases through
``tests/issue145_pg_support.py`` ends with an ``if: always()`` cleanup step.
That step used to be the same heredoc copied into each job, so a fix to the
prefix filter, the backend termination or the error handling had to be applied
in every copy and one stale copy could silently leave resources behind. This
script is that one definition; the workflows invoke it and nothing else.

Cleanup converges instead of trusting one snapshot: a run's fixtures can still
be tearing down while this step starts, and a role cannot be dropped while a
database it owns (or is granted on) still exists. Each pass therefore re-queries
the catalog, attempts every matching database independently, re-queries matching
roles after those attempts, and repeats a **bounded** number of times while
objects remain. A failing object is retried on the next pass, but a pass that
drops nothing ends the loop, so a permanently blocked object cannot spin.

Safety boundaries are deliberately narrow and are asserted by
``tests/test_workflow_sn145_cleanup.py``:

* only names matching ``sn145\\_%`` (an escaped underscore, so ``sn145x`` is
  *not* a match) are selected — never an arbitrary database or role;
* identifiers come from ``pg_database``/``pg_roles`` (data, not literals) and
  are quoted by the driver with ``sql.Identifier`` instead of string
  formatting, so a name containing a quote is still exactly one identifier;
* each database's backends are terminated except this connection's own, and
  the drop then uses PostgreSQL 16's ``WITH (FORCE)`` so a client that
  reconnects in the window between the termination and the drop cannot keep
  the database (and the roles that depend on it) alive;
* the remaining objects are attempted independently;
* any failure is reported (including the objects still present) and never
  fails the job, and it never prints the connection string or a credential.
"""

from __future__ import annotations

import os

import psycopg
from psycopg import sql

ADMIN_ENV = "ISSUE145_PG_ADMIN_URL"

#: The one namespace the disposable fixture may create. ``\_`` is an escaped
#: underscore in a LIKE pattern, so ``sn145_`` is a literal prefix.
DATABASES_SQL = r"SELECT datname FROM pg_database WHERE datname LIKE 'sn145\_%'"
ROLES_SQL = r"SELECT rolname FROM pg_roles WHERE rolname LIKE 'sn145\_%'"

TERMINATE_BACKENDS_SQL = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    "WHERE datname = %s AND pid <> pg_backend_pid()"
)

#: How many re-query/drop rounds a cleanup may take. Three is enough for the
#: only ordering that matters (a database created after the first query, then
#: the roles that could not be dropped while it existed) and keeps a blocked
#: object from being retried indefinitely.
MAX_PASSES = 3


def drop_database(conn, database: str) -> None:
    """Terminate this database's other backends, then force-drop it.

    ``WITH (FORCE)`` closes the window between the termination and the drop:
    a session that reconnects in that window would otherwise make ``DROP
    DATABASE`` fail with "being accessed by other users", leaving the
    database — and therefore the roles that still depend on it — behind. It is
    PostgreSQL 16 behaviour, and it can only reach the uniquely named
    ``sn145_*`` database selected above.
    """
    conn.execute(TERMINATE_BACKENDS_SQL, (database,))
    conn.execute(
        sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
            sql.Identifier(database)
        )
    )


def drop_role(conn, role: str) -> None:
    """Drop one leftover role."""
    conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


class CleanupResult:
    """What one cleanup run dropped and what it could not drop.

    A plain class rather than a dataclass: the tests load this script by path
    without registering it in ``sys.modules``, and ``dataclasses`` resolves the
    annotated field types through that entry.
    """

    __slots__ = ("databases", "roles", "failures", "remaining")

    def __init__(self) -> None:
        self.databases = 0
        self.roles = 0
        self.failures = 0
        self.remaining: list[str] = []


def _names(conn, statement: str) -> list[str]:
    return [row[0] for row in conn.execute(statement).fetchall()]


def drop_leftovers(conn) -> CleanupResult:
    """Drop every matching database and role; return a :class:`CleanupResult`.

    Every drop is attempted independently: one that cannot be performed (a
    role still referenced by a grant, a database the admin login may not drop)
    must not stop the remaining drops, so a later object is never left behind
    only because an earlier one failed. Only the exception type is reported,
    once per object, and an object that failed is retried on the next pass so a
    database dropped later in this pass still lets its roles go.
    """
    result = CleanupResult()
    failed: set[str] = set()
    for pass_index in range(MAX_PASSES):
        progress = False
        remaining_databases: list[str] = []
        for database in _names(conn, DATABASES_SQL):
            try:
                drop_database(conn, database)
            except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
                remaining_databases.append(f"database {database}")
                if database not in failed:
                    failed.add(database)
                    print(f"cleanup: database drop failed ({type(exc).__name__})")
                continue
            progress = True
            result.databases += 1

        remaining_roles: list[str] = []
        for role in _names(conn, ROLES_SQL):
            try:
                drop_role(conn, role)
            except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
                remaining_roles.append(f"role {role}")
                if role not in failed:
                    failed.add(role)
                    print(f"cleanup: role drop failed ({type(exc).__name__})")
                continue
            progress = True
            result.roles += 1

        result.remaining = remaining_databases + remaining_roles
        # A pass that dropped nothing would repeat exactly the same failing
        # statements, so it ends the loop. Otherwise a second, confirming pass
        # re-queries the catalog even when nothing remains: a fixture that was
        # still tearing down can create a database after the first query, and
        # only a fresh query sees it.
        if not progress:
            break
        if not result.remaining and pass_index >= 1:
            break

    # ``failures`` is what is still present at the end, not how many attempts
    # failed: an object that failed once and was dropped on the next pass was
    # cleaned up successfully and must not be reported as a failure. Objects
    # still present are named in ``remaining``.
    result.failures = len(result.remaining)
    return result


def main() -> int:
    """Clean up and always exit 0: this step must not mask a test result.

    One exit path, deliberately. Every branch prints its own outcome and the
    function ends with the same status, so the step can never turn a green test
    result red. Stating that once — instead of returning ``0`` from three
    places — keeps the guarantee visible to a reader (and to static analysis)
    without changing behaviour.
    """
    url = (os.environ.get(ADMIN_ENV) or "").strip()
    if not url:
        print(f"cleanup skipped: {ADMIN_ENV} is not set")
    else:
        try:
            with psycopg.connect(url, autocommit=True) as conn:
                result = drop_leftovers(conn)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask results
            # Type only: a connection error can quote the URL it failed on.
            print(f"cleanup skipped: {type(exc).__name__}")
        else:
            suffix = f", {result.failures} failed" if result.failures else ""
            print(
                f"cleanup: dropped {result.databases} database(s), "
                f"{result.roles} role(s){suffix}"
            )
            if result.remaining:
                # Names come from the catalog, never from the URL; reporting
                # them is what makes a non-converging cleanup visible instead
                # of silent.
                print(
                    "cleanup: still present after cleanup: "
                    + ", ".join(result.remaining)
                )
    return 0


if __name__ == "__main__":  # pragma: no cover - script entry point
    raise SystemExit(main())
