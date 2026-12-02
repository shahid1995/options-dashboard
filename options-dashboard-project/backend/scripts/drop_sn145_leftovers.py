"""Drop the disposable ``sn145_*`` databases and roles a test run left behind.

Every PostgreSQL CI job that provisions disposable databases through
``tests/issue145_pg_support.py`` ends with an ``if: always()`` cleanup step.
That step used to be the same heredoc copied into each job, so a fix to the
prefix filter, the backend termination or the error handling had to be applied
in every copy and one stale copy could silently leave resources behind. This
script is that one definition; the workflows invoke it and nothing else.

Safety boundaries are deliberately narrow and are asserted by
``tests/test_workflow_sn145_cleanup.py``:

* only names matching ``sn145\\_%`` (an escaped underscore, so ``sn145x`` is
  *not* a match) are selected — never an arbitrary database or role;
* identifiers come from ``pg_database``/``pg_roles`` (data, not literals) and
  are quoted by the driver with ``sql.Identifier`` instead of string
  formatting, so a name containing a quote is still exactly one identifier;
* each database's backends are terminated except this connection's own, and
  the remaining objects are attempted independently;
* any failure is reported as a skipped cleanup and never fails the job, and it
  never prints the connection string or a credential.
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


def drop_database(conn, database: str) -> None:
    """Terminate this database's other backends, then drop it."""
    conn.execute(TERMINATE_BACKENDS_SQL, (database,))
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)))


def drop_role(conn, role: str) -> None:
    """Drop one leftover role."""
    conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def drop_leftovers(conn) -> tuple[int, int, int]:
    """Drop every matching database and role; return ``(dbs, roles, failures)``.

    Every drop is attempted independently: one that cannot be performed (a
    role still referenced by a grant, a database the admin login may not drop)
    must not stop the remaining drops, so a later object is never left behind
    only because an earlier one failed. Only the exception type is reported.
    """
    databases = [row[0] for row in conn.execute(DATABASES_SQL).fetchall()]
    dropped_databases = 0
    failures = 0
    for database in databases:
        try:
            drop_database(conn, database)
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
            failures += 1
            print(f"cleanup: database drop failed ({type(exc).__name__})")
        else:
            dropped_databases += 1
    roles = [row[0] for row in conn.execute(ROLES_SQL).fetchall()]
    dropped_roles = 0
    for role in roles:
        try:
            drop_role(conn, role)
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
            failures += 1
            print(f"cleanup: role drop failed ({type(exc).__name__})")
        else:
            dropped_roles += 1
    return dropped_databases, dropped_roles, failures


def main() -> int:
    """Clean up and always exit 0: this step must not mask a test result."""
    url = (os.environ.get(ADMIN_ENV) or "").strip()
    if not url:
        print(f"cleanup skipped: {ADMIN_ENV} is not set")
        return 0
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            databases, roles, failures = drop_leftovers(conn)
        suffix = f", {failures} failed" if failures else ""
        print(f"cleanup: dropped {databases} database(s), {roles} role(s){suffix}")
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask results
        # Type only: a connection error can quote the URL it failed on.
        print(f"cleanup skipped: {type(exc).__name__}")
    return 0


if __name__ == "__main__":  # pragma: no cover - script entry point
    raise SystemExit(main())
