"""Wait, with a bounded retry, for the disposable PostgreSQL service container.

A GitHub Actions ``services:`` container's ``pg_isready`` health check proves
the server accepted connections inside the container; it does not prove the
job's mapped port is reachable the moment the next step starts. Connecting once
turned that small race into a red job *before* pytest ran, so no ``.rc`` or
JUnit report was written and the gate failed on missing evidence instead of on
a test result.

This helper retries only transient, connection-level failures
(:class:`psycopg.OperationalError` with no SQLSTATE, a ``08`` class SQLSTATE or
``57P03``/``53300``), within a finite attempt count and deadline. Anything else
— a wrong password (``28P01``), a missing database (``3D000``), a permission
error (``42501``) — is a configuration defect and is raised immediately, so a
misconfigured run fails fast instead of looking slow.

It prints no DSN, host, user or password: only the attempt number, the elapsed
time and, per failure, the exception type and SQLSTATE.

Deadline enforcement (review 4841889191)
----------------------------------------
Reading a monotonic clock after an operation returns only *notices* an
overrun; it cannot stop the operation. ``connect_timeout`` bounds connection
establishment and ``statement_timeout`` bounds server-side execution, but
neither bounds a stalled client-side read, a half-open socket or a blocking
``close()`` — libpq has no per-statement socket timeout, so a probe can block
past the budget in C code that Python cannot interrupt.

Each attempt therefore runs in a child process: ``fork`` where the platform has
it, ``spawn`` otherwise (Windows, where a forked child would also duplicate the
parent's handles). The parent waits at most the remaining budget and then kills
the child, so a connection that never returns, a query that never returns and a
teardown that never returns all cost at most the budget. The child reports what
happened through a pipe (success, exception type, SQLSTATE, retryability); the
parent applies the retry policy and the retry sleep, both bounded by what is
left of the deadline.
"""

from __future__ import annotations

import math
import multiprocessing
import os
import time
from typing import NamedTuple

import psycopg

ADMIN_ENV = "ISSUE145_PG_ADMIN_URL"

#: Enough attempts for a slow container start (~60 s at the default delay),
#: still finite so a genuinely broken service fails the step.
DEFAULT_ATTEMPTS = 30
DEFAULT_DELAY_SECONDS = 2.0
DEFAULT_DEADLINE_SECONDS = 90.0

#: SQLSTATEs worth retrying: connection exceptions, the server still starting
#: up, and a momentarily full connection slot. An ``OperationalError`` with no
#: SQLSTATE is a client-side connection failure (refused, DNS, timeout).
_RETRYABLE_SQLSTATES = frozenset({"57P03", "53300"})


class RetryExhausted(RuntimeError):
    """The server did not become reachable within the bounded retry budget."""


class _BudgetSpent(RuntimeError):
    """The remaining budget ran out before the probe could be attempted."""


class _DeadlineExceeded(RuntimeError):
    """The parent killed an attempt that outlived the remaining budget."""


class _Outcome(NamedTuple):
    """What one bounded attempt produced, as the parent sees it.

    A NamedTuple rather than a dataclass: the test harness loads this file
    through a private import spec, and ``@dataclass`` resolves the defining
    module through ``sys.modules``, which that loader does not register.
    """

    ok: bool = False
    error_type: str | None = None
    sqlstate: str | None = None
    retryable: bool = False
    is_driver: bool = False
    timed_out: bool = False


def is_retryable(exc: BaseException) -> bool:
    """True for a transient readiness/connection failure, never for a defect."""
    if not isinstance(exc, psycopg.OperationalError):
        return False
    state = getattr(exc, "sqlstate", None)
    if state is None:
        return True
    return state.startswith("08") or state in _RETRYABLE_SQLSTATES


def _statement_timeout_option(milliseconds: int) -> str:
    """A libpq connection option that bounds every statement of the session.

    Passed as a connection option rather than run as the session's first
    statement: the first statement had no bound of its own, and the timeout it
    installed was derived from a budget read before the connect.
    """
    return f"-c statement_timeout={max(1, int(milliseconds))}"


def probe_once(
    url: str,
    *,
    budget: float,
    connect=None,
    clock=time.monotonic,
) -> None:
    """Connect and run ``SELECT 1``, bounded by ``budget`` seconds.

    Intended to run inside the bounded child process. ``connect`` and ``clock``
    are injectable so the timeout arithmetic can be exercised directly; the
    wall-clock bound itself is the parent's job, because a blocked libpq call
    cannot be interrupted from inside this function.
    """
    connect = psycopg.connect if connect is None else connect
    started = clock()
    if budget <= 0:
        raise _BudgetSpent()
    connect_timeout = max(1, min(5, int(math.ceil(budget))))
    with connect(
        url,
        connect_timeout=connect_timeout,
        options=_statement_timeout_option(int(budget * 1000)),
    ) as conn:
        # Connection establishment consumes part of the budget. The statement
        # timeout is derived from what is LEFT, not from the budget read before
        # the connect call.
        left = budget - (clock() - started)
        if left <= 0:
            raise _BudgetSpent()
        # Parameterised on purpose: PostgreSQL's ``SET`` does not accept bind
        # parameters, but ``set_config(name, value, is_local)`` does.
        # ``is_local=True`` keeps the timeout transaction-scoped.
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)",
            (str(max(1, int(left * 1000))),),
        )
        conn.execute("SELECT 1")


def _report(pipe, outcome: _Outcome) -> None:
    """Send the outcome as a primitive tuple.

    A tuple, not the NamedTuple instance: the test harness loads this file
    through a private import spec, so pickling a class defined here would fail
    in the child ("import of module ... failed").
    """
    pipe.send(tuple(outcome))


def _child(pipe, url: str, budget: float, connect) -> None:  # pragma: no cover
    """Run one probe in a forked child and report the result, never a DSN."""
    try:
        probe_once(url, budget=budget, connect=connect)
    except _BudgetSpent:
        _report(pipe, _Outcome(retryable=True, timed_out=True))
    except psycopg.Error as exc:
        _report(
            pipe,
            _Outcome(
                error_type=type(exc).__name__,
                sqlstate=getattr(exc, "sqlstate", None),
                retryable=is_retryable(exc),
                is_driver=True,
            ),
        )
    except BaseException as exc:  # noqa: BLE001 - reported, then discarded
        _report(pipe, _Outcome(error_type=type(exc).__name__, is_driver=False))
    else:
        _report(pipe, _Outcome(ok=True))
    finally:
        try:
            pipe.close()
        except Exception:  # pragma: no cover - defensive
            pass


def _child_spawn(pipe, url: str, budget: float) -> None:  # pragma: no cover
    """Run one probe in a SPAWNED child (the Windows/macOS path).

    ``psycopg.connect`` is resolved inside the child: a spawned child only
    receives picklable arguments, and the real driver is imported there anyway.
    """
    _child(pipe, url, budget, psycopg.connect)


def _child_context():
    """The process context for one attempt, and whether it is ``fork``.

    ``fork`` is preferred: it inherits the injected ``connect`` (a test double
    may close over state) without pickling. Where ``fork`` does not exist —
    Windows, where a forked process would also risk duplicating the parent's
    sockets and handles — ``spawn`` gives the same hard wall-clock bound: the
    parent still only waits the remaining budget and then kills the child, so
    a blocked connect, query or teardown costs at most the budget.

    Fail closed only when NO process context exists: silently degrading to an
    unbounded call is exactly the defect this helper exists to fix.
    """
    methods = multiprocessing.get_all_start_methods()
    if "fork" in methods:
        return multiprocessing.get_context("fork"), True
    if "spawn" in methods:
        return multiprocessing.get_context("spawn"), False
    raise RuntimeError(
        "the PostgreSQL readiness probe needs a process context (fork or "
        "spawn) to enforce its wall-clock deadline; this platform has none"
    )


def run_bounded(url: str, budget: float, connect) -> _Outcome:
    """One attempt in a child process, killed when ``budget`` seconds elapse.

    A process is the only mechanism here that reliably terminates a blocked
    C-level call (libpq connect/recv/close) and a blocked Python call alike: the
    parent's ``kill`` cannot be ignored. Returns an outcome that says whether
    the attempt succeeded, failed retryably, failed permanently, or was killed
    at the deadline.

    A ``fork`` context carries the injected ``connect`` into the child; a
    ``spawn`` context (Windows) cannot pickle a test double, so it uses the
    real driver and refuses a custom connector instead of silently ignoring it.
    """
    context, forked = _child_context()
    if not forked and connect is not None and connect is not psycopg.connect:
        raise RuntimeError(
            "a custom connector cannot cross a spawn process boundary (this "
            "platform has no 'fork' start method); pass no connector or run on "
            "a platform with 'fork'"
        )
    receive, send = context.Pipe(duplex=False)
    if forked:
        target, args = _child, (send, url, budget, connect)
    else:
        target, args = _child_spawn, (send, url, budget)
    process = context.Process(
        target=target,
        args=args,
        daemon=True,
    )
    # Review 4853428129: the budget clock starts BEFORE ``process.start()``.
    # Forking/importing the child costs real time, and polling with the full
    # remaining budget ignored it, so the caller could observe the result after
    # its own deadline.
    started = time.monotonic()
    process.start()
    send.close()
    try:
        remaining = max(0.0, budget - (time.monotonic() - started))
        finished = receive.poll(remaining)
        if not finished:
            return _Outcome(
                error_type=_DeadlineExceeded.__name__,
                retryable=True,
                is_driver=False,
                timed_out=True,
            )
        try:
            return _Outcome(*receive.recv())
        except EOFError:  # pragma: no cover - child died before reporting
            return _Outcome(error_type="ChildExit", retryable=True)
    finally:
        receive.close()
        if process.is_alive():
            # Blocked past the deadline: terminate hard IMMEDIATELY (no grace
            # join before the kill, which would add its wait to the deadline),
            # then reap with a bounded join.
            process.kill()
            process.join(5.0)
        else:
            process.join(0.05)


def wait_for_postgres(
    url: str,
    *,
    connect=None,
    attempts: int | None = None,
    delay: float | None = None,
    deadline: float | None = None,
    sleep=None,
    clock=None,
    runner=None,
) -> int:
    """Return the attempt number on which the server answered, or raise.

    A successful connection must also execute a trivial statement, so a port
    that accepts TCP but cannot serve a query is not reported as ready.

    The defaults are resolved here rather than at definition time so a caller
    (or a test) can substitute the driver, the clock or the budget. The budget
    is always finite: ``attempts`` and ``deadline`` bound the loop, and every
    attempt — connect, query and teardown — runs inside ``runner``, which kills
    it when the remaining budget is spent.
    """
    connect = psycopg.connect if connect is None else connect
    attempts = DEFAULT_ATTEMPTS if attempts is None else attempts
    delay = DEFAULT_DELAY_SECONDS if delay is None else delay
    deadline = DEFAULT_DEADLINE_SECONDS if deadline is None else deadline
    sleep = time.sleep if sleep is None else sleep
    clock = time.monotonic if clock is None else clock
    runner = run_bounded if runner is None else runner
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    started = clock()
    last: _Outcome | None = None
    for attempt in range(1, attempts + 1):
        # The deadline covers the WHOLE probe, not only connection setup.
        remaining = deadline - (clock() - started)
        if remaining <= 0:
            break
        outcome = runner(url, remaining, connect)
        if outcome.ok:
            if clock() - started >= deadline:
                # The probe completed only because it returned just as the
                # budget ended: readiness after the deadline is not readiness.
                last = _Outcome(
                    error_type=_DeadlineExceeded.__name__, timed_out=True
                )
                break
            return attempt
        if outcome.timed_out:
            # Killed at the deadline: the budget is gone, so there is nothing
            # left to retry with.
            last = outcome
            break
        if not outcome.is_driver:
            # ``is_driver`` is False for anything that is not a psycopg error:
            # an injectable connect that raised RuntimeError, or a killed
            # child. Only driver errors may be classified as retryable.
            raise RuntimeError(
                f"the PostgreSQL readiness probe raised a non-driver error "
                f"({outcome.error_type}); SQLSTATE {outcome.sqlstate or 'none'}"
            )
        if not outcome.retryable:
            # Re-raise a credential/configuration defect instead of retrying it.
            error = psycopg.OperationalError(
                f"{outcome.error_type}; SQLSTATE {outcome.sqlstate or 'none'}"
            )
            error.sqlstate = outcome.sqlstate  # type: ignore[attr-defined]
            raise error
        last = outcome
        if attempt == attempts or clock() - started >= deadline:
            break
        # Review 4841889202: never sleep past the deadline. With 0.5 s left a
        # full default delay would already overrun the budget before the next
        # check could stop the loop.
        sleep(min(delay, max(0.0, deadline - (clock() - started))))
    raise RetryExhausted(
        f"the PostgreSQL service did not accept a connection within {attempts} "
        f"attempt(s); last failure {last.error_type if last else 'none'} "
        f"(SQLSTATE {(last.sqlstate if last else None) or 'none'})"
    )


def main() -> int:
    url = (os.environ.get(ADMIN_ENV) or "").strip()
    if not url:
        print(f"::error::{ADMIN_ENV} is not set; cannot wait for PostgreSQL")
        return 1
    try:
        attempt = wait_for_postgres(url)
    except RetryExhausted as exc:
        print(f"::error::{exc}")
        return 1
    except psycopg.Error as exc:
        # Not retried on purpose: a credential or configuration failure is not
        # a readiness race. Only the type and SQLSTATE are printed.
        state = getattr(exc, "sqlstate", None)
        print(
            "::error::the PostgreSQL service refused the connection for a "
            f"non-retryable reason ({type(exc).__name__}, SQLSTATE {state or 'none'})"
        )
        return 1
    print(f"PostgreSQL accepted a connection on attempt {attempt}")
    return 0


if __name__ == "__main__":  # pragma: no cover - script entry point
    raise SystemExit(main())
