"""URL derivation for the disposable PostgreSQL 16.16 fixture.

No test here connects to a database: every assertion is about the conninfo the
derived URL produces, read through the same parsers the fixture uses
(SQLAlchemy 2.0 ``make_url`` and psycopg 3/libpq ``conninfo_to_dict``).

The regression these tests lock in: ``_derived_url`` used to *drop* query-form
``user``/``password`` while replacing the database, so a working administrator
URL such as ``postgresql:///postgres?user=admin&password=...&host=...`` lost the
credentials that had just connected successfully.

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
        "postgresql:///postgres"
        f"?user=admin&password={ADMIN_SECRET}&host=db.example&port=5432"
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
        f"postgresql:///postgres?host=db.example&port=5432&user=admin&password={ADMIN_SECRET}",
    ],
)
def test_role_url_replaces_the_administrator_credentials(original):
    derived = _role_url("sn145_run_migrator", ROLE_SECRET, original, "sn145_run")

    effective = _effective(derived)
    assert effective["user"] == "sn145_run_migrator"
    assert effective["password"] == ROLE_SECRET
    assert effective["dbname"] == "sn145_run"
    assert ADMIN_SECRET not in derived


def test_query_form_host_and_port_are_preserved():
    original = (
        "postgresql://admin@ignored.example/postgres"
        "?host=real.example&port=6432&sslmode=require&connect_timeout=7"
    )
    derived = _replace_database(original, "sn145_run")

    effective = _effective(derived)
    assert effective["host"] == "real.example"
    assert effective["port"] == "6432"
    assert effective["sslmode"] == "require"
    assert effective["connect_timeout"] == "7"
    assert effective["dbname"] == "sn145_run"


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
