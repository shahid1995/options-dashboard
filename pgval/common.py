"""Shared helpers for the Issue #193 PostgreSQL 16.16 Appendix B validation harness.

All connections are to a disposable local PostgreSQL 16.16 instance only.
No Neon, Render, staging or production endpoint is ever used.
"""
import os
import psycopg

PGHOST = os.environ.get("PGHOST", "/tmp/pgsock")
PGPORT = int(os.environ.get("PGPORT", "54321"))
PGUSER = os.environ.get("PGUSER", "postgres")
PGDB = os.environ.get("PGDATABASE", "postgres")

def dsn(db=None):
    parts = [f"host={PGHOST}", f"port={PGPORT}", f"user={PGUSER}"]
    parts.append(f"dbname={db if db else PGDB}")
    return " ".join(parts)

def conn(db=None, autocommit=True, user=None):
    d = dsn(db)
    if user:
        d = d.replace(f"user={PGUSER}", f"user={user}")
    c = psycopg.connect(d, autocommit=autocommit)
    return c

def run_sql(db, sql, user=None):
    c = conn(db, user=user)
    try:
        cur = c.execute(sql)
        rows = cur.fetchall() if cur.description else []
        cols = [d.name for d in cur.description] if cur.description else []
        return cols, rows, None
    except Exception as e:
        return [], [], str(e)
    finally:
        c.close()

def server_version():
    c = conn("postgres")
    v = c.execute("SELECT version()").fetchone()[0]
    n = c.execute("SHOW server_version_num").fetchone()[0]
    c.close()
    return v, n
