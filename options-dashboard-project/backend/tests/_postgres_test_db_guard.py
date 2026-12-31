"""Fail-closed safety guard for destructive PostgreSQL integration tests.

``test_postgres_integration.py`` creates schema and runs
``TRUNCATE ... RESTART IDENTITY CASCADE`` against a real PostgreSQL server.
It must never be possible to point those operations at an application,
staging or production database, even by accident.

The guard is deliberately strict and fail-closed:

* the test target never comes from ``DATABASE_URL`` - only the dedicated
  ``TEST_POSTGRES_URL`` variable is accepted;
* the caller must explicitly opt in with ``TEST_POSTGRES_ALLOW_DESTRUCTIVE=1``;
* the backend must be PostgreSQL;
* the host must be loopback (``localhost``, ``127.0.0.1``, ``::1``);
* the database name must be in the dedicated test-database allowlist
  (``strikenova_test``);
* the target must not resolve to the same database as the application
  ``DATABASE_URL`.

Errors never include credentials, the full URL or a password.
"""

from __future__ import annotations

import os
from typing import NoReturn

from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import ArgumentError

TEST_POSTGRES_URL_ENV = "TEST_POSTGRES_URL"
TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV = "TEST_POSTGRES_ALLOW_DESTRUCTIVE"
APP_DATABASE_URL_ENV = "DATABASE_URL"

#: The only database names destructive integration tests may target.
ALLOWED_TEST_DATABASE_NAMES = frozenset({"strikenova_test"})

#: Destructive test databases must live on this machine.
ALLOWED_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: libpq environment variables that can override the validated connection
#: target. PGHOSTADDR supplies the network address even when the URL (or
#: PGHOST) names localhost, and PGSERVICE/PGSERVICEFILE can inject connection
#: defaults. Any non-empty routing override is refused (fail closed).
LIBPQ_ROUTING_ENV_VARS = (
    "PGHOSTADDR",
    "PGHOST",
    "PGPORT",
    "PGSERVICE",
    "PGSERVICEFILE",
)


class UnsafeTestDatabaseError(RuntimeError):
    """The configured PostgreSQL target is not an approved test database."""


def _loopback_canonical(host: str | None) -> str:
    value = (host or "").strip().lower()
    if value in {"localhost", "127.0.0.1", "::1"}:
        return "loopback"
    return value


def _reject(reason: str) -> NoReturn:
    raise UnsafeTestDatabaseError(
        f"Refusing destructive PostgreSQL test operation: {reason}"
    )


def validate_destructive_test_database(
    test_url: str | None = None,
    *,
    app_database_url: str | None = None,
    allow_destructive: str | None = None,
) -> str:
    """Validate and return the dedicated destructive-test PostgreSQL URL.

    Explicit keyword arguments override the environment (used by tests).
    Raises :class:`UnsafeTestDatabaseError` for anything that is not an
    explicitly opted-in, loopback, allowlisted test database.
    """
    if test_url is None:
        test_url = os.getenv(TEST_POSTGRES_URL_ENV, "")
    if allow_destructive is None:
        allow_destructive = os.getenv(TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV, "")
    if app_database_url is None:
        app_database_url = os.getenv(APP_DATABASE_URL_ENV, "")

    if not isinstance(test_url, str) or not test_url.strip():
        _reject(f"{TEST_POSTGRES_URL_ENV} is not set")

    if allow_destructive != "1":
        _reject(
            f"explicit destructive-test opt-in missing "
            f"(set {TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV}=1)"
        )

    # libpq reads PG* environment variables as connection defaults. They are
    # checked even when an explicit URL is supplied, because libpq still
    # consults them for parameters the URL does not set (notably hostaddr).
    for env_name in LIBPQ_ROUTING_ENV_VARS:
        if (os.getenv(env_name) or "").strip():
            _reject(
                f"{env_name} is set; libpq routing environment overrides are "
                f"not allowed for destructive test databases"
            )

    try:
        url = make_url(test_url.strip())
    except (ArgumentError, TypeError, ValueError):
        _reject(f"{TEST_POSTGRES_URL_ENV} is not a valid database URL")

    if url.get_backend_name() != "postgresql":
        _reject(f"{TEST_POSTGRES_URL_ENV} must use the PostgreSQL backend")

    # libpq-style query parameters (host, hostaddr, port, dbname, service, ...)
    # can redirect a connection or override the validated target. Refuse any
    # query string and keep TEST_POSTGRES_URL a plain, inspectable URL.
    if url.query:
        _reject(f"{TEST_POSTGRES_URL_ENV} must not contain query parameters")

    host = url.host or ""
    if host.strip().lower() not in ALLOWED_LOOPBACK_HOSTS:
        _reject(
            f"host {host!r} is not an approved loopback host "
            f"(allowed: {sorted(ALLOWED_LOOPBACK_HOSTS)})"
        )

    database = (url.database or "").strip()
    if not database:
        _reject("database name is missing")
    if database not in ALLOWED_TEST_DATABASE_NAMES:
        _reject(
            f"database {database!r} is not an approved destructive-test database "
            f"(allowed: {sorted(ALLOWED_TEST_DATABASE_NAMES)})"
        )

    # Never allow the destructive test target to be the application database.
    # Compare by target (database + loopback host) rather than string identity
    # so 'localhost' vs '127.0.0.1' and query-string differences cannot bypass it.
    # Fail closed when DATABASE_URL is set but cannot be understood: an
    # unparseable application URL, or a PostgreSQL URL with no explicit host
    # (libpq would default to a local socket/loopback target), cannot be
    # proven distinct from the destructive test database.
    if app_database_url:
        try:
            app_url = make_url(app_database_url)
        except (ArgumentError, TypeError, ValueError):
            _reject(
                f"{APP_DATABASE_URL_ENV} is not a valid database URL; "
                f"cannot verify {TEST_POSTGRES_URL_ENV} is a distinct database"
            )
        app_backend = app_url.get_backend_name()
        if app_backend == "postgresql":
            # libpq query parameters (host, hostaddr, port, dbname, service,
            # ...) can redirect the application connection independently of
            # the parsed host/database. Fail closed rather than compare only
            # the pre-query components.
            if app_url.query:
                _reject(
                    f"{APP_DATABASE_URL_ENV} PostgreSQL URL contains query "
                    f"parameters; cannot verify {TEST_POSTGRES_URL_ENV} is a "
                    f"distinct database"
                )
            app_host = (app_url.host or "").strip()
            if not app_host:
                _reject(
                    f"{APP_DATABASE_URL_ENV} PostgreSQL URL has no explicit host; "
                    f"cannot verify {TEST_POSTGRES_URL_ENV} is a distinct database"
                )
            app_db = (app_url.database or "").strip()
            if not app_db:
                _reject(
                    f"{APP_DATABASE_URL_ENV} PostgreSQL URL has no database name; "
                    f"cannot verify {TEST_POSTGRES_URL_ENV} is a distinct database"
                )
            if (
                app_db == database
                and _loopback_canonical(app_host)
                == _loopback_canonical(url.host)
            ):
                _reject(
                    f"{TEST_POSTGRES_URL_ENV} reuses the application "
                    f"{APP_DATABASE_URL_ENV} database {database!r}"
                )

    return test_url.strip()
