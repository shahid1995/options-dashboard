"""Safety guard for the PostgreSQL journal-close concurrency test.

This module is deliberately free of module-level skips or engine construction
so that its validation logic can be unit-tested without a PostgreSQL server.
The integration test in test_journal_close_postgres.py imports these helpers
and fails closed before any connection is opened when the configured target
is unsafe.
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Any

OPT_IN_ENV = "STRIKENOVA_ENABLE_LOCAL_POSTGRES_CONCURRENCY_TEST"

ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# libpq environment variables that can route the connection or load routing
# parameters from a service file independently of the validated URL.  The
# guard rejects any non-empty value for these variables: the URL is the only
# accepted source of connection destination.  Developers must unset them when
# running the integration test; CI sets none of them.
FORBIDDEN_ROUTING_ENV_VARS = (
    "PGHOSTADDR",
    "PGHOST",
    "PGPORT",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGSYSCONFDIR",
)

# Query parameters that libpq/psycopg merge into the connection arguments
# after the URL authority and path.  A URL carrying one of these cannot be
# used as identity evidence.
FORBIDDEN_QUERY_KEYS = frozenset(
    {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "database",
        "user",
        "password",
        "service",
        "servicefile",
        "passfile",
    }
)

# Generic database names that are never a dedicated test database.
GENERIC_DB_NAMES = frozenset(
    {
        "postgres",
        "production",
        "strikenova",
        "template0",
        "template1",
    }
)

# Substrings that indicate a non-test target in a host or database name.
UNSAFE_INDICATORS = ("production", "staging", "live", "neon", "prod")


class PostgresTestSkip(Exception):
    """Raised when the PostgreSQL integration test should skip cleanly."""


class PostgresTargetUnsafeError(ValueError):
    """Raised when a configured target fails a safety check (fail closed)."""


def _opt_in_enabled(value: Any) -> bool:
    if value is None:
        value = os.getenv(OPT_IN_ENV, "")
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _validate_libpq_routing_environment() -> None:
    """Reject libpq routing/service overrides before any engine is created."""
    present = [
        name
        for name in FORBIDDEN_ROUTING_ENV_VARS
        if (os.getenv(name) or "").strip()
    ]
    if present:
        raise PostgresTargetUnsafeError(
            "PostgreSQL connection-routing environment override(s) are not allowed "
            f"for the local concurrency test: {', '.join(present)}. Unset them so "
            "the validated TEST_DATABASE_URL is the only connection target."
        )


def validate_postgres_test_target(url: str, *, opt_in: Any = None) -> None:
    """Validate a candidate TEST_DATABASE_URL before any connection is opened.

    Raises PostgresTestSkip when no URL is configured (clean skip).
    Raises PostgresTargetUnsafeError for any unsafe or unauthorized target.
    Returns None when the target passes all checks.
    """
    url = (url or "").strip()
    if not url:
        raise PostgresTestSkip("TEST_DATABASE_URL is not configured")

    _validate_libpq_routing_environment()

    from sqlalchemy.engine import make_url

    try:
        parsed = make_url(url)
    except Exception:  # pragma: no cover - defensive
        raise PostgresTargetUnsafeError("TEST_DATABASE_URL is not a valid SQLAlchemy URL")

    backend = parsed.get_backend_name()
    if backend in ("postgres", "postgresql"):
        backend = "postgresql"
    if backend != "postgresql":
        raise PostgresTargetUnsafeError(
            "TEST_DATABASE_URL must use the PostgreSQL dialect"
        )

    host = (parsed.host or "").strip().rstrip(".").lower()
    if not host:
        raise PostgresTargetUnsafeError("TEST_DATABASE_URL does not name a PostgreSQL host")
    if "," in host:
        raise PostgresTargetUnsafeError(
            "TEST_DATABASE_URL names multiple hosts; a failover list cannot be proven safe"
        )
    if host not in ALLOWED_HOSTS:
        raise PostgresTargetUnsafeError(
            "TEST_DATABASE_URL host is not an allowlisted local loopback address"
        )
    for indicator in UNSAFE_INDICATORS:
        if indicator in host:
            raise PostgresTargetUnsafeError(
                "TEST_DATABASE_URL host contains a non-test indicator"
            )

    try:
        port = int(parsed.port or 5432)
    except (TypeError, ValueError):
        raise PostgresTargetUnsafeError("TEST_DATABASE_URL has a non-numeric port")
    if not (0 < port <= 65535):
        raise PostgresTargetUnsafeError("TEST_DATABASE_URL has an out-of-range port")

    query_keys = {str(key).lower() for key in (parsed.query or {})}
    if query_keys & FORBIDDEN_QUERY_KEYS:
        raise PostgresTargetUnsafeError(
            "TEST_DATABASE_URL carries query parameters that can override the host, "
            "database or login"
        )

    database = (parsed.database or "").strip()
    if not database:
        raise PostgresTargetUnsafeError("TEST_DATABASE_URL does not name a PostgreSQL database")
    low_db = database.lower()
    if low_db in GENERIC_DB_NAMES:
        raise PostgresTargetUnsafeError(
            "TEST_DATABASE_URL uses a generic database name; a dedicated test database is required"
        )
    for indicator in UNSAFE_INDICATORS:
        if indicator in low_db:
            raise PostgresTargetUnsafeError(
                "TEST_DATABASE_URL database name contains a non-test indicator"
            )
    if not (low_db.endswith("_test") or low_db.startswith("test_")):
        raise PostgresTargetUnsafeError(
            "TEST_DATABASE_URL database name must be test-specific (end in '_test' "
            "or start with 'test_')"
        )

    # Explicit opt-in is mandatory whenever a URL is present.
    if not _opt_in_enabled(opt_in):
        raise PostgresTargetUnsafeError(
            "STRIKENOVA_ENABLE_LOCAL_POSTGRES_CONCURRENCY_TEST is not explicitly enabled"
        )


from sqlalchemy import create_engine, text


def create_guarded_engine():
    """Validate the environment, then create the engine. Never connects on failure."""
    url = os.getenv("TEST_DATABASE_URL", "").strip()
    validate_postgres_test_target(url)
    return create_engine(url, pool_pre_ping=True, pool_size=10, max_overflow=10)


# ---------------------------------------------------------------------------
# Per-run schema isolation helpers
# ---------------------------------------------------------------------------

SCHEMA_NAME_PREFIX = "test_journal_close_"
SCHEMA_NAME_RE = re.compile(r"^test_journal_close_[0-9a-f]{32}$")


def generate_test_schema_name() -> str:
    """Return a fresh, safely generated schema name for one test run."""
    return f"{SCHEMA_NAME_PREFIX}{uuid.uuid4().hex}"


def validate_test_schema_name(name: Any) -> bool:
    """Return True only for a name generated by this module."""
    return isinstance(name, str) and SCHEMA_NAME_RE.fullmatch(name) is not None


def quote_schema_name(name: Any) -> str:
    """Return a safely quoted PostgreSQL schema identifier.

    Only names produced by :func:`generate_test_schema_name` are accepted, so
    no caller-supplied or environment-derived identifier can reach the DDL.
    """
    if not validate_test_schema_name(name):
        raise PostgresTargetUnsafeError("invalid or unsafe test schema name")
    return '"' + str(name).replace('"', '""') + '"'


def quote_identifier(name: Any) -> str:
    """Alias for :func:`quote_schema_name`."""
    return quote_schema_name(name)


def schema_exists(engine: Any, schema_name: str) -> bool:
    """Return whether a schema already exists. Used before creation."""
    if not validate_test_schema_name(schema_name):
        raise PostgresTargetUnsafeError("invalid or unsafe test schema name")
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT 1 FROM pg_namespace WHERE nspname = :name"),
            {"name": schema_name},
        ).scalar()
    return bool(row)


def create_isolated_schema(engine: Any, schema_name: str) -> bool:
    """Create one test-owned schema after proving it did not already exist.

    Returns True on success. Raises on any failure; no broad cleanup is
    attempted here.
    """
    if not validate_test_schema_name(schema_name):
        raise PostgresTargetUnsafeError("invalid or unsafe test schema name")
    quoted = quote_schema_name(schema_name)
    with engine.connect() as conn:
        existing = conn.execute(
            text("SELECT 1 FROM pg_namespace WHERE nspname = :name"),
            {"name": schema_name},
        ).scalar()
        if existing:
            raise PostgresTargetUnsafeError(
                "refusing to reuse an existing test schema"
            )
        conn.execute(text(f"CREATE SCHEMA {quoted}"))
        conn.commit()
    return True


def drop_isolated_schema(
    engine: Any, schema_name: str, *, created: bool = True
) -> bool:
    """Drop only the exact schema created by this test run.

    When ``created`` is False this is a no-op, so a failed creation never
    triggers cleanup.
    """
    if not created:
        return False
    if not validate_test_schema_name(schema_name):
        raise PostgresTargetUnsafeError("invalid or unsafe test schema name")
    quoted = quote_schema_name(schema_name)
    with engine.connect() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quoted} CASCADE"))
        conn.commit()
    return True


def create_schema_bound_engine(url: str, schema_name: str, **kwargs: Any) -> Any:
    """Create an engine whose default schema maps to ``schema_name``."""
    if not validate_test_schema_name(schema_name):
        raise PostgresTargetUnsafeError("invalid or unsafe test schema name")
    options = dict(kwargs)
    execution_options = dict(options.pop("execution_options", {}) or {})
    execution_options.setdefault(
        "schema_translate_map", {None: schema_name}
    )
    connect_args = dict(options.pop("connect_args", {}) or {})
    connect_args.setdefault(
        "options", f"-c search_path={schema_name}"
    )
    options["execution_options"] = execution_options
    options["connect_args"] = connect_args
    return create_engine(url, **options)


# Backward/alternate names for callers and tests.
generate_schema_name = generate_test_schema_name
generate_schema = generate_test_schema_name
validate_schema_name = validate_test_schema_name
is_safe_schema_name = validate_test_schema_name
quote_identifier_alias = quote_identifier
create_schema = create_isolated_schema
create_test_schema = create_isolated_schema
drop_schema = drop_isolated_schema
drop_test_schema = drop_isolated_schema
create_isolated_engine = create_schema_bound_engine
create_schema_engine = create_schema_bound_engine
