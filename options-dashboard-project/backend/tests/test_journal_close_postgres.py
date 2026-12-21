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
from app.schemas import ExitRequestIn
from app.services.journal import LegClosedError, TradeClosedError, close_leg
from app.services.paper_execution import exit_position

from tests.postgres_target_guard import (
    create_isolated_schema,
    create_schema_bound_engine,
    drop_isolated_schema,
    generate_test_schema_name,
    validate_postgres_test_target,
)
from tests.postgres_worker_outcomes import (
    WORKER_CLOSED,
    WORKER_DUPLICATE,
    WORKER_ERROR,
    _assert_worker_outcomes,
    _worker_result,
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


@pytest.fixture()
def seeded_position_journal(isolated_schema):
    assert IsolatedSession is not None
    session = IsolatedSession()
    now = datetime.now(timezone.utc)
    trade = Trade(
        user_id=USER_ID,
        symbol="NIFTY",
        strategy_tag="Postgres Position Close",
        status="open",
        entry_net=100.0 * 65,
        entry_at=now,
    )
    session.add(trade)
    session.flush()
    leg = Leg(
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
    session.add(leg)
    session.flush()
    position = Position(
        user_id=USER_ID,
        symbol="NIFTY",
        expiry="2026-08-27",
        strike=25000,
        option_type="call",
        net_quantity=1,
        average_entry_price=100.0,
        lot_size=65,
        realized_pnl=0.0,
        status="open",
        strategy_execution_id=None,
        opened_at=now,
        updated_at=now,
    )
    session.add(position)
    session.flush()
    session.add(
        PaperOrder(
            user_id=USER_ID,
            client_order_id="pg-position-entry",
            execution_id=None,
            position_id=position.id,
            kind="entry",
            symbol="NIFTY",
            expiry="2026-08-27",
            strike=25000,
            option_type="call",
            action="buy",
            quantity=1,
            lot_size=65,
            status="FILLED",
            filled_quantity=1,
            fill_price=100.0,
            price_source="market",
            journal_leg_id=leg.id,
            created_at=now,
            updated_at=now,
        )
    )
    session.commit()
    ids = (trade.id, leg.id, position.id)
    session.close()

    yield ids

    cleanup = IsolatedSession()
    try:
        cleanup.query(PaperTransaction).filter(
            PaperTransaction.user_id == USER_ID
        ).delete()
        cleanup.query(PaperOrder).filter(PaperOrder.user_id == USER_ID).delete()
        cleanup.query(Position).filter(Position.user_id == USER_ID).delete()
        cleanup.query(Leg).filter(Leg.trade_id == ids[0]).delete()
        cleanup.query(Trade).filter(Trade.id == ids[0]).delete()
        cleanup.query(StrategyExecution).filter(
            StrategyExecution.user_id == USER_ID
        ).delete()
        cleanup.query(BulkExitRecord).filter(
            BulkExitRecord.user_id == USER_ID
        ).delete()
        cleanup.commit()
    finally:
        cleanup.close()


def test_position_exit_preserves_legacy_close_that_wins_postgres(
    seeded_position_journal,
):
    trade_id, leg_id, position_id = seeded_position_journal
    legacy_price = 50.0
    position_price = 70.0

    legacy_locked = threading.Event()
    position_pid_ready = threading.Event()
    contention_observed = threading.Event()
    contention_verified = {"value": False}
    results = [None, None]
    legacy_pid = {}
    position_pid = {}
    legacy_session_closed = {"value": False}
    position_session_closed = {"value": False}
    monitor_closed = {"value": False}

    def legacy_worker() -> None:
        result = _worker_result("legacy", legacy_price)
        session = None
        try:
            session = IsolatedSession()
            trade = session.execute(
                select(Trade).where(Trade.id == trade_id).with_for_update()
            ).scalar_one_or_none()
            if trade is None:
                result["error"] = "seeded trade was not found"
                return
            legacy_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            legacy_locked.set()
            if not contention_observed.wait(timeout=10):
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            if not contention_verified["value"]:
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            closed_trade = close_leg(
                USER_ID, trade_id, leg_id, legacy_price, session
            )
            result.update(status=WORKER_CLOSED, trade=closed_trade)
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected legacy error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            legacy_session_closed["value"] = True
            results[0] = result

    def position_worker() -> None:
        result = _worker_result("position", position_price)
        session = None
        try:
            if not legacy_locked.wait(timeout=10):
                result["error"] = "legacy did not acquire the lock"
                return
            session = IsolatedSession()
            position_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            position_pid_ready.set()
            exit_out = exit_position(
                USER_ID,
                position_id,
                ExitRequestIn(
                    client_order_id="pg-position-exit-legacy-wins", quantity=1
                ),
                session,
                position_price,
                commit=False,
            )
            session.commit()
            result.update(status=WORKER_CLOSED, order=exit_out.order)
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected position error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            position_session_closed["value"] = True
            results[1] = result

    t_legacy = threading.Thread(target=legacy_worker, name="pg-legacy-winner")
    t_position = threading.Thread(target=position_worker, name="pg-position-loser")
    t_legacy.start()
    t_position.start()

    try:
        assert legacy_locked.wait(timeout=10), "legacy did not acquire the lock"
        assert position_pid_ready.wait(timeout=10), "position exit did not start"

        with BASE_ENGINE.connect() as monitor_conn:
            blocked, diagnostics = _wait_for_blocking(
                monitor_conn,
                position_pid["value"],
                legacy_pid["value"],
                timeout=10.0,
            )
            monitor_closed["value"] = True

        contention_verified["value"] = blocked
        contention_observed.set()

        t_legacy.join(timeout=30)
        t_position.join(timeout=30)

        assert blocked, (
            "position exit was not blocked by legacy close: "
            f"position_pid={position_pid['value']}, "
            f"legacy_pid={legacy_pid['value']}, "
            f"diagnostics={diagnostics}"
        )
        assert not t_legacy.is_alive(), "legacy thread did not terminate"
        assert not t_position.is_alive(), "position thread did not terminate"

        legacy_result, position_result = results
        assert legacy_result is not None, "legacy did not report an outcome"
        assert position_result is not None, "position did not report an outcome"
        for result in (legacy_result, position_result):
            assert result["status"] != WORKER_ERROR, (
                f"unexpected {result['role']} failure: {result['error']}"
            )
            assert result["status"] == WORKER_CLOSED, (
                f"{result['role']} did not complete: {result!r}"
            )
        assert legacy_session_closed["value"] is True
        assert position_session_closed["value"] is True

        legacy_exit_at = legacy_result["trade"].exit_at
        assert legacy_exit_at is not None
        legacy_realized = round((legacy_price - 100.0) * 65, 2)

        session = IsolatedSession()
        try:
            leg = session.get(Leg, leg_id)
            assert leg is not None
            assert leg.exit_price == pytest.approx(legacy_price)
            assert leg.exit_at == legacy_exit_at
            assert leg.realized_pnl == pytest.approx(legacy_realized)

            trade = session.get(Trade, trade_id)
            assert trade is not None
            assert trade.status == "closed"
            assert trade.exit_at == legacy_exit_at
            assert trade.realized_pnl == pytest.approx(legacy_realized)
            assert trade.realized_pnl == pytest.approx(
                (leg.realized_pnl or 0.0)
            )

            position = session.get(Position, position_id)
            assert position is not None
            assert position.status == "closed"
            assert position.net_quantity == 0
            assert position.realized_pnl == pytest.approx(
                (position_price - 100.0) * 65
            )

            orders = session.scalars(
                select(PaperOrder)
                .where(PaperOrder.user_id == USER_ID)
                .order_by(PaperOrder.id)
            ).all()
            assert len(orders) == 2
            entry_orders = [o for o in orders if o.kind == "entry"]
            exit_orders = [o for o in orders if o.kind == "exit"]
            assert len(entry_orders) == 1
            assert len(exit_orders) == 1
            assert exit_orders[0].fill_price == pytest.approx(position_price)

            txns = session.scalars(
                select(PaperTransaction).where(
                    PaperTransaction.user_id == USER_ID
                )
            ).all()
            assert len(txns) == 1
            assert txns[0].order_id == exit_orders[0].id

            assert session.query(StrategyExecution).count() == 0
            assert session.query(BulkExitRecord).count() == 0
        finally:
            session.close()
    finally:
        contention_observed.set()
        t_legacy.join(timeout=30)
        t_position.join(timeout=30)

    assert monitor_closed["value"] is True


def test_position_exit_wins_and_legacy_close_cannot_overwrite_postgres(
    seeded_position_journal,
):
    trade_id, leg_id, position_id = seeded_position_journal
    position_price = 70.0
    legacy_price = 50.0

    position_locked = threading.Event()
    legacy_pid_ready = threading.Event()
    contention_observed = threading.Event()
    contention_verified = {"value": False}
    results = [None, None]
    position_pid = {}
    legacy_pid = {}
    position_session_closed = {"value": False}
    legacy_session_closed = {"value": False}
    monitor_closed = {"value": False}

    def position_worker() -> None:
        result = _worker_result("position", position_price)
        session = None
        try:
            session = IsolatedSession()
            trade = session.execute(
                select(Trade).where(Trade.id == trade_id).with_for_update()
            ).scalar_one_or_none()
            if trade is None:
                result["error"] = "seeded trade was not found"
                return
            position_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            position_locked.set()
            if not contention_observed.wait(timeout=10):
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            if not contention_verified["value"]:
                result["error"] = "PostgreSQL lock contention was not observed"
                return
            exit_out = exit_position(
                USER_ID,
                position_id,
                ExitRequestIn(
                    client_order_id="pg-position-exit-position-wins", quantity=1
                ),
                session,
                position_price,
                commit=False,
            )
            closed_leg = session.scalar(
                select(Leg)
                .where(Leg.id == leg_id)
                .execution_options(populate_existing=True)
            )
            if closed_leg is None:
                result["error"] = "seeded leg was not found after exit"
                return
            result.update(
                status=WORKER_CLOSED,
                order=exit_out.order,
                leg_exit_at=closed_leg.exit_at,
                leg_exit_price=closed_leg.exit_price,
                leg_realized=closed_leg.realized_pnl,
            )
            session.commit()
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected position error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            position_session_closed["value"] = True
            results[1] = result

    def legacy_worker() -> None:
        result = _worker_result("legacy", legacy_price)
        session = None
        try:
            if not position_locked.wait(timeout=10):
                result["error"] = "position exit did not acquire the lock"
                return
            session = IsolatedSession()
            legacy_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            legacy_pid_ready.set()
            try:
                closed_trade = close_leg(
                    USER_ID, trade_id, leg_id, legacy_price, session
                )
                result.update(status=WORKER_CLOSED, trade=closed_trade)
            except (TradeClosedError, LegClosedError) as exc:
                result.update(status=WORKER_DUPLICATE, error=str(exc))
        except Exception as exc:  # pragma: no cover - diagnostic path
            result["error"] = (
                f"unexpected legacy error: {type(exc).__name__}: {exc}"
            )
        finally:
            if session is not None:
                session.close()
            legacy_session_closed["value"] = True
            results[0] = result

    t_position = threading.Thread(target=position_worker, name="pg-position-winner")
    t_legacy = threading.Thread(target=legacy_worker, name="pg-legacy-loser")
    t_position.start()
    t_legacy.start()

    try:
        assert position_locked.wait(timeout=10), "position exit did not acquire the lock"
        assert legacy_pid_ready.wait(timeout=10), "legacy close did not start"

        with BASE_ENGINE.connect() as monitor_conn:
            blocked, diagnostics = _wait_for_blocking(
                monitor_conn,
                legacy_pid["value"],
                position_pid["value"],
                timeout=10.0,
            )
            monitor_closed["value"] = True

        contention_verified["value"] = blocked
        contention_observed.set()

        t_position.join(timeout=30)
        t_legacy.join(timeout=30)

        assert blocked, (
            "legacy close was not blocked by position exit: "
            f"legacy_pid={legacy_pid['value']}, "
            f"position_pid={position_pid['value']}, "
            f"diagnostics={diagnostics}"
        )
        assert not t_position.is_alive(), "position thread did not terminate"
        assert not t_legacy.is_alive(), "legacy thread did not terminate"

        legacy_result, position_result = results
        assert legacy_result is not None, "legacy did not report an outcome"
        assert position_result is not None, "position did not report an outcome"
        for result in (legacy_result, position_result):
            assert result["status"] != WORKER_ERROR, (
                f"unexpected {result['role']} failure: {result['error']}"
            )
        assert position_result["status"] == WORKER_CLOSED, (
            f"position exit did not complete: {position_result!r}"
        )
        assert legacy_result["status"] == WORKER_DUPLICATE, (
            f"legacy close was not rejected: {legacy_result!r}"
        )
        assert "already closed" in (legacy_result["error"] or "")
        assert position_session_closed["value"] is True
        assert legacy_session_closed["value"] is True

        expected_realized = round((position_price - 100.0) * 65, 2)
        assert position_result["leg_exit_at"] is not None
        assert position_result["leg_exit_price"] == pytest.approx(position_price)
        assert position_result["leg_realized"] == pytest.approx(expected_realized)

        session = IsolatedSession()
        try:
            leg = session.get(Leg, leg_id)
            assert leg is not None
            assert leg.exit_price == pytest.approx(position_price)
            assert leg.exit_at == position_result["leg_exit_at"]
            assert leg.realized_pnl == pytest.approx(expected_realized)

            trade = session.get(Trade, trade_id)
            assert trade is not None
            assert trade.status == "closed"
            assert trade.exit_at == leg.exit_at
            assert trade.realized_pnl == pytest.approx(
                (leg.realized_pnl or 0.0)
            )

            position = session.get(Position, position_id)
            assert position is not None
            assert position.status == "closed"
            assert position.net_quantity == 0
            assert position.realized_pnl == pytest.approx(expected_realized)

            orders = session.scalars(
                select(PaperOrder)
                .where(PaperOrder.user_id == USER_ID)
                .order_by(PaperOrder.id)
            ).all()
            assert len(orders) == 2
            entry_orders = [o for o in orders if o.kind == "entry"]
            exit_orders = [o for o in orders if o.kind == "exit"]
            assert len(entry_orders) == 1
            assert len(exit_orders) == 1
            assert exit_orders[0].fill_price == pytest.approx(position_price)

            txns = session.scalars(
                select(PaperTransaction).where(
                    PaperTransaction.user_id == USER_ID
                )
            ).all()
            assert len(txns) == 1
            assert txns[0].order_id == exit_orders[0].id

            assert session.query(StrategyExecution).count() == 0
            assert session.query(BulkExitRecord).count() == 0
        finally:
            session.close()
    finally:
        contention_observed.set()
        t_position.join(timeout=30)
        t_legacy.join(timeout=30)

    assert monitor_closed["value"] is True
