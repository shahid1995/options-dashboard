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
"""

from __future__ import annotations

import os
import time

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


def is_retryable(exc: BaseException) -> bool:
    """True for a transient readiness/connection failure, never for a defect."""
    if not isinstance(exc, psycopg.OperationalError):
        return False
    state = getattr(exc, "sqlstate", None)
    if state is None:
        return True
    return state.startswith("08") or state in _RETRYABLE_SQLSTATES


def wait_for_postgres(
    url: str,
    *,
    connect=None,
    attempts: int | None = None,
    delay: float | None = None,
    deadline: float | None = None,
    sleep=None,
    clock=None,
) -> int:
    """Return the attempt number on which the server answered, or raise.

    A successful connection must also execute a trivial statement, so a port
    that accepts TCP but cannot serve a query is not reported as ready.

    The defaults are resolved here rather than at definition time so a caller
    (or a test) can substitute the driver, the clock or the budget. The budget
    is always finite: ``attempts`` and ``deadline`` bound the loop, and the
    loop also stops as soon as either is reached.
    """
    connect = psycopg.connect if connect is None else connect
    attempts = DEFAULT_ATTEMPTS if attempts is None else attempts
    delay = DEFAULT_DELAY_SECONDS if delay is None else delay
    deadline = DEFAULT_DEADLINE_SECONDS if deadline is None else deadline
    sleep = time.sleep if sleep is None else sleep
    clock = time.monotonic if clock is None else clock
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    started = clock()
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        # The deadline covers the WHOLE probe, not only connection setup: a
        # server that accepts the socket and then stalls before SELECT 1 (or
        # during close) must not run past it. The remaining budget bounds the
        # connect timeout, the server-side statement timeout and the floor
        # delay between attempts.
        remaining = deadline - (clock() - started)
        if remaining <= 0:
            break
        try:
            connect_timeout = max(1, min(5, int(remaining) or 1))
            # Review 4841889191: ``connect_timeout`` bounds only connection
            # establishment and the server-side timeout used to be set by the
            # FIRST statement of the session, which therefore had no bound at
            # all. Pass the statement timeout as a connection OPTION so the
            # server applies it before any statement runs, and recompute the
            # remaining budget after connecting so the query gets what is
            # left rather than the budget read before the connect.
            connect_options = f"-c statement_timeout={max(1, int(remaining * 1000))}"
            with connect(
                url, connect_timeout=connect_timeout, options=connect_options
            ) as conn:
                remaining = deadline - (clock() - started)
                if remaining <= 0:
                    # The connection itself consumed the budget: report
                    # exhaustion instead of probing a server that may stall.
                    break
                # Parameterised on purpose: PostgreSQL's ``SET`` does not
                # accept bind parameters, but ``set_config(name, value,
                # is_local)`` does. ``is_local=True`` keeps the timeout
                # transaction-scoped, and the numeric value is bound as a
                # parameter instead of being interpolated into the statement
                # text. The value is the budget left after connecting.
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(max(1, int(remaining * 1000))),),
                )
                conn.execute("SELECT 1")
            if clock() - started >= deadline:
                # The probe completed only after the budget was spent: report
                # exhaustion rather than readiness.
                break
            return attempt
        except psycopg.Error as exc:
            if not is_retryable(exc):
                raise
            last = exc
        if attempt == attempts or clock() - started >= deadline:
            break
        # Review 4841889202: never sleep past the deadline. With 0.5 s left a
        # full default delay would already overrun the budget before the next
        # check could stop the loop.
        sleep(min(delay, max(0.0, deadline - (clock() - started))))
    raise RetryExhausted(
        f"the PostgreSQL service did not accept a connection within {attempts} "
        f"attempt(s); last failure {type(last).__name__} "
        f"(SQLSTATE {getattr(last, 'sqlstate', None) or 'none'})"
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
