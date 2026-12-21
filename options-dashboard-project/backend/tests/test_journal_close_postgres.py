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


def test_close_leg_postgres_concurrent_duplicate_close(seeded_trade):
    trade_id, leg_id, other_leg_id = seeded_trade

    winner_locked = threading.Event()
    loser_pid_ready = threading.Event()
    contention_observed = threading.Event()
    results = [None, None]
    winner_pid = {}
    loser_pid = {}
    winner_session_closed = {"value": False}
    loser_session_closed = {"value": False}
    monitor_closed = {"value": False}

    def winner() -> None:
        session = IsolatedSession()
        try:
            trade = session.execute(
                select(Trade).where(Trade.id == trade_id).with_for_update()
            ).scalar_one()
            assert trade is not None
            winner_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            winner_locked.set()
            assert contention_observed.wait(timeout=10), (
                "PostgreSQL lock contention was not observed"
            )
            closed_trade = close_leg(USER_ID, trade_id, leg_id, 50.0, session)
            results[0] = {
                "ok": True,
                "price": 50.0,
                "trade": closed_trade,
            }
        except Exception as exc:  # pragma: no cover - diagnostic path
            results[0] = {"ok": False, "price": 50.0, "error": repr(exc)}
        finally:
            session.close()
            winner_session_closed["value"] = True

    def loser() -> None:
        assert winner_locked.wait(timeout=10), "winner did not acquire the lock"
        session = IsolatedSession()
        try:
            loser_pid["value"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar()
            loser_pid_ready.set()
            try:
                closed_trade = close_leg(USER_ID, trade_id, leg_id, 40.0, session)
                results[1] = {"ok": True, "price": 40.0, "trade": closed_trade}
            except LegClosedError as exc:
                results[1] = {"ok": False, "price": 40.0, "error": str(exc)}
            except Exception as exc:  # pragma: no cover - diagnostic path
                results[1] = {"ok": False, "price": 40.0, "error": repr(exc)}
        finally:
            session.close()
            loser_session_closed["value"] = True

    t_winner = threading.Thread(target=winner, name="pg-close-winner")
    t_loser = threading.Thread(target=loser, name="pg-close-loser")
    t_winner.start()
    t_loser.start()

    try:
        assert winner_locked.wait(timeout=10), "winner did not acquire the lock"
        assert loser_pid_ready.wait(timeout=10), "loser did not start"

        blocked = False
        diagnostics = {}
        with BASE_ENGINE.connect() as monitor_conn:
            blocked, diagnostics = _wait_for_blocking(
                monitor_conn,
                loser_pid["value"],
                winner_pid["value"],
                timeout=10.0,
            )
            monitor_closed["value"] = True

        try:
            assert blocked, (
                "loser was not blocked by winner: "
                f"loser_pid={loser_pid['value']}, "
                f"winner_pid={winner_pid['value']}, "
                f"diagnostics={diagnostics}"
            )
        finally:
            contention_observed.set()

        t_winner.join(timeout=30)
        t_loser.join(timeout=30)

        assert not t_winner.is_alive() and not t_loser.is_alive()
        assert sum(bool(r and r.get("ok")) for r in results) == 1
        loser_result = next(r for r in results if r and not r.get("ok"))
        assert "Leg already closed" in loser_result["error"]

        winner_price = next(r["price"] for r in results if r and r.get("ok"))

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
        if not monitor_closed["value"]:
            monitor_closed["value"] = True

    assert monitor_closed["value"] is True
