"""Disposable PostgreSQL 16.16 provisioning for the ADR-017/018 tests.

The tests only run when ``ISSUE145_PG_ADMIN_URL`` points at a disposable
PostgreSQL 16.16 server whose admin role can CREATE ROLE/DATABASE (the GitHub
Actions service container, or a local scratch cluster). No production,
staging, Neon or provider credential is ever read or used.

Every database gets its own uniquely named owner / migrator / application
roles so a run can never collide with another run on the same server.
"""

from __future__ import annotations

import ipaddress
import os
import pathlib
import secrets
import subprocess
import sys
import textwrap
from collections import Counter
from urllib.parse import quote, unquote

import psycopg
from psycopg import sql

ADMIN_ENV = "ISSUE145_PG_ADMIN_URL"
REQUIRED_SERVER_VERSION_NUM = 160016  # PostgreSQL 16.16 exactly
BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]

#: Topology B (ADR §8.3): a separate NOLOGIN owner role owns application
#: objects; the migrator reaches it only through an explicit SET ROLE window.
TOPOLOGY_B = "B"
#: Topology A (ADR §8.3): no separate owner role exists; the migration
#: identity itself creates and owns application objects.
TOPOLOGY_A = "A"
TOPOLOGIES = (TOPOLOGY_A, TOPOLOGY_B)

#: Query parameters that name the login or the database. The disposable
#: fixture replaces the effective values, so a query-form copy is resolved into
#: the value that actually takes effect instead of being dropped blindly.
_CREDENTIAL_QUERY_KEYS = ("user", "password")
_DATABASE_QUERY_KEYS = ("dbname", "database")
_REPLACED_QUERY_KEYS = frozenset(_CREDENTIAL_QUERY_KEYS + _DATABASE_QUERY_KEYS)

#: Endpoint or credential representations this fixture cannot rewrite safely.
#: A ``service``/``servicefile`` can redirect the connection to another endpoint
#: and a ``passfile`` can supply a different password, so a URL carrying one is
#: refused *before* any role or database is created rather than derived.
_UNSUPPORTED_ENDPOINT_KEYS = frozenset({"service", "servicefile", "passfile"})

#: Query parameters that name the endpoint. The application's guarded migration
#: parser refuses them (``app.db._FORBIDDEN_CONNECTION_QUERY_KEYS``), so this
#: fixture refuses them *before* provisioning instead of deriving environment
#: URLs that its own parser would reject only at migration time.
_QUERY_ENDPOINT_KEYS = frozenset({"host", "hostaddr", "port"})

#: The only URI schemes libpq itself understands. ``psycopg.connect`` receives
#: this fixture's URL verbatim, so a SQLAlchemy-only driver suffix such as
#: ``postgresql+psycopg://`` is not accepted here either.
_URL_SCHEMES = frozenset({"postgres", "postgresql"})


def _query_pairs(url: str) -> list[tuple[str, str]]:
    """Return the decoded ``key=value`` query pairs of a SQLAlchemy URL.

    ``make_url(url).query`` collapses repeated keys and decodes a ``+`` as a
    space, neither of which libpq does, so ambiguity and effective values
    cannot be read from it: the raw query string is inspected here instead.
    Keys are returned as written; callers comparing against libpq parameter
    names lower-case them.
    """
    _scheme, separator, rest = url.partition("://")
    if not separator or "?" not in rest:
        return []
    pairs = []
    for part in rest.split("?", 1)[1].split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        pairs.append((unquote(key), unquote(value)))
    return pairs


def _encode(value: str) -> str:
    """Percent-encode one URI component exactly as libpq decodes it.

    libpq percent-decodes both the authority and the query of a
    ``postgresql://`` URI and treats ``+`` literally in both. Encoding every
    reserved character (and a space as ``%20``) therefore round-trips the
    value; the ``+``-for-space form SQLAlchemy's own URL renderer emits for
    query values would silently change what libpq reads (``options=-c+...``
    or ``application_name=my+app``).
    """
    return quote(value, safe="")


def _is_ipv6_literal(host: str) -> bool:
    """True only when ``host`` parses as an IPv6 address (zone id allowed).

    ``make_url`` leaves the authority host percent-encoded, so a scoped
    address arrives as ``fe80::1%25eth0``. The ``%25`` is normalised to the
    ``%`` form only for the parse; the original spelling is what is rendered,
    so libpq still decodes it exactly once.
    """
    try:
        ipaddress.IPv6Address(host.replace("%25", "%", 1))
    except ValueError:
        return False
    return True


def _render_url(parsed, *, database, user, password, pairs) -> str:
    """Render a derived ``postgresql://``-style URL from the values libpq receives.

    The scheme is whatever the admin URL used: ``make_url`` keeps ``postgres``
    and ``postgresql`` distinct in ``drivername``, both are accepted by
    :func:`_require_url_form`, and libpq accepts both in a connection URI, so
    the derived URL keeps the caller's scheme rather than normalising it.

    Every component is written from an already-decoded value, so the effective
    conninfo of the result matches the effective conninfo of the original for
    everything the rewrite does not deliberately replace (SSL mode, timeout,
    ``options``, application name, ...).

    The host is the one component written verbatim, because SQLAlchemy keeps it
    the way the URI spelled it: ``make_url`` returns the authority's host
    **without** percent-decoding it (``[fe80::1%25eth0]`` -> ``fe80::1%25eth0``,
    ``db%2Eexample`` -> ``db%2Eexample``), and libpq decodes it once when the
    derived URI is parsed. Re-encoding it here would therefore double-encode:
    libpq would receive the zone identifier as ``fe80::1%25eth0`` instead of
    ``fe80::1%eth0`` and the derived URL would name a different host than the
    admin URL. ``test_ipv6_host_with_a_zone_identifier_round_trips`` locks the
    round trip through libpq's own parser.
    """
    url = f"{parsed.drivername}://"
    if user is not None or password is not None:
        url += "" if user is None else _encode(user)
        if password is not None:
            url += ":" + _encode(password)
        url += "@"
    if parsed.host is not None:
        host = parsed.host
        # Bracket only a real IPv6 literal. A bare ":" test treated any
        # colon-containing value as IPv6 (and a colon cannot occur in a DNS
        # name or IPv4 address anyway); parsing is the reliable discriminator
        # and it accepts a scoped address.
        url += f"[{host}]" if _is_ipv6_literal(host) else host
        if parsed.port is not None:
            url += f":{parsed.port}"
    if database is not None:
        url += "/" + _encode(database)
    if pairs:
        url += "?" + "&".join(f"{_encode(key)}={_encode(value)}" for key, value in pairs)
    return url


def _require_url_form(url: str) -> None:
    """Refuse any libpq conninfo that is not a plain ``postgresql://`` URI.

    libpq also accepts keyword/value conninfo (``host=... service=...``),
    which this fixture cannot rewrite with the same guarantees as a URL: its
    keys are not a query string, so the checks below cannot see them, and a
    ``service``/``servicefile``/``passfile`` key inside it would be applied by
    libpq as soon as a connection opens. Only the *form* is reported; no value
    from the string is ever echoed.
    """
    scheme, separator, _rest = url.partition("://")
    if separator and scheme.lower() in _URL_SCHEMES:
        return
    raise ValueError(
        "the disposable PostgreSQL admin URL must be a postgresql:// URI; "
        "keyword/value conninfo strings and other schemes are not supported"
    )


def _reject_unsupported_endpoint_parameters(url: str) -> None:
    """Refuse endpoint/credential indirection before anything connects.

    ``service``/``servicefile`` can redirect the connection to another
    endpoint and ``passfile`` can supply a different password, so this fixture
    cannot rewrite the URL safely. A query-form ``host``/``hostaddr``/``port``
    is refused for a different but equally load-bearing reason: the
    application's guarded parser refuses those keys, so a derived role URL that
    carried one would provision a database and be rejected afterwards. The
    endpoint must be in the URL authority. Validation reads the raw query
    string, so it neither depends on parser normalization nor can it be
    skipped, and the error names only parameters: no value or credential is
    ever echoed.
    """
    keys = {key.lower() for key, _value in _query_pairs(url)}
    unsupported = sorted(keys & _UNSUPPORTED_ENDPOINT_KEYS)
    if unsupported:
        raise ValueError(
            "the disposable PostgreSQL admin URL uses unsupported connection "
            f"parameter(s) {unsupported}; use an explicit host/port instead"
        )
    query_endpoint = sorted(keys & _QUERY_ENDPOINT_KEYS)
    if query_endpoint:
        raise ValueError(
            "the disposable PostgreSQL admin URL names its endpoint with "
            f"query parameter(s) {query_endpoint}; the guarded migration parser "
            "refuses those, so put the endpoint in the URL authority "
            "(host:port) instead"
        )


def _reject_ambiguous_target_parameters(url: str) -> None:
    """Refuse repeated or conflicting login/database query parameters.

    ``make_url(url).query`` collapses a repeated key into a tuple while libpq
    applies the last value, so the effective database or login of such a URL
    cannot be established from its text. The raw query string is inspected
    instead, which is what lets this run before anything connects: the same
    check inside :func:`_derived_url` only runs once the caller asks for a
    derived URL, which is after provisioning DDL has already happened.

    The database keys are compared through :func:`_query_pairs` rather than
    ``make_url(...).query`` because the two disagree on ``+``: SQLAlchemy's
    query parser treats it as a space (``urllib.parse.parse_qsl`` form
    encoding), while libpq — the component that actually connects — keeps it
    literal. ``?dbname=a+b&database=a%20b`` is therefore one value to
    SQLAlchemy and two different databases to libpq, and only the raw pairs
    show that. :func:`_query_pairs` percent-decodes without touching ``+``,
    the same way libpq does, so an equivalent duplicate (``a%20b`` against
    ``a b``) is still accepted.
    """
    counts = Counter(key.lower() for key, _value in _query_pairs(url))
    # ``.get(key, 0)`` is explicit: a key absent from the URL has count zero.
    # ``Counter.__missing__`` would return the same value, but the intent must
    # not depend on that implicit behaviour if ``counts`` ever changes type.
    repeated = sorted(
        key for key in _REPLACED_QUERY_KEYS if counts.get(key, 0) > 1
    )
    if repeated:
        raise ValueError(
            "the disposable PostgreSQL admin URL repeats "
            f"{repeated} in its query string; the effective value cannot be "
            "established safely"
        )
    named_databases = {
        key.lower(): value
        for key, value in _query_pairs(url)
        if key.lower() in _DATABASE_QUERY_KEYS
    }
    if len(set(named_databases.values())) > 1:
        raise ValueError(
            "the disposable PostgreSQL admin URL names the database twice "
            f"({sorted(named_databases)}) with different values; refusing to guess"
        )


def _validate_admin_url(url: str) -> None:
    """Every static check this fixture makes before it touches a server.

    :func:`provision` calls this before the version probe and
    :func:`_derived_url` calls it before deriving anything, so no provisioning
    entry point can reach a connection (or run DDL) with a URL another entry
    point would refuse.
    """
    _require_url_form(url)
    _require_authority_host(url)
    _reject_unsupported_endpoint_parameters(url)
    _reject_ambiguous_target_parameters(url)
    _reject_ambient_endpoint_overrides()


def _reject_ambient_endpoint_overrides() -> None:
    """Refuse libpq environment overrides that reroute the connection.

    ``PGHOSTADDR`` overrides the host the URL names, so a validated scratch
    URL could still connect to a different cluster (and then run provisioning
    DDL there). The check runs before ANY connection attempt and never echoes
    the value or the DSN.
    """
    if os.environ.get("PGHOSTADDR"):
        raise ValueError(
            "PGHOSTADDR is set in the environment: libpq would override the "
            "disposable PostgreSQL URL's host. Unset it before running these "
            "tests"
        )


def _require_authority_host(url: str) -> None:
    """Require an explicit host in the authority before any server contact.

    A hostless URL (``postgresql:///postgres``, with or without query-only
    credentials) connects over libpq's default Unix socket to whatever server
    happens to answer there. Every derived URL inherits this host, so refusing
    it here — before the version probe, before provisioning DDL — is the only
    point where the whole fixture can guarantee it never creates roles and
    databases on a server the configured URL did not name.
    """
    from sqlalchemy.engine import make_url

    host = make_url(url).host
    if not host:
        raise ValueError(
            "the disposable PostgreSQL admin URL must name a host in its "
            "authority: a hostless URL would connect over libpq's default "
            "socket to an unspecified server"
        )
    if "," in host:
        # A comma-separated failover list would connect to the first host that
        # answers while the derived URLs keep the list, which the guarded
        # migration parser rejects afterwards. Refuse before any DDL.
        raise ValueError(
            "the disposable PostgreSQL admin URL must name exactly one host; "
            "multi-host failover lists are not supported"
        )


def _effective_login(parsed, query: dict[str, str]) -> tuple[str | None, str | None]:
    """The administrator login libpq will actually use for this URL.

    psycopg hands the URL to libpq, which merges URI query parameters after
    the authority components, so a query-form ``user``/``password`` overrides
    the ``user:password@host`` form (verified against the pinned psycopg).
    Reading only the authority would silently discard credentials the original
    admin URL really used.
    """
    return (
        query.get("user", parsed.username),
        query.get("password", parsed.password),
    )


class Provisioned:
    def __init__(self, admin_url: str, prefix: str, topology: str = TOPOLOGY_B):
        if topology not in TOPOLOGIES:
            raise ValueError(f"unknown topology {topology!r}; expected one of {TOPOLOGIES}")
        self.admin_url = admin_url
        self.prefix = prefix
        self.topology = topology
        self.database = prefix
        # Topology A has no separate owner role at all: the attribute is empty
        # so every consumer (settings, SET ROLE window) is genuinely bypassed.
        self.owner_role = f"{prefix}_owner" if topology == TOPOLOGY_B else ""
        self.migrator_role = f"{prefix}_migrator"
        self.app_role = f"{prefix}_app"
        self.migrator_password = secrets.token_hex(16)
        self.app_password = secrets.token_hex(16)

    @property
    def admin_database_url(self) -> str:
        return _replace_database(self.admin_url, self.database)

    @property
    def migrator_url(self) -> str:
        return _role_url(self.migrator_role, self.migrator_password, self.admin_url, self.database)

    @property
    def app_url(self) -> str:
        return _role_url(self.app_role, self.app_password, self.admin_url, self.database)

    def env(self, **overrides: str) -> dict[str, str]:
        """Environment for a subprocess that must use this database.

        Hermetic with respect to this application's configuration: every
        ambient ``STRIKENOVA_*`` variable is dropped before the fixture's own
        values are applied. Starting from ``dict(os.environ)`` and overriding
        six keys did not make the subprocess describe *this* database — an
        exported ``STRIKENOVA_MIGRATION_TARGET_ALIASES``, a stale
        ``STRIKENOVA_OWNER_ROLE`` in a job that forgets to override it, or any
        other provider marker ``config.py`` reads would still reach the child
        and could make it migrate, or refuse to migrate, a target this fixture
        never provisioned. The operating system's own variables (``PATH``,
        ``LD_LIBRARY_PATH``, the locale) are kept; the fixture's explicit
        values come next; ``overrides`` win last.
        """
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("STRIKENOVA_")
        }
        env.update(
            {
                "DATABASE_URL": self.app_url,
                "STRIKENOVA_MIGRATION_DATABASE_URL": self.migrator_url,
                "STRIKENOVA_OWNER_ROLE": self.owner_role,
                "STRIKENOVA_MIGRATOR_ROLE": self.migrator_role,
                "STRIKENOVA_RUNTIME_ROLE": self.app_role,
                "STRIKENOVA_ENV": "",
                # The backend directory, not the pytest process's cwd: a
                # subprocess must be able to import ``app`` whatever directory
                # the caller happened to run from (``run_cli`` also sets this).
                "PYTHONPATH": str(BACKEND_DIR),
            }
        )
        env.update(overrides)
        return env


def _derived_url(
    url: str,
    *,
    database: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> str:
    """Rebuild a URL with one database/login, preserving the endpoint.

    psycopg applies URI query parameters *after* the authority and the path
    (libpq's own merge order), so ``?user=``/``?password=``/``?dbname=`` are
    the effective values, not the authority's. The rewrite therefore resolves
    those parameters into the values that actually take effect and promotes
    them into the fields this fixture sets, dropping only the query copies it
    replaced. Query-form ``host``/``hostaddr``/``port`` are refused: the
    application's guarded migration parser refuses them too, so a derived role
    URL carrying one would provision a database and then be rejected at
    migration time. The endpoint must be in the URL authority. Every unrelated
    option (SSL mode, connect timeout, application name) is preserved.

    A ``service``/``servicefile``/``passfile`` can redirect the endpoint or
    credentials in ways this rewrite cannot see; that representation is
    refused before any resource is created, as is any conninfo string that is
    not a plain ``postgresql://`` URI. Repeated or conflicting
    credential/database parameters are refused too, because their effective
    meaning cannot be established safely. No value is ever echoed in an error.

    The URL is rendered from the values libpq will receive, not from
    SQLAlchemy's decoded view of them: ``URL.render_as_string`` writes a space
    in a query value as ``+``, which libpq reads literally, and leaves a
    decoded space in an authority password unencoded, which libpq rejects. The
    regression tests compare libpq's own effective conninfo for the original
    and the derived URL rather than the URL text.
    """
    from sqlalchemy.engine import make_url

    # Trim once, so validation, parsing and the rendered URL all describe the
    # same string rather than a value whose last component still carries the
    # whitespace an exported secret arrived with.
    url = url.strip()
    # Refuse an indirectly specified endpoint or credential before the URL is
    # parsed or a connection is opened: the caller's DDL must never reach a
    # server the URL only appears to name.
    _validate_admin_url(url)

    parsed = make_url(url)
    pairs = _query_pairs(url)
    # Repeated copies of a replaced key were refused above, so the first (and
    # only) copy is the effective value libpq applies.
    query: dict[str, str] = {}
    for key, value in pairs:
        query.setdefault(key.lower(), value)
    named_databases = {
        key: query[key] for key in _DATABASE_QUERY_KEYS if key in query
    }

    effective_user, effective_password = _effective_login(parsed, query)
    effective_database = None
    if database is None:
        for key in _DATABASE_QUERY_KEYS:
            if key in named_databases:
                effective_database = named_databases[key]
                break
        else:
            # ``URL.database`` keeps the encoded form (``qa%20data``), while
            # libpq decodes it to ``qa data``. Rendering the encoded text again
            # would double-encode it to ``qa%2520data``, so decode before the
            # fallback value is rendered.
            effective_database = (
                None if parsed.database is None else unquote(parsed.database)
            )

    derived_user = effective_user if username is None else username
    derived_password = effective_password if password is None else password
    derived_database = effective_database if database is None else database

    kept = [
        (key, value)
        for key, value in pairs
        if key.lower() not in _REPLACED_QUERY_KEYS
    ]
    return _render_url(
        parsed,
        database=derived_database,
        user=derived_user,
        password=derived_password,
        pairs=kept,
    )


def _replace_database(url: str, database: str) -> str:
    return _derived_url(url, database=database)


def _role_url(role: str, password: str, admin_url: str, database: str) -> str:
    return _derived_url(
        admin_url, database=database, username=role, password=password
    )


def admin_url() -> str | None:
    value = (os.environ.get(ADMIN_ENV) or "").strip()
    return value or None


#: Bounded first contact with the disposable server. Without it a stalled
#: endpoint made the job hang until the workflow's own timeout instead of
#: failing with an actionable message.
PG_VERSION_PROBE_TIMEOUT_SECONDS = 10


def require_pg16_16(url: str) -> None:
    try:
        with psycopg.connect(
            url, connect_timeout=PG_VERSION_PROBE_TIMEOUT_SECONDS
        ) as conn:
            row = conn.execute("SHOW server_version_num").fetchone()
            banner = conn.execute("SHOW server_version").fetchone()[0]
    except psycopg.OperationalError:
        # No DSN, host, user or password is carried into the message or the
        # chained exception: a connect error can quote the URL it failed on.
        raise RuntimeError(
            "the PostgreSQL endpoint did not answer within "
            f"{PG_VERSION_PROBE_TIMEOUT_SECONDS}s; check that the disposable "
            "server is running and reachable (connection details omitted)"
        ) from None
    number = int(row[0])
    if number != REQUIRED_SERVER_VERSION_NUM:
        raise RuntimeError(
            f"the Issue #145 acceptance run requires PostgreSQL 16.16 "
            f"(server_version_num {REQUIRED_SERVER_VERSION_NUM}); got {banner} ({number})"
        )


def _cleanup_after_failure(prov: Provisioned, error: BaseException) -> None:
    """Best-effort cleanup that never replaces the original setup error.

    ``drop()`` opens its own connection, so it can fail for a reason unrelated
    to the setup failure (the server went away, the admin login lost CONNECT).
    Re-raising that would hide what actually broke, so the cleanup failure is
    attached to the original exception as a note and the original error is what
    the caller sees. The note carries only the cleanup exception's type: a
    connection error can quote the URL it failed on, and no credential or
    connection string may reach a log.
    """
    try:
        drop(prov)
    except BaseException as cleanup:  # noqa: BLE001 - deliberately not raised
        error.add_note(
            "cleanup of the disposable database also failed "
            f"({type(cleanup).__name__}); the original setup error is preserved "
            "and any leftover database/roles may need dropping manually"
        )


def provision(url: str | None = None, *, topology: str = TOPOLOGY_B) -> Provisioned:
    """Create a fresh database and the identities for one ADR-018 topology.

    ``topology=B`` (the founder-directed arrangement) creates a separate
    ``NOLOGIN`` owner role and grants the migrator exactly
    ``INHERIT FALSE, SET TRUE`` membership of it, so the owner window is the
    only way the migrator can own a created object.

    ``topology=A`` creates no owner role at all: the migrator owns the
    database and therefore every object it creates. The two fixtures are
    independently provisioned rather than one being derived from the other
    by blanking a setting.

    In both topologies the default privileges that let the runtime identity
    use future application tables are scoped to ``IN SCHEMA public`` and
    attached to the role that actually creates those tables (ADR-018), so the
    ``migration_internal`` schema never inherits a runtime grant.
    """
    # Trim once, here, and use the trimmed value for validation, the version
    # probe and the connection. A URL exported with a trailing newline would
    # otherwise be validated as text that includes it (so a final query value
    # carries the newline) while libpq is handed the same untrimmed string:
    # the checks and the connection would not describe the same URL.
    url = (url or admin_url() or "").strip()
    if not url:
        raise RuntimeError(f"{ADMIN_ENV} is not configured")
    # Reject an indirectly specified endpoint, credential or ambiguous target
    # before the version probe opens a connection. This is the earliest point
    # that can prevent the provisioning DDL below from running at all: the
    # property rewrite alone is too late, because roles and the database exist
    # by then, and a repeated ``dbname`` used to be refused only there. The
    # URI-form check comes first because a keyword/value conninfo string has no
    # query string for the parameter checks to inspect.
    _validate_admin_url(url)
    require_pg16_16(url)
    prefix = "sn145_" + secrets.token_hex(5)
    prov = Provisioned(url, prefix, topology)
    creator = prov.owner_role or prov.migrator_role

    # A half-provisioned database/role set must never survive a failed setup:
    # without this, a raise between the two blocks would leak resources that no
    # fixture could ever drop (it never received the Provisioned object).
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            if prov.owner_role:
                conn.execute(
                    sql.SQL("CREATE ROLE {} NOLOGIN").format(
                        sql.Identifier(prov.owner_role)
                    )
                )
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(prov.migrator_role),
                    sql.Literal(prov.migrator_password),
                )
            )
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(prov.app_role),
                    sql.Literal(prov.app_password),
                )
            )
            conn.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(prov.database),
                    sql.Identifier(prov.migrator_role),
                )
            )

        with psycopg.connect(prov.admin_database_url, autocommit=True) as conn:
            if prov.owner_role:
                conn.execute(
                    sql.SQL("GRANT CREATE, USAGE ON SCHEMA public TO {}").format(
                        sql.Identifier(prov.owner_role)
                    )
                )
                conn.execute(
                    sql.SQL(
                        "GRANT {} TO {} WITH INHERIT FALSE, SET TRUE, ADMIN FALSE"
                    ).format(
                        sql.Identifier(prov.owner_role),
                        sql.Identifier(prov.migrator_role),
                    )
                )
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
                    sql.Identifier(prov.app_role)
                )
            )
            # The runtime identity is a DML identity only: no schema DDL.
            conn.execute(
                sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(
                    sql.Identifier(prov.app_role)
                )
            )
            # Application tables created by the creator role are usable by the
            # runtime identity with ordinary DML only (ADR-018). Schema-scoped
            # on purpose: a global default would also cover migration_internal.
            conn.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                    "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
                ).format(
                    sql.Identifier(creator), sql.Identifier(prov.app_role)
                )
            )
            conn.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                    "GRANT USAGE ON SEQUENCES TO {}"
                ).format(
                    sql.Identifier(creator), sql.Identifier(prov.app_role)
                )
            )
    except BaseException as error:
        _cleanup_after_failure(prov, error)
        raise
    return prov


def migrator_engine(prov: Provisioned):
    """SQLAlchemy engine for the migration identity of a provisioned database."""
    from sqlalchemy import create_engine

    from app.db import normalize_database_url

    return create_engine(normalize_database_url(prov.migrator_url), pool_pre_ping=True)


def run_cli(prov: Provisioned, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    """Run ``python -m app.migrate ...`` against this database.

    This is the supported guarded operator path. Nothing here bypasses the
    lease or connects as the provisioned superuser.
    """
    env = prov.env()
    env["PYTHONPATH"] = str(BACKEND_DIR)
    return subprocess.run(
        [sys.executable, "-m", "app.migrate", *args],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def install_lease(prov: Provisioned) -> subprocess.CompletedProcess:
    """Install the ADR-017 lease objects as the migration identity."""
    result = run_cli(prov, "bootstrap-lease")
    if result.returncode != 0:
        raise RuntimeError(
            "bootstrap-lease failed: " + (result.stderr or result.stdout)[-3000:]
        )
    return result


def run_guarded_upgrade(prov: Provisioned) -> subprocess.CompletedProcess:
    """Build the application schema through the guarded migration CLI."""
    result = run_cli(prov, "upgrade", "head")
    if result.returncode != 0:
        raise RuntimeError(
            "guarded upgrade head failed: " + (result.stderr or result.stdout)[-3000:]
        )
    return result


def provision_schema_ready(
    url: str | None = None, *, topology: str = TOPOLOGY_A
) -> Provisioned:
    """Provision a disposable database and build its schema the supported way.

    Used by the PostgreSQL compatibility and SQLite -> PostgreSQL import
    rehearsals, which need a real migrated schema but are not testing the
    lease itself. The schema is always created by ``python -m app.migrate
    upgrade head`` under the migration identity: a bare ``alembic upgrade
    head`` is refused by ``alembic/env.py`` and must never be re-enabled for
    tests.

    Topology A is the default because those rehearsals then run their data
    work as the migration identity, which owns the objects it created.
    """
    prov = provision(url, topology=topology)
    try:
        install_lease(prov)
        run_guarded_upgrade(prov)
        grant_importer_write_privileges(prov)
    except BaseException as error:
        _cleanup_after_failure(prov, error)
        raise
    return prov


def grant_importer_write_privileges(prov: Provisioned) -> None:
    """Re-grant the legacy importer's write privileges on a disposable database.

    ``python -m app.migrate upgrade head`` deliberately leaves Topology A in
    the ADR §8.3 shape: the migrator *owns* ``positions`` and ``paper_orders``
    but has had INSERT/UPDATE/DELETE/TRUNCATE revoked, because a production
    startup only reads them. The rehearsals that use this helper are
    **importer** tests — they copy legacy SQLite rows into those tables as the
    migration identity — so they explicitly re-grant exactly the privileges
    the importer needs.

    The table grant is the two verbs the rehearsals' own SQL uses: ``INSERT``
    for ``tools/migrate_sqlite_to_postgres.py``, which writes rows with
    ``INSERT``/``executemany`` and never updates them, and ``DELETE`` for
    ``tests/test_rehearsal_ci_database.py::_clear_postgres_target``, which
    clears the target with ``DELETE FROM`` before each run. ``UPDATE`` and
    ``TRUNCATE`` are not granted: neither statement exists in the code under
    rehearsal, ``TRUNCATE`` is ``False`` in the §8.3 matrix the application
    asserts, and both were part of the ``ALL``-style grant this helper used to
    hand out.

    The sequence grant is the exact minimum the importer path needs, and no
    more: ``USAGE`` for the ``nextval`` inside every ``INSERT ... RETURNING id``
    and ``UPDATE`` because ``tools/migrate_sqlite_to_postgres.py`` repairs
    every sequence with ``setval`` after the copy. ``SELECT`` (which would
    expose ``last_value`` for reading) and ``TRUNCATE`` are not granted, so the
    ``ALL`` this helper used to grant is narrowed to the two privileges the
    importer actually exercises. ``USAGE`` alone is not enough: ``setval``
    requires ``UPDATE``, and the importer rehearsals would fail ``42501`` on
    the sequence repair if the helper granted only ``USAGE``.

    The sequence is resolved from the catalog with ``pg_get_serial_sequence``
    — the same way ``app.db`` and the verifier resolve it — so it is the
    object the contract names even if the physical sequence was renamed, and a
    missing one is a schema that does not meet the contract rather than a
    grant silently skipped.

    This is a documented, test-only concession on a throwaway database: the
    application never re-grants, the startup backfill runs restricted, and the
    §8.3 matrix itself is asserted by
    ``test_issue145_application_integration.py``.
    """
    if prov.owner_role:
        raise RuntimeError(
            "the importer grants assume Topology A (the migrator owns the "
            "application tables); Topology B uses grant_backfill_privileges"
        )
    with psycopg.connect(prov.migrator_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL(
                "GRANT INSERT, DELETE ON TABLE "
                "public.{}, public.{}, public.{} TO {}"
            ).format(
                sql.Identifier("positions"),
                sql.Identifier("paper_orders"),
                sql.Identifier("strategy_leg_exposures"),
                sql.Identifier(prov.migrator_role),
            )
        )
        # The importer's exact needs: USAGE for `nextval` in
        # `INSERT ... RETURNING id`, UPDATE for the `setval` sequence repair in
        # tools/migrate_sqlite_to_postgres.py. Nothing else (no SELECT, no
        # TRUNCATE), so this helper cannot silently widen the matrix beyond
        # what the importer actually exercises.
        # The sequence is composed from its catalog-resolved schema and relation
        # name as two identifier parameters — never from a name string treated
        # as SQL.
        conn.execute(
            sql.SQL("GRANT USAGE, UPDATE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*_exposure_sequence(conn)),
                sql.Identifier(prov.migrator_role),
            )
        )


def _exposure_sequence(conn) -> tuple[str, str]:
    """Resolve ``public.strategy_leg_exposures.id``'s sequence from the catalog.

    The physical sequence name is not assumed: ``pg_get_serial_sequence`` names
    the object the contract refers to even after a rename or a re-creation, and
    the schema/name pair is then read back from ``pg_class``/``pg_namespace``
    so callers can compose it as ``sql.Identifier(schema, name)`` instead of
    treating a database-returned string as SQL. A missing sequence is a schema
    that does not meet the contract, and skipping the grant would leave the
    rehearsal asserting a privilege matrix it never applied.
    """
    row = conn.execute(
        "SELECT c.relname, n.nspname "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.oid = to_regclass("
        "  pg_get_serial_sequence('public.strategy_leg_exposures', 'id'))"
    ).fetchone()
    if not row or len(row) < 2 or not row[0] or not row[1]:
        raise RuntimeError(
            "public.strategy_leg_exposures has no id sequence; the ADR §8.3 "
            "sequence grant cannot be applied to a schema that does not "
            "match the contract"
        )
    return str(row[1]), str(row[0])


def grant_backfill_privileges(prov: Provisioned) -> None:
    """ADR §8.3 Topology B: the migrator's entire application privilege set.

    The grant is issued over the cluster superuser connection because the
    fixture has no owner session: in this topology the §8.3 grantor is the
    schema owner, and the disposable cluster's superuser stands in for that
    administrative role. This is fixture setup, not application behaviour —
    the application itself always connects as the migrator and relies on the
    grants below. The set is deliberately exactly SELECT on ``positions`` and
    ``paper_orders``, SELECT/INSERT on ``strategy_leg_exposures`` and USAGE on
    its sequence: no ``ALL``, no DDL, no ownership.
    """
    if not prov.owner_role:
        raise RuntimeError(
            "the §8.3 backfill grants are a Topology B operation: in Topology A "
            "the migration identity owns the application tables and the guarded "
            "upgrade already applied the §8.3 Topology A restrictions"
        )
    with psycopg.connect(prov.admin_database_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL("GRANT SELECT ON public.{} TO {}").format(
                sql.Identifier("positions"), sql.Identifier(prov.migrator_role)
            )
        )
        conn.execute(
            sql.SQL("GRANT SELECT ON public.{} TO {}").format(
                sql.Identifier("paper_orders"), sql.Identifier(prov.migrator_role)
            )
        )
        conn.execute(
            sql.SQL("GRANT SELECT, INSERT ON public.{} TO {}").format(
                sql.Identifier("strategy_leg_exposures"),
                sql.Identifier(prov.migrator_role),
            )
        )
        # Resolved from the catalog exactly as Topology A does, so a renamed
        # serial sequence is still the object the §8.3 contract names, and a
        # missing one fails loudly here instead of targeting a relation that
        # does not exist.
        conn.execute(
            sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*_exposure_sequence(conn)),
                sql.Identifier(prov.migrator_role),
            )
        )


def drop(prov: Provisioned) -> None:
    """Drop this fixture's database and its roles.

    A drop that cannot be performed must not stop the remaining drops: a role
    still referenced by a grant or a default privilege used to abort the loop
    and leave the roles after it behind, with nothing recording which one
    failed. The same is true of the database drop itself — a ``DROP DATABASE``
    refused with "being accessed by other users" (or lacking the privilege)
    used to raise before any role was attempted, leaving every role behind.
    The database and each role are therefore attempted independently, every
    failure is collected, and one error naming the surviving objects is raised
    after the last attempt, so a caller (including the best-effort cleanup in
    :func:`_cleanup_after_failure`) still sees a single exception. Object
    names are fixture identifiers, never credentials.
    """
    failures: list[tuple[str, psycopg.Error]] = []
    with psycopg.connect(prov.admin_url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (prov.database,),
        )
        # ``WITH (FORCE)`` closes the window between the termination above and
        # the drop: a session that reconnects in that window would otherwise
        # make DROP DATABASE fail (leaving the roles behind) with "being
        # accessed by other users". PostgreSQL 16 supports it, and it can only
        # reach this fixture's own uniquely named database. A failure is kept
        # rather than raised so the role drops below still run.
        try:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(prov.database)
                )
            )
        except psycopg.Error as exc:
            failures.append((prov.database, exc))
        roles = [prov.app_role, prov.migrator_role]
        if prov.owner_role:
            roles.append(prov.owner_role)
        for role in roles:
            try:
                # Revoke anything the role still holds before DROP ROLE. A
                # grant or a default-privilege entry owned by the role is a
                # dependency DROP ROLE refuses, and leaving it behind after
                # the database drop is exactly how roles used to survive this
                # fixture. DROP OWNED is a no-op for a role that holds
                # nothing and is only issued for roles that still exist.
                if conn.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
                ).fetchone():
                    conn.execute(
                        sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role))
                    )
                conn.execute(
                    sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role))
                )
            except psycopg.Error as exc:
                failures.append((role, exc))
    if failures:
        names = ", ".join(name for name, _exc in failures)
        raise RuntimeError(
            f"could not drop disposable object(s) {names} for {prov.database}; "
            "each remaining role was still attempted"
        ) from failures[0][1]


def seed_legacy_users(
    admin_database_url: str,
    users: int,
    positions_per_user: int = 1,
    start_user: int = 1,
) -> None:
    """Insert provably unambiguous legacy positions/orders for the backfill."""
    with psycopg.connect(admin_database_url, autocommit=True) as conn:
        for u in range(start_user, start_user + users):
            user_id = f"issue145-user-{u}"
            for p in range(1, positions_per_user + 1):
                execution = f"issue145-exec-{u}-{p}"
                strike = 24000 + p * 50
                position_id = conn.execute(
                    "INSERT INTO positions (user_id, symbol, expiry, strike, option_type, "
                    "net_quantity, average_entry_price, lot_size, realized_pnl, status, "
                    "strategy_execution_id, opened_at, updated_at) "
                    "VALUES (%s,'NIFTY','2026-08-27',%s,'call',1,100.0,65,0.0,'open',%s,now(),now()) "
                    "RETURNING id",
                    (user_id, strike, execution),
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO paper_orders (user_id, client_order_id, execution_id, "
                    "position_id, kind, symbol, expiry, strike, option_type, action, "
                    "quantity, lot_size, status, filled_quantity, fill_price, price_source, "
                    "created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,'entry','NIFTY','2026-08-27',%s,'call','buy',"
                    "1,65,'FILLED',1,100.0,'market',now(),now())",
                    (user_id, f"issue145-legacy-{u}-{p}", execution, position_id, strike),
                )


