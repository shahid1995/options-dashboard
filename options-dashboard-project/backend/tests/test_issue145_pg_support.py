"""URL derivation for the disposable PostgreSQL 16.16 fixture.

No test here connects to a database: every assertion is about the conninfo the
derived URL produces, read through the same parsers the fixture uses
(SQLAlchemy 2.0 ``make_url`` and psycopg 3/libpq ``conninfo_to_dict``).

The regression these tests lock in: ``_derived_url`` used to *drop* query-form
``user``/``password`` while replacing the database, so a working administrator
URL such as ``postgresql:///postgres?user=admin&password=...&host=...`` lost the
credentials that had just connected successfully.
"""

from __future__ import annotations

import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import make_url

from tests.issue145_pg_support import (
    Provisioned,
    _derived_url,
    _replace_database,
    _role_url,
)

ADMIN_SECRET = "s3cr3t-admin-pw"
ROLE_SECRET = "r0le-generated-pw"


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
