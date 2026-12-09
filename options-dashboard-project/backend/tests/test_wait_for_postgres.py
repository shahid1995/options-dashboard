"""The readiness helper must enforce its deadline and refuse defects.

``scripts/wait_for_postgres.py`` exists because a service container's
``pg_isready`` health check does not guarantee the job's mapped port is
reachable when the next step starts: connecting once turned that race into a
red job before pytest could write its ``.rc``/JUnit evidence.

Review 4841889191 rejected the first deadline fix: a clock read after an
operation returns only *notices* an overrun. Each attempt now runs in a forked
child that the parent kills at the deadline, so the tests below include real
blocking operations (a connect, a query and a teardown that each sleep far past
the deadline) and measure the parent's wall-clock return, not a mocked clock
that advances only after the blocking call has already returned.
"""

from __future__ import annotations

import importlib.util
import multiprocessing
import pathlib
import time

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
    """In-process fake connection used directly by ``probe_once``."""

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
    """``psycopg.connect`` replacement that fails a fixed number of times.

    ``multiprocessing`` gives the counter shared memory: each attempt runs in
    its own forked child, so a plain attribute would be incremented in a copy
    that dies with the child and every attempt would fail.
    """

    def __init__(self, failures, error_factory, before_success=None):
        self.failures = failures
        self.error_factory = error_factory
        self.before_success = before_success
        self._calls = multiprocessing.get_context("fork").Value("i", 0)

    @property
    def calls(self):
        return self._calls.value

    def __call__(self, url, **_kwargs):
        with self._calls.get_lock():
            self._calls.value += 1
            call = self._calls.value
        if self.before_success is not None:
            self.before_success(call)
        if call <= self.failures:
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
        URL,
        connect=connect,
        attempts=10,
        delay=0.01,
        deadline=30.0,
        sleep=sleeps.append,
    )
    assert attempt == 4
    # 3 failures -> 3 waits, each the configured delay.
    assert sleeps == [0.01, 0.01, 0.01]


def test_an_unspecified_sqlstate_is_treated_as_a_connection_failure():
    connect = _Failing(1, lambda: _operational(None))
    assert (
        wait.wait_for_postgres(
            URL, connect=connect, attempts=3, delay=0, deadline=30.0,
            sleep=lambda _s: None,
        )
        == 2
    )


def test_exhaustion_raises_a_bounded_failure():
    connect = _Failing(99, lambda: _operational("08001"))
    with pytest.raises(wait.RetryExhausted) as caught:
        wait.wait_for_postgres(
            URL, connect=connect, attempts=3, delay=0, deadline=30.0,
            sleep=lambda _s: None,
        )
    message = str(caught.value)
    assert "3 attempt(s)" in message
    assert "OperationalError" in message
    assert "08001" in message
    assert "not-printed" not in message
    assert connect.calls == 3


def test_a_deadline_stops_the_retries_before_the_attempt_budget():
    # started, then the first attempt's pre-probe read — already past the 10 s
    # deadline, so the loop stops BEFORE opening a connection.
    ticks = iter([0.0, 20.0, 100.0, 200.0, 300.0])
    connect = _Failing(99, lambda: _operational("08006"))
    with pytest.raises(wait.RetryExhausted):
        wait.wait_for_postgres(
            URL,
            connect=connect,
            attempts=10,
            delay=0,
            deadline=10.0,
            sleep=lambda _s: None,
            clock=lambda: next(ticks),
        )
    assert connect.calls == 0


def test_authentication_failure_is_not_retried():
    connect = _Failing(99, lambda: _operational("28P01"))
    with pytest.raises(psycopg.OperationalError) as caught:
        wait.wait_for_postgres(
            URL, connect=connect, attempts=10, deadline=30.0, sleep=lambda _s: None
        )
    assert caught.value.sqlstate == "28P01"
    assert connect.calls == 1


def test_missing_database_is_not_retried():
    connect = _Failing(99, lambda: _operational("3D000"))
    with pytest.raises(psycopg.OperationalError):
        wait.wait_for_postgres(
            URL, connect=connect, attempts=10, deadline=30.0, sleep=lambda _s: None
        )
    assert connect.calls == 1


def test_a_non_driver_error_is_never_swallowed():
    connect = _Failing(99, lambda: RuntimeError("unexpected"))
    with pytest.raises(RuntimeError) as caught:
        wait.wait_for_postgres(
            URL, connect=connect, attempts=10, deadline=30.0, sleep=lambda _s: None
        )
    # The child ran the fake connect, so the parent reports the type it saw
    # instead of a driver classification.
    assert "RuntimeError" in str(caught.value)
    assert connect.calls == 1


def test_a_successful_connection_must_serve_a_statement():
    conn = _Conn()
    wait.probe_once(URL, budget=5.0, connect=lambda _url, **_k: conn)
    assert conn.statements[-1] == "SELECT 1"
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


# ---------------------------------------------------------------------------
# Real blocked operations: the deadline must terminate them, not notice them
# ---------------------------------------------------------------------------


def _blocking_connect(seconds: float, block_on: str):
    """A connect double that blocks in connect, in the query, or in close."""

    class _Blocking:
        def execute(self, statement, params=None):
            if block_on == "query":
                time.sleep(seconds)
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            if block_on == "close":
                time.sleep(seconds)
            return False

    def connect(url, **_kwargs):
        if block_on == "connect":
            time.sleep(seconds)
        return _Blocking()

    return connect


def _assert_deadline_enforced(connect, budget: float) -> float:
    started = time.monotonic()
    with pytest.raises(wait.RetryExhausted):
        wait.wait_for_postgres(
            URL,
            connect=connect,
            attempts=3,
            delay=0,
            deadline=budget,
            sleep=lambda _s: None,
        )
    return time.monotonic() - started


def test_a_connect_that_blocks_past_the_deadline_is_killed():
    elapsed = _assert_deadline_enforced(
        _blocking_connect(60.0, "connect"), budget=1.0
    )
    assert elapsed < 10.0, f"the probe returned only after {elapsed:.1f}s"


def test_a_query_that_blocks_past_the_deadline_is_killed():
    elapsed = _assert_deadline_enforced(
        _blocking_connect(60.0, "query"), budget=1.0
    )
    assert elapsed < 10.0, f"the probe returned only after {elapsed:.1f}s"


def test_a_teardown_that_blocks_past_the_deadline_is_killed():
    elapsed = _assert_deadline_enforced(
        _blocking_connect(60.0, "close"), budget=1.0
    )
    assert elapsed < 10.0, f"the probe returned only after {elapsed:.1f}s"


def test_a_successful_probe_inside_the_deadline_reports_readiness():
    started = time.monotonic()
    assert (
        wait.wait_for_postgres(
            URL,
            connect=_blocking_connect(0.0, "none"),
            attempts=3,
            delay=0,
            deadline=30.0,
            sleep=lambda _s: None,
        )
        == 1
    )
    assert time.monotonic() - started < 10.0


def test_no_false_success_after_the_deadline_has_expired():
    """A probe that finished only after the budget is not readiness."""
    ticks = iter([0.0, 0.0, 20.0])
    with pytest.raises(wait.RetryExhausted):
        wait.wait_for_postgres(
            URL,
            connect=_blocking_connect(0.0, "none"),
            attempts=3,
            delay=0,
            deadline=1.0,
            sleep=lambda _s: None,
            clock=lambda: next(ticks),
        )


def test_the_retry_sleep_is_clamped_to_the_remaining_budget():
    """Review 4841889202: never sleep past the deadline."""
    now = [0.0]
    sleeps: list[float] = []
    connect = _Failing(1, lambda: _operational("08006"))

    def clock() -> float:
        now[0] += 0.1
        return now[0]

    attempt = wait.wait_for_postgres(
        URL,
        connect=connect,
        attempts=5,
        delay=100.0,
        deadline=2.0,
        sleep=sleeps.append,
        clock=clock,
    )
    assert attempt == 2
    # The requested delay is 100 s; only the budget left is slept.
    assert sleeps and sleeps[0] == pytest.approx(1.9, abs=0.2)


def test_the_statement_timeout_reflects_the_budget_left_after_connecting():
    """Review 4841889191: the query timeout must be the REMAINING budget."""
    now = [0.0]
    executed: list[tuple[str, tuple]] = []

    class _SlowConnect:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, *args):
            executed.append((sql, args))
            return None

    def connect(url, **kwargs):
        now[0] = 1.5  # 1.5 s of the 2 s budget spent connecting
        return _SlowConnect()

    wait.probe_once(URL, budget=2.0, connect=connect, clock=lambda: now[0])
    timeout_param = [
        args[0][0] for sql, args in executed if "set_config" in sql
    ][0]
    # 2000 ms budget - 1500 ms spent connecting = 500 ms left.
    assert timeout_param == "500"
