"""The readiness helper must retry races and refuse configuration errors.

``scripts/wait_for_postgres.py`` exists because a service container's
``pg_isready`` health check does not guarantee the job's mapped port is
reachable when the next step starts: connecting once turned that race into a
red job before pytest could write its ``.rc``/JUnit evidence. These tests drive
the helper with a fake ``connect`` so every branch is deterministic and no
server is involved.
"""

from __future__ import annotations

import importlib.util
import pathlib

import psycopg
import pytest

SCRIPT_PATH = (
    pathlib.Path(__file__).resolve().parents[1] / "scripts" / "wait_for_postgres.py"
)


def _load_helper():
    spec = importlib.util.spec_from_file_location(
        "wait_for_postgres_under_test", SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wait = _load_helper()

URL = "postgresql://postgres:not-printed@127.0.0.1:5432/postgres"


class _Conn:
    def __init__(self):
        self.statements = []
        self.params = []

    def execute(self, statement, params=None):
        self.statements.append(statement)
        self.params.append(params)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _Failing:
    """``psycopg.connect`` replacement that fails a fixed number of times."""

    def __init__(self, failures, error_factory, before_success=None):
        self.failures = failures
        self.error_factory = error_factory
        self.before_success = before_success
        self.calls = 0

    def __call__(self, url, **_kwargs):
        self.calls += 1
        if self.before_success is not None:
            self.before_success(self.calls)
        if self.calls <= self.failures:
            raise self.error_factory()
        return _Conn()


def _operational(state=None):
    error = psycopg.OperationalError("connection refused")
    error.sqlstate = state
    return error


def test_transient_connection_refusal_is_retried_until_it_succeeds():
    sleeps: list[float] = []
    connect = _Failing(3, lambda: _operational("08006"))
    attempt = wait.wait_for_postgres(
        URL, connect=connect, attempts=10, delay=0.5, sleep=sleeps.append
    )
    assert attempt == 4
    # 3 failures -> 3 waits, each the configured delay.
    assert sleeps == [0.5, 0.5, 0.5]


def test_an_unspecified_sqlstate_is_treated_as_a_connection_failure():
    connect = _Failing(1, lambda: _operational(None))
    assert wait.wait_for_postgres(URL, connect=connect, attempts=3, sleep=lambda _s: None) == 2


def test_exhaustion_raises_a_bounded_failure():
    connect = _Failing(99, lambda: _operational("08001"))
    try:
        wait.wait_for_postgres(
            URL, connect=connect, attempts=3, delay=0, sleep=lambda _s: None
        )
    except wait.RetryExhausted as exc:
        message = str(exc)
        assert "3 attempt(s)" in message
        assert "OperationalError" in message
        assert "08001" in message
        assert "not-printed" not in message
    else:
        raise AssertionError("exhausting the bounded retry must raise")
    assert connect.calls == 3


def test_a_deadline_stops_the_retries_before_the_attempt_budget():
    # started, then the first attempt's pre-probe read — already past the 10 s
    # deadline, so the loop stops BEFORE opening a connection.
    ticks = iter([0.0, 20.0, 100.0, 200.0, 300.0])

    connect = _Failing(99, lambda: _operational("08006"))
    try:
        wait.wait_for_postgres(
            URL,
            connect=connect,
            attempts=10,
            delay=0,
            deadline=10.0,
            sleep=lambda _s: None,
            clock=lambda: next(ticks),
        )
    except wait.RetryExhausted:
        pass
    else:
        raise AssertionError("the deadline must end the retry loop")
    # The deadline now bounds the WHOLE probe, so the first attempt is not even
    # started once the remaining budget is exhausted.
    assert connect.calls == 0


def test_authentication_failure_is_not_retried():
    connect = _Failing(99, lambda: _operational("28P01"))
    try:
        wait.wait_for_postgres(URL, connect=connect, attempts=10, sleep=lambda _s: None)
    except psycopg.OperationalError as exc:
        assert exc.sqlstate == "28P01"
    else:
        raise AssertionError("a credential failure must not be retried")
    assert connect.calls == 1


def test_missing_database_is_not_retried():
    connect = _Failing(99, lambda: _operational("3D000"))
    try:
        wait.wait_for_postgres(URL, connect=connect, attempts=10, sleep=lambda _s: None)
    except psycopg.OperationalError:
        pass
    else:
        raise AssertionError("a missing database is a configuration defect")
    assert connect.calls == 1


def test_a_non_driver_error_is_never_swallowed():
    connect = _Failing(99, lambda: RuntimeError("unexpected"))
    try:
        wait.wait_for_postgres(URL, connect=connect, attempts=10, sleep=lambda _s: None)
    except RuntimeError:
        pass
    else:
        raise AssertionError("only driver errors may be classified")


def test_a_successful_connection_must_serve_a_statement():
    conn = _Conn()
    wait.wait_for_postgres(URL, connect=lambda _url, **_k: conn, attempts=1)
    assert conn.statements[-1] == "SELECT 1"
    # Bound through set_config rather than interpolated into a SET statement.
    timeout_index = next(
        i for i, s in enumerate(conn.statements)
        if s.startswith("SELECT set_config('statement_timeout'")
    )
    # The value is bound, not interpolated, and it is transaction-local.
    assert conn.params[timeout_index]
    assert conn.params[timeout_index][0].isdigit()
    assert conn.statements[timeout_index].endswith(", true)")
    assert not any(s.startswith("SET statement_timeout") for s in conn.statements)


def test_main_reports_a_non_retryable_failure_without_the_dsn(monkeypatch, capsys):
    monkeypatch.setenv(wait.ADMIN_ENV, URL)
    monkeypatch.setattr(
        wait.psycopg, "connect", _Failing(99, lambda: _operational("28P01"))
    )
    assert wait.main() == 1
    printed = capsys.readouterr().out
    assert "non-retryable" in printed
    assert "28P01" in printed
    assert "not-printed" not in printed
    assert "postgresql://" not in printed


def test_main_fails_when_the_admin_url_is_missing(monkeypatch, capsys):
    monkeypatch.delenv(wait.ADMIN_ENV, raising=False)
    assert wait.main() == 1
    assert wait.ADMIN_ENV in capsys.readouterr().out


def test_main_reports_exhaustion_as_an_error(monkeypatch, capsys):
    monkeypatch.setenv(wait.ADMIN_ENV, URL)
    monkeypatch.setattr(
        wait.psycopg, "connect", _Failing(99, lambda: _operational("08006"))
    )
    monkeypatch.setattr(wait, "DEFAULT_ATTEMPTS", 2)
    monkeypatch.setattr(wait, "DEFAULT_DELAY_SECONDS", 0)
    assert wait.main() == 1
    assert "::error::" in capsys.readouterr().out


def test_the_deadline_bounds_a_probe_that_stalls_after_connecting():
    """A server that accepts the socket but stalls the query must not run free.

    The previous loop only checked the deadline between attempts, so a
    ``SELECT 1`` (or the close) that never returned could hold the step until
    the job timeout. The probe now carries the remaining budget into a
    server-side statement timeout and re-checks the deadline after the probe.
    """
    helper = _load_helper()
    now = [0.0]

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, *args):
            if sql.strip() == "SELECT 1":
                now[0] += 500.0  # the query stalled far past the deadline
            return None

    with pytest.raises(helper.RetryExhausted):
        helper.wait_for_postgres(
            "postgresql://user:secret@127.0.0.1:5432/postgres",
            connect=lambda url, **kw: _Conn(),
            attempts=3,
            delay=0,
            deadline=90,
            sleep=lambda seconds: None,
            clock=lambda: now[0],
        )
    assert now[0] >= 90


def test_a_probe_inside_the_deadline_still_succeeds():
    helper = _load_helper()

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, *args):
            return None

    assert (
        helper.wait_for_postgres(
            "postgresql://user:secret@127.0.0.1:5432/postgres",
            connect=lambda url, **kw: _Conn(),
            attempts=3,
            delay=0,
            deadline=90,
            sleep=lambda seconds: None,
            clock=lambda: 0.0,
        )
        == 1
    )


def test_the_retry_sleep_is_clamped_to_the_remaining_budget():
    """Review 4841889202: never sleep past the deadline.

    A retry with 1.8 s of budget left must sleep 1.8 s, not the full default
    delay (which would overrun the budget before the next deadline check).
    """
    helper = _load_helper()
    now = [0.0]
    sleeps: list[float] = []

    class _FailingOnce:
        calls = 0

        def __call__(self, url, **kwargs):
            _FailingOnce.calls += 1
            if _FailingOnce.calls == 1:
                raise _operational("08006")
            return _Conn()

    def clock() -> float:
        now[0] += 0.1
        return now[0]

    attempt = helper.wait_for_postgres(
        "postgresql://user:secret@127.0.0.1:5432/postgres",
        connect=_FailingOnce(),
        attempts=5,
        delay=100.0,
        deadline=2.0,
        sleep=sleeps.append,
        clock=clock,
    )
    assert attempt == 2
    # The requested delay is 100 s; only the ~1.7 s of budget left is slept.
    assert sleeps and sleeps[0] == pytest.approx(1.7, abs=0.1)


def test_the_statement_timeout_reflects_the_budget_left_after_connecting():
    """Review 4841889191: the query timeout must be the REMAINING budget.

    Connection establishment consumes part of the deadline. The server-side
    statement timeout has to be derived from what is left, not from the
    budget read before the connect call.
    """
    helper = _load_helper()
    now = [0.0]
    executed: list[tuple[str, tuple]] = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, *args):
            executed.append((sql, args))
            return None

    def connect(url, **kwargs):
        now[0] = 1.5  # 1.5 s of the 2 s budget spent connecting
        return _Conn()

    assert (
        helper.wait_for_postgres(
            "postgresql://user:secret@127.0.0.1:5432/postgres",
            connect=connect,
            attempts=3,
            delay=0,
            deadline=2.0,
            sleep=lambda seconds: None,
            clock=lambda: now[0],
        )
        == 1
    )
    timeout_param = [
        args[0][0] for sql, args in executed if "set_config" in sql
    ][0]
    assert timeout_param == "500"
