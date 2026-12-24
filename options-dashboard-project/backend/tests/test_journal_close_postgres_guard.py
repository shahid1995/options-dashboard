"""Unit tests for the PostgreSQL target safety guard.

These tests never connect to a database: they exercise the validation logic
directly and mock engine creation to prove unsafe targets are rejected before
any connection is attempted.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.postgres_target_guard import (
    FORBIDDEN_ROUTING_ENV_VARS,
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
from tests.postgres_worker_outcomes import (
    WORKER_CLOSED,
    WORKER_DUPLICATE,
    WORKER_ERROR,
    _assert_worker_outcomes,
    _worker_result,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
SAFE_URL = "postgresql+psycopg://tester:secret@127.0.0.1:5432/journal_close_test"


@pytest.fixture(autouse=True)
def _clear_libpq_routing_env(monkeypatch):
    """Keep guard tests independent of the developer's libpq environment."""
    for name in FORBIDDEN_ROUTING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_missing_url_skips(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv(OPT_IN_ENV, raising=False)
    with pytest.raises(PostgresTestSkip):
        validate_postgres_test_target("")


def test_missing_opt_in_fails_closed(monkeypatch):
    monkeypatch.delenv(OPT_IN_ENV, raising=False)
    with pytest.raises(PostgresTargetUnsafeError):
        validate_postgres_test_target(SAFE_URL, opt_in=None)


def test_missing_opt_in_fails_closed_with_env_url_present(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", SAFE_URL)
    monkeypatch.delenv(OPT_IN_ENV, raising=False)
    with pytest.raises(PostgresTargetUnsafeError, match=OPT_IN_ENV):
        validate_postgres_test_target(os.getenv("TEST_DATABASE_URL", ""), opt_in=None)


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


def test_pghostaddr_absent_allows_safe_url():
    validate_postgres_test_target(SAFE_URL, opt_in="1")


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("PGHOSTADDR", "203.0.113.10"),
        ("PGHOSTADDR", "127.0.0.1"),
        ("PGHOSTADDR", "::1"),
        ("PGHOST", "db.example.com"),
        ("PGHOST", "127.0.0.1"),
        ("PGPORT", "6543"),
        ("PGSERVICE", "production-service"),
        ("PGSERVICEFILE", "/tmp/pg_service.conf"),
        ("PGSYSCONFDIR", "/tmp/pgconf"),
    ],
)
def test_libpq_routing_environment_overrides_rejected(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(PostgresTargetUnsafeError, match=variable):
        validate_postgres_test_target(SAFE_URL, opt_in="1")


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("PGHOSTADDR", "203.0.113.10"),
        ("PGSERVICE", "production-service"),
        ("PGSERVICEFILE", "/tmp/pg_service.conf"),
    ],
)
def test_routing_override_does_not_create_engine(
    monkeypatch, variable, value
):
    monkeypatch.setenv("TEST_DATABASE_URL", SAFE_URL)
    monkeypatch.setenv(OPT_IN_ENV, "1")
    monkeypatch.setenv(variable, value)
    called = {"n": 0}

    def fake_create_engine(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("engine must not be created for a routing override")

    monkeypatch.setattr(
        "tests.postgres_target_guard.create_engine", fake_create_engine
    )
    with pytest.raises(PostgresTargetUnsafeError, match=variable):
        create_guarded_engine()
    assert called["n"] == 0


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


# ---------------------------------------------------------------------------
# Worker outcome handling for the PostgreSQL concurrency integration test.
# These tests never connect to a database: they prove that worker outcomes
# are classified explicitly and that every failure mode fails the main test
# instead of being mistaken for the expected duplicate-close rejection.
# ---------------------------------------------------------------------------


def _outcome(role, status, price, error=None):
    return {
        "role": role,
        "status": status,
        "price": price,
        "trade": object(),
        "error": error,
    }


def test_worker_result_defaults_to_error_state():
    result = _worker_result("winner", 50.0)
    assert result["status"] == WORKER_ERROR
    assert result["error"] is None
    assert result["trade"] is None


def test_worker_outcomes_accept_closed_winner_and_duplicate_loser():
    _assert_worker_outcomes(
        _outcome("winner", WORKER_CLOSED, 50.0),
        _outcome("loser", WORKER_DUPLICATE, 40.0, "Leg already closed"),
    )


def test_worker_outcomes_reject_unexpected_winner_failure():
    with pytest.raises(AssertionError, match="unexpected winner failure"):
        _assert_worker_outcomes(
            _outcome("winner", WORKER_ERROR, 50.0, "OperationalError: boom"),
            _outcome("loser", WORKER_DUPLICATE, 40.0, "Leg already closed"),
        )


def test_worker_outcomes_reject_unexpected_loser_failure():
    with pytest.raises(AssertionError, match="unexpected loser failure"):
        _assert_worker_outcomes(
            _outcome("winner", WORKER_CLOSED, 50.0),
            _outcome("loser", WORKER_ERROR, 40.0, "ProgrammingError: bad"),
        )


def test_worker_outcomes_reject_swapped_roles():
    with pytest.raises(AssertionError, match="winner did not close"):
        _assert_worker_outcomes(
            _outcome("winner", WORKER_DUPLICATE, 50.0, "Leg already closed"),
            _outcome("loser", WORKER_CLOSED, 40.0),
        )
    with pytest.raises(AssertionError, match="loser did not receive"):
        _assert_worker_outcomes(
            _outcome("winner", WORKER_CLOSED, 50.0),
            _outcome("loser", WORKER_CLOSED, 40.0),
        )


def test_worker_outcomes_reject_missing_result():
    with pytest.raises(AssertionError, match="winner thread did not report"):
        _assert_worker_outcomes(
            None,
            _outcome("loser", WORKER_DUPLICATE, 40.0, "Leg already closed"),
        )


def test_worker_outcomes_reject_unverified_contention_failure():
    with pytest.raises(
        AssertionError, match="PostgreSQL lock contention was not observed"
    ):
        _assert_worker_outcomes(
            _outcome(
                "winner",
                WORKER_ERROR,
                50.0,
                "PostgreSQL lock contention was not observed",
            ),
            _outcome("loser", WORKER_CLOSED, 40.0),
        )


# ---------------------------------------------------------------------------
# Collection isolation for the guard unit tests.  The child pytest process
# runs with a configured safe URL, no concurrency opt-in, and a libpq routing
# override: collecting the guard tests must succeed because the guard module
# does not import the guarded integration module, while collecting the
# integration module must still fail closed at import time.
# ---------------------------------------------------------------------------


def _collection_env(*, test_database_url, enable_opt_in, routing_overrides=()):
    env = os.environ.copy()
    for name in (
        "TEST_DATABASE_URL",
        OPT_IN_ENV,
        *FORBIDDEN_ROUTING_ENV_VARS,
        "PYTEST_ADDOPTS",
        "PYTEST_CURRENT_TEST",
    ):
        env.pop(name, None)
    if test_database_url is not None:
        env["TEST_DATABASE_URL"] = test_database_url
    if enable_opt_in is not None:
        env[OPT_IN_ENV] = enable_opt_in
    for name, value in routing_overrides:
        env[name] = value
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_collection(env, target):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--collect-only",
            "-q",
            target,
        ],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_guard_module_collects_with_configured_url_missing_opt_in_and_routing_override():
    env = _collection_env(
        test_database_url=SAFE_URL,
        enable_opt_in=None,
        routing_overrides=(("PGHOSTADDR", "203.0.113.10"),),
    )
    result = _run_collection(env, "tests/test_journal_close_postgres_guard.py")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "test_guard_module_collects" in output


@pytest.mark.parametrize(
    ("routing_overrides", "expected_text"),
    [
        ((("PGHOSTADDR", "203.0.113.10"),), "PGHOSTADDR"),
        ((), OPT_IN_ENV),
    ],
)
def test_integration_module_still_fails_closed_during_collection(
    routing_overrides, expected_text
):
    env = _collection_env(
        test_database_url=SAFE_URL,
        enable_opt_in=None,
        routing_overrides=routing_overrides,
    )
    result = _run_collection(env, "tests/test_journal_close_postgres.py")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "PostgresTargetUnsafeError" in output
    assert expected_text in output
