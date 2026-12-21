"""PostgreSQL concurrency verification for journal leg close.

Real PostgreSQL only.  The target is validated by
``tests.postgres_target_guard`` before any connection is opened; unsafe or
unauthorized targets fail closed.  Set TEST_DATABASE_URL to a dedicated local
PostgreSQL database whose name ends in ``_test`` (or starts with ``test_``)
and set STRIKENOVA_ENABLE_LOCAL_POSTGRES_CONCURRENCY_TEST=1 before running.

Each run creates one uniquely named PostgreSQL schema and creates every
application table only inside that schema.  Whole-database metadata operations
are not used, and cleanup drops only the schema created by the current run.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.db import Base
import app.models  # noqa: F401
from app.models import (
    BulkExitRecord,
    Leg,
    PaperOrder,
    PaperTransaction,
    Position,
    StrategyExecution,
    Trade,
)
from app.services.journal import LegClosedError, close_leg

from tests.postgres_target_guard import (
    create_isolated_schema,
    create_schema_bound_engine,
    drop_isolated_schema,
    generate_test_schema_name,
    validate_postgres_test_target,
)

DB_URL = os.getenv("TEST_DATABASE_URL", "").strip()
if DB_URL:
    # A present but unsafe target propagates and fails collection closed.
    # An absent URL is handled by a test-level skip in the fixture below.
    validate_postgres_test_target(DB_URL)

BASE_ENGINE = None
SCHEMA_NAME = generate_test_schema_name()

ISOLATED_ENGINE = None
IsolatedSession = None

USER_ID = "pg-close-leg-user"


@pytest.fixture(scope="module")
def isolated_schema():
    global BASE_ENGINE, ISOLATED_ENGINE, IsolatedSession

    if not DB_URL:
        pytest.skip("TEST_DATABASE_URL is not configured")

    created = False
    try:
        BASE_ENGINE = create_engine(DB_URL, pool_pre_ping=True)
        created = create_isolated_schema(BASE_ENGINE, SCHEMA_NAME)
        ISOLATED_ENGINE = create_schema_bound_engine(
            DB_URL,
            SCHEMA_NAME,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=10,
        )
        IsolatedSession = sessionmaker(
            bind=ISOLATED_ENGINE, autocommit=False, autoflush=False
        )
        Base.metadata.create_all(bind=ISOLATED_ENGINE)
        yield
    finally:
        if ISOLATED_ENGINE is not None:
            ISOLATED_ENGINE.dispose()
            ISOLATED_ENGINE = None
        IsolatedSession = None
        if BASE_ENGINE is not None:
            if created:
                drop_isolated_schema(BASE_ENGINE, SCHEMA_NAME, created=created)
            BASE_ENGINE.dispose()
            BASE_ENGINE = None


@pytest.fixture()
def seeded_trade(isolated_schema):
    assert IsolatedSession is not None
    session = IsolatedSession()
    now = datetime.now(timezone.utc)
    trade = Trade(
        user_id=USER_ID,
        symbol="NIFTY",
        strategy_tag="Postgres Close",
        status="open",
        entry_net=0.0,
        entry_at=now,
    )
    session.add(trade)
    session.flush()
    leg_one = Leg(
        trade_id=trade.id,
        symbol="NIFTY",
        expiration_date="2026-08-27",
        strike_price=25000,
        option_type="call",
        action="buy",
        premium=100.0,
        quantity=1,
        lot_size=65,
    )
    leg_two = Leg(
        trade_id=trade.id,
        symbol="NIFTY",
        expiration_date="2026-08-27",
        strike_price=24550,
        option_type="call",
        action="sell",
        premium=50.0,
        quantity=1,
        lot_size=65,
    )
    session.add_all([leg_one, leg_two])
    session.commit()
    trade_id = trade.id
    leg_id = leg_one.id
    other_leg_id = leg_two.id
    session.close()

    yield trade_id, leg_id, other_leg_id

    cleanup = IsolatedSession()
    try:
        cleanup.query(Leg).filter(Leg.trade_id == trade_id).delete()
        cleanup.query(Trade).filter(Trade.id == trade_id).delete()
        cleanup.commit()
    finally:
        cleanup.close()


def _wait_for_blocking(
    monitor_conn, loser_pid, winner_pid, timeout=10.0
):
    """Poll PostgreSQL until loser_pid is blocked by winner_pid."""
    deadline = time.monotonic() + timeout
    last_wait_type = None
    last_wait_event = None
    last_state = None
    last_blocking = []
    while time.monotonic() < deadline:
        blocking = monitor_conn.execute(
            text("SELECT pg_blocking_pids(:pid)"), {"pid": loser_pid}
        ).scalar()
        last_blocking = list(blocking or [])
        activity = monitor_conn.execute(
            text(
                "SELECT wait_event_type, wait_event, state "
                "FROM pg_stat_activity WHERE pid = :pid"
            ),
            {"pid": loser_pid},
        ).mappings().first()
        if activity is not None:
            last_wait_type = activity["wait_event_type"]
            last_wait_event = activity["wait_event"]
            last_state = activity["state"]
        if winner_pid in last_blocking and last_wait_type == "Lock":
            return True, {
                "blocking": last_blocking,
                "wait_event_type": last_wait_type,
                "wait_event": last_wait_event,
                "state": last_state,
            }
        time.sleep(0.05)
    return False, {
        "blocking": last_blocking,
        "wait_event_type": last_wait_type,
        "wait_event": last_wait_event,
        "state": last_state,
    }


WORKER_CLOSED = "closed"
WORKER_DUPLICATE = "duplicate"
WORKER_ERROR = "error"


def _worker_result(role: str, price: float) -> dict:
    """Return a fail-closed worker outcome record.

    A worker starts in the error state and moves to ``closed`` or
    ``duplicate`` only after the production call returns or raises the
    expected domain error.  Worker threads never assert; every assertion runs
    in the main pytest thread so an assertion failure cannot be caught and
    reported as an ordinary worker exception.
    """
    return {
        "role": role,
        "status": WORKER_ERROR,
        "price": price,
        "trade": None,
        "error": None,
    }


def _assert_worker_outcomes(winner_result, loser_result) -> None:
    """Evaluate both worker outcomes in the main test thread."""
    assert winner_result is not None, "winner thread did not report an outcome"
    assert loser_result is not None, "loser thread did not report an outcome"

    for result in (winner_result, loser_result):
        assert result["status"] != WORKER_ERROR, (
            f"unexpected {result['role']} failure: {result['error']}"
        )

    assert winner_result["status"] == WORKER_CLOSED, (
        f"winner did not close the leg: {winner_result!r}"
    )
    assert loser_result["status"] == WORKER_DUPLICATE, (
        "loser did not receive the expected duplicate-close rejection: "
        f"{loser_result!r}"
    )
    assert "Leg already closed" in (loser_result["error"] or ""), (
        f"loser rejection did not report an already-closed leg: {loser_result!r}"
    )


def test_close_leg_postgres_concurrent_duplicate_close(seeded_trade):
    trade_id, leg_id, other_leg_id = seeded_trade

    winner_locked = threading.Event()
    loser_pid_ready = threading.Event()
    contention_observed = threading.Event()
    contention_verified = {"value": False}
    results = [None, None]
    winner_pid = {}
    loser_pid = {}
    winner_session_closed = {"value": False}
    loser_session_closed = {"value": False}
    monitor_closed = {"value": False}

    def winner() -> None:
        result = _worker_result("winner", 50.0)
        session = None
        try:
            session = IsolatedSession()
            trade = session.execute(
                select(Trade).where(Trade.id == trade_id).with_for_update()
            ).scalar_one_or_none()
            if trade is None:
                result["error"] = "seeded trade was not found"
                return
            winner_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            winner_locked.set()
            if not contention_observed.wait(timeout=10):
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            if not contention_verified["value"]:
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            closed_trade = close_leg(USER_ID, trade_id, leg_id, 50.0, session)
            result.update(status=WORKER_CLOSED, trade=closed_trade)
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected winner error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            winner_session_closed["value"] = True
            results[0] = result

    def loser() -> None:
        result = _worker_result("loser", 40.0)
        session = None
        try:
            if not winner_locked.wait(timeout=10):
                result["error"] = "winner did not acquire the lock"
                return
            session = IsolatedSession()
            loser_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            loser_pid_ready.set()
            try:
                closed_trade = close_leg(
                    USER_ID, trade_id, leg_id, 40.0, session
                )
                result.update(status=WORKER_CLOSED, trade=closed_trade)
            except LegClosedError as exc:
                result.update(status=WORKER_DUPLICATE, error=str(exc))
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected loser error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            loser_session_closed["value"] = True
            results[1] = result

    t_winner = threading.Thread(target=winner, name="pg-close-winner")
    t_loser = threading.Thread(target=loser, name="pg-close-loser")
    t_winner.start()
    t_loser.start()

    try:
        assert winner_locked.wait(timeout=10), "winner did not acquire the lock"
        assert loser_pid_ready.wait(timeout=10), "loser did not start"

        with BASE_ENGINE.connect() as monitor_conn:
            blocked, diagnostics = _wait_for_blocking(
                monitor_conn,
                loser_pid["value"],
                winner_pid["value"],
                timeout=10.0,
            )
            monitor_closed["value"] = True

        # Release the winner only with the real observation result.  A failed
        # observation makes the winner return an error without closing.
        contention_verified["value"] = blocked
        contention_observed.set()

        t_winner.join(timeout=30)
        t_loser.join(timeout=30)

        assert blocked, (
            "loser was not blocked by winner: "
            f"loser_pid={loser_pid['value']}, "
            f"winner_pid={winner_pid['value']}, "
            f"diagnostics={diagnostics}"
        )
        assert not t_winner.is_alive(), "winner thread did not terminate"
        assert not t_loser.is_alive(), "loser thread did not terminate"

        winner_result, loser_result = results
        _assert_worker_outcomes(winner_result, loser_result)
        winner_price = winner_result["price"]

        assert winner_session_closed["value"] is True
        assert loser_session_closed["value"] is True

        session = IsolatedSession()
        try:
            leg = session.get(Leg, leg_id)
            assert leg is not None
            assert leg.exit_price == pytest.approx(winner_price)
            assert leg.exit_at is not None
            assert leg.realized_pnl == pytest.approx(
                (winner_price - 100.0) * 65
            )

            other_leg = session.get(Leg, other_leg_id)
            assert other_leg is not None
            assert other_leg.exit_at is None
            assert other_leg.exit_price is None

            trade = session.get(Trade, trade_id)
            assert trade is not None
            assert trade.status == "open"
            assert trade.exit_at is None

            assert session.query(StrategyExecution).count() == 0
            assert session.query(PaperOrder).count() == 0
            assert session.query(Position).count() == 0
            assert session.query(PaperTransaction).count() == 0
            assert session.query(BulkExitRecord).count() == 0
        finally:
            session.close()
    finally:
        contention_observed.set()
        t_winner.join(timeout=30)
        t_loser.join(timeout=30)

    assert monitor_closed["value"] is True


def test_close_leg_postgres_concurrent_different_legs_finalizes_trade(seeded_trade):
    trade_id, first_leg_id, second_leg_id = seeded_trade
    first_price = 60.0
    second_price = 40.0

    leader_locked = threading.Event()
    follower_pid_ready = threading.Event()
    contention_observed = threading.Event()
    contention_verified = {"value": False}
    results = [None, None]
    leader_pid = {}
    follower_pid = {}
    leader_session_closed = {"value": False}
    follower_session_closed = {"value": False}
    monitor_closed = {"value": False}

    def leader() -> None:
        result = _worker_result("leader", first_price)
        session = None
        try:
            session = IsolatedSession()
            trade = session.execute(
                select(Trade).where(Trade.id == trade_id).with_for_update()
            ).scalar_one_or_none()
            if trade is None:
                result["error"] = "seeded trade was not found"
                return
            leader_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            leader_locked.set()
            if not contention_observed.wait(timeout=10):
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            if not contention_verified["value"]:
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            closed_trade = close_leg(
                USER_ID, trade_id, first_leg_id, first_price, session
            )
            result.update(status=WORKER_CLOSED, trade=closed_trade)
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected leader error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            leader_session_closed["value"] = True
            results[0] = result

    def follower() -> None:
        result = _worker_result("follower", second_price)
        session = None
        try:
            if not leader_locked.wait(timeout=10):
                result["error"] = "leader did not acquire the lock"
                return
            session = IsolatedSession()
            follower_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            follower_pid_ready.set()
            closed_trade = close_leg(
                USER_ID, trade_id, second_leg_id, second_price, session
            )
            result.update(status=WORKER_CLOSED, trade=closed_trade)
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected follower error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            follower_session_closed["value"] = True
            results[1] = result

    t_leader = threading.Thread(target=leader, name="pg-diff-leader")
    t_follower = threading.Thread(target=follower, name="pg-diff-follower")
    t_leader.start()
    t_follower.start()

    try:
        assert leader_locked.wait(timeout=10), "leader did not acquire the lock"
        assert follower_pid_ready.wait(timeout=10), "follower did not start"

        with BASE_ENGINE.connect() as monitor_conn:
            blocked, diagnostics = _wait_for_blocking(
                monitor_conn,
                follower_pid["value"],
                leader_pid["value"],
                timeout=10.0,
            )
            monitor_closed["value"] = True

        # Release the leader only with the real observation result.  A failed
        # observation makes the leader return an error without closing.
        contention_verified["value"] = blocked
        contention_observed.set()

        t_leader.join(timeout=30)
        t_follower.join(timeout=30)

        assert blocked, (
            "follower was not blocked by leader: "
            f"follower_pid={follower_pid['value']}, "
            f"leader_pid={leader_pid['value']}, "
            f"diagnostics={diagnostics}"
        )
        assert not t_leader.is_alive(), "leader thread did not terminate"
        assert not t_follower.is_alive(), "follower thread did not terminate"

        for result in results:
            assert result is not None, "a worker did not report an outcome"
            assert result["status"] != WORKER_ERROR, (
                f"unexpected {result['role']} failure: {result['error']}"
            )
            assert result["status"] == WORKER_CLOSED, (
                f"{result['role']} did not close its leg: {result!r}"
            )

        leader_result, follower_result = results
        assert leader_result["price"] == pytest.approx(first_price)
        assert follower_result["price"] == pytest.approx(second_price)
        assert leader_session_closed["value"] is True
        assert follower_session_closed["value"] is True

        session = IsolatedSession()
        try:
            first_leg = session.get(Leg, first_leg_id)
            second_leg = session.get(Leg, second_leg_id)
            assert first_leg is not None
            assert second_leg is not None
            assert first_leg.exit_price == pytest.approx(first_price)
            assert second_leg.exit_price == pytest.approx(second_price)
            assert first_leg.exit_at is not None
            assert second_leg.exit_at is not None
            assert first_leg.realized_pnl == pytest.approx(
                (first_price - 100.0) * 65
            )
            assert second_leg.realized_pnl == pytest.approx(
                (50.0 - second_price) * 65
            )

            trade = session.get(Trade, trade_id)
            assert trade is not None
            assert trade.status == "closed"
            assert trade.exit_at is not None
            assert trade.exit_at == second_leg.exit_at
            assert trade.realized_pnl == pytest.approx(
                (first_leg.realized_pnl or 0.0)
                + (second_leg.realized_pnl or 0.0)
            )

            assert session.query(StrategyExecution).count() == 0
            assert session.query(PaperOrder).count() == 0
            assert session.query(Position).count() == 0
            assert session.query(PaperTransaction).count() == 0
            assert session.query(BulkExitRecord).count() == 0
        finally:
            session.close()
    finally:
        contention_observed.set()
        t_leader.join(timeout=30)
        t_follower.join(timeout=30)

    assert monitor_closed["value"] is True
