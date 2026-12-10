"""URL derivation for the disposable PostgreSQL 16.16 fixture.

No test here connects to a database: every assertion is about the conninfo the
derived URL produces, read through the same parsers the fixture uses
(SQLAlchemy 2.0 ``make_url`` and psycopg 3/libpq ``conninfo_to_dict``).

The regression these tests lock in: ``_derived_url`` used to *drop* query-form
``user``/``password`` while replacing the database, so a working administrator
URL such as ``postgresql://db.example/postgres?user=admin&password=...`` lost
the credentials that had just connected successfully.

The rejection tests lock in the opposite boundary: only a plain
``postgresql://`` URI whose effective endpoint and credentials this fixture can
rewrite is accepted, and every rejection happens before a version probe or a
connection, so no ``CREATE ROLE``/``CREATE DATABASE`` can run first.
"""

from __future__ import annotations

import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import make_url

from tests import issue145_pg_support as pg_support
from tests.issue145_pg_support import (
    BACKEND_DIR,
    TOPOLOGY_A,
    Provisioned,
    _derived_url,
    _replace_database,
    _role_url,
)

ADMIN_SECRET = "s3cr3t-admin-pw"
ROLE_SECRET = "r0le-generated-pw"
UNSUPPORTED_VALUE = "redirected-endpoint-secret"


def _effective(url: str) -> dict[str, str]:
    """The conninfo libpq would actually use for ``url``."""
    return dict(conninfo_to_dict(url))


def test_authority_form_admin_credentials_are_preserved():
    derived = _replace_database(
        f"postgresql://admin:{ADMIN_SECRET}@db.example:5432/postgres", "sn145_run"
    )

    parsed = make_url(derived)
    assert parsed.username == "admin"
    assert parsed.password == ADMIN_SECRET
    assert parsed.database == "sn145_run"
    assert parsed.host == "db.example"
    assert parsed.port == 5432
    effective = _effective(derived)
    assert effective["user"] == "admin"
    assert effective["dbname"] == "sn145_run"


def test_query_only_admin_credentials_are_preserved():
    """The regression: credentials supplied through libpq query parameters."""
    original = (
        "postgresql://db.example:5432/postgres"
        f"?user=admin&password={ADMIN_SECRET}"
    )
    assert _effective(original)["user"] == "admin"

    derived = _replace_database(original, "sn145_run")

    effective = _effective(derived)
    assert effective["user"] == "admin"
    assert effective["password"] == ADMIN_SECRET
    assert effective["dbname"] == "sn145_run"
    assert effective["host"] == "db.example"


def test_database_only_derivation_keeps_the_effective_credentials():
    """A query credential overriding an authority credential stays effective."""
    original = (
        "postgresql://operator:stale@db.example/postgres"
        f"?user=admin&password={ADMIN_SECRET}"
    )
    assert _effective(original)["password"] == ADMIN_SECRET

    derived = _replace_database(original, "sn145_run")

    effective = _effective(derived)
    assert effective["user"] == "admin"
    assert effective["password"] == ADMIN_SECRET
    assert effective["dbname"] == "sn145_run"
    # The replaced query copies are gone: the authority now carries them.
    assert "user" not in make_url(derived).query
    assert "password" not in make_url(derived).query


@pytest.mark.parametrize(
    "original",
    [
        f"postgresql://admin:{ADMIN_SECRET}@db.example:5432/postgres",
        f"postgresql://db.example:5432/postgres?user=admin&password={ADMIN_SECRET}",
    ],
)
def test_role_url_replaces_the_administrator_credentials(original):
    derived = _role_url("sn145_run_migrator", ROLE_SECRET, original, "sn145_run")

    effective = _effective(derived)
    assert effective["user"] == "sn145_run_migrator"
    assert effective["password"] == ROLE_SECRET
    assert effective["dbname"] == "sn145_run"
    assert ADMIN_SECRET not in derived


@pytest.mark.parametrize("key", ["host", "hostaddr", "port"])
def test_query_form_endpoint_is_refused(key):
    """The guarded parser refuses these keys, so deriving one must not happen.

    ``app.db._parse_migration_target`` refuses query-form ``host``/``hostaddr``/
    ``port`` (SQLSTATE 45004). A fixture that preserved them would provision a
    database successfully and then hand the application an environment URL it
    rejects, so the fixture refuses the form up front instead.
    """
    original = (
        "postgresql://admin@ignored.example/postgres"
        f"?{key}=real.example&sslmode=require&connect_timeout=7"
    )

    with pytest.raises(ValueError) as exc:
        _replace_database(original, "sn145_run")

    message = str(exc.value)
    assert f"'{key}'" in message or key in message
    assert "query parameter(s)" in message
    assert "authority" in message


def test_unrelated_options_are_preserved():
    derived = _replace_database(
        "postgresql://admin@db.example/postgres"
        "?application_name=issue145&sslmode=verify-full&connect_timeout=5",
        "sn145_run",
    )

    query = dict(make_url(derived).query)
    assert query["application_name"] == "issue145"
    assert query["sslmode"] == "verify-full"
    assert query["connect_timeout"] == "5"


# ---------------------------------------------------------------------------
# libpq semantics of the derived URL
# ---------------------------------------------------------------------------
#
# ``make_url(url).query`` is SQLAlchemy's own decoding, not libpq's: it treats
# ``+`` as a space, while libpq reads a query ``+`` literally and only decodes
# ``%XX``. Rendering a URL from those decoded values therefore changed what the
# derived connection actually used (``options=-c%20...`` arrived as
# ``-c+...``), so each test below compares the effective conninfo libpq reads
# (``conninfo_to_dict``) for the original and the derived URL.


def test_encoded_space_in_options_keeps_its_libpq_meaning():
    original = (
        "postgresql://admin@db.example:5432/postgres"
        "?options=-c%20search_path%3Dx"
    )
    assert _effective(original)["options"] == "-c search_path=x"

    derived = _replace_database(original, "sn145_run")

    assert _effective(derived)["options"] == "-c search_path=x"
    # The space stays percent-encoded: a ``+`` would be read literally.
    assert "+" not in derived.partition("?")[2]


def test_query_form_password_with_a_literal_plus_keeps_its_value():
    """libpq reads ``?password=a+b`` as ``a+b``, and so must the derived URL.

    SQLAlchemy decodes the query value to ``a b``; promoting that decoded value
    into the authority produced a URL libpq refuses (an unencoded space).
    """
    original = (
        "postgresql://admin@db.example:5432/postgres"
        "?password=a+b&sslmode=require"
    )
    assert _effective(original)["password"] == "a+b"

    derived = _replace_database(original, "sn145_run")

    effective = _effective(derived)
    assert effective["password"] == "a+b"
    assert effective["sslmode"] == "require"
    assert effective["dbname"] == "sn145_run"


def test_query_form_password_with_an_encoded_plus_keeps_its_value():
    original = (
        "postgresql://admin@db.example:5432/postgres?password=a%2Bb"
    )
    assert _effective(original)["password"] == "a+b"

    derived = _replace_database(original, "sn145_run")

    assert _effective(derived)["password"] == "a+b"


def test_hostless_admin_url_is_refused_before_derivation():
    """A hostless URL reaches libpq's default socket, so it is never derived.

    Credentials supplied only through query parameters used to be kept in the
    query so that an authority without a host kept working. Such a URL connects
    over the default Unix socket to whatever server answers there, which means
    provisioning could create roles and databases on a server the URL never
    named; the fixture refuses the form before the version probe instead.
    """
    original = "postgresql:///postgres?user=admin&password=a%2Bb%20c"
    assert _effective(original)["password"] == "a+b c"

    with pytest.raises(ValueError) as exc:
        _replace_database(original, "sn145_run")

    assert "host" in str(exc.value)


def test_encoded_database_name_is_not_double_encoded():
    """The no-override fallback renders libpq's decoded database name.

    ``URL.database`` keeps the encoded text (``qa%20data``) while libpq decodes
    it (``qa data``); rendering the encoded text again produced
    ``qa%2520data``, which names a different database.
    """
    original = "postgresql://admin@db.example:5432/qa%20data"
    assert _effective(original)["dbname"] == "qa data"

    derived = _derived_url(original, username="sn145_run_migrator")

    assert _effective(derived)["dbname"] == "qa data"
    assert _effective(derived)["user"] == "sn145_run_migrator"


def test_authority_credentials_with_reserved_characters_round_trip():
    original = (
        "postgresql://admin:s%40cr%20t%2Bb@db.example:5432/postgres"
        "?sslmode=require"
    )
    assert _effective(original)["password"] == "s@cr t+b"

    derived = _replace_database(original, "sn145_run")

    effective = _effective(derived)
    assert effective["password"] == "s@cr t+b"
    assert effective["user"] == "admin"
    assert effective["sslmode"] == "require"


def test_a_literal_percent_sequence_in_an_authority_password_survives_derivation():
    """The userinfo is decoded once by SQLAlchemy and encoded once by the fixture.

    ``make_url`` (SQLAlchemy 2.0.43) already percent-decodes ``username`` and
    ``password``, so the value this fixture re-encodes is the text libpq will
    use. Decoding it again before encoding would turn a password that really
    is ``s%40cr%20t`` into ``s@cr t`` and derive credentials that no longer
    authenticate, which is why the derivation below is a round trip through
    libpq's own parser rather than a string check.
    """
    original = "postgresql://admin:s%2540cr%2520t@db.example:5432/postgres"
    assert _effective(original)["password"] == "s%40cr%20t"

    # No credential override: this is the admin-database derivation path.
    derived = _replace_database(original, "sn145_run")

    effective = _effective(derived)
    assert effective["user"] == "admin"
    assert effective["password"] == "s%40cr%20t"
    assert effective["dbname"] == "sn145_run"


def test_role_url_replaces_the_credentials_and_keeps_other_options():
    original = (
        "postgresql://admin:superseded@db.example:5432/postgres"
        "?options=-c%20statement_timeout%3D5000&application_name=my%20app"
    )

    derived = _role_url("sn145_run_migrator", ROLE_SECRET, original, "sn145_run")

    effective = _effective(derived)
    assert effective["user"] == "sn145_run_migrator"
    assert effective["password"] == ROLE_SECRET
    assert effective["dbname"] == "sn145_run"
    # Everything the rewrite does not replace keeps its effective meaning.
    assert effective["options"] == "-c statement_timeout=5000"
    assert effective["application_name"] == "my app"
    assert "superseded" not in derived


def test_unrelated_query_values_keep_their_effective_meaning():
    original = (
        "postgresql://admin@db.example/postgres"
        "?application_name=my%20app&options=-c%20search_path%3Dx"
        "&sslmode=require&connect_timeout=5"
    )

    derived = _replace_database(original, "sn145_run")

    before = _effective(original)
    after = _effective(derived)
    for key in ("application_name", "options", "sslmode", "connect_timeout"):
        assert after[key] == before[key], key
    assert after["dbname"] == "sn145_run"


def test_repeated_credential_parameter_is_refused_without_echoing_it():
    with pytest.raises(ValueError) as exc:
        _replace_database(
            f"postgresql://admin@db.example/postgres?password={ADMIN_SECRET}"
            f"&password={ADMIN_SECRET}2",
            "sn145_run",
        )

    message = str(exc.value)
    assert "repeats" in message
    assert "password" in message
    assert ADMIN_SECRET not in message
    assert f"{ADMIN_SECRET}2" not in message


def test_repeated_database_parameter_is_refused():
    with pytest.raises(ValueError) as exc:
        _replace_database(
            "postgresql://admin@db.example/postgres?dbname=one&dbname=two", "sn145_run"
        )

    assert "repeats" in str(exc.value)
    assert "dbname" in str(exc.value)


def test_conflicting_database_parameters_are_refused():
    with pytest.raises(ValueError) as exc:
        _replace_database(
            "postgresql://admin@db.example/postgres?dbname=one&database=two",
            "sn145_run",
        )

    assert "names the database twice" in str(exc.value)


def test_existing_dbname_override_protection_is_kept():
    """A convenience ``?dbname=`` must never beat the database being created."""
    derived = _replace_database(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres?dbname=postgres",
        "sn145_run",
    )

    effective = _effective(derived)
    assert effective["dbname"] == "sn145_run"
    assert "dbname" not in make_url(derived).query


def test_existing_database_override_protection_is_kept():
    derived = _replace_database(
        "postgresql://admin@db.example/postgres?database=postgres", "sn145_run"
    )

    parsed = make_url(derived)
    assert parsed.database == "sn145_run"
    assert "database" not in parsed.query


def test_derivation_without_an_explicit_database_keeps_the_effective_one():
    derived = _replace_database("postgresql://admin@db.example/postgres", "unused")
    assert make_url(derived).database == "unused"

    derived = _derived_url("postgresql://admin@db.example/postgres?dbname=actual")
    assert make_url(derived).database == "actual"
    assert "dbname" not in make_url(derived).query


@pytest.mark.parametrize("key", ["service", "servicefile", "passfile"])
def test_unsupported_endpoint_parameters_are_still_refused(key):
    with pytest.raises(ValueError) as exc:
        _replace_database(
            f"postgresql://admin@db.example/postgres?{key}=x", "sn145_run"
        )

    assert "unsupported connection parameter" in str(exc.value)
    assert key in str(exc.value)


@pytest.mark.parametrize(
    "conninfo",
    [
        # libpq's keyword/value form: no query string, so the parameter scan
        # above never sees the indirection and psycopg would apply it itself.
        f"host=db.example port=5432 dbname=postgres user=admin password={ADMIN_SECRET} "
        "service=redirected",
        f"service={UNSUPPORTED_VALUE} dbname=postgres",
        f"SERVICEFILE=/tmp/{UNSUPPORTED_VALUE}.conf dbname=postgres",
        f"passfile=/tmp/{UNSUPPORTED_VALUE}.conf dbname=postgres",
    ],
)
def test_keyword_value_conninfo_is_refused_without_echoing_it(conninfo):
    """The only supported admin connection string is a ``postgresql://`` URI."""
    with pytest.raises(ValueError) as exc:
        _replace_database(conninfo, "sn145_run")

    message = str(exc.value)
    assert "postgresql://" in message
    assert UNSUPPORTED_VALUE not in message
    assert ADMIN_SECRET not in message


def _render(statement) -> str:
    """Render a psycopg SQL object without a live connection."""
    as_string = getattr(statement, "as_string", None)
    return as_string(None) if as_string is not None else str(statement)


class _RecordingConnection:
    """A psycopg connection double: records SQL, never reaches a server."""

    def __init__(self, statements: list[str]):
        self.statements = statements
        self.autocommit = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, statement, params=None):
        self.statements.append(_render(statement))
        return self

    def fetchone(self):
        return ("160016",)  # server_version_num for PostgreSQL 16.16


@pytest.mark.parametrize("key", ["service", "servicefile", "passfile"])
def test_provision_refuses_unsupported_parameter_before_probing_or_connecting(
    monkeypatch, key
):
    """The documented rejection must beat the version probe and the DDL.

    ``provision()`` used to call ``require_pg16_16`` and connect first, so an
    admin URL with ``service``/``servicefile``/``passfile`` could create roles
    and a database before the derivation refused it. These doubles fail the
    test if either step is reached at all.
    """
    version_probes: list[str] = []
    connections: list[tuple] = []
    statements: list[str] = []

    monkeypatch.setattr(pg_support, "require_pg16_16", version_probes.append)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: (
            connections.append((args, kwargs)) or _RecordingConnection(statements)
        ),
    )

    url = (
        f"postgresql://admin:{ADMIN_SECRET}@db.example:5432/postgres"
        f"?{key}={UNSUPPORTED_VALUE}"
    )
    with pytest.raises(ValueError) as exc:
        pg_support.provision(url)

    message = str(exc.value)
    assert "unsupported connection parameter" in message
    assert key in message
    # Refused, never echoed: neither the parameter value nor the password.
    assert UNSUPPORTED_VALUE not in message
    assert ADMIN_SECRET not in message
    # Ordering proof: no version probe, no connection, and therefore no
    # CREATE ROLE / CREATE DATABASE statement can have executed.
    assert version_probes == []
    assert connections == []
    assert statements == []


@pytest.mark.parametrize(
    "conninfo",
    [
        f"host=db.example port=5432 dbname=postgres user=admin password={ADMIN_SECRET} "
        "service=redirected",
        f"passfile=/tmp/{UNSUPPORTED_VALUE}.conf dbname=postgres",
    ],
)
def test_provision_refuses_keyword_value_conninfo_before_probing_or_connecting(
    monkeypatch, conninfo
):
    """A keyword/value conninfo cannot smuggle an unsupported key past the gate.

    The rejection has to happen before ``require_pg16_16``, because that probe
    already opens a libpq connection, and libpq would apply a ``service`` (or
    a ``passfile``) itself without this fixture ever seeing the key.
    """
    version_probes: list[str] = []
    connections: list[tuple] = []
    statements: list[str] = []

    monkeypatch.setattr(pg_support, "require_pg16_16", version_probes.append)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: (
            connections.append((args, kwargs)) or _RecordingConnection(statements)
        ),
    )

    with pytest.raises(ValueError) as exc:
        pg_support.provision(conninfo)

    message = str(exc.value)
    assert "postgresql://" in message
    # Refused, never echoed: neither the indirection value nor the password.
    assert UNSUPPORTED_VALUE not in message
    assert ADMIN_SECRET not in message
    assert version_probes == []
    assert connections == []
    assert statements == []


def test_provision_still_cleans_up_when_setup_fails_after_it_begins(monkeypatch):
    """Validation must not disturb the existing half-provisioned cleanup."""
    statements: list[str] = []
    dropped: list[Provisioned] = []

    class _FailingConnection(_RecordingConnection):
        def execute(self, statement, params=None):
            if _render(statement).startswith("CREATE DATABASE"):
                raise RuntimeError("simulated CREATE DATABASE failure")
            return super().execute(statement, params)

    monkeypatch.setattr(pg_support, "require_pg16_16", lambda url: None)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _FailingConnection(statements),
    )
    monkeypatch.setattr(pg_support, "drop", dropped.append)

    with pytest.raises(RuntimeError, match="simulated CREATE DATABASE failure"):
        pg_support.provision("postgresql://admin@db.example/postgres")

    assert len(dropped) == 1
    assert dropped[0].database.startswith("sn145_")
    assert any(statement.startswith("CREATE ROLE") for statement in statements)
    assert not any(statement.startswith("CREATE DATABASE") for statement in statements)


def test_provisioned_role_urls_use_the_generated_credentials():
    """The fixture's own accessors, not just the helper, take precedence."""
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example:5432/postgres", "sn145_abcd1234"
    )

    migrator = _effective(prov.migrator_url)
    assert migrator["user"] == prov.migrator_role
    assert migrator["password"] == prov.migrator_password
    assert migrator["dbname"] == prov.database

    app = _effective(prov.app_url)
    assert app["user"] == prov.app_role
    assert app["password"] == prov.app_password
    assert app["dbname"] == prov.database

    admin = _effective(prov.admin_database_url)
    assert admin["user"] == "admin"
    assert admin["password"] == ADMIN_SECRET
    assert admin["dbname"] == prov.database


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://admin@db.example/postgres?dbname=one&dbname=two",
        "postgresql://admin@db.example/postgres?database=one&database=two",
        "postgresql://admin@db.example/postgres?dbname=one&database=two",
        f"postgresql://admin@db.example/postgres?user=admin&user={ADMIN_SECRET}",
    ],
)
def test_provision_refuses_an_ambiguous_admin_url_before_probing(monkeypatch, url):
    """A repeated or conflicting target key is refused before any side effect.

    ``_derived_url`` detected this only when ``admin_database_url`` was
    evaluated for the ACL connection - after the version probe and after
    ``CREATE ROLE``/``CREATE DATABASE``. Cleanup made the late rejection
    non-destructive, not equivalent to never acting at all.
    """
    version_probes: list[str] = []
    connections: list[tuple] = []
    statements: list[str] = []

    monkeypatch.setattr(pg_support, "require_pg16_16", version_probes.append)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: (
            connections.append((args, kwargs)) or _RecordingConnection(statements)
        ),
    )

    with pytest.raises(ValueError) as exc:
        pg_support.provision(url)

    message = str(exc.value)
    assert "repeats" in message or "names the database twice" in message
    assert ADMIN_SECRET not in message
    # Ordering proof: nothing was probed, connected to, or executed.
    assert version_probes == []
    assert connections == []
    assert statements == []


def test_provision_still_accepts_one_database_override(monkeypatch):
    """A single valid ``?dbname=`` convenience stays supported."""
    version_probes: list[str] = []
    statements: list[str] = []

    monkeypatch.setattr(pg_support, "require_pg16_16", version_probes.append)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _RecordingConnection(statements),
    )

    url = "postgresql://admin@db.example/postgres?dbname=postgres"
    prov = pg_support.provision(url)

    assert version_probes == [url]
    assert prov.database.startswith("sn145_")
    assert any(statement.startswith("CREATE DATABASE") for statement in statements)


CLEANUP_NOTE = "cleanup of the disposable database also failed"


def test_provision_preserves_the_setup_error_when_cleanup_fails(monkeypatch):
    """A failing ``drop()`` must not replace the error that stopped setup."""
    statements: list[str] = []
    cleanup_attempts: list[Provisioned] = []

    class _FailingConnection(_RecordingConnection):
        def execute(self, statement, params=None):
            if _render(statement).startswith("CREATE DATABASE"):
                raise RuntimeError("simulated CREATE DATABASE failure")
            return super().execute(statement, params)

    def failing_drop(prov):
        cleanup_attempts.append(prov)
        raise pg_support.psycopg.OperationalError(
            f"cleanup could not connect to {prov.admin_url}"
        )

    monkeypatch.setattr(pg_support, "require_pg16_16", lambda url: None)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _FailingConnection(statements),
    )
    monkeypatch.setattr(pg_support, "drop", failing_drop)

    with pytest.raises(RuntimeError) as exc:
        pg_support.provision("postgresql://admin@db.example/postgres")

    # The original error type, message and traceback survive.
    assert str(exc.value) == "simulated CREATE DATABASE failure"
    assert exc.value.__traceback__ is not None
    # Cleanup was still attempted exactly once, and its failure is reported
    # separately instead of replacing the setup failure.
    assert len(cleanup_attempts) == 1
    notes = getattr(exc.value, "__notes__", [])
    assert len(notes) == 1
    assert CLEANUP_NOTE in notes[0]
    assert "OperationalError" in notes[0]
    # No credential or connection string reaches the note or the message.
    rendered = str(exc.value) + " ".join(notes)
    assert "postgresql://" not in rendered
    assert ADMIN_SECRET not in rendered


def test_provision_setup_error_is_unchanged_when_cleanup_succeeds(monkeypatch):
    """Successful cleanup leaves the setup error exactly as it was raised."""
    statements: list[str] = []
    dropped: list[Provisioned] = []

    class _FailingConnection(_RecordingConnection):
        def execute(self, statement, params=None):
            if _render(statement).startswith("CREATE DATABASE"):
                raise RuntimeError("simulated CREATE DATABASE failure")
            return super().execute(statement, params)

    monkeypatch.setattr(pg_support, "require_pg16_16", lambda url: None)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _FailingConnection(statements),
    )
    monkeypatch.setattr(pg_support, "drop", dropped.append)

    with pytest.raises(RuntimeError) as exc:
        pg_support.provision("postgresql://admin@db.example/postgres")

    assert str(exc.value) == "simulated CREATE DATABASE failure"
    assert len(dropped) == 1
    assert not getattr(exc.value, "__notes__", [])


def test_provision_schema_ready_preserves_the_setup_error_when_cleanup_fails(
    monkeypatch,
):
    """The same guarantee holds for the schema-ready entry point."""
    prov = Provisioned("postgresql://admin@db.example/postgres", "sn145_schema")
    cleanup_attempts: list[Provisioned] = []

    def failing_install(_prov):
        raise RuntimeError("simulated bootstrap-lease failure")

    def failing_drop(_prov):
        cleanup_attempts.append(_prov)
        raise pg_support.psycopg.OperationalError("cleanup connection refused")

    monkeypatch.setattr(pg_support, "provision", lambda *args, **kwargs: prov)
    monkeypatch.setattr(pg_support, "install_lease", failing_install)
    monkeypatch.setattr(pg_support, "drop", failing_drop)

    with pytest.raises(RuntimeError) as exc:
        pg_support.provision_schema_ready("postgresql://admin@db.example/postgres")

    assert str(exc.value) == "simulated bootstrap-lease failure"
    assert cleanup_attempts == [prov]
    notes = getattr(exc.value, "__notes__", [])
    assert len(notes) == 1
    assert CLEANUP_NOTE in notes[0]


@pytest.mark.parametrize(
    "raw",
    [
        "postgresql://admin@db.example:5432/postgres\n",
        "postgresql://admin@db.example:5432/postgres \r\n",
        "postgresql://admin@db.example:5432/postgres?sslmode=require&connect_timeout=5\n",
    ],
)
def test_provision_validates_and_connects_with_the_trimmed_admin_url(monkeypatch, raw):
    """Whitespace from an exported secret must not reach validation or libpq.

    ``ISSUE145_PG_ADMIN_URL`` is commonly exported with a trailing newline. An
    untrimmed value meant the endpoint checks inspected a string that ended in
    the newline - so a final query value carried it - while the same string was
    handed to libpq. Both now see one trimmed value.
    """
    stripped = raw.strip()
    validated: list[str] = []
    probes: list[str] = []
    connections: list[tuple] = []
    statements: list[str] = []

    monkeypatch.setattr(pg_support, "_validate_admin_url", validated.append)
    monkeypatch.setattr(pg_support, "require_pg16_16", probes.append)
    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: (
            connections.append((args, kwargs)) or _RecordingConnection(statements)
        ),
    )

    prov = pg_support.provision(raw)

    assert validated[0] == stripped
    # Later derivations of the same admin URL stay trimmed too.
    assert all(entry == entry.strip() for entry in validated)
    assert probes == [stripped]
    # Every connection this fixture opens is described by the trimmed value.
    assert connections
    assert connections[0][0][0] == stripped
    assert prov.admin_url == stripped


@pytest.mark.parametrize("suffix", ["\n", " \r\n", "\t"])
def test_derived_url_trims_the_admin_url_before_parsing(suffix):
    """A trailing newline must not become part of the last query value."""
    derived = _replace_database(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres"
        f"?connect_timeout=5{suffix}",
        "sn145_run",
    )

    assert derived == derived.strip()
    effective = _effective(derived)
    assert effective["connect_timeout"] == "5"
    assert effective["dbname"] == "sn145_run"


class _RoleDropFailure(_RecordingConnection):
    """A connection double whose ``DROP ROLE`` of one role is refused."""

    def __init__(self, statements: list[str], failing_role: str):
        super().__init__(statements)
        self.failing_role = failing_role

    def execute(self, statement, params=None):
        rendered = _render(statement)
        # Record first: the statement is evidence that the drop was attempted,
        # and the refusal is raised from here by the server in reality.
        self.statements.append(rendered)
        if rendered.startswith("DROP ROLE") and self.failing_role in rendered:
            raise pg_support.psycopg.errors.DependentObjectsStillExist(
                "role is still referenced by a grant"
            )
        return self


def test_drop_attempts_every_role_and_reports_the_survivors(monkeypatch):
    """One refused role drop must not leave the roles after it behind.

    The old loop aborted on the first ``psycopg.Error``, so a migrator role
    still referenced by a grant/ACL left the owner role (and any later role)
    in place with nothing recording which drop failed.
    """
    statements: list[str] = []
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres", "sn145_drop"
    )

    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _RoleDropFailure(statements, prov.migrator_role),
    )

    with pytest.raises(RuntimeError) as exc:
        pg_support.drop(prov)

    message = str(exc.value)
    assert prov.migrator_role in message
    assert prov.database in message
    assert "each remaining role was still attempted" in message
    # No credential or connection string reaches the error.
    assert ADMIN_SECRET not in message
    assert "postgresql://" not in message
    assert isinstance(exc.value.__cause__, pg_support.psycopg.errors.DependentObjectsStillExist)

    # Every role was attempted, in order: the refused migrator drop did not
    # skip the owner role queued after it.
    drops = [statement for statement in statements if statement.startswith("DROP ROLE")]
    assert len(drops) == 3
    migrator_index = next(i for i, s in enumerate(drops) if prov.migrator_role in s)
    owner_index = next(i for i, s in enumerate(drops) if prov.owner_role in s)
    assert owner_index > migrator_index


def test_cleanup_after_failure_still_attaches_the_single_drop_error(monkeypatch):
    """``drop()`` raises once, so the cleanup note keeps naming one type."""
    statements: list[str] = []
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres", "sn145_drop"
    )

    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _RoleDropFailure(statements, prov.migrator_role),
    )
    original = RuntimeError("simulated setup failure")

    pg_support._cleanup_after_failure(prov, original)

    notes = original.__notes__
    assert len(notes) == 1
    assert CLEANUP_NOTE in notes[0]
    assert "RuntimeError" in notes[0]
    assert ADMIN_SECRET not in notes[0]


class _DatabaseDropFailure(_RecordingConnection):
    """A connection double whose ``DROP DATABASE`` is refused."""

    def execute(self, statement, params=None):
        rendered = _render(statement)
        self.statements.append(rendered)
        if rendered.startswith("DROP DATABASE"):
            raise pg_support.psycopg.errors.ObjectInUse(
                "database is being accessed by other users"
            )
        return self


def test_drop_still_attempts_every_role_when_the_database_drop_fails(monkeypatch):
    """A refused database drop must not leave every role behind.

    ``DROP DATABASE`` used to run outside the per-role ``try``, so one refusal
    (a reconnecting session despite ``FORCE``, or a missing privilege) raised
    before the first ``DROP ROLE`` and left all three roles on the server with
    nothing recording it.
    """
    statements: list[str] = []
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres", "sn145_drop"
    )

    monkeypatch.setattr(
        pg_support.psycopg,
        "connect",
        lambda *args, **kwargs: _DatabaseDropFailure(statements),
    )

    with pytest.raises(RuntimeError) as exc:
        pg_support.drop(prov)

    message = str(exc.value)
    # The error names the surviving database and keeps the single-exception
    # contract the best-effort cleanup relies on.
    assert prov.database in message
    assert "each remaining role was still attempted" in message
    assert ADMIN_SECRET not in message
    assert "postgresql://" not in message
    assert isinstance(exc.value.__cause__, pg_support.psycopg.errors.ObjectInUse)

    # Every role drop was still attempted, after the failed database drop.
    drops = [statement for statement in statements if statement.startswith("DROP ROLE")]
    assert len(drops) == 3
    for role in (prov.app_role, prov.migrator_role, prov.owner_role):
        assert any(role in statement for statement in drops)


def test_env_pythonpath_points_at_the_backend_directory_from_any_cwd(
    tmp_path, monkeypatch
):
    """A subprocess started through ``env()`` must import ``app`` from anywhere.

    ``PYTHONPATH`` used to be ``os.getcwd()``, which only worked when pytest
    happened to run from ``backend/``.
    """
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres", "sn145_env"
    )
    monkeypatch.chdir(tmp_path)

    assert tmp_path != BACKEND_DIR
    assert prov.env()["PYTHONPATH"] == str(BACKEND_DIR)


def test_env_is_hermetic_about_ambient_strikenova_configuration(monkeypatch):
    """No ambient ``STRIKENOVA_*`` setting may configure the subprocess.

    ``env()`` used to start from ``dict(os.environ)`` and override six keys, so
    an exported ``STRIKENOVA_MIGRATION_TARGET_ALIASES``, a stale
    ``STRIKENOVA_OWNER_ROLE``, a provider marker read by ``config.py`` or the
    retired rehearsal switch still reached the child — a subprocess that did
    not describe the database this fixture provisioned.
    """
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres", "sn145_env"
    )
    monkeypatch.setenv(
        "STRIKENOVA_MIGRATION_TARGET_ALIASES",
        f"prod=postgresql://admin:{ADMIN_SECRET}@db.example/other",
    )
    monkeypatch.setenv("STRIKENOVA_OWNER_ROLE", "ambient_owner")
    monkeypatch.setenv("STRIKENOVA_DATABASE_PROVIDER", "neon")
    monkeypatch.setenv("STRIKENOVA_ALEMBIC_SCHEMA_REHEARSAL", "1")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    env = prov.env()

    # Every ambient value is gone, not merely overridden.
    for name in (
        "STRIKENOVA_MIGRATION_TARGET_ALIASES",
        "STRIKENOVA_DATABASE_PROVIDER",
        "STRIKENOVA_ALEMBIC_SCHEMA_REHEARSAL",
    ):
        assert name not in env
    # The fixture's own values are present.
    assert env["STRIKENOVA_OWNER_ROLE"] == prov.owner_role
    assert env["STRIKENOVA_MIGRATOR_ROLE"] == prov.migrator_role
    assert env["STRIKENOVA_RUNTIME_ROLE"] == prov.app_role
    assert env["DATABASE_URL"] == prov.app_url
    assert env["STRIKENOVA_MIGRATION_DATABASE_URL"] == prov.migrator_url
    assert env["STRIKENOVA_ENV"] == ""
    # The operating system's own environment still reaches the child.
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["PYTHONPATH"] == str(BACKEND_DIR)
    assert ADMIN_SECRET not in "".join(env.values())


def test_env_applies_explicit_overrides_last(monkeypatch):
    """A caller's explicit override still wins over the fixture defaults."""
    prov = Provisioned(
        f"postgresql://admin:{ADMIN_SECRET}@db.example/postgres", "sn145_env"
    )
    monkeypatch.setenv("STRIKENOVA_OWNER_ROLE", "ambient_owner")

    env = prov.env(
        STRIKENOVA_OWNER_ROLE="",
        DATABASE_URL="postgresql://override@db.example/override",
    )

    assert env["STRIKENOVA_OWNER_ROLE"] == ""
    assert env["DATABASE_URL"] == "postgresql://override@db.example/override"
    assert env["STRIKENOVA_MIGRATOR_ROLE"] == prov.migrator_role


def test_ipv6_host_with_a_zone_identifier_round_trips():
    """The derived URL must keep libpq's effective host unchanged.

    SQLAlchemy keeps the authority host exactly as the URI spelled it (it does
    not percent-decode ``%25``), so the derived URL must write it back
    verbatim. Re-encoding the host — the tempting "encode every component"
    fix — would double-encode the zone identifier and make libpq read
    ``fe80::1%25eth0`` instead of ``fe80::1%eth0``.
    """
    original = "postgresql://admin@[fe80::1%25eth0]:5432/postgres"
    derived = _role_url("sn145_app", ROLE_SECRET, original, "sn145_run")

    assert make_url(derived).host == "fe80::1%25eth0"
    assert _effective(derived)["host"] == _effective(original)["host"]
    assert _effective(derived)["host"] == "fe80::1%eth0"



def test_plus_stays_literal_in_a_database_query_value():
    """``+`` is a space to SQLAlchemy but a literal character to libpq.

    ``?dbname=a+b&database=a%20b`` therefore names ONE database to
    ``make_url(...).query`` and TWO different databases to the component that
    actually connects. The ambiguity check reads the raw query pairs for
    exactly this reason; reading SQLAlchemy's decoded view collapsed the two
    values into one and accepted the URL.
    """
    url = "postgresql://admin@db.example:5432/postgres?dbname=a+b&database=a%20b"

    assert make_url(url).query == {"dbname": "a b", "database": "a b"}
    assert _effective(
        "postgresql://admin@db.example:5432/postgres?dbname=a+b"
    )["dbname"] == "a+b"

    with pytest.raises(ValueError) as exc:
        _replace_database(url, "sn145_run")

    message = str(exc.value)
    assert "names the database twice" in message
    assert "dbname" in message and "database" in message
    # No query value (and no credential) is echoed back.
    assert "a+b" not in message
    assert "a b" not in message


def test_one_database_key_spelled_in_two_cases_is_rejected():
    """``dbname`` and ``DBNAME`` are the same key, so naming both is repeated.

    Both entry points normalise case: the repeated-key check counts lower-cased
    pairs and this conflicting-database loop lower-cases the key it stores, so
    neither an equal nor a different value can slip through as an
    unrecognised spelling.
    """
    for url in (
        "postgresql://admin@db.example/postgres?dbname=x&DBNAME=y",
        "postgresql://admin@db.example/postgres?dbname=x&DBNAME=x",
    ):
        with pytest.raises(ValueError) as exc:
            pg_support._reject_ambiguous_target_parameters(url)
        assert "repeats" in str(exc.value)
        assert "dbname" in str(exc.value)

        with pytest.raises(ValueError):
            _replace_database(url, "sn145_run")


@pytest.mark.parametrize(
    "url",
    [
        # One selector, literal '+'.
        "postgresql://admin@db.example/postgres?dbname=a+b",
        # One selector, the same value percent-encoded.
        "postgresql://admin@db.example/postgres?dbname=a%2Bb",
        # One selector with an encoded space.
        "postgresql://admin@db.example/postgres?dbname=a%20b",
        # Two selectors naming the same database: still unambiguous.
        "postgresql://admin@db.example/postgres?dbname=a%20b&database=a%20b",
        "postgresql://admin@db.example/postgres?dbname=a+b&database=a%2Bb",
    ],
)
def test_single_or_equivalent_database_selectors_stay_accepted(url):
    derived = _replace_database(url, "sn145_run")

    assert _effective(derived)["dbname"] == "sn145_run"


class _SequenceConnection:
    """A connection double that answers the sequence lookup from catalog values.

    ``sequence`` is the ``(relname, nspname)`` pair the catalog query returns,
    or ``None`` for a schema with no serial sequence.
    """

    def __init__(self, sequence):
        self.sequence = sequence
        self.queries: list[str] = []
        self.statements: list[str] = []

    def execute(self, statement, params=None):
        text = statement if isinstance(statement, str) else _render(statement)
        if "pg_get_serial_sequence" in text:
            self.queries.append(text)
            return self
        self.statements.append(text)
        return self

    def fetchone(self):
        return self.sequence

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_importer_grant_resolves_the_sequence_and_grants_only_what_it_uses(
    monkeypatch,
):
    """The grant follows ``pg_get_serial_sequence`` and never widens to ALL.

    ``USAGE`` covers ``nextval`` for ``INSERT ... RETURNING id`` and ``UPDATE``
    covers the importer's ``setval`` sequence repair. ``ALL`` (and therefore
    ``SELECT``/``TRUNCATE``) is not part of that minimum.
    """
    fake = _SequenceConnection(("renamed_exposure_seq", "public"))
    prov = Provisioned(
        "postgresql://admin@db.example/postgres", "sn145_seq", TOPOLOGY_A
    )
    monkeypatch.setattr(pg_support.psycopg, "connect", lambda *a, **k: fake)

    pg_support.grant_importer_write_privileges(prov)

    assert any("pg_get_serial_sequence" in query for query in fake.queries)
    # The table grant is the two verbs the rehearsals' SQL uses: INSERT for the
    # importer's ``executemany`` copy and DELETE for the rehearsal's
    # ``_clear_postgres_target``. No UPDATE and no TRUNCATE, which the code
    # under rehearsal never issues.
    table_grants = [
        statement for statement in fake.statements if " ON TABLE " in statement
    ]
    assert table_grants == [
        'GRANT INSERT, DELETE ON TABLE public."positions", '
        'public."paper_orders", public."strategy_leg_exposures" '
        'TO "sn145_seq_migrator"'
    ]
    assert not [s for s in table_grants if "UPDATE" in s or "TRUNCATE" in s]
    sequence_grants = [
        statement for statement in fake.statements if "SEQUENCE" in statement
    ]
    # The schema and relation are two identifier parameters, so the catalog
    # values can never be spliced into the statement as SQL text.
    assert sequence_grants == [
        'GRANT USAGE, UPDATE ON SEQUENCE "public"."renamed_exposure_seq" '
        'TO "sn145_seq_migrator"'
    ]
    assert all("GRANT ALL" not in statement for statement in fake.statements)


def test_importer_grant_fails_loudly_when_the_sequence_is_missing(monkeypatch):
    """A missing sequence is a schema-contract failure, not a skipped grant."""
    fake = _SequenceConnection(None)
    prov = Provisioned(
        "postgresql://admin@db.example/postgres", "sn145_seq", TOPOLOGY_A
    )
    monkeypatch.setattr(pg_support.psycopg, "connect", lambda *a, **k: fake)

    with pytest.raises(RuntimeError) as exc:
        pg_support.grant_importer_write_privileges(prov)

    assert "no id sequence" in str(exc.value)
    assert not [statement for statement in fake.statements if "SEQUENCE" in statement]


# ---------------------------------------------------------------------------
# PR #178 review remediation: ambient endpoint overrides
# ---------------------------------------------------------------------------


def test_ambient_pghostaddr_is_rejected_before_any_connection(monkeypatch):
    """libpq would silently reroute a validated scratch URL via PGHOSTADDR."""
    monkeypatch.setenv("PGHOSTADDR", "10.9.8.7")
    with pytest.raises(ValueError, match="PGHOSTADDR"):
        pg_support._validate_admin_url(
            "postgresql://user:secret@127.0.0.1:5432/postgres"
        )


def test_explicit_single_host_scratch_url_is_still_valid(monkeypatch):
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    pg_support._validate_admin_url(
        "postgresql://user:secret@127.0.0.1:5432/postgres"
    )


def test_multi_host_failover_authority_is_rejected_before_connecting(monkeypatch):
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    with pytest.raises(ValueError, match="one host"):
        pg_support._validate_admin_url(
            "postgresql://user:secret@h1,h2/postgres"
        )
