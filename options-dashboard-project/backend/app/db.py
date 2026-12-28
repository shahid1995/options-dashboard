import os

from dataclasses import dataclass
from typing import Callable

from sqlalchemy import create_engine, text, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Database path resolution
# ---------------------------------------------------------------------------
#
# Phase 7.20 audit discovered that the previous relative path
# ("sqlite:///./paper_journal.db") resolved differently depending on
# the process working directory, causing data loss across server
# restarts and CLI invocations.
#
# FIX: When DATABASE_URL is not set, resolve relative to this file's
# parent directory (backend/), so the database always lives at
#   backend/paper_journal.db
# regardless of where Python/Uvicorn/CLI is launched from.
#
# When DATABASE_URL IS set (e.g. Railway PostgreSQL), use it as-is.
# ---------------------------------------------------------------------------

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_DB_PATH = os.path.join(_BACKEND_DIR, "paper_journal.db")


def normalize_database_url(url: str) -> str:
    """Normalize database URLs to dialects supported by this application.

    Railway may provide either ``postgres://`` or ``postgresql://`` style
    URLs. The application uses psycopg 3, so bare PostgreSQL URLs are mapped
    to ``postgresql+psycopg://``. Explicit driver URLs are preserved.
    SQLite and other SQLAlchemy URLs are returned unchanged.
    """
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _runtime_config_error(message: str):
    from app._migration_lease import LeaseError, SQLSTATE_CONFIG

    return LeaseError(SQLSTATE_CONFIG, message)


def _runtime_expected_role(url: str) -> str:
    """Return the authenticated login required for the runtime engine.

    ADR-018 requires the runtime identity to be named explicitly whenever
    DATABASE_URL targets PostgreSQL. A missing, empty or whitespace-only
    setting fails closed, the URL authority login must match it exactly, and
    a query-string login override is refused. This runs during module import
    when the runtime engine is built, so it must not call helpers defined
    later in this module.
    """
    from sqlalchemy.engine import make_url

    configured_value = getattr(settings, "STRIKENOVA_RUNTIME_ROLE", None)
    configured = (
        configured_value.strip() if isinstance(configured_value, str) else ""
    )
    if not configured:
        raise _runtime_config_error(
            "STRIKENOVA_RUNTIME_ROLE is not configured: the runtime login "
            "cannot be proven to be the intended identity without a role name"
        )
    try:
        parsed = make_url(url)
    except Exception:  # noqa: BLE001 - never echo the URL in the error
        raise _runtime_config_error(
            "DATABASE_URL is not a usable SQLAlchemy database URL"
        ) from None
    if any(str(key).lower() in {"user", "username"} for key in parsed.query):
        raise _runtime_config_error(
            "DATABASE_URL contains a query-string login override; the "
            "authenticated role must be named only in the URL authority"
        )
    authority_login = (parsed.username or "").strip()
    if not authority_login:
        raise _runtime_config_error(
            "DATABASE_URL must name the runtime login so the authenticated "
            "database identity can be verified"
        )
    if authority_login != configured:
        raise _runtime_config_error(
            "DATABASE_URL authority login does not match STRIKENOVA_RUNTIME_ROLE"
        )
    return configured


def _runtime_identity_problems(observed, expected_role: str) -> list[str]:
    """Describe any mismatch between the authenticated and required runtime role."""
    if observed is None:
        return ["the runtime connection returned no database identity"]
    session_user, current_user = observed
    problems: list[str] = []
    if session_user != expected_role:
        problems.append("session_user does not match the configured runtime login")
    if current_user != expected_role:
        problems.append("current_user does not match the configured runtime login")
    return problems


def _install_runtime_identity_guard(engine_, url: str) -> None:
    """Reject every runtime DBAPI connection not authenticated as the app role."""
    expected_role = _runtime_expected_role(url)

    @event.listens_for(engine_, "connect")
    def _verify_runtime_identity(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SELECT session_user::text, current_user::text")
            observed = cursor.fetchone()
        finally:
            cursor.close()
            dbapi_connection.rollback()
        problems = _runtime_identity_problems(observed, expected_role)
        if problems:
            raise _runtime_config_error(
                "runtime connection authenticated as an unexpected database identity: "
                + "; ".join(problems)
            )


def _engine():
    if settings.DATABASE_URL:
        url = normalize_database_url(settings.DATABASE_URL)
    else:
        # Absolute file path wrapped in sqlite:/// URI
        url = f"sqlite:///{_DEFAULT_DB_PATH}"
    if url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
        eng = create_engine(url, connect_args=connect_args)
        # Phase 7.23B: Switch SQLite to WAL journal mode for crash safety.
        @event.listens_for(eng, "connect")
        def _set_wal(dbapi_conn, _rec):
            dbapi_conn.execute("PRAGMA journal_mode=WAL")
            dbapi_conn.execute("PRAGMA synchronous=NORMAL")
    else:
        # Phase 9E: Production PostgreSQL configuration
        eng = create_engine(
            url,
            pool_size=5,
            max_overflow=10,
            pool_timeout=30,
            pool_recycle=1800,
            pool_pre_ping=True,
        )
        _install_runtime_identity_guard(eng, url)

    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _set_wal(dbapi_conn, _rec):
            dbapi_conn.execute("PRAGMA journal_mode=WAL")
            dbapi_conn.execute("PRAGMA synchronous=NORMAL")

    return eng


engine = _engine()
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_database_path() -> str:
    """Return the absolute filesystem path of the active database."""
    if settings.DATABASE_URL:
        return settings.DATABASE_URL
    return _DEFAULT_DB_PATH


def get_db():
    """FastAPI dependency: yields a database session, closed after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def resolve_migration_database_url(explicit_url: str | None = None) -> str:
    """Resolve the candidate database URL for an Alembic invocation.

    Precedence (PR #107 review contract):

    1. ``explicit_url`` — an operator-supplied ``sqlalchemy.url`` (the
       alembic.ini / CLI-configured value passed in by ``alembic/env.py``);
       the highest-priority, intentional operator override.
    2. ``STRIKENOVA_MIGRATION_DATABASE_URL`` — the dedicated migration
       identity.
    3. ``DATABASE_URL`` — the runtime URL.
    4. The local SQLite file when nothing is configured.

    This resolver only *proposes* a URL; it is not the policy boundary.
    :func:`assert_guarded_migration_configuration` is, and it fails closed
    (``45004``) when ``DATABASE_URL`` is PostgreSQL and
    ``STRIKENOVA_MIGRATION_DATABASE_URL`` is missing or resolves to the same
    database identity. The fallback in step 3 therefore cannot produce an
    unguarded PostgreSQL migration: it only serves SQLite, which keeps its
    historical single-process, single-identity behaviour.

    Blank/whitespace values are treated as unset at every level, and every
    resolved URL passes through :func:`normalize_database_url` exactly like
    the startup migration path (``cockroachdb+psycopg://`` and other
    explicit driver URLs are preserved). This resolver never changes which
    identity serves application traffic — the runtime engine keeps using
    ``DATABASE_URL`` (ADR-014's production guard semantics are untouched).
    """
    normalized_explicit = (explicit_url or "").strip()
    if normalized_explicit and not normalized_explicit.startswith("driver://"):
        return normalize_database_url(normalized_explicit)
    migration_url = getattr(settings, "STRIKENOVA_MIGRATION_DATABASE_URL", None)
    if migration_url and migration_url.strip():
        return normalize_database_url(migration_url.strip())
    runtime_url = settings.DATABASE_URL
    if runtime_url and runtime_url.strip():
        return normalize_database_url(runtime_url.strip())
    return f"sqlite:///{_DEFAULT_DB_PATH}"


def _migration_engine_url() -> str:
    """Resolve the URL used by Alembic migrations.

    Identity separation (ADR-017/018): on PostgreSQL every migration runs
    under the dedicated migration identity named by
    ``STRIKENOVA_MIGRATION_DATABASE_URL``. Single-identity deployment is no
    longer supported for PostgreSQL: a missing or identical migration
    identity is refused by :func:`assert_guarded_migration_configuration`
    with SQLSTATE ``45004`` rather than silently reusing the runtime URL.
    SQLite keeps the historical single-process path.

    Delegates to :func:`resolve_migration_database_url` so the startup path
    and the standalone Alembic CLI resolve URLs identically.
    """
    return resolve_migration_database_url()


# ---------------------------------------------------------------------------
# ADR-017 migration lease / ADR-018 identity separation
# ---------------------------------------------------------------------------


def _runtime_url_from_settings() -> str | None:
    value = (settings.DATABASE_URL or "").strip()
    return normalize_database_url(value) if value else None


def _is_postgres_url(url: str) -> bool:
    return url.split(":", 1)[0].startswith(("postgres", "cockroachdb"))


def _sqlite_target_identity(url: str) -> tuple[str, object] | None:
    """Return a conservative target identity for a SQLite URL.

    Ordinary file paths are resolved to one absolute real path so
    ``sqlite:///./runtime.db`` and ``sqlite:///runtime.db`` name the same
    file. In-memory names, URI filenames and URLs with options are compared
    byte-for-byte because their meaning depends on options this helper does
    not resolve; matching paths alone must not accept a VFS override.
    """
    from sqlalchemy.engine import make_url

    normalized = normalize_database_url(url.strip())
    try:
        parsed = make_url(normalized)
    except Exception:  # noqa: BLE001 - callers treat an unknown target as different
        return None
    if parsed.get_backend_name() != "sqlite":
        return None
    database = parsed.database
    if (
        not database
        or database == ":memory:"
        or database.startswith("file:")
        or parsed.query
        or parsed.host
        or parsed.username
    ):
        return ("exact", normalized)
    return ("file", os.path.realpath(os.path.abspath(os.path.expanduser(database))))


@dataclass(frozen=True)
class _MigrationTarget:
    """One parsed PostgreSQL endpoint: role, host, port and database.

    Passwords are deliberately absent: they are not identity attributes, a
    different password is not a different identity, and no value of this
    dataclass may ever appear in a log or exception.
    """

    backend: str
    role: str
    host: str
    port: int
    database: str

    @property
    def endpoint(self) -> tuple[str, int]:
        return (self.host, self.port)


def _config_error(message: str):
    from app._migration_lease import LeaseError, SQLSTATE_CONFIG

    return LeaseError(SQLSTATE_CONFIG, message)


def _parse_migration_target(url: str, *, label: str) -> _MigrationTarget:
    """Parse a URL into a :class:`_MigrationTarget`, failing closed.

    A malformed, blank, partial or non-PostgreSQL URL is refused with SQLSTATE
    45004. The raised message names only the setting and the failing attribute:
    the URL itself (which may carry a password) is never embedded.
    """
    from sqlalchemy.engine import make_url

    value = (url or "").strip()
    if not value:
        raise _config_error(f"{label} is not configured")
    try:
        parsed = make_url(value)
    except Exception as exc:  # noqa: BLE001 - never echo the URL in the error
        raise _config_error(
            f"{label} is not a usable SQLAlchemy database URL ({type(exc).__name__})"
        ) from None

    backend = parsed.get_backend_name()
    if backend in ("postgres", "postgresql"):
        backend = "postgresql"
    if backend != "postgresql":
        # SQLite/CockroachDB and every other dialect are not alternative
        # PostgreSQL migration targets (ADR-018; CockroachDB is retired).
        raise _config_error(
            f"{label} targets the {backend!r} dialect; the ADR-017 lease and the "
            "ADR-018 identity separation are PostgreSQL-only"
        )

    role = (parsed.username or "").strip()
    if any(str(key).lower() in {"user", "username"} for key in parsed.query):
        raise _config_error(
            f"{label} contains a query-string login override; the authenticated role "
            "must be named only in the URL authority"
        )
    host = (parsed.host or "").strip().rstrip(".").lower()
    database = (parsed.database or "").strip()
    try:
        port = int(parsed.port or 5432)
    except (TypeError, ValueError):
        raise _config_error(f"{label} has a non-numeric port") from None

    if not host:
        raise _config_error(f"{label} does not name a PostgreSQL host")
    if not database:
        raise _config_error(f"{label} does not name a PostgreSQL database")
    if not role:
        raise _config_error(
            f"{label} does not name a PostgreSQL login; an anonymous or "
            "implicit identity cannot be proven distinct"
        )
    if not (0 < port <= 65535):
        raise _config_error(f"{label} has an out-of-range port")
    return _MigrationTarget(backend, role, host, port, database)


def _declared_endpoint_aliases() -> dict[str, set[str]]:
    """Parse ``STRIKENOVA_MIGRATION_TARGET_ALIASES`` into equivalence sets.

    The setting is a comma-separated list of explicit ``hostA=hostB`` pairs,
    e.g. a Neon pooled route and its direct route for the *same* endpoint. It
    is an explicit operator declaration, never an implicit suffix heuristic:
    without a declaration, different host strings are different targets.

    Each pair is validated (both hosts present, distinct, no empty entries)
    and malformed configuration fails closed with SQLSTATE 45004 rather than
    being ignored.
    """
    raw = (getattr(settings, "STRIKENOVA_MIGRATION_TARGET_ALIASES", "") or "").strip()
    groups: dict[str, set[str]] = {}
    if not raw:
        return groups

    parent: dict[str, str] = {}

    def find(host: str) -> str:
        parent.setdefault(host, host)
        while parent[host] != host:
            parent[host] = parent[parent[host]]
            host = parent[host]
        return host

    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if item.count("=") != 1:
            raise _config_error(
                "STRIKENOVA_MIGRATION_TARGET_ALIASES entries must be 'hostA=hostB' pairs"
            )
        left, right = (part.strip().rstrip(".").lower() for part in item.split("="))
        if not left or not right or left == right:
            raise _config_error(
                "STRIKENOVA_MIGRATION_TARGET_ALIASES must declare two distinct, "
                "non-empty hosts per entry"
            )
        if any(ch in left + right for ch in "*/ ") or not left or not right:
            raise _config_error(
                "STRIKENOVA_MIGRATION_TARGET_ALIASES must name literal hosts, "
                "not patterns or wildcards"
            )
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for host in parent:
        groups.setdefault(find(host), set()).add(host)
    return groups


def _same_endpoint(runtime: _MigrationTarget, migration: _MigrationTarget) -> bool:
    """Prove the two URLs address the same logical PostgreSQL endpoint.

    Identical ``host:port`` is accepted directly. A different host is accepted
    only when it is declared equivalent through
    ``STRIKENOVA_MIGRATION_TARGET_ALIASES``; the declaration is checked for a
    matching port, and the connection-time check in
    :func:`_verify_logical_target` then proves both routes reach one cluster.
    """
    if runtime.endpoint == migration.endpoint:
        return True
    for members in _declared_endpoint_aliases().values():
        if runtime.host in members and migration.host in members:
            return runtime.port == migration.port
    return False


def _configured_migration_role() -> str:
    """The configured dedicated migration identity (fail closed when unnamed)."""
    role = (getattr(settings, "STRIKENOVA_MIGRATOR_ROLE", "") or "").strip()
    if not role:
        raise _config_error(
            "STRIKENOVA_MIGRATOR_ROLE is not configured: the migration login "
            "cannot be proven to be the intended identity without a role name"
        )
    return role


def _configured_runtime_role() -> str:
    """The configured runtime identity (fail closed when missing or blank)."""
    value = getattr(settings, "STRIKENOVA_RUNTIME_ROLE", None)
    role = value.strip() if isinstance(value, str) else ""
    if not role:
        raise _config_error(
            "STRIKENOVA_RUNTIME_ROLE is not configured: the runtime login "
            "cannot be proven to be the intended identity without a role name"
        )
    return role


def _assert_configured_identities(
    runtime: _MigrationTarget, migration: _MigrationTarget
) -> None:
    """The URL logins must be exactly the identities the settings name.

    ADR-018 separates two *named* identities. "Differs from the runtime login"
    is a weaker contract: an unrelated login, a shared admin login or a
    superuser that merely differs from the runtime role satisfies separation
    while executing migrations as the wrong principal. The URLs are therefore
    bound to ``STRIKENOVA_MIGRATOR_ROLE`` and to ``STRIKENOVA_RUNTIME_ROLE``
    (both required on PostgreSQL) here, before an engine, a connection, a
    lease or any DDL exists.
    """
    migrator_role = _configured_migration_role()
    if migration.role != migrator_role:
        raise _config_error(
            "STRIKENOVA_MIGRATION_DATABASE_URL connects as "
            f"{migration.role!r}, not the configured migration identity "
            f"{migrator_role!r}"
        )
    runtime_role = _configured_runtime_role()
    if runtime.role != runtime_role:
        raise _config_error(
            f"DATABASE_URL connects as {runtime.role!r}, not the configured "
            f"runtime identity {runtime_role!r}"
        )


def assert_guarded_migration_configuration(
    runtime_url: str | None = None,
    migration_url: str | None = None,
) -> str:
    """Fail closed unless the migration login serves the runtime database.

    ADR-018 §8.1 requires two *distinct* identities for *one* logical
    database. The stored ``DATABASE_URL`` and ``STRIKENOVA_MIGRATION_DATABASE_URL``
    are therefore checked on four independent properties:

    1. both are PostgreSQL (SQLite/CockroachDB are never migration targets);
    2. the two logins differ — a different password for the same login is not
       separation;
    3. the database name is identical;
    4. the endpoint (``host:port``) is identical, or is declared equivalent in
       ``STRIKENOVA_MIGRATION_TARGET_ALIASES``;
    5. the migration login *is* ``STRIKENOVA_MIGRATOR_ROLE`` and the runtime
       login *is* ``STRIKENOVA_RUNTIME_ROLE`` (both required on PostgreSQL) — being
       different from each other is not the same as being the named identities.

    A URL that cannot be parsed into all attributes fails here, before an
    engine, a connection, a lease or any DDL exists. This proves what the
    configuration *asks for*; :func:`_assert_migration_session_identity` and
    the engine connection guard prove what the server actually authenticated.
    SQLite keeps its historical single-process, single-identity behaviour.
    """
    runtime_url = runtime_url or _runtime_url_from_settings()
    migration_url = migration_url or _migration_engine_url()

    if not runtime_url or not _is_postgres_url(runtime_url):
        if _is_postgres_url(migration_url or ""):
            raise _config_error(
                "STRIKENOVA_MIGRATION_DATABASE_URL is PostgreSQL while "
                "DATABASE_URL is not: a migration identity without a PostgreSQL "
                "runtime database has no proven target"
            )
        if migration_url:
            effective_runtime_url = runtime_url or f"sqlite:///{_DEFAULT_DB_PATH}"
            runtime_identity = _sqlite_target_identity(effective_runtime_url)
            migration_identity = _sqlite_target_identity(migration_url)
            if runtime_identity is None or migration_identity is None:
                same_target = normalize_database_url(
                    effective_runtime_url
                ) == normalize_database_url(migration_url)
            else:
                same_target = runtime_identity == migration_identity
            if not same_target:
                raise _config_error(
                    "STRIKENOVA_MIGRATION_DATABASE_URL addresses a different SQLite "
                    "target than the runtime database; SQLite keeps the single "
                    "runtime target"
                )
        return migration_url

    explicit = (
        getattr(settings, "STRIKENOVA_MIGRATION_DATABASE_URL", None) or ""
    ).strip()
    if not explicit:
        raise _config_error(
            "STRIKENOVA_MIGRATION_DATABASE_URL is required when DATABASE_URL is "
            "PostgreSQL: the runtime identity must never execute migrations"
        )

    runtime = _parse_migration_target(runtime_url, label="DATABASE_URL")
    migration = _parse_migration_target(
        normalize_database_url(explicit), label="STRIKENOVA_MIGRATION_DATABASE_URL"
    )
    # Validate any declared equivalence eagerly, even when the endpoints
    # already match: a malformed declaration is a configuration error, not
    # something to ignore until it happens to matter.
    _declared_endpoint_aliases()

    if migration.role == runtime.role:
        raise _config_error(
            "the migration and runtime URLs name the same PostgreSQL login "
            f"({migration.role!r}); a different password is not identity "
            "separation"
        )
    if migration.database != runtime.database:
        raise _config_error(
            "the migration and runtime URLs name different PostgreSQL databases "
            f"({migration.database!r} vs {runtime.database!r}); the migration "
            "login must serve the runtime database"
        )
    if not _same_endpoint(runtime, migration):
        raise _config_error(
            "the migration and runtime URLs address different PostgreSQL "
            f"endpoints (ports {migration.port} vs {runtime.port}); declare a "
            "proven equivalent route in STRIKENOVA_MIGRATION_TARGET_ALIASES "
            "rather than assuming one"
        )
    _assert_configured_identities(runtime, migration)
    return migration_url


#: SQLSTATEs that mean "this installation does not let this role read
#: ``pg_control_system()``": ``insufficient_privilege`` when the function's
#: PUBLIC EXECUTE has been revoked (the documented hardening) and
#: ``undefined_function`` when the server does not provide it at all. They are
#: the only conditions under which weaker identity evidence is acceptable.
_IDENTITY_FALLBACK_SQLSTATES = frozenset({"42501", "42883"})


def _cluster_system_identifier(conn) -> str | None:
    """Read the cluster's ``system_identifier`` when the role may execute it.

    ``pg_control_system()`` is created with the default function ACL
    (``=X/<owner>``, i.e. PUBLIC EXECUTE) on stock PostgreSQL 16, so an
    ordinary LOGIN role reads it without superuser. PostgreSQL documents that
    a hardened installation may revoke it; that refusal, and a server without
    the function, return ``None`` so the caller can fall back to the
    probabilistic fingerprint and say so.

    Every other failure — a lost connection, a timeout, a permissions error on
    another object, a malformed query — raises instead of returning ``None``.
    Treating an unexpected database error as "the function is unavailable"
    would silently downgrade deterministic identity evidence.
    """
    from sqlalchemy.exc import DBAPIError

    from app._migration_lease import sqlstate_of

    try:
        return conn.exec_driver_sql(
            "SELECT system_identifier::text FROM pg_control_system()"
        ).scalar()
    except DBAPIError as exc:
        state = sqlstate_of(exc)
        if state in _IDENTITY_FALLBACK_SQLSTATES:
            return None
        raise _config_error(
            "cannot read pg_control_system().system_identifier from one of the "
            f"connections (SQLSTATE {state or 'none'}); refusing to fall back to "
            "the probabilistic cluster fingerprint on an unexpected database error"
        ) from None


def _logical_target_signature(conn) -> tuple:
    """Read the server-side identity of the cluster/database a connection sees.

    ``system_identifier`` (when readable) is a 64-bit value generated by
    ``initdb``. It is stable across restarts, identical for two connections to
    one cluster, and different for any other cluster — deterministic identity
    evidence. ``current_database()``, the postmaster start time and the
    database OID stay in the tuple: they are what remains comparable when a
    provider has revoked ``pg_control_system()``.
    """
    row = conn.exec_driver_sql(
        "SELECT current_database(), pg_postmaster_start_time()::text, "
        "(SELECT oid FROM pg_database WHERE datname = current_database())"
    ).one()
    return (row[0], row[1], row[2], _cluster_system_identifier(conn))


def _verify_logical_target(migration_engine) -> None:
    """Prove, from the server, that both URLs reach one cluster and database.

    The static check compares what the URLs *say*. This check compares what the
    server *is*: two connections that report the same database name, the same
    postmaster start time and the same ``pg_database`` OID are served by one
    PostgreSQL cluster. It runs after the static check and before the engine is
    returned, so no caller can acquire the lease, run DDL or bootstrap on an
    unproven target.

    Errors raised here never include a URL: only the failing attribute and the
    observation are reported.
    """
    from sqlalchemy.pool import NullPool

    runtime_url = _runtime_url_from_settings()
    if not runtime_url or not _is_postgres_url(runtime_url):
        raise _config_error(
            "cannot prove the migration target: a PostgreSQL DATABASE_URL is "
            "required to compare the runtime and migration connections"
        )
    expected_database = _parse_migration_target(
        runtime_url, label="DATABASE_URL"
    ).database

    with migration_engine.connect() as conn:
        observed = _logical_target_signature(conn)
        conn.rollback()

    runtime_engine = create_engine(runtime_url, poolclass=NullPool, pool_pre_ping=True)
    _install_runtime_identity_guard(runtime_engine, runtime_url)
    try:
        with runtime_engine.connect() as conn:
            actual_login, actual_role = conn.exec_driver_sql(
                "SELECT session_user::text, current_user::text"
            ).one()
            expected_runtime_role = _runtime_expected_role(runtime_url)
            if actual_login != expected_runtime_role or actual_role != expected_runtime_role:
                raise _config_error(
                    "the runtime connection's authenticated login/current role does not "
                    "match STRIKENOVA_RUNTIME_ROLE"
                )
            runtime_observed = _logical_target_signature(conn)
            conn.rollback()
    finally:
        runtime_engine.dispose()

    import logging

    logger = logging.getLogger(__name__)

    if observed[0] != expected_database:
        raise _config_error(
            "the migration connection reports database "
            f"{observed[0]!r}, not the runtime database {expected_database!r}"
        )

    # Deterministic evidence first: two connections served by one cluster read
    # the same system_identifier, and any other cluster has a different one.
    if observed[3] is not None and runtime_observed[3] is not None:
        if observed[3] != runtime_observed[3]:
            raise _config_error(
                "the migration and runtime connections report different "
                "PostgreSQL cluster identifiers (pg_control_system()."
                "system_identifier differs); refusing to migrate a different "
                "cluster"
            )
    else:
        # PostgreSQL documents that pg_control_system() may be revoked in a
        # hardened installation. Say so instead of silently presenting the
        # weaker comparison as equivalent.
        logger.warning(
            "pg_control_system().system_identifier is not readable by %s; "
            "falling back to the probabilistic fingerprint (database name, "
            "postmaster start time, database OID)",
            "one of the migration/runtime roles",
        )

    if observed[:3] != runtime_observed[:3]:
        raise _config_error(
            "the migration and runtime connections do not belong to the same "
            "PostgreSQL cluster/database (database, postmaster start time or "
            "database OID differ); refusing to migrate a different target"
        )


#: Identity evidence read from every migration connection: the login the
#: server authenticated (``session_user``), the role the session currently runs
#: as (``current_user``, which ``SET ROLE`` and inherited memberships change),
#: and that login's role attributes. A URL login proves what the configuration
#: requests; only this proves what the connection actually is.
_MIGRATION_IDENTITY_SQL = (
    "SELECT session_user, current_user, r.rolcanlogin, r.rolsuper, "
    "r.rolcreaterole, r.rolcreatedb, r.rolbypassrls, r.rolreplication "
    "FROM pg_roles r WHERE r.rolname = session_user"
)

#: Role attributes a migration identity must never carry (ADR-018 §8.1).
_MIGRATION_FORBIDDEN_ATTRIBUTES: tuple[tuple[int, str], ...] = (
    (3, "SUPERUSER"),
    (4, "CREATEROLE"),
    (5, "CREATEDB"),
    (6, "BYPASSRLS"),
    (7, "REPLICATION"),
)


def _migration_identity_problems(observed, migrator_role: str, *, stage: str) -> list[str]:
    """Problems with one live connection's identity evidence (none == proven).

    ``observed`` is one :data:`_MIGRATION_IDENTITY_SQL` row: the server's
    ``session_user``/``current_user`` and the session login's role attributes.
    Topology B may elevate ``current_user`` to the NOLOGIN owner inside the
    approved DDL window, so callers check this outside that window; the
    session login itself must be the configured migrator at every point.
    """
    if observed is None:
        message = (
            f"{stage}: the connection's session login is not a role in pg_roles, "
            "so its identity cannot be proven"
        )
        return [message]
    session_user, current_user = observed[0], observed[1]
    problems: list[str] = []
    if session_user != migrator_role:
        problems.append(
            f"{stage}: the connection's session_user is {session_user!r}, not the "
            f"configured migration identity {migrator_role!r}"
        )
    if current_user != migrator_role:
        problems.append(
            f"{stage}: the connection is operating as current_user "
            f"{current_user!r}, not the configured migration identity "
            f"{migrator_role!r}"
        )
    if not observed[2]:
        problems.append(
            f"{stage}: the migration identity {migrator_role!r} is not a LOGIN role"
        )
    for index, name in _MIGRATION_FORBIDDEN_ATTRIBUTES:
        if observed[index]:
            problems.append(
                f"{stage}: the migration identity {migrator_role!r} has {name}"
            )
    return problems


def _assert_migration_session_identity(conn, *, stage: str) -> None:
    """Fail closed unless this live connection is the configured migrator.

    Called before the lease is acquired (via the engine guard), after
    ``RESET ROLE`` and before the §8.3 verification, and before the startup
    backfill writes. It never repairs or connects elsewhere: it reads the
    server's own view of the session and refuses with SQLSTATE ``45004``.
    """
    observed = conn.exec_driver_sql(_MIGRATION_IDENTITY_SQL).one_or_none()
    problems = _migration_identity_problems(
        observed, _configured_migration_role(), stage=stage
    )
    if problems:
        raise _config_error("; ".join(problems))


def _install_migration_identity_guard(engine_) -> None:
    """Verify every DBAPI connection the migration engine opens.

    Sampling one connection would let a different pooled connection run the
    lease, the DDL or a backfill transaction under another identity. The
    listener is registered before the engine's first connection and raises
    SQLSTATE ``45004`` while the connection is still being created, so a
    wrong identity can never execute a statement on the migration path.
    """
    migrator_role = _configured_migration_role()

    @event.listens_for(engine_, "connect")
    def _verify_connected_identity(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(_MIGRATION_IDENTITY_SQL)
            observed = cursor.fetchone()
        finally:
            cursor.close()
            dbapi_connection.rollback()
        problems = _migration_identity_problems(
            observed,
            migrator_role,
            stage="the migration engine's new connection",
        )
        if problems:
            raise _config_error("; ".join(problems))


def _migration_engine():
    """Build, verify and return the engine for the dedicated migration identity."""
    url = assert_guarded_migration_configuration()
    engine_ = create_engine(
        url,
        poolclass=None,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=2,
        pool_timeout=30,
    )
    try:
        if not url.startswith("sqlite"):
            _install_migration_identity_guard(engine_)
            _verify_logical_target(engine_)
    except BaseException:
        engine_.dispose()
        raise
    return engine_


def _quote_role(role: str) -> str:
    return '"' + role.replace('"', '""') + '"'


def _set_owner_role(conn) -> None:
    """ADR §8.3 Topology B: explicit owner-role window around Alembic DDL."""
    owner_role = (getattr(settings, "STRIKENOVA_OWNER_ROLE", "") or "").strip()
    if not owner_role:
        return
    conn.exec_driver_sql(f"SET ROLE {_quote_role(owner_role)}")
    current = conn.exec_driver_sql("SELECT current_user").scalar()
    if current != owner_role:
        from app._migration_lease import LeaseError, SQLSTATE_CONFIG

        raise LeaseError(
            SQLSTATE_CONFIG,
            f"SET ROLE {owner_role!r} did not take effect (current_user={current!r})",
        )


def _reset_owner_role(conn) -> None:
    owner_role = (getattr(settings, "STRIKENOVA_OWNER_ROLE", "") or "").strip()
    if not owner_role:
        return
    conn.exec_driver_sql("RESET ROLE")
    current = conn.exec_driver_sql("SELECT current_user").scalar()
    migrator_role = settings.STRIKENOVA_MIGRATOR_ROLE
    if current != migrator_role:
        from app._migration_lease import LeaseError, SQLSTATE_CONFIG

        raise LeaseError(
            SQLSTATE_CONFIG,
            f"RESET ROLE did not restore the migration identity "
            f"(current_user={current!r}, expected {migrator_role!r})",
        )


#: ADR §8.3 Topology A: the ordinary privileges the migration identity must
#: NOT keep on the application objects the startup backfill touches, once the
#: Alembic chain has created them. The migrator owns those objects, and
#: PostgreSQL 16 lets an owner revoke its own ordinary privileges — the
#: revoke is effective and a later INSERT/UPDATE/DELETE fails ``42501`` even
#: for the owner. Ownership still permits ``ALTER``/``DROP``: those are
#: inherent ownership powers, not ordinary privileges, and no revoke can
#: remove them (ADR §8.4 and D-2 therefore govern who owns the tables).
_TOPOLOGY_A_RESTRICTED_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("positions", ("INSERT", "UPDATE", "DELETE", "TRUNCATE")),
    ("paper_orders", ("INSERT", "UPDATE", "DELETE", "TRUNCATE")),
    ("strategy_leg_exposures", ("UPDATE", "DELETE", "TRUNCATE")),
)

#: ADR §8.3 Topology A: tables whose ``id`` sequence is restricted to
#: ``USAGE`` only (``REVOKE ALL`` then ``GRANT USAGE``), so ``nextval`` works
#: for ``INSERT … RETURNING id`` while ``SELECT`` on the sequence does not.
_TOPOLOGY_A_RESTRICTED_SEQUENCES: tuple[str, ...] = ("strategy_leg_exposures",)


def apply_migrator_privilege_restrictions(conn) -> int:
    """Apply the ADR §8.3 Topology A restrictions to the migration identity.

    Called inside the protected DDL transaction, after Alembic has created (or
    re-created) the application objects and before the protected backfill, so
    the restriction is committed together with the schema and is re-applied by
    every later ``upgrade head`` instead of silently disappearing. Topology B
    does not use this path: its objects are owned by the separate owner role
    and its privileges come from the §8.3 grants.

    Returns the number of objects whose privileges were restricted. Only
    ordinary table/sequence privileges are revoked (see
    ``_TOPOLOGY_A_RESTRICTED_TABLES``), together with ``REFERENCES`` and
    ``TRIGGER``: the migrator keeps its inherent
    ownership powers to ``ALTER``/``DROP`` those objects, and it could grant
    the privileges back to itself — these revokes bound accident, not intent.
    """
    owner_role = (getattr(settings, "STRIKENOVA_OWNER_ROLE", "") or "").strip()
    if owner_role:
        return 0
    migrator_role = (settings.STRIKENOVA_MIGRATOR_ROLE or "").strip()
    if not migrator_role:
        return 0
    migrator = _quote_role(migrator_role)
    restricted = 0
    for table, privileges in _TOPOLOGY_A_RESTRICTED_TABLES:
        relation = f"public.{_quote_role(table)}"
        if conn.exec_driver_sql(f"SELECT to_regclass('{relation}')").scalar() is None:
            continue
        conn.exec_driver_sql(
            f"REVOKE {', '.join(privileges)} ON TABLE {relation} FROM {migrator}"
        )
        # REFERENCES and TRIGGER are not in the §8.3 matrix either: the first
        # lets the backfill identity point a foreign key at the table, the
        # second lets it attach a trigger. The verifier examines both, so the
        # restriction must cover them as well.
        conn.exec_driver_sql(
            f"REVOKE REFERENCES, TRIGGER ON TABLE {relation} FROM {migrator}"
        )
        restricted += 1
    for table in _TOPOLOGY_A_RESTRICTED_SEQUENCES:
        sequence = conn.exec_driver_sql(
            f"SELECT pg_get_serial_sequence('public.{table}', 'id')"
        ).scalar()
        if not sequence:
            continue
        conn.exec_driver_sql(f"REVOKE ALL ON SEQUENCE {sequence} FROM {migrator}")
        conn.exec_driver_sql(f"GRANT USAGE ON SEQUENCE {sequence} TO {migrator}")
        restricted += 1
    return restricted


def apply_migrator_backfill_grants(conn) -> int:
    """ADR §8.3 Topology B: install the migrator's four application grants.

    Runs inside the verified ``SET ROLE`` owner window, because only the owner
    may grant on its own objects. ``GRANT`` is idempotent, so every later
    ``upgrade head`` converges on the same matrix instead of relying on
    out-of-band provisioning. In Topology A this is a no-op (returns 0): the
    migrator already owns the objects and the §8.3 revokes bound them.

    Returns the number of statements executed. This is the migration writing
    the intended privileges, not a verifier repairing a bad installation.
    """
    owner_role = (getattr(settings, "STRIKENOVA_OWNER_ROLE", "") or "").strip()
    migrator_role = (settings.STRIKENOVA_MIGRATOR_ROLE or "").strip()
    if not owner_role or not migrator_role:
        return 0
    current = conn.exec_driver_sql("SELECT current_user").scalar()
    if current != owner_role:
        from app._migration_lease import LeaseError, SQLSTATE_CONFIG

        raise LeaseError(
            SQLSTATE_CONFIG,
            f"the §8.3 Topology B grants require the owner window "
            f"(current_user={current!r}, expected {owner_role!r})",
        )
    migrator = _quote_role(migrator_role)
    statements = (
        f"GRANT SELECT ON TABLE public.\"positions\" TO {migrator}",
        f"GRANT SELECT ON TABLE public.\"paper_orders\" TO {migrator}",
        f"GRANT SELECT, INSERT ON TABLE public.\"strategy_leg_exposures\" TO {migrator}",
        f"GRANT USAGE ON SEQUENCE public.\"strategy_leg_exposures_id_seq\" TO {migrator}",
    )
    for statement in statements:
        conn.exec_driver_sql(statement)
    return len(statements)


def _verify_application_privileges(conn) -> None:
    """Run the read-only ADR §8.3 application privilege verifier."""
    from app._migration_lease import verify_application_privileges

    # Topology B's owner window must already be closed here: the DDL run calls
    # this after RESET ROLE, and the backfill run calls it before its first
    # write. Proving the session and current role again is what shows the
    # elevation did not outlive the window and that the verification (and the
    # backfill that follows it) executes as the configured migrator.
    _assert_migration_session_identity(
        conn, stage="before the §8.3 application privilege verification"
    )
    verify_application_privileges(
        conn,
        migrator_role=settings.STRIKENOVA_MIGRATOR_ROLE,
        runtime_role=_configured_runtime_role(),
        owner_role=(getattr(settings, "STRIKENOVA_OWNER_ROLE", "") or "").strip() or None,
    )


def _run_guarded_migrations(
    alembic_cfg,
    command,
    logger,
    post_migration_callback: Callable[["MigrationWork"], None] | None = None,
) -> None:
    """Run Alembic DDL inside the ADR-017 lease transaction (ADR §7.1, §13).

    The lease row lock, the advisory guard and the DDL share one physical
    connection and one transaction. ``enter`` is the first statement of that
    transaction and again the last statement before ``COMMIT``.
    """
    from app._migration_lease import LeaseError, MigrationLease, preflight

    migration_engine = _migration_engine()
    lease = MigrationLease(migration_engine)
    preflight(migration_engine)
    lease.acquire()
    primary: BaseException | None = None
    try:
        with migration_engine.connect() as conn:
            # Session-level bounded lock wait, before the transaction begins.
            conn.exec_driver_sql(
                f"SET lock_timeout = '{settings.MIGRATION_LEASE_LOCK_TIMEOUT_MS}ms'"
            )
            conn.commit()
            with conn.begin():
                lease.enter(conn)  # FIRST statement of the protected transaction
                alembic_cfg.attributes["connection"] = conn
                alembic_cfg.attributes["lease_guard"] = lease
                _set_owner_role(conn)
                command.upgrade(alembic_cfg, "head")
                # Only reached on success: an exception rolls the whole
                # transaction back, so the elevation cannot outlive it.
                # Topology B installs the migrator's four §8.3 grants while
                # the owner window is still open (only the owner may grant).
                granted = apply_migrator_backfill_grants(conn)
                if granted:
                    logger.info(
                        "ADR §8.3 Topology B: installed %d migrator grant(s)",
                        granted,
                    )
                _reset_owner_role(conn)
                # ADR §8.3 Topology A: bound the migration identity's ordinary
                # privileges before the backfill runs, in the same transaction
                # as the DDL and on every upgrade (never just the first one).
                restricted = apply_migrator_privilege_restrictions(conn)
                if restricted:
                    logger.info(
                        "ADR §8.3 Topology A: restricted %d application object(s) "
                        "for the migration identity",
                        restricted,
                    )
                # The privilege topology is ENFORCED, not merely tested: the
                # effective matrix is read back from the catalogs after the
                # DDL and the topology step, inside the same transaction, and
                # before the protected transaction may commit or the backfill
                # may start. A mismatch aborts the whole migration.
                _verify_application_privileges(conn)
                lease.enter(conn)  # refresh immediately before COMMIT
        logger.info("Alembic migrations applied successfully under the lease")

        if post_migration_callback is not None:
            post_migration_callback(MigrationWork(engine=migration_engine, lease=lease))
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            lease.release()
        except (LeaseError, SQLAlchemyError):  # cleanup must never mask the migration cause
            logger.exception(
                "migration lease cleanup failed (fingerprint=%s)", lease.fingerprint
            )
            if primary is None:
                raise
        finally:
            migration_engine.dispose()


def _run_alembic_migrations(
    post_migration_callback: Callable[["MigrationWork"], None] | None = None,
) -> None:
    """Run Alembic migrations against the migration identity.

    On SQLite the historical single-process path is preserved. On PostgreSQL
    the ADR-017 lease guards the DDL transaction and the post-migration
    backfill (``post_migration_callback``), and the runtime identity never
    executes DDL.
    """
    import logging
    from alembic.config import Config
    from alembic import command

    logger = logging.getLogger(__name__)
    alembic_cfg = Config("alembic.ini")
    migration_url = assert_guarded_migration_configuration()
    # ConfigParser treats raw percent signs as interpolation tokens; escape them
    # so URL-encoded credentials survive unchanged in Alembic configuration.
    alembic_cfg.set_main_option("sqlalchemy.url", migration_url.replace("%", "%%"))

    if migration_url.startswith("sqlite"):
        # Single-process by construction: no distributed lease is needed.
        logger.info("SQLite target: migration lease skipped (single-process)")
        alembic_cfg.attributes["connectable"] = engine
        command.upgrade(alembic_cfg, "head")
        logger.info("Alembic migrations applied successfully")
        if post_migration_callback is not None:
            post_migration_callback(MigrationWork(engine=engine, lease=None))
        return

    if migration_url.split(":", 1)[0].startswith("cockroachdb"):
        from app._migration_lease import LeaseError, SQLSTATE_CONFIG

        raise LeaseError(
            SQLSTATE_CONFIG,
            "CockroachDB is retired (ADR-019); the ADR-017 lease is "
            "PostgreSQL-only and no unleased CockroachDB migration path exists",
        )

    _run_guarded_migrations(alembic_cfg, command, logger, post_migration_callback)


@dataclass
class MigrationWork:
    """Context handed to post-migration work (the startup exposure backfill)."""

    engine: object
    lease: object | None


def run_startup_backfill(work: MigrationWork) -> None:
    """Run the exposure backfill as the migration identity (ADR §7.2–§7.3).

    SQLite keeps one session and one implicit transaction. PostgreSQL
    enumerates users in a short committed transaction, then processes one
    user per protected transaction whose FIRST statement is ``enter`` and
    whose last statement before ``COMMIT`` is a second ``enter``.
    """
    import logging

    from sqlalchemy.orm import Session

    from app.services.leg_exposure import backfill_all_exposures, backfill_exposures

    logger = logging.getLogger(__name__)
    if work.lease is None:
        session = sessionmaker(bind=work.engine)()
        try:
            backfill_all_exposures(session)
        finally:
            session.close()
        return

    with work.engine.connect() as conn:
        # Fail closed before the first backfill write: the effective matrix is
        # re-read from the catalogs, never assumed from the DDL transaction.
        _verify_application_privileges(conn)
        conn.rollback()
        user_ids = [
            row[0]
            for row in conn.execute(
                text("SELECT DISTINCT user_id FROM positions ORDER BY user_id")
            )
        ]
        # Enumeration is its own short transaction (ADR §7.2).
        conn.commit()

    logger.info("startup backfill: %d user(s) to process", len(user_ids))
    statement_timeout_ms = settings.MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS
    for user_id in user_ids:
        with work.engine.connect() as conn:
            with conn.begin():
                work.lease.enter(conn)  # FIRST statement of the user transaction
                conn.exec_driver_sql(
                    f"SET LOCAL statement_timeout = {int(statement_timeout_ms)}"
                )
                session = Session(
                    bind=conn,
                    autoflush=False,
                    expire_on_commit=False,
                    join_transaction_mode="create_savepoint",
                )
                try:
                    backfill_exposures(session, user_id)
                    session.commit()  # release the savepoint, not the outer tx
                except BaseException:
                    session.rollback()
                    raise
                finally:
                    session.close()
                work.lease.enter(conn)  # MANDATORY pre-commit refresh


# ---------------------------------------------------------------------------
# DATABASE SCHEMA ARCHITECTURE (Phase 10.1B — final)
# ---------------------------------------------------------------------------
#
# Alembic is the SOLE authoritative schema management mechanism.
#
# Startup sequence:
#   1. Alembic upgrade head       — versioned, authoritative schema DDL
#   2. Data backfill (idempotent) — strategy-leg attribution backfill
#   3. Composite indexes         — SQLite-only pipeline query indexes
#
# Removed in Phase 10.1B:
#   - Base.metadata.create_all() — no longer in production startup
#   - ensure_column()            — all 15 legacy columns are in baseline
#   - _existing_columns()        — no longer needed
#
# CLI tools (candle_backfill, run_backfill, run_daily, etc.) may still
# call Base.metadata.create_all() for their own database setup — those
# are separate from the web application startup path.
#
# greeks_checkpoint remains CLI-owned raw SQL, intentionally outside
# Base.metadata and the Alembic baseline.
# ---------------------------------------------------------------------------


def init_db():
    """Initialize database on application startup.

    Alembic owns the authoritative schema. This function:
      1. Runs ``alembic upgrade head`` (schema DDL)
      2. Runs idempotent data backfills
      3. Creates composite indexes (SQLite only)

    Called ONCE from the FastAPI lifespan handler. Never called during
    request processing.
    """
    from app import models  # noqa: F401  # pylint: disable=unused-import


    # Conservative one-time backfill for pre-existing, provably unambiguous
    # executions. Rows already present are never duplicated. On PostgreSQL it
    # runs as the migration identity inside the ADR-017 lease, one protected
    # transaction per user (ADR §7.2–§7.3); on SQLite it runs as before.
    _run_alembic_migrations(post_migration_callback=run_startup_backfill)

    # These indexes are intentionally SQLite-only and are not part of the
    # cross-dialect Alembic schema.
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for stmt in [
                "CREATE INDEX IF NOT EXISTS ix_ingestion_log_operation_status ON ingestion_log (operation, status)",
                "CREATE INDEX IF NOT EXISTS ix_ingestion_log_completed_at ON ingestion_log (completed_at)",
                "CREATE INDEX IF NOT EXISTS ix_data_completeness_status ON data_completeness (status)",
                "CREATE INDEX IF NOT EXISTS ix_ingestion_checkpoint_status ON ingestion_checkpoint (pipeline, status)",
            ]:
                conn.execute(text(stmt))


# ---------------------------------------------------------------------------
# Database health check (Phase 7.21)
# ---------------------------------------------------------------------------

# Tables that should exist in the historical-data schema.
_HISTORICAL_TABLES = [
    "nifty_candles",
    "contract_specs",
    "option_candles",
    "option_greeks",
]


def check_database_health() -> dict:
    """Return a diagnostic snapshot of the production database.

    Designed to be called before any backfill to confirm the database
    is accessible, correctly located, and has the expected schema.

    Returns
    -------
    dict
        A machine-readable health report with path, size, row counts,
        and accessibility status.
    """
    from sqlalchemy import inspect as sa_inspect, func, select

    db_path = get_database_path()
    report: dict = {
        "database_path": db_path,
        "file_exists": False,
        "file_size_bytes": 0,
        "accessible": False,
        "tables_present": [],
        "tables_missing": [],
        "row_counts": {},
        "oldest_record": None,
        "newest_record": None,
    }

    # File check
    if os.path.isfile(db_path):
        report["file_exists"] = True
        report["file_size_bytes"] = os.path.getsize(db_path)

    # Schema check
    try:
        insp = sa_inspect(engine)
        existing_tables = set(insp.get_table_names())
        report["tables_present"] = sorted(
            t for t in _HISTORICAL_TABLES if t in existing_tables
        )
        report["tables_missing"] = sorted(
            t for t in _HISTORICAL_TABLES if t not in existing_tables
        )
    except SQLAlchemyError as e:
        report["schema_error"] = str(e)
        return report

    # Row counts and date range
    db = SessionLocal()
    try:
        from app.models import NiftyCandle, ContractSpec, OptionCandle, OptionGreeks

        for label, model in [
            ("nifty_candles", NiftyCandle),
            ("contract_specs", ContractSpec),
            ("option_candles", OptionCandle),
            ("option_greeks", OptionGreeks),
        ]:
            count = db.scalar(select(func.count(model.id))) or 0
            report["row_counts"][label] = count

        # Date range from nifty_candles (if any data)
        nifty_oldest = db.scalar(
            select(NiftyCandle.open_time).order_by(NiftyCandle.open_time.asc()).limit(1)
        )
        nifty_newest = db.scalar(
            select(NiftyCandle.open_time).order_by(NiftyCandle.open_time.desc()).limit(1)
        )
        if nifty_oldest:
            report["oldest_record"] = str(nifty_oldest)
        if nifty_newest:
            report["newest_record"] = str(nifty_newest)

        report["accessible"] = True
    except SQLAlchemyError as e:
        report["access_error"] = str(e)
    finally:
        db.close()

    return report
