"""Unit tests for the PostgreSQL target safety guard.

These tests never connect to a database: they exercise the validation logic
directly and mock engine creation to prove unsafe targets are rejected before
any connection is attempted.
"""

from __future__ import annotations

import os

import pytest

from tests.postgres_target_guard import (
    OPT_IN_ENV,
    PostgresTargetUnsafeError,
    PostgresTestSkip,
    create_guarded_engine,
    create_isolated_schema,
    drop_isolated_schema,
    generate_test_schema_name,
    quote_schema_name,
    validate_postgres_test_target,
    validate_test_schema_name,
)

SAFE_URL = "postgresql+psycopg://tester:secret@127.0.0.1:5432/journal_close_test"


def test_missing_url_skips(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv(OPT_IN_ENV, raising=False)
    with pytest.raises(PostgresTestSkip):
        validate_postgres_test_target("")


def test_missing_opt_in_fails_closed():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(SAFE_URL, opt_in=None)


def test_sqlite_url_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "sqlite:///tmp/test.db", opt_in="1"
        )


def test_malformed_url_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target("not a url at all", opt_in="1")


def test_remote_host_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@db.example.com:5432/journal_close_test",
            opt_in="1",
        )


def test_host_with_staging_indicator_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@staging-db:5432/journal_close_test",
            opt_in="1",
        )


def test_generic_database_name_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@127.0.0.1:5432/postgres", opt_in="1"
        )


def test_database_name_with_production_indicator_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@127.0.0.1:5432/production_test",
            opt_in="1",
        )


def test_local_postgres_approved_name_passes():
    validate_postgres_test_target(SAFE_URL, opt_in="1")


def test_all_opt_in_conditions_satisfied_passes(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", SAFE_URL)
    monkeypatch.setenv(OPT_IN_ENV, "1")
    validate_postgres_test_target(os.getenv("TEST_DATABASE_URL", ""), opt_in=None)


def test_unsafe_target_does_not_create_engine(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+psycopg://u:p@remote.example:5432/x_test")
    monkeypatch.setenv(OPT_IN_ENV, "1")

    called = {"n": 0}

    def fake_create_engine(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("engine must not be created for unsafe target")

    monkeypatch.setattr("tests.postgres_target_guard.create_engine", fake_create_engine)
    with pytest.raises(PostgresTargetUnsafeError):
        create_guarded_engine()
    assert called["n"] == 0


def test_missing_url_create_engine_not_called(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv(OPT_IN_ENV, raising=False)

    called = {"n": 0}

    def fake_create_engine(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("engine must not be created without a URL")

    monkeypatch.setattr("tests.postgres_target_guard.create_engine", fake_create_engine)
    with pytest.raises(PostgresTestSkip):
        create_guarded_engine()
    assert called["n"] == 0


def test_approved_target_creates_engine(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", SAFE_URL)
    monkeypatch.setenv(OPT_IN_ENV, "1")

    called = {"n": 0}

    def fake_create_engine(*args, **kwargs):
        called["n"] += 1
        return object()

    monkeypatch.setattr("tests.postgres_target_guard.create_engine", fake_create_engine)
    result = create_guarded_engine()
    assert called["n"] == 1
    assert result is not None


def test_percent_encoded_credentials_pass():
    url = "postgresql+psycopg://user%40name:p%40ss@127.0.0.1:5432/journal_close_test"
    validate_postgres_test_target(url, opt_in="1")


def test_ipv6_loopback_passes():
    url = "postgresql+psycopg://u:p@[::1]:5432/journal_close_test"
    validate_postgres_test_target(url, opt_in="1")


def test_alternative_postgresql_dialect_passes():
    url = "postgresql+psycopg2://u:p@127.0.0.1:5432/journal_close_test"
    validate_postgres_test_target(url, opt_in="1")


def test_allowed_query_parameter_passes():
    url = "postgresql+psycopg://u:p@127.0.0.1:5432/journal_close_test?application_name=journal-close-test"
    validate_postgres_test_target(url, opt_in="1")


def test_forbidden_query_parameter_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@127.0.0.1:5432/journal_close_test?user=other",
            opt_in="1",
        )


def test_multi_host_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@127.0.0.1,127.0.0.2:5432/journal_close_test",
            opt_in="1",
        )


def test_missing_database_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@127.0.0.1:5432/", opt_in="1"
        )


def test_staging_like_database_rejected():
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(
            "postgresql+psycopg://u:p@127.0.0.1:5432/staging_close_test",
            opt_in="1",
        )


def test_local_approved_with_env_opt_in_passes(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", SAFE_URL)
    monkeypatch.setenv(OPT_IN_ENV, "1")
    validate_postgres_test_target(os.getenv("TEST_DATABASE_URL", ""), opt_in=None)


def test_generate_schema_name_is_unique_and_valid():
    names = {generate_test_schema_name() for _ in range(20)}
    assert len(names) == 20
    assert all(validate_test_schema_name(name) for name in names)


def test_validate_schema_name_rejects_unsafe_values():
    assert not validate_test_schema_name("public")
    assert not validate_test_schema_name("")
    assert not validate_test_schema_name("test_journal_close_not_hex")
    assert not validate_test_schema_name("test_journal_close_" + "g" * 32)
    assert not validate_test_schema_name("DROP TABLE x")


def test_quote_schema_name_rejects_invalid():
    with pytest.raises(PostgresTargetUnsafeError):
        quote_schema_name("public")


def test_create_isolated_schema_rejects_existing_schema():
    schema_name = generate_test_schema_name()

    class _Result:
        def scalar(self):
            return 1

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params=None):
            return _Result()

        def commit(self):
            raise AssertionError("commit must not run for an existing schema")

    class _Engine:
        def connect(self):
            return _Conn()

    with pytest.raises(PostgresTargetUnsafeError):
        create_isolated_schema(_Engine(), schema_name)


def test_create_isolated_schema_creates_only_named_schema():
    schema_name = generate_test_schema_name()
    calls = []

    class _Result:
        def scalar(self):
            return None

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params=None):
            calls.append(str(statement))
            return _Result()

        def commit(self):
            calls.append("COMMIT")

    class _Engine:
        def connect(self):
            return _Conn()

    assert create_isolated_schema(_Engine(), schema_name) is True
    assert any("CREATE SCHEMA" in call for call in calls)
    assert any(schema_name in call for call in calls)


def test_drop_isolated_schema_noop_when_not_created():
    calls = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params=None):
            calls.append(str(statement))

        def commit(self):
            calls.append("COMMIT")

    class _Engine:
        def connect(self):
            return _Conn()

    assert drop_isolated_schema(_Engine(), generate_test_schema_name(), created=False) is False
    assert calls == []


def test_drop_isolated_schema_drops_only_named_schema():
    schema_name = generate_test_schema_name()
    calls = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params=None):
            calls.append(str(statement))

        def commit(self):
            calls.append("COMMIT")

    class _Engine:
        def connect(self):
            return _Conn()

    assert drop_isolated_schema(_Engine(), schema_name, created=True) is True
    assert any("DROP SCHEMA" in call for call in calls)
    assert any(schema_name in call for call in calls)
