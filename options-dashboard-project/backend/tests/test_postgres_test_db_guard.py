"""Safety-boundary tests for the destructive PostgreSQL test guard.

These tests never connect to PostgreSQL. They prove that unapproved targets
are rejected before any engine is created and before any SQL (including
``TRUNCATE`) can execute.
"""

from __future__ import annotations

import pytest

from tests import test_postgres_integration as pg_mod
from tests._postgres_test_db_guard import (
    LIBPQ_ROUTING_ENV_VARS,
    TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV,
    TEST_POSTGRES_URL_ENV,
    UnsafeTestDatabaseError,
    validate_destructive_test_database,
)

APPROVED_URL = "postgresql+psycopg://test:test@localhost:5432/strikenova_test"
SECRET_PASSWORD = "super-secret-password-should-not-appear"


@pytest.fixture(autouse=True)
def _clean_guard_env(monkeypatch):
    monkeypatch.delenv(TEST_POSTGRES_URL_ENV, raising=False)
    monkeypatch.delenv(TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    # Keep guard tests hermetic on machines that export libpq connection
    # defaults (the guard itself fails closed when these are set).
    for env_name in LIBPQ_ROUTING_ENV_VARS:
        monkeypatch.delenv(env_name, raising=False)
    # The integration module captures its default target at import time (for
    # collection/skip logic). The CI postgres job exports an approved target,
    # so reset that captured value too and let each test set it explicitly.
    monkeypatch.setattr(pg_mod, "TEST_POSTGRES_URL", "")


def _set_env(monkeypatch, url=None, allow=None, app_url=None):
    if url is not None:
        monkeypatch.setenv(TEST_POSTGRES_URL_ENV, url)
        monkeypatch.setattr(pg_mod, "TEST_POSTGRES_URL", url)
    else:
        monkeypatch.setattr(pg_mod, "TEST_POSTGRES_URL", "")
    if allow is not None:
        monkeypatch.setenv(TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV, allow)
    if app_url is not None:
        monkeypatch.setenv("DATABASE_URL", app_url)


class TestGuardApprovesOnlyDedicatedTestTarget:
    def test_approved_loopback_test_database_with_opt_in_is_accepted(self):
        assert validate_destructive_test_database(
            APPROVED_URL, app_database_url="", allow_destructive="1"
        ) == APPROVED_URL
        for host in ("127.0.0.1", "[::1]"):
            url = f"postgresql+psycopg://test:test@{host}:5432/strikenova_test"
            assert validate_destructive_test_database(
                url, app_database_url="", allow_destructive="1"
            ) == url

    @pytest.mark.parametrize(
        "url,allow",
        [
            (None, "1"),
            ("", "1"),
            ("   ", "1"),
            (APPROVED_URL, None),
            (APPROVED_URL, ""),
            (APPROVED_URL, "0"),
            (APPROVED_URL, "true"),
            (APPROVED_URL, "yes"),
            (APPROVED_URL, "1 "),
        ],
    )
    def test_missing_test_url_or_explicit_opt_in_is_rejected(self, url, allow):
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database(
                url, app_database_url="", allow_destructive=allow
            )


class TestGuardRejectsUnsafeTargets:
    @pytest.mark.parametrize(
        "url",
        [
            # Ordinary application / default PostgreSQL database names.
            "postgresql+psycopg://test:test@localhost:5432/strikenova",
            "postgresql+psycopg://test:test@localhost:5432/options_dashboard",
            "postgresql+psycopg://test:test@localhost:5432/testdb",
            "postgresql+psycopg://test:test@localhost:5432/postgres",
            "postgresql+psycopg://test:test@localhost:5432/template1",
            # Staging / production lookalikes are not in the allowlist.
            "postgresql+psycopg://test:test@localhost:5432/strikenova_prod",
            "postgresql+psycopg://test:test@localhost:5432/strikenova_staging",
            "postgresql+psycopg://test:test@localhost:5432/strikenova_test_prod",
            "postgresql+psycopg://test:test@localhost:5432/prod",
            "postgresql+psycopg://test:test@localhost:5432/strikenova_test_backup",
        ],
    )
    def test_unexpected_database_name_is_rejected(self, url):
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database(
                url, app_database_url="", allow_destructive="1"
            )

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql+psycopg://test:test@db.example.com:5432/strikenova_test",
            "postgresql+psycopg://test:test@10.0.0.5:5432/strikenova_test",
            "postgresql+psycopg://test:test@192.168.1.20:5432/strikenova_test",
            "postgresql+psycopg://test:test@prod-db.internal:5432/strikenova_test",
            "postgresql+psycopg://test:test@localhost.evil.example:5432/strikenova_test",
            "postgresql+psycopg://test:test@host.docker.internal:5432/strikenova_test",
        ],
    )
    def test_non_loopback_host_is_rejected(self, url):
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database(
                url, app_database_url="", allow_destructive="1"
            )

    @pytest.mark.parametrize(
        "suffix",
        [
            "?host=db.example.com",
            "?hostaddr=10.0.0.5",
            "?port=6543",
            "?dbname=strikenova",
            "?service=production",
            "?sslmode=disable",
        ],
    )
    def test_query_parameters_cannot_redirect_the_test_connection(self, suffix):
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database(
                APPROVED_URL + suffix, app_database_url="", allow_destructive="1"
            )

    @pytest.mark.parametrize(
        "url",
        [
            "sqlite:///./strikenova_test.db",
            "mysql+pymysql://test:test@localhost:3306/strikenova_test",
            "not-a-url",
            "postgresql+psycopg://test:test@localhost:5432/",
        ],
    )
    def test_non_postgres_or_malformed_url_is_rejected(self, url):
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database(
                url, app_database_url="", allow_destructive="1"
            )

    @pytest.mark.parametrize(
        "app_url",
        [
            "postgresql+psycopg://app:app@localhost:5432/strikenova_test",
            "postgresql://app:app@127.0.0.1:5432/strikenova_test",
            "postgresql+psycopg://app:app@localhost:5432/strikenova_test?sslmode=disable",
        ],
    )
    def test_reusing_application_database_target_is_rejected(self, app_url):
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database(
                APPROVED_URL, app_database_url=app_url, allow_destructive="1"
            )

    @pytest.mark.parametrize(
        "app_url",
        [
            # Hostless PostgreSQL URLs default to a local socket/loopback
            # target, so they may point at the destructive test database.
            "postgresql+psycopg:///strikenova_test",
            "postgresql:///strikenova_test",
            # Even a different database name is ambiguous without an explicit
            # host: fail closed whenever the application host is unknown.
            "postgresql+psycopg:///strikenova",
            f"postgresql+psycopg://app:{SECRET_PASSWORD}@/strikenova_test",
        ],
    )
    def test_hostless_application_postgresql_url_fails_closed(self, app_url):
        with pytest.raises(UnsafeTestDatabaseError) as exc_info:
            validate_destructive_test_database(
                APPROVED_URL, app_database_url=app_url, allow_destructive="1"
            )
        message = str(exc_info.value)
        assert SECRET_PASSWORD not in message
        assert app_url not in message

    @pytest.mark.parametrize(
        "app_url",
        [
            "not-a-url",
            "://missing-scheme",
            "   ",
            f"postgresql+psycopg://app:{SECRET_PASSWORD}@localhost:notaport/strikenova_test",
            "postgresql+psycopg://[::1/strikenova_test",
            # PostgreSQL URL without a database name cannot be compared.
            "postgresql+psycopg://app:app@localhost:5432/",
            "postgresql+psycopg:///",
        ],
    )
    def test_malformed_application_database_url_fails_closed(self, app_url):
        with pytest.raises(UnsafeTestDatabaseError) as exc_info:
            validate_destructive_test_database(
                APPROVED_URL, app_database_url=app_url, allow_destructive="1"
            )
        message = str(exc_info.value)
        assert SECRET_PASSWORD not in message
        assert app_url not in message

    @pytest.mark.parametrize(
        "app_url",
        [
            # Query parameters can redirect libpq to the test database even
            # when the parsed host/database look different.
            (
                "postgresql+psycopg://app:app@db.example.com:5432/"
                "strikenova_test?host=localhost"
            ),
            (
                "postgresql+psycopg://app:app@localhost:5432/"
                "strikenova?dbname=strikenova_test"
            ),
            (
                f"postgresql+psycopg://app:{SECRET_PASSWORD}@db.example.com:5432/"
                "strikenova?service=production&host=127.0.0.1"
            ),
        ],
    )
    def test_postgresql_application_url_with_query_parameters_fails_closed(
        self, app_url
    ):
        with pytest.raises(UnsafeTestDatabaseError) as exc_info:
            validate_destructive_test_database(
                APPROVED_URL, app_database_url=app_url, allow_destructive="1"
            )
        message = str(exc_info.value)
        assert SECRET_PASSWORD not in message
        assert app_url not in message

    def test_malformed_or_hostless_application_env_fails_closed(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg:///strikenova_test")
        monkeypatch.setenv(TEST_POSTGRES_URL_ENV, APPROVED_URL)
        monkeypatch.setenv(TEST_POSTGRES_ALLOW_DESTRUCTIVE_ENV, "1")
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database()

        monkeypatch.setenv("DATABASE_URL", "not-a-url")
        with pytest.raises(UnsafeTestDatabaseError):
            validate_destructive_test_database()

    def test_application_database_on_a_different_database_is_allowed(self):
        assert validate_destructive_test_database(
            APPROVED_URL,
            app_database_url="postgresql+psycopg://app:app@localhost:5432/strikenova",
            allow_destructive="1",
        ) == APPROVED_URL
        assert validate_destructive_test_database(
            APPROVED_URL,
            app_database_url="postgresql+psycopg://app:app@db.example.com:5432/strikenova",
            allow_destructive="1",
        ) == APPROVED_URL
        for sqlite_url in (
            "sqlite:///./paper_journal.db",
            "sqlite+pysqlite:///:memory:",
            "sqlite://",
        ):
            assert validate_destructive_test_database(
                APPROVED_URL,
                app_database_url=sqlite_url,
                allow_destructive="1",
            ) == APPROVED_URL

    @pytest.mark.parametrize("env_name", LIBPQ_ROUTING_ENV_VARS)
    def test_libpq_routing_environment_override_is_rejected(self, monkeypatch, env_name):
        # PGHOSTADDR redirects the network address libpq connects to even when
        # the URL names localhost; PGSERVICE/PGSERVICEFILE can inject defaults.
        monkeypatch.setenv(env_name, "203.0.113.10")
        with pytest.raises(UnsafeTestDatabaseError) as exc_info:
            validate_destructive_test_database(
                APPROVED_URL, app_database_url="", allow_destructive="1"
            )
        message = str(exc_info.value)
        assert env_name in message
        assert APPROVED_URL not in message
        assert SECRET_PASSWORD not in message
        assert "test:test@" not in message

    def test_empty_libpq_routing_environment_variables_are_ignored(self, monkeypatch):
        for env_name in LIBPQ_ROUTING_ENV_VARS:
            monkeypatch.setenv(env_name, "")
        assert validate_destructive_test_database(
            APPROVED_URL, app_database_url="", allow_destructive="1"
        ) == APPROVED_URL

    def test_rejection_message_never_leaks_credentials(self):
        url = f"postgresql+psycopg://app:{SECRET_PASSWORD}@db.example.com:5432/strikenova"
        with pytest.raises(UnsafeTestDatabaseError) as exc_info:
            validate_destructive_test_database(
                url, app_database_url="", allow_destructive="1"
            )
        message = str(exc_info.value)
        assert SECRET_PASSWORD not in message
        assert "app:" not in message
        assert url not in message


class TestUnapprovedTargetCannotReachDestructiveSql:
    def test_rejected_target_never_creates_engine(self, monkeypatch):
        _set_env(
            monkeypatch,
            url="postgresql+psycopg://test:test@localhost:5432/strikenova",
            allow="1",
        )
        calls = []

        def exploding_create_engine(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("create_engine must not run for an unapproved target")

        monkeypatch.setattr(pg_mod.sqlalchemy, "create_engine", exploding_create_engine)
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._create_pg_engine()
        assert calls == []

    def test_application_database_url_alone_cannot_reach_engine(self, monkeypatch):
        # Even with DATABASE_URL pointing at PostgreSQL, the module ignores it:
        # TEST_POSTGRES_URL is absent, so nothing destructive can run.
        _set_env(
            monkeypatch,
            url=None,
            allow="1",
            app_url="postgresql+psycopg://app:app@localhost:5432/strikenova",
        )
        calls = []

        def exploding_create_engine(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("create_engine must not run without TEST_POSTGRES_URL")

        monkeypatch.setattr(pg_mod.sqlalchemy, "create_engine", exploding_create_engine)
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._create_pg_engine()
        assert calls == []

    def test_rejected_target_never_reaches_truncate_sql(self, monkeypatch):
        _set_env(
            monkeypatch,
            url="postgresql+psycopg://test:test@localhost:5432/strikenova_prod",
            allow="1",
        )
        events = []

        class FakeEngine:
            def begin(self):
                events.append("begin")
                raise AssertionError("TRUNCATE path must not be entered")

        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._truncate_ingestion_tables(FakeEngine())
        assert events == []

    def test_missing_opt_in_blocks_engine_and_truncate(self, monkeypatch):
        _set_env(monkeypatch, url=APPROVED_URL, allow=None)
        events = []

        def exploding_create_engine(*args, **kwargs):
            events.append("create_engine")
            raise AssertionError("opt-in missing: create_engine must not run")

        class FakeEngine:
            def begin(self):
                events.append("begin")
                raise AssertionError("opt-in missing: SQL must not run")

        monkeypatch.setattr(pg_mod.sqlalchemy, "create_engine", exploding_create_engine)
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._create_pg_engine()
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._truncate_ingestion_tables(FakeEngine())
        assert events == []

    def test_libpq_routing_override_blocks_engine_and_truncate(self, monkeypatch):
        # An otherwise approved target is still refused when libpq env routing
        # overrides (e.g. PGHOSTADDR pointing off-host) are exported.
        _set_env(monkeypatch, url=APPROVED_URL, allow="1")
        monkeypatch.setenv("PGHOSTADDR", "203.0.113.10")
        events = []

        def exploding_create_engine(*args, **kwargs):
            events.append("create_engine")
            raise AssertionError("routing override: create_engine must not run")

        class FakeEngine:
            def begin(self):
                events.append("begin")
                raise AssertionError("routing override: SQL must not run")

        monkeypatch.setattr(pg_mod.sqlalchemy, "create_engine", exploding_create_engine)
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._create_pg_engine()
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._truncate_ingestion_tables(FakeEngine())
        assert events == []

    def test_guard_is_checked_inside_the_integration_module_before_engine(self, monkeypatch):
        # The module reads only TEST_POSTGRES_URL, never DATABASE_URL.
        assert pg_mod.TEST_POSTGRES_URL == ""
        _set_env(monkeypatch, allow="1", app_url=APPROVED_URL)
        assert pg_mod.TEST_POSTGRES_URL == ""
        with pytest.raises(UnsafeTestDatabaseError):
            pg_mod._create_pg_engine()
