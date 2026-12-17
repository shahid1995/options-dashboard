"""Shared helpers for the Issue #193 PostgreSQL 16.16 Appendix B validation harness.

All connections are to a disposable local PostgreSQL 16.16 instance only.
No Neon, Render, staging or production endpoint is ever used.
"""
import os
import psycopg
from psycopg.conninfo import make_conninfo

# Use a private per-user socket directory, not a shared /tmp path. The README
# explains how to create it with mode 0700 before starting the local server.
DEFAULT_PGHOST = os.path.join(
    os.path.expanduser("~"), ".cache", "pgval", "run"
)
FIXTURE_DATA_DIR = os.path.realpath(
    os.path.join(os.path.expanduser("~"), ".cache", "pgval", "data")
)
PGHOST = os.environ.get("PGHOST") or DEFAULT_PGHOST
PGPORT = int(os.environ.get("PGPORT", "54321"))
PGUSER = os.environ.get("PGUSER", "postgres")
PGDB = os.environ.get("PGDATABASE", "postgres")


def dsn(db=None, user=None):
    """Build a libpq connection string with properly quoted values."""
    return make_conninfo(
        host=PGHOST,
        port=str(PGPORT),
        user=user or PGUSER,
        dbname=db or PGDB,
    )


def conn(db=None, autocommit=True, user=None):
    """Open one connection. Callers own it and should use a with block."""
    return psycopg.connect(dsn(db, user=user), autocommit=autocommit)


def assert_disposable_fixture(c):
    """Refuse destructive work unless connected to the dedicated local fixture."""
    version_num = c.execute("SHOW server_version_num").fetchone()[0]
    if int(version_num) != 160016:
        raise RuntimeError(f"expected server_version_num 160016, got {version_num}")
    data_dir = c.execute("SHOW data_directory").fetchone()[0]
    if os.path.realpath(data_dir) != FIXTURE_DATA_DIR:
        raise RuntimeError(
            "refusing destructive pgval operation: connected server data_directory "
            f"{data_dir!r} is not the disposable fixture {FIXTURE_DATA_DIR!r}"
        )


def run_sql(db, sql, user=None):
    """Run one SQL statement and return (columns, rows, error)."""
    with conn(db, user=user) as c:
        try:
            cur = c.execute(sql)
            rows = cur.fetchall() if cur.description else []
            cols = [d.name for d in cur.description] if cur.description else []
            return cols, rows, None
        except Exception as e:
            return [], [], str(e)


def server_version():
    """Return (version text, server_version_num text)."""
    with conn("postgres") as c:
        v = c.execute("SELECT version()").fetchone()[0]
        n = c.execute("SHOW server_version_num").fetchone()[0]
    return v, n
