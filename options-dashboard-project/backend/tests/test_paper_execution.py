"""Phase 5.0 tests — server-authoritative paper trading engine.

Covers the spec's §36 matrix: order lifecycle, idempotency, positions
(netting / weighted average / partial & full exits / reversal), P&L
(realized / unrealized), portfolio summary, multi-leg grouping, atomic
failure, market-hours safety, chain-data gating, concurrency-style
duplicates, user isolation, journal linkage and reconciliation.
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.routers.paper import MARKET_CLOSED_MSG, MARKET_UNKNOWN_MSG
from app.services import token_store

# Day 34: seed every bare entry intent through the genuine Day-28→Day-33
# chain into the real paper execution engine (no candidate fabrication).
from tests.day34_seeding import day34_gated_seeding  # noqa: F401  (autouse fixture)

LOT = 65
EXPIRY = "2026-08-27"
EXPIRY2 = "2026-09-03"

# Strike -> {side: ltp} per expiry. Tests mutate this dict between calls to
# simulate the market price moving (weighted averages, realized P&L).
DEFAULT_CHAIN = {
    EXPIRY: {
        24350: {"call": 125.25, "put": 90.0},
        24550: {"call": 35.60, "put": 200.0},
        25000: {"call": 200.0, "put": 80.0},
        25100: {"call": 80.0, "put": 210.0},
        26000: {"call": 100.0, "put": 150.0},
    },
    EXPIRY2: {
        24350: {"call": 130.0, "put": 95.0},
        24400: {"call": 105.0, "put": 85.0},
    },
}


def chain_payload(expiry: str, quotes: dict) -> dict:
    """Raw Upstox-style chain payload consumed by ``transform_chain``."""
    data = []
    for strike, sides in quotes.items():
        item = {"strike_price": strike, "underlying_spot_price": 24000.0}
        item["call_options"] = {"market_data": {"ltp": sides["call"]}, "option_greeks": {}}
        item["put_options"] = {"market_data": {"ltp": sides["put"]}, "option_greeks": {}}
        data.append(item)
    return {"data": data}


@pytest.fixture(autouse=True)
def market_open_gate():
    with gate_status("open"):
        yield


def gate_status(status_value):
    status = SimpleNamespace(
        status=status_value,
        source="test",
        trade_date="2026-08-14",
        checked_at="2026-08-14T10:00:00+05:30",
        message=f"test market status: {status_value}",
        error=None,
    )
    return patch("app.routers.paper.get_market_status", new=AsyncMock(return_value=status))


@pytest.fixture
def chain_quotes():
    return deepcopy(DEFAULT_CHAIN)


@pytest.fixture(autouse=True)
def chain_mock(chain_quotes):
    """Backend chain fetches are the authoritative fill-price source."""

    async def fake(token, instrument_key, expiry):
        return chain_payload(expiry, chain_quotes.get(expiry, {}))

    with patch("app.services.upstox.get_option_chain", new=AsyncMock(side_effect=fake)) as m:
        yield m


@pytest.fixture
def db_session(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    import app.db as _db_mod
    monkeypatch.setattr(_db_mod, "SessionLocal", TestSession)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def logged_in(client, db_session):
    from tests.test_helpers import create_test_identity
    session_id, _ = create_test_identity(db_session, "tok-phase5")
    return session_id


def headers(session_id):
    return {"X-Session-Id": session_id}


# ---- payload builders -------------------------------------------------------


def exec_payload(**overrides):
    payload = {
        "client_order_id": "exec-phase5-0001",
        "symbol": "NIFTY",
        "strategy_tag": "Bull Call Spread",
        "strategy_id": "strat-1",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": 24350,
                "option_type": "call",
                "action": "buy",
                "quantity": 1,
                "lot_size": LOT,
            },
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": 24550,
                "option_type": "call",
                "action": "sell",
                "quantity": 1,
                "lot_size": LOT,
            },
        ],
    }
    payload.update(overrides)
    return payload


def single_leg_payload(**overrides):
    payload = {
        "client_order_id": "exec-phase5-single",
        "symbol": "NIFTY",
        "strategy_tag": "Long Call",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": 24350,
                "option_type": "call",
                "action": "buy",
                "quantity": 1,
                "lot_size": LOT,
            }
        ],
    }
    payload.update(overrides)
    return payload


def execute(client, session_id, payload):
    return client.post("/paper/executions", headers=headers(session_id), json=payload)


def exit_position(client, session_id, position_id, payload):
    return client.post(
        f"/paper/positions/{position_id}/exit", headers=headers(session_id), json=payload
    )


def first_position(db_session):
    from app.models import Position

    return db_session.query(Position).order_by(Position.id).first()


# ---- Order lifecycle (§5) ----------------------------------------------------


def test_order_status_constants():
    from app.services.paper_execution import EXECUTION_STATUSES, ORDER_STATUSES

    assert ORDER_STATUSES == {"PENDING", "FILLED", "PARTIALLY_FILLED", "CANCELLED", "REJECTED"}
    assert EXECUTION_STATUSES == {"PENDING", "FILLED", "PARTIAL", "FAILED", "CANCELLED"}


def test_transition_pending_to_filled():
    from app.services.paper_execution import can_transition, transition

    assert can_transition("PENDING", "FILLED")
    assert transition("PENDING", "FILLED") == "FILLED"


def test_transition_pending_to_rejected_and_cancelled():
    from app.services.paper_execution import can_transition

    assert can_transition("PENDING", "REJECTED")
    assert can_transition("PENDING", "CANCELLED")


def test_transition_partial_to_filled():
    from app.services.paper_execution import can_transition

    assert can_transition("PARTIALLY_FILLED", "FILLED")


def test_invalid_transition_cancelled_to_filled():
    from app.services.paper_execution import PaperExecutionError, can_transition, transition

    assert not can_transition("CANCELLED", "FILLED")
    assert not can_transition("REJECTED", "FILLED")
    with pytest.raises(PaperExecutionError) as exc:
        transition("CANCELLED", "FILLED")
    assert exc.value.code == "INVALID_STATE_TRANSITION"


# ---- Idempotency (§6) -------------------------------------------------------


def test_duplicate_same_request_is_idempotent(client, logged_in, db_session):
    from app.models import PaperOrder, PaperTransaction, Position, StrategyExecution

    first = execute(client, logged_in, exec_payload())
    assert first.status_code == 200
    exec_id = first.json()["execution_id"]

    replay = execute(client, logged_in, exec_payload())  # same client_order_id
    assert replay.status_code == 200
    body = replay.json()
    assert body["execution_id"] == exec_id
    assert body["duplicated"] is True

    # Nothing was created twice: one execution, its orders, positions, ledger.
    assert db_session.query(StrategyExecution).count() == 1
    assert db_session.query(PaperOrder).count() == 2
    assert db_session.query(Position).count() == 2
    assert db_session.query(PaperTransaction).count() == 2


def test_duplicate_exit_is_idempotent(client, logged_in, db_session):
    from app.models import PaperOrder, PaperTransaction, Position

    execute(client, logged_in, single_leg_payload(client_order_id="exit-idem-entry"))
    pos = first_position(db_session)

    first = exit_position(
        client, logged_in, pos.id, {"client_order_id": "exit-idem-1", "quantity": 1}
    )
    assert first.status_code == 200
    assert first.json()["duplicated"] is False

    replay = exit_position(
        client, logged_in, pos.id, {"client_order_id": "exit-idem-1", "quantity": 1}
    )
    assert replay.status_code == 200
    assert replay.json()["duplicated"] is True
    assert replay.json()["position"]["status"] == "closed"

    # Only one exit order + one exit transaction; the position wasn't re-closed.
    assert db_session.query(PaperOrder).filter(PaperOrder.kind == "exit").count() == 1
    assert (
        db_session.query(PaperTransaction).filter(PaperTransaction.type.like("EXIT_%")).count()
        == 1
    )
    assert db_session.query(Position).count() == 1


# ---- Positions (§12-§18) ----------------------------------------------------


def test_open_long(client, logged_in, db_session):
    execute(client, logged_in, single_leg_payload())
    pos = first_position(db_session)
    assert pos.net_quantity == 1
    assert pos.average_entry_price == 125.25
    assert pos.lot_size == LOT
    assert pos.status == "open"


def test_open_short(client, logged_in, db_session):
    execute(
        client,
        logged_in,
        single_leg_payload(client_order_id="exec-short", legs=[{
            "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
            "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT,
        }]),
    )
    pos = first_position(db_session)
    assert pos.net_quantity == -1
    assert pos.average_entry_price == 125.25


def test_add_same_direction_nets_into_one_position(client, logged_in, db_session):
    from app.models import Position

    execute(client, logged_in, single_leg_payload(client_order_id="exec-net-1"))
    execute(client, logged_in, single_leg_payload(client_order_id="exec-net-2"))
    positions = db_session.query(Position).all()
    assert len(positions) == 1  # same instrument nets, no duplicate open row
    assert positions[0].net_quantity == 2


def test_weighted_average_entry_price(client, logged_in, db_session, chain_quotes):
    # BUY 1 @ 125.25 then BUY 2 @ 110.00 → (1*125.25 + 2*110) / 3 = 115.0833.
    execute(client, logged_in, single_leg_payload(client_order_id="exec-wavg-1"))
    chain_quotes[EXPIRY][24350]["call"] = 110.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-wavg-2", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "buy", "quantity": 2, "lot_size": LOT,
    }]))
    pos = first_position(db_session)
    assert pos.net_quantity == 3
    assert abs(pos.average_entry_price - 115.083333) < 0.01


def test_partial_exit_keeps_remaining_and_average(client, logged_in, db_session, chain_quotes):
    chain_quotes[EXPIRY][24350]["call"] = 100.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-partial", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "buy", "quantity": 5, "lot_size": LOT,
    }]))
    pos = first_position(db_session)
    assert pos.net_quantity == 5

    chain_quotes[EXPIRY][24350]["call"] = 120.0
    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-partial", "quantity": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["position"]["net_quantity"] == 3
    assert body["position"]["average_entry_price"] == 100.0  # unchanged for the remainder
    assert body["position"]["realized_pnl"] == (120.0 - 100.0) * 2 * LOT  # 2600
    assert body["position"]["status"] == "open"


def test_full_exit_closes_position_but_keeps_record(client, logged_in, db_session):
    execute(client, logged_in, single_leg_payload())
    pos = first_position(db_session)
    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-full", "quantity": 1})
    assert resp.status_code == 200
    body = resp.json()
    assert body["position"]["net_quantity"] == 0
    assert body["position"]["status"] == "closed"
    assert body["position"]["closed_at"] is not None
    # Historical record remains queryable.
    from app.models import Position

    assert db_session.query(Position).count() == 1
    assert db_session.query(Position).first().status == "closed"


def test_reverse_position_flips_direction(client, logged_in, db_session, chain_quotes):
    chain_quotes[EXPIRY][24350]["call"] = 100.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-rev-1", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "buy", "quantity": 1, "lot_size": LOT,
    }]))
    chain_quotes[EXPIRY][24350]["call"] = 120.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-rev-2", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "sell", "quantity": 3, "lot_size": LOT,
    }]))
    pos = first_position(db_session)
    # 1 covered at +1300 realized; 2 leftover short at 120.
    assert pos.net_quantity == -2
    assert pos.average_entry_price == 120.0
    assert pos.realized_pnl == (120.0 - 100.0) * 1 * LOT


# ---- P&L (§15-§18) ----------------------------------------------------------


def test_long_realized_pnl(client, logged_in, db_session, chain_quotes):
    chain_quotes[EXPIRY][24350]["call"] = 100.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-rl-1"))
    pos = first_position(db_session)
    chain_quotes[EXPIRY][24350]["call"] = 120.0
    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-rl-1", "quantity": 1})
    assert resp.json()["order"]["realized_pnl"] == (120.0 - 100.0) * 1 * LOT


def test_short_realized_pnl(client, logged_in, db_session, chain_quotes):
    chain_quotes[EXPIRY][24350]["call"] = 200.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-rs-1", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT,
    }]))
    pos = first_position(db_session)
    chain_quotes[EXPIRY][24350]["call"] = 150.0
    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-rs-1", "quantity": 1})
    assert resp.json()["order"]["realized_pnl"] == (200.0 - 150.0) * 1 * LOT


def test_unrealized_pnl_helper():
    from app.services.paper_execution import unrealized_pnl

    assert unrealized_pnl(2, 100.0, 120.0, LOT) == 20.0 * 2 * LOT  # long
    assert unrealized_pnl(-2, 100.0, 90.0, LOT) == 10.0 * 2 * LOT  # short
    assert unrealized_pnl(0, 100.0, 120.0, LOT) == 0.0  # closed


def test_execution_realized_includes_partial_exits(client, logged_in, db_session, chain_quotes):
    """Regression: an execution's realized P&L must accumulate on PARTIAL exits
    too, so it always equals the sum of its positions' realizations (Phase 5.1
    analytics treats that sum as the authoritative strategy result)."""
    from app.models import StrategyExecution

    chain_quotes[EXPIRY][24350]["call"] = 100.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-partial-real", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "buy", "quantity": 5, "lot_size": LOT,
    }]))
    pos = first_position(db_session)

    chain_quotes[EXPIRY][24350]["call"] = 120.0
    exit_position(client, logged_in, pos.id, {"client_order_id": "exit-partial-real-1", "quantity": 2})
    chain_quotes[EXPIRY][24350]["call"] = 130.0
    exit_position(client, logged_in, pos.id, {"client_order_id": "exit-partial-real-2", "quantity": 3})

    execution = db_session.query(StrategyExecution).first()
    # (120-100)*2 + (130-100)*3 realized, in rupees.
    assert execution.realized_pnl == pytest.approx((20 * 2 + 30 * 3) * LOT, abs=0.01)
    assert execution.exit_at is not None  # set only when fully closed


def test_full_exit_realized_matches_partial_sum(client, logged_in, db_session, chain_quotes):
    chain_quotes[EXPIRY][24350]["call"] = 100.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-sum", legs=[{
        "symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
        "option_type": "call", "action": "buy", "quantity": 3, "lot_size": LOT,
    }]))
    pos = first_position(db_session)
    chain_quotes[EXPIRY][24350]["call"] = 110.0
    exit_position(client, logged_in, pos.id, {"client_order_id": "exit-sum-1", "quantity": 2})
    pos = db_session.query(type(pos)).get(pos.id)
    chain_quotes[EXPIRY][24350]["call"] = 115.0
    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-sum-2", "quantity": 1})
    assert resp.json()["position"]["realized_pnl"] == (110 - 100) * 2 * LOT + (115 - 100) * 1 * LOT


# ---- Portfolio & cash (§20-§24) ---------------------------------------------


def test_cash_updates_for_debit_and_credit(client, logged_in):
    # Debit spread: BUY 125.25 + SELL 35.60 → net debit 89.65 × 65 = 5827.25.
    execute(client, logged_in, exec_payload(client_order_id="exec-cash-1"))
    port = client.get("/paper/portfolio", headers=headers(logged_in)).json()["summary"]
    assert port["available_cash"] == pytest.approx(500000 - (125.25 - 35.60) * LOT)

    # Credit spread: sell 25000 CE @ 200, buy 25100 CE @ 80 → net credit 7800.
    execute(client, logged_in, exec_payload(client_order_id="exec-cash-2", legs=[
        {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 25000,
         "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT},
        {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 25100,
         "option_type": "call", "action": "buy", "quantity": 1, "lot_size": LOT},
    ]))
    port = client.get("/paper/portfolio", headers=headers(logged_in)).json()["summary"]
    assert port["available_cash"] == pytest.approx(
        500000 - (125.25 - 35.60) * LOT + (200.0 - 80.0) * LOT
    )


def test_portfolio_summary_counts_and_realized(client, logged_in, db_session, chain_quotes):
    chain_quotes[EXPIRY][24350]["call"] = 100.0
    execute(client, logged_in, single_leg_payload(client_order_id="exec-ps-1"))
    pos = first_position(db_session)
    chain_quotes[EXPIRY][24350]["call"] = 120.0
    exit_position(client, logged_in, pos.id, {"client_order_id": "exit-ps-1", "quantity": 1})

    body = client.get("/paper/portfolio", headers=headers(logged_in)).json()
    summary = body["summary"]
    assert summary["realized_pnl"] == (120.0 - 100.0) * LOT
    assert summary["unrealized_pnl"] is None  # never fabricated without marks
    assert summary["total_pnl"] == summary["realized_pnl"]
    assert summary["open_position_count"] == 0
    assert summary["open_strategy_count"] == 0
    assert summary["available_cash"] == pytest.approx(500000 - 100.0 * LOT + 120.0 * LOT)


def test_portfolio_summary_after_multiple_positions(client, logged_in):
    execute(client, logged_in, exec_payload(client_order_id="exec-multi-1"))
    body = client.get("/paper/portfolio", headers=headers(logged_in)).json()
    summary = body["summary"]
    assert summary["open_position_count"] == 2
    assert summary["open_strategy_count"] == 1
    assert summary["invested_value"] == pytest.approx(125.25 * LOT + 35.60 * LOT)
    assert summary["realized_pnl"] == 0.0


def test_portfolio_groups_group_multi_leg(client, logged_in):
    execute(client, logged_in, exec_payload(client_order_id="exec-grp-1"))
    body = client.get("/paper/portfolio", headers=headers(logged_in)).json()
    groups = body["groups"]
    assert len(groups) == 1
    g = groups[0]
    assert g["strategy_tag"] == "Bull Call Spread"
    assert g["entry_net"] == pytest.approx((125.25 - 35.60) * LOT)
    assert len(g["legs"]) == 2
    assert {o["action"] for o in g["legs"]} == {"buy", "sell"}
    assert {o["option_type"] for o in g["legs"]} == {"call"}


# ---- Multi-leg execution (§7/§8) ---------------------------------------------


def test_grouped_execution_creates_execution_orders_and_positions(client, logged_in, db_session):
    from app.models import PaperOrder, PaperTransaction, Position, StrategyExecution

    resp = execute(client, logged_in, exec_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "FILLED"
    assert body["filled_count"] == 2
    assert body["failed_count"] == 0
    assert len(body["orders"]) == 2
    # All generated orders share the execution id.
    assert {o["execution_id"] for o in body["orders"]} == {body["execution_id"]}
    assert body["entry_net"] == pytest.approx((125.25 - 35.60) * LOT)

    assert db_session.query(StrategyExecution).count() == 1
    assert db_session.query(PaperOrder).count() == 2
    assert db_session.query(Position).count() == 2
    assert db_session.query(PaperTransaction).count() == 2


def test_individual_leg_positions(client, logged_in, db_session):
    from app.models import Position

    execute(client, logged_in, exec_payload())
    positions = db_session.query(Position).order_by(Position.strike).all()
    assert len(positions) == 2
    assert positions[0].strike == 24350 and positions[0].net_quantity == 1
    assert positions[1].strike == 24550 and positions[1].net_quantity == -1


def test_partial_strategy_failure_is_atomic(client, logged_in, db_session, chain_quotes):
    from app.models import PaperOrder, PaperTransaction, Position, StrategyExecution, Trade

    # One leg's strike is missing from its expiry chain → whole execution blocks.
    chain_quotes[EXPIRY] = {24350: {"call": 125.25, "put": 90.0}}  # 24550 gone
    resp = execute(client, logged_in, exec_payload())
    assert resp.status_code == 409
    assert "CHAIN_DATA_MISSING" in resp.json()["detail"]
    # Zero writes — never a misleading partial success.
    assert db_session.query(StrategyExecution).count() == 0
    assert db_session.query(PaperOrder).count() == 0
    assert db_session.query(Position).count() == 0
    assert db_session.query(PaperTransaction).count() == 0
    assert db_session.query(Trade).count() == 0


def test_multi_expiry_execution_uses_each_expirys_chain(client, logged_in, db_session):
    # Calendar: BUY 24350 CE on Aug 27 @125.25, SELL 24350 CE on Sep 3 @130.
    resp = execute(client, logged_in, exec_payload(legs=[
        {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
         "option_type": "call", "action": "buy", "quantity": 1, "lot_size": LOT},
        {"symbol": "NIFTY", "expiration_date": EXPIRY2, "strike_price": 24350,
         "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT},
    ]))
    assert resp.status_code == 200
    prices = {o["expiry"]: o["fill_price"] for o in resp.json()["orders"]}
    assert prices[EXPIRY] == 125.25
    assert prices[EXPIRY2] == 130.0
    from app.models import Position

    assert db_session.query(Position).count() == 2


# ---- Safety (§9/§10) ---------------------------------------------------------


def test_market_closed_blocks_execution(client, logged_in, db_session):
    from app.models import PaperOrder, Position, StrategyExecution

    with gate_status("closed"):
        resp = execute(client, logged_in, exec_payload())
    assert resp.status_code == 409
    assert resp.json()["detail"] == MARKET_CLOSED_MSG
    assert db_session.query(StrategyExecution).count() == 0
    assert db_session.query(PaperOrder).count() == 0
    assert db_session.query(Position).count() == 0


def test_market_unknown_blocks_execution(client, logged_in, db_session):
    from app.models import Position

    with gate_status("unknown"):
        resp = execute(client, logged_in, exec_payload())
    assert resp.status_code == 409
    assert resp.json()["detail"] == MARKET_UNKNOWN_MSG
    assert db_session.query(Position).count() == 0


def test_market_closed_blocks_exit(client, logged_in, db_session):
    execute(client, logged_in, single_leg_payload())
    pos = first_position(db_session)
    with gate_status("closed"):
        resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-gate"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == MARKET_CLOSED_MSG
    assert db_session.query(type(pos)).get(pos.id).status == "open"


def test_missing_chain_blocks_exit(client, logged_in, db_session, chain_quotes):
    execute(client, logged_in, single_leg_payload())
    pos = first_position(db_session)
    chain_quotes[EXPIRY] = {}  # chain no longer resolves the instrument
    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-noc"})
    assert resp.status_code == 409
    assert "CHAIN_DATA_MISSING" in resp.json()["detail"]
    assert db_session.query(type(pos)).get(pos.id).status == "open"


def test_invalid_quantity_and_insufficient_position(client, logged_in, db_session):
    execute(client, logged_in, single_leg_payload())
    pos = first_position(db_session)

    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-qty-0", "quantity": 0})
    assert resp.status_code == 422  # schema: quantity ge=1

    resp = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-qty-5", "quantity": 5})
    assert resp.status_code == 400
    assert "INSUFFICIENT_POSITION" in resp.json()["detail"]
    assert db_session.query(type(pos)).get(pos.id).net_quantity == 1


def test_exit_unknown_position_returns_404(client, logged_in):
    resp = exit_position(client, logged_in, 99999, {"client_order_id": "exit-404"})
    assert resp.status_code == 404
    assert "POSITION_NOT_FOUND" in resp.json()["detail"]


# ---- Concurrency (§34) -------------------------------------------------------


def test_two_different_exits_only_one_succeeds(client, logged_in, db_session):
    execute(client, logged_in, single_leg_payload())
    pos = first_position(db_session)

    # Simulates two simultaneous close attempts on a +1 position.
    first = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-race-1", "quantity": 1})
    second = exit_position(client, logged_in, pos.id, {"client_order_id": "exit-race-2", "quantity": 1})
    assert first.status_code == 200
    assert second.status_code == 400
    assert "INSUFFICIENT_POSITION" in second.json()["detail"]
    assert db_session.query(type(pos)).get(pos.id).net_quantity == 0


def test_simultaneous_duplicate_entries_single_execution(client, logged_in, db_session):
    from app.models import PaperOrder, StrategyExecution

    # Same idempotency key submitted back-to-back (double click / retry).
    a = execute(client, logged_in, single_leg_payload(client_order_id="exec-race-entry"))
    b = execute(client, logged_in, single_leg_payload(client_order_id="exec-race-entry"))
    assert a.json()["execution_id"] == b.json()["execution_id"]
    assert db_session.query(StrategyExecution).count() == 1
    assert db_session.query(PaperOrder).count() == 1


# ---- Isolation (§35) ---------------------------------------------------------


def test_user_b_cannot_see_user_a_positions(client, db_session):
    from tests.test_helpers import create_test_identity
    session_a, _ = create_test_identity(db_session, "tok-user-a")
    execute(client, session_a, single_leg_payload(client_order_id="exec-iso-a"))

    session_b, _ = create_test_identity(db_session, "tok-user-b")
    resp = client.get("/paper/positions", headers=headers(session_b))
    assert resp.status_code == 200
    assert resp.json() == []

    resp = client.get("/paper/orders", headers=headers(session_b))
    assert resp.status_code == 200
    assert resp.json() == []

    port = client.get("/paper/portfolio", headers=headers(session_b)).json()["summary"]
    assert port["available_cash"] == 500000
    assert port["open_position_count"] == 0


def test_user_b_cannot_exit_user_a_position(client, db_session):
    from app.models import Position
    from tests.test_helpers import create_test_identity

    session_a, _ = create_test_identity(db_session, "tok-user-a")
    execute(client, session_a, single_leg_payload(client_order_id="exec-iso-b"))
    pos = db_session.query(Position).first()

    session_b, _ = create_test_identity(db_session, "tok-user-b")
    resp = exit_position(client, session_b, pos.id, {"client_order_id": "exit-iso-b"})
    assert resp.status_code == 404
    assert db_session.query(Position).first().status == "open"


# ---- Journal linkage (§22) ---------------------------------------------------


def test_execution_creates_journal_record_with_same_execution_id(client, logged_in, db_session):
    from app.models import Leg, Trade

    resp = execute(client, logged_in, exec_payload())
    exec_id = resp.json()["execution_id"]

    trades = db_session.query(Trade).all()
    assert len(trades) == 1
    assert trades[0].strategy_execution_id == exec_id
    assert trades[0].client_order_id == "exec-phase5-0001"
    assert trades[0].status == "open"
    assert trades[0].entry_net == pytest.approx((125.25 - 35.60) * LOT)
    legs = db_session.query(Leg).all()
    assert len(legs) == 2
    # Journal legs carry the AUTHORITATIVE fill prices.
    assert {l.premium for l in legs} == {125.25, 35.60}


def test_full_exit_closes_journal_trade(client, logged_in, db_session):
    from app.models import Leg, Trade

    execute(client, logged_in, single_leg_payload(client_order_id="exec-jrnl"))
    pos = first_position(db_session)
    exit_position(client, logged_in, pos.id, {"client_order_id": "exit-jrnl", "quantity": 1})

    trade = db_session.query(Trade).first()
    assert trade.status == "closed"
    assert trade.exit_at is not None
    assert trade.realized_pnl == (125.25 - 125.25) * LOT  # flat exit at same price
    leg = db_session.query(Leg).first()
    assert leg.exit_price == 125.25
    assert leg.realized_pnl == 0.0


# ---- Reconciliation (§23) ----------------------------------------------------


def test_reconcile_valid_after_trades(client, logged_in):
    execute(client, logged_in, exec_payload(client_order_id="exec-rec-1"))
    body = client.get("/paper/reconcile", headers=headers(logged_in)).json()
    assert body["valid"] is True
    assert body["discrepancies"] == []


def test_reconcile_detects_cash_mismatch(client, logged_in, db_session):
    from app.models import PaperTransaction

    execute(client, logged_in, exec_payload(client_order_id="exec-rec-2"))
    txn = db_session.query(PaperTransaction).first()
    db_session.delete(txn)
    db_session.commit()

    body = client.get("/paper/reconcile", headers=headers(logged_in)).json()
    assert body["valid"] is False
    assert any(d["type"] == "CASH_MISMATCH" for d in body["discrepancies"])


# ---- Reset (§30 UI support) --------------------------------------------------


def test_portfolio_reset_clears_state(client, logged_in, db_session):
    from app.models import PaperOrder, Position, StrategyExecution, Trade

    execute(client, logged_in, exec_payload(client_order_id="exec-reset"))
    resp = client.post("/paper/portfolio/reset", headers=headers(logged_in))
    assert resp.status_code == 200
    summary = resp.json()["summary"]
    assert summary["available_cash"] == 500000
    assert summary["open_position_count"] == 0
    assert db_session.query(StrategyExecution).count() == 0
    assert db_session.query(PaperOrder).count() == 0
    assert db_session.query(Position).count() == 0
    assert db_session.query(Trade).count() == 0# ---- Auth guard --------------------------------------------------------------
def test_execution_requires_login(client):
    resp = client.post("/paper/executions", json=exec_payload())
    assert resp.status_code == 401


def test_positions_requires_login(client):
    assert client.get("/paper/positions").status_code == 401


def test_portfolio_requires_login(client):
    assert client.get("/paper/portfolio").status_code == 401


# ---- Phase 5.2.1: strategy identity (§3/§4) ---------------------------------

# Long Seagull legs: BUY 24350 CE, SELL 24550 CE, SELL 25000 PE (EXPIRY).
# Every strategy below uses instruments that no other strategy in this file
# touches — positions net by (symbol, expiry, strike, option_type), so
# overlapping instruments would merge rows and blur execution identity.
SEAGULL_LEGS = [
    {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24350,
     "option_type": "call", "action": "buy", "quantity": 1, "lot_size": LOT},
    {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24550,
     "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT},
    {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 25000,
     "option_type": "put", "action": "sell", "quantity": 1, "lot_size": LOT},
]

# Bull Put Spread legs: SELL 25100 PE, BUY 26000 PE (EXPIRY).
BULL_PUT_LEGS = [
    {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 25100,
     "option_type": "put", "action": "sell", "quantity": 1, "lot_size": LOT},
    {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 26000,
     "option_type": "put", "action": "buy", "quantity": 1, "lot_size": LOT},
]

# Bull Condor legs on EXPIRY2 (distinct instruments): BUY 24350 CE, SELL 24400
# CE, SELL 24350 PE, BUY 24400 PE.
BULL_CONDOR_LEGS = [
    {"symbol": "NIFTY", "expiration_date": EXPIRY2, "strike_price": 24350,
     "option_type": "call", "action": "buy", "quantity": 1, "lot_size": LOT},
    {"symbol": "NIFTY", "expiration_date": EXPIRY2, "strike_price": 24400,
     "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT},
    {"symbol": "NIFTY", "expiration_date": EXPIRY2, "strike_price": 24350,
     "option_type": "put", "action": "sell", "quantity": 1, "lot_size": LOT},
    {"symbol": "NIFTY", "expiration_date": EXPIRY2, "strike_price": 24400,
     "option_type": "put", "action": "buy", "quantity": 1, "lot_size": LOT},
]


def test_named_strategy_tags_preserved_on_positions(client, logged_in):
    """Long Seagull / Bull Put Spread / Bull Condor never render as Custom."""
    seagull = execute(client, logged_in, exec_payload(
        client_order_id="exec-tag-seagull", strategy_tag="Long Seagull", legs=SEAGULL_LEGS
    )).json()
    bps = execute(client, logged_in, exec_payload(
        client_order_id="exec-tag-bps", strategy_tag="Bull Put Spread", legs=BULL_PUT_LEGS
    )).json()
    condor = execute(client, logged_in, exec_payload(
        client_order_id="exec-tag-condor", strategy_tag="Bull Condor", legs=BULL_CONDOR_LEGS
    )).json()

    positions = client.get("/paper/positions", headers=headers(logged_in)).json()
    assert len(positions) == 3 + 2 + 4
    tags = {p["strategy_tag"] for p in positions}
    assert tags == {"Long Seagull", "Bull Put Spread", "Bull Condor"}
    # Every position carries its execution id — the authoritative grouping key.
    by_exec = {}
    for p in positions:
        by_exec.setdefault(p["strategy_execution_id"], set()).add(p["strategy_tag"])
    assert by_exec[seagull["execution_id"]] == {"Long Seagull"}
    assert by_exec[bps["execution_id"]] == {"Bull Put Spread"}
    assert by_exec[condor["execution_id"]] == {"Bull Condor"}


def test_custom_unnamed_strategy_remains_custom(client, logged_in):
    # No real strategy name in the request → backend falls back to "Custom"
    # (never a lie, never inferred from the legs).
    payload = exec_payload(client_order_id="exec-tag-custom")
    del payload["strategy_tag"]
    resp = execute(client, logged_in, payload)
    assert resp.status_code == 200
    positions = client.get("/paper/positions", headers=headers(logged_in)).json()
    assert len(positions) == 2
    assert {p["strategy_tag"] for p in positions} == {"Custom"}


def test_legacy_position_without_execution_falls_back_to_custom(client, logged_in, db_session):
    from datetime import datetime, timezone

    from app.models import Position

    now = datetime.now(timezone.utc)
    db_session.add(Position(
        user_id=db_session._test_user_id, symbol="NIFTY", expiry=EXPIRY, strike=24400,
        option_type="call", net_quantity=1, average_entry_price=50.0,
        lot_size=LOT, realized_pnl=0.0, status="open",
        strategy_execution_id=None, opened_at=now,
    ))
    db_session.commit()
    positions = client.get("/paper/positions", headers=headers(logged_in)).json()
    assert any(p["strategy_tag"] == "Custom" for p in positions)


def test_dangling_execution_id_falls_back_to_custom(client, logged_in, db_session):
    from datetime import datetime, timezone

    from app.models import Position

    now = datetime.now(timezone.utc)
    db_session.add(Position(
        user_id=db_session._test_user_id, symbol="NIFTY", expiry=EXPIRY, strike=24450,
        option_type="put", net_quantity=-1, average_entry_price=60.0,
        lot_size=LOT, realized_pnl=0.0, status="open",
        strategy_execution_id="exec-no-longer-exists", opened_at=now,
    ))
    db_session.commit()
    positions = client.get("/paper/positions", headers=headers(logged_in)).json()
    assert any(p["strategy_tag"] == "Custom" for p in positions)


def test_same_execution_groups_and_distinct_executions_stay_separate(client, logged_in):
    # Two SEPARATE Long Seagull executions: same strategy name, different ids,
    # non-overlapping instruments (positions net by instrument, so a repeat of
    # identical legs would merge into one group — this test uses distinct
    # strikes to prove different executions never mix).
    first = execute(client, logged_in, exec_payload(
        client_order_id="exec-seagull-a", strategy_tag="Long Seagull", legs=SEAGULL_LEGS
    )).json()
    second_legs = [
        {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 25100,
         "option_type": "call", "action": "buy", "quantity": 1, "lot_size": LOT},
        {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 26000,
         "option_type": "call", "action": "sell", "quantity": 1, "lot_size": LOT},
        {"symbol": "NIFTY", "expiration_date": EXPIRY, "strike_price": 24550,
         "option_type": "put", "action": "sell", "quantity": 1, "lot_size": LOT},
    ]
    second = execute(client, logged_in, exec_payload(
        client_order_id="exec-seagull-b", strategy_tag="Long Seagull", legs=second_legs
    )).json()
    assert first["execution_id"] != second["execution_id"]

    positions = client.get("/paper/positions", headers=headers(logged_in)).json()
    ids = {p["strategy_execution_id"] for p in positions}
    assert ids == {first["execution_id"], second["execution_id"]}
    # The three legs of one execution group together; the other execution's
    # legs never mix in.
    for exec_id in ids:
        legs = [p for p in positions if p["strategy_execution_id"] == exec_id]
        assert len(legs) == 3
        assert {p["strategy_tag"] for p in legs} == {"Long Seagull"}


def test_positions_response_exposes_execution_id_and_strategy_tag(client, logged_in):
    execute(client, logged_in, exec_payload(client_order_id="exec-tag-expose"))
    pos = client.get("/paper/positions", headers=headers(logged_in)).json()[0]
    assert pos["strategy_execution_id"]
    assert pos["strategy_tag"] == "Bull Call Spread"


# ---- Phase 5.2.1: option tick-size fills (§17/§18/§20) ------------------------


def test_entry_fill_price_is_tick_rounded(client, logged_in, chain_quotes, db_session):
    from app.models import PaperOrder

    # Raw broker LTP 125.23 is NOT a valid ₹0.05 tick → fill at 125.25.
    chain_quotes[EXPIRY][24350]["call"] = 125.23
    resp = execute(client, logged_in, exec_payload(client_order_id="exec-tick-entry"))
    assert resp.status_code == 200
    fills = {o["strike"]: o["fill_price"] for o in resp.json()["orders"]}
    assert fills[24350] == 125.25
    assert fills[24550] == pytest.approx(35.60)
    # The persisted authoritative order agrees (fill boundary == display).
    order = db_session.query(PaperOrder).filter_by(kind="entry", strike=24350).one()
    assert order.fill_price == 125.25


def test_exit_fill_price_is_tick_rounded(client, logged_in, chain_quotes):
    execute(client, logged_in, exec_payload(client_order_id="exec-tick-exit"))
    positions = client.get("/paper/positions", headers=headers(logged_in)).json()
    pos = next(p for p in positions if p["strike"] == 24550)
    # Raw LTP 35.62 → valid tick 35.60.
    chain_quotes[EXPIRY][24550]["call"] = 35.62
    resp = exit_position(client, logged_in, pos["id"], {"client_order_id": "exit-tick-1", "quantity": 1})
    assert resp.status_code == 200
    assert resp.json()["order"]["fill_price"] == 35.60


def test_bulk_exit_fill_prices_are_tick_rounded(client, logged_in, chain_quotes):
    execute(client, logged_in, exec_payload(client_order_id="exec-tick-bulk"))
    # 24350 call 125.23 → 125.25; 24550 call 35.62 → 35.60.
    chain_quotes[EXPIRY][24350]["call"] = 125.23
    chain_quotes[EXPIRY][24550]["call"] = 35.62
    resp = client.post(
        "/paper/positions/exit-all",
        headers=headers(logged_in),
        json={"client_order_id": "exitall-tick-1"},
    )
    assert resp.status_code == 200
    fills = {p["strike"]: p["fill_price"] for p in resp.json()["positions"]}
    assert fills[24350] == 125.25
    assert fills[24550] == 35.60


# ---- Phase 5.2.1: active-position semantics (§7) ------------------------------


def test_zero_quantity_positions_never_appear_as_active(client, logged_in, db_session):
    from app.models import Position

    execute(client, logged_in, exec_payload(client_order_id="exec-zero-qty"))
    # Force one instrument to zero quantity while keeping status="open" —
    # it must never surface in the ACTIVE list (the server-side invariant is
    # status == "open" AND net_quantity != 0).
    pos = db_session.query(Position).filter_by(strike=24350).one()
    pos.net_quantity = 0
    pos.status = "open"
    db_session.commit()

    active = client.get("/paper/positions", headers=headers(logged_in)).json()
    assert all(p["net_quantity"] != 0 for p in active)
    assert all(p["status"] == "open" for p in active)
    assert len(active) == 1  # only the 24550 leg remains


def test_open_positions_are_user_isolated(client, logged_in, db_session):
    from datetime import datetime, timezone

    from app.models import Position

    other_user = "tok-other-user"
    now = datetime.now(timezone.utc)
    db_session.add(Position(
        user_id=other_user, symbol="NIFTY", expiry=EXPIRY, strike=24600,
        option_type="call", net_quantity=3, average_entry_price=40.0,
        lot_size=LOT, realized_pnl=0.0, status="open",
        strategy_execution_id=None, opened_at=now,
    ))
    db_session.commit()

    execute(client, logged_in, exec_payload(client_order_id="exec-isolation"))
    active = client.get("/paper/positions", headers=headers(logged_in)).json()
    assert all(p["strategy_execution_id"] is not None for p in active)
    assert all(p["strike"] != 24600 for p in active)
    assert len(active) == 2


# ---- Journal parent locking and lost-update protection ----------------------


def test_journal_trade_locks_are_acquired_in_ascending_order():
    """Parent journal rows lock one at a time in ascending primary-key order."""
    from types import SimpleNamespace

    from app.services import paper_execution as pe

    class RecordingSession:
        def __init__(self):
            self.locked_ids = []

        def scalar(self, statement):
            params = statement.compile().params
            id_values = [
                value for key, value in params.items() if key.startswith("id_")
            ]
            assert len(id_values) == 1
            assert statement._for_update_arg is not None
            assert "FOR UPDATE" in str(statement)
            self.locked_ids.append(id_values[0])
            return SimpleNamespace(id=id_values[0], user_id="user-1")

    session = RecordingSession()
    locked = pe._lock_journal_trades("user-1", [7, 2, 5, 2], session)

    assert locked == {2, 5, 7}
    assert session.locked_ids == [2, 5, 7]


def test_bulk_exit_prelocks_all_touched_journal_parents_before_loop(
    client, logged_in, db_session, monkeypatch
):
    """Bulk exit locks the union of touched parents before any position exit."""
    from sqlalchemy import select

    from app.models import Trade
    from app.services import paper_execution as pe

    execute(client, logged_in, single_leg_payload(client_order_id="bulk-lock-1"))
    second = single_leg_payload(client_order_id="bulk-lock-2")
    second["legs"] = [
        {
            "symbol": "NIFTY",
            "expiration_date": EXPIRY,
            "strike_price": 25000,
            "option_type": "put",
            "action": "buy",
            "quantity": 1,
            "lot_size": LOT,
        }
    ]
    execute(client, logged_in, second)
    expected_trade_ids = tuple(
        sorted(db_session.scalars(select(Trade.id)).all())
    )
    assert len(expected_trade_ids) == 2

    events = []
    real_lock = pe._lock_journal_trades
    real_exit = pe.exit_position

    def recording_lock(user_id, trade_ids, db):
        events.append(("lock", tuple(sorted({int(t) for t in trade_ids}))))
        return real_lock(user_id, trade_ids, db)

    def recording_exit(*args, **kwargs):
        events.append(("exit", None))
        return real_exit(*args, **kwargs)

    monkeypatch.setattr(pe, "_lock_journal_trades", recording_lock)
    monkeypatch.setattr(pe, "exit_position", recording_exit)

    resp = client.post(
        "/paper/positions/exit-all",
        headers=headers(logged_in),
        json={"client_order_id": "bulk-lock-exit"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "SUCCESS"
    assert events[0] == ("lock", expected_trade_ids)
    assert events[1][0] == "exit"


def test_exit_position_preserves_previously_closed_journal_leg(tmp_path):
    """A stale position-exit session cannot overwrite a committed leg close."""
    from datetime import datetime, timezone

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.models import (
        Leg,
        PaperOrder,
        PaperTransaction,
        Position,
        Trade,
    )
    from app.schemas import ExitRequestIn
    from app.services.journal import close_leg as close_leg_service
    from app.services.paper_execution import exit_position as exit_position_service

    engine = create_engine(
        f"sqlite:///{tmp_path / 'position-journal-race.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    now = datetime.now(timezone.utc)
    setup = Session()
    try:
        trade = Trade(
            user_id="race-user",
            symbol="NIFTY",
            strategy_tag="Race",
            status="open",
            entry_net=100.0 * LOT,
            entry_at=now,
        )
        setup.add(trade)
        setup.flush()
        leg = Leg(
            trade_id=trade.id,
            symbol="NIFTY",
            expiration_date=EXPIRY,
            strike_price=25000,
            option_type="call",
            action="buy",
            premium=100.0,
            quantity=1,
            lot_size=LOT,
        )
        setup.add(leg)
        setup.flush()
        position = Position(
            user_id="race-user",
            symbol="NIFTY",
            expiry=EXPIRY,
            strike=25000,
            option_type="call",
            net_quantity=1,
            average_entry_price=100.0,
            lot_size=LOT,
            realized_pnl=0.0,
            status="open",
            strategy_execution_id=None,
            opened_at=now,
            updated_at=now,
        )
        setup.add(position)
        setup.flush()
        setup.add(
            PaperOrder(
                user_id="race-user",
                client_order_id="position-journal-entry",
                execution_id=None,
                position_id=position.id,
                kind="entry",
                symbol="NIFTY",
                expiry=EXPIRY,
                strike=25000,
                option_type="call",
                action="buy",
                quantity=1,
                lot_size=LOT,
                status="FILLED",
                filled_quantity=1,
                fill_price=100.0,
                price_source="market",
                journal_leg_id=leg.id,
                created_at=now,
                updated_at=now,
            )
        )
        setup.commit()
        trade_id = trade.id
        leg_id = leg.id
        position_id = position.id
    finally:
        setup.close()

    stale = Session(expire_on_commit=False)
    winner = Session()
    try:
        stale_trade = stale.scalar(
            select(Trade).where(Trade.id == trade_id)
        )
        assert stale_trade is not None
        assert stale_trade.legs[0].exit_at is None
        stale.commit()

        close_leg_service("race-user", trade_id, leg_id, 50.0, winner)
        winner_leg = winner.get(Leg, leg_id)
        original_exit_at = winner_leg.exit_at
        original_realized = winner_leg.realized_pnl
        assert original_exit_at is not None

        # The stale session still holds the pre-close open leg in its
        # identity map, yet the exit must leave the winner's journal values.
        stale_leg = stale.get(Leg, leg_id)
        assert stale_leg.exit_at is None
        exit_position_service(
            "race-user",
            position_id,
            ExitRequestIn(
                client_order_id="position-journal-exit", quantity=1
            ),
            stale,
            70.0,
        )

        stale.expire_all()
        stored_leg = stale.get(Leg, leg_id)
        assert stored_leg.exit_price == pytest.approx(50.0)
        assert stored_leg.exit_at == original_exit_at
        assert stored_leg.realized_pnl == pytest.approx(original_realized)

        stored_trade = stale.get(Trade, trade_id)
        assert stored_trade.status == "closed"
        assert stored_trade.exit_at == original_exit_at
        assert stored_trade.realized_pnl == pytest.approx(original_realized)
        assert stored_trade.realized_pnl == pytest.approx(
            stored_leg.realized_pnl or 0.0
        )

        stored_position = stale.get(Position, position_id)
        assert stored_position.status == "closed"
        assert stored_position.net_quantity == 0
        assert stored_position.realized_pnl == pytest.approx(
            (70.0 - 100.0) * LOT
        )

        orders = stale.scalars(
            select(PaperOrder)
            .where(PaperOrder.user_id == "race-user")
            .order_by(PaperOrder.id)
        ).all()
        assert [order.kind for order in orders] == ["entry", "exit"]
        assert orders[1].fill_price == pytest.approx(70.0)

        txns = stale.scalars(
            select(PaperTransaction).where(
                PaperTransaction.user_id == "race-user"
            )
        ).all()
        assert len(txns) == 1
        assert txns[0].order_id == orders[1].id
    finally:
        stale.close()
        winner.close()
        engine.dispose()


def _seed_journal_entry(
    session,
    *,
    user_id,
    position_id,
    client_order_id,
    symbol,
    expiry,
    strike,
    option_type,
    quantity,
    premium,
    lot_size,
    now,
    owned=True,
):
    """Seed one open parent trade, journal leg, and linked FILLED entry order."""
    from app.models import Leg, PaperOrder, Trade

    trade = Trade(
        user_id=user_id,
        symbol=symbol,
        strategy_tag=f"Standalone {client_order_id}",
        status="open",
        entry_net=premium * quantity * lot_size,
        entry_at=now,
    )
    session.add(trade)
    session.flush()
    leg = Leg(
        trade_id=trade.id,
        symbol=symbol,
        expiration_date=expiry,
        strike_price=strike,
        option_type=option_type,
        action="buy",
        premium=premium,
        quantity=quantity,
        lot_size=lot_size,
    )
    session.add(leg)
    session.flush()
    order = PaperOrder(
        user_id=user_id,
        client_order_id=client_order_id,
        execution_id=None,
        position_id=position_id if owned else None,
        kind="entry",
        symbol=symbol,
        expiry=expiry,
        strike=strike,
        option_type=option_type,
        action="buy",
        quantity=quantity,
        lot_size=lot_size,
        status="FILLED",
        filled_quantity=quantity,
        fill_price=premium,
        price_source="market",
        journal_leg_id=leg.id,
        created_at=now,
        updated_at=now,
    )
    session.add(order)
    session.flush()
    return trade, leg, order


@pytest.mark.parametrize("exit_target", ["upper", "lower"])
def test_standalone_position_exit_closes_only_own_journal_leg(
    tmp_path, exit_target
):
    """Case-variant standalone positions cannot close each other's journal leg."""
    from datetime import datetime, timezone

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.models import Leg, PaperOrder, PaperTransaction, Position, Trade
    from app.schemas import ExitRequestIn
    from app.services.paper_execution import exit_position as exit_position_service

    engine = create_engine(
        f"sqlite:///{tmp_path / 'standalone-ownership.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    now = datetime.now(timezone.utc)
    user_id = "standalone-owner"
    expiry = EXPIRY
    strike = 25000
    option_type = "call"

    setup = Session()
    try:
        upper_position = Position(
            user_id=user_id,
            symbol="FINNIFTY",
            expiry=expiry,
            strike=strike,
            option_type=option_type,
            net_quantity=1,
            average_entry_price=100.0,
            lot_size=LOT,
            realized_pnl=0.0,
            status="open",
            strategy_execution_id=None,
            opened_at=now,
            updated_at=now,
        )
        lower_position = Position(
            user_id=user_id,
            symbol="finnifty",
            expiry=expiry,
            strike=strike,
            option_type=option_type,
            net_quantity=1,
            average_entry_price=200.0,
            lot_size=LOT,
            realized_pnl=0.0,
            status="open",
            strategy_execution_id=None,
            opened_at=now,
            updated_at=now,
        )
        setup.add_all([upper_position, lower_position])
        setup.flush()
        upper_entry = _seed_journal_entry(
            setup,
            user_id=user_id,
            position_id=upper_position.id,
            client_order_id="legacy-upper-entry",
            symbol="FINNIFTY",
            expiry=expiry,
            strike=strike,
            option_type=option_type,
            quantity=1,
            premium=100.0,
            lot_size=LOT,
            now=now,
        )
        lower_entry = _seed_journal_entry(
            setup,
            user_id=user_id,
            position_id=lower_position.id,
            client_order_id="legacy-lower-entry",
            symbol="FINNIFTY",
            expiry=expiry,
            strike=strike,
            option_type=option_type,
            quantity=1,
            premium=200.0,
            lot_size=LOT,
            now=now,
        )
        setup.commit()
        position_ids = {
            "upper": upper_position.id,
            "lower": lower_position.id,
        }
        journal_ids = {
            "upper": (upper_entry[0].id, upper_entry[1].id),
            "lower": (lower_entry[0].id, lower_entry[1].id),
        }
        snapshots = {
            "upper": {
                "position": (
                    upper_position.status,
                    upper_position.net_quantity,
                    upper_position.realized_pnl,
                ),
                "leg": (
                    upper_entry[1].exit_at,
                    upper_entry[1].exit_price,
                    upper_entry[1].realized_pnl,
                ),
                "trade": (
                    upper_entry[0].status,
                    upper_entry[0].exit_at,
                    upper_entry[0].realized_pnl,
                ),
            },
            "lower": {
                "position": (
                    lower_position.status,
                    lower_position.net_quantity,
                    lower_position.realized_pnl,
                ),
                "leg": (
                    lower_entry[1].exit_at,
                    lower_entry[1].exit_price,
                    lower_entry[1].realized_pnl,
                ),
                "trade": (
                    lower_entry[0].status,
                    lower_entry[0].exit_at,
                    lower_entry[0].realized_pnl,
                ),
            },
        }
    finally:
        setup.close()

    other_key = "lower" if exit_target == "upper" else "upper"
    other_before = snapshots[other_key]
    expected_entry_price = 100.0 if exit_target == "upper" else 200.0

    session = Session()
    try:
        exit_position_service(
            user_id,
            position_ids[exit_target],
            ExitRequestIn(
                client_order_id=f"exit-{exit_target}-standalone", quantity=1
            ),
            session,
            250.0,
        )
        session.expire_all()

        exited_position = session.get(Position, position_ids[exit_target])
        assert exited_position.status == "closed"
        assert exited_position.net_quantity == 0
        assert exited_position.realized_pnl == pytest.approx(
            (250.0 - expected_entry_price) * LOT
        )

        exited_trade_id, exited_leg_id = journal_ids[exit_target]
        exited_leg = session.get(Leg, exited_leg_id)
        exited_trade = session.get(Trade, exited_trade_id)
        assert exited_leg.exit_at is not None
        assert exited_leg.exit_price == pytest.approx(250.0)
        assert exited_leg.realized_pnl == pytest.approx(
            (250.0 - expected_entry_price) * LOT
        )
        assert exited_trade.status == "closed"
        assert exited_trade.exit_at == exited_leg.exit_at
        assert exited_trade.realized_pnl == pytest.approx(
            exited_leg.realized_pnl
        )

        other_position = session.get(Position, position_ids[other_key])
        other_trade_id, other_leg_id = journal_ids[other_key]
        other_leg = session.get(Leg, other_leg_id)
        other_trade = session.get(Trade, other_trade_id)
        assert (
            other_position.status,
            other_position.net_quantity,
            other_position.realized_pnl,
        ) == other_before["position"]
        assert (
            other_leg.exit_at,
            other_leg.exit_price,
            other_leg.realized_pnl,
        ) == other_before["leg"]
        assert (
            other_trade.status,
            other_trade.exit_at,
            other_trade.realized_pnl,
        ) == other_before["trade"]

        orders = session.scalars(
            select(PaperOrder)
            .where(PaperOrder.user_id == user_id)
            .order_by(PaperOrder.id)
        ).all()
        exit_orders = [order for order in orders if order.kind == "exit"]
        assert len(exit_orders) == 1
        assert exit_orders[0].position_id == position_ids[exit_target]
        txns = session.scalars(
            select(PaperTransaction).where(
                PaperTransaction.user_id == user_id
            )
        ).all()
        assert len(txns) == 1
    finally:
        session.close()
        engine.dispose()


def test_standalone_position_fifo_uses_only_own_multiple_entries(tmp_path):
    """Multiple owned entry orders keep FIFO across partial and final exits."""
    from datetime import datetime, timezone

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.models import Leg, PaperOrder, PaperTransaction, Position, Trade
    from app.schemas import ExitRequestIn
    from app.services.paper_execution import exit_position as exit_position_service

    engine = create_engine(
        f"sqlite:///{tmp_path / 'standalone-fifo.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    now = datetime.now(timezone.utc)
    user_id = "standalone-fifo-user"

    setup = Session()
    try:
        position = Position(
            user_id=user_id,
            symbol="FINNIFTY",
            expiry=EXPIRY,
            strike=25000,
            option_type="call",
            net_quantity=3,
            average_entry_price=150.0,
            lot_size=LOT,
            realized_pnl=0.0,
            status="open",
            strategy_execution_id=None,
            opened_at=now,
            updated_at=now,
        )
        setup.add(position)
        setup.flush()
        first_entry = _seed_journal_entry(
            setup,
            user_id=user_id,
            position_id=position.id,
            client_order_id="fifo-owned-entry-one",
            symbol="FINNIFTY",
            expiry=EXPIRY,
            strike=25000,
            option_type="call",
            quantity=1,
            premium=100.0,
            lot_size=LOT,
            now=now,
        )
        second_entry = _seed_journal_entry(
            setup,
            user_id=user_id,
            position_id=position.id,
            client_order_id="fifo-owned-entry-two",
            symbol="FINNIFTY",
            expiry=EXPIRY,
            strike=25000,
            option_type="call",
            quantity=2,
            premium=200.0,
            lot_size=LOT,
            now=now,
        )
        unrelated_trade = Trade(
            user_id=user_id,
            symbol="BANKNIFTY",
            strategy_tag="Unrelated",
            status="open",
            entry_net=100.0 * LOT,
            entry_at=now,
        )
        setup.add(unrelated_trade)
        setup.flush()
        unrelated_leg = Leg(
            trade_id=unrelated_trade.id,
            symbol="BANKNIFTY",
            expiration_date=EXPIRY,
            strike_price=25000,
            option_type="call",
            action="buy",
            premium=100.0,
            quantity=1,
            lot_size=LOT,
        )
        setup.add(unrelated_leg)
        setup.commit()
        position_id = position.id
        first_trade_id, first_leg_id = first_entry[0].id, first_entry[1].id
        second_trade_id, second_leg_id = second_entry[0].id, second_entry[1].id
        unrelated_trade_id, unrelated_leg_id = (
            unrelated_trade.id,
            unrelated_leg.id,
        )
    finally:
        setup.close()

    session = Session()
    try:
        exit_position_service(
            user_id,
            position_id,
            ExitRequestIn(client_order_id="fifo-partial-exit", quantity=1),
            session,
            250.0,
        )
        session.expire_all()

        position = session.get(Position, position_id)
        first_leg = session.get(Leg, first_leg_id)
        second_leg = session.get(Leg, second_leg_id)
        first_trade = session.get(Trade, first_trade_id)
        second_trade = session.get(Trade, second_trade_id)
        assert position.status == "open"
        assert position.net_quantity == 2
        assert position.realized_pnl == pytest.approx(
            (250.0 - 150.0) * LOT
        )
        assert first_leg.exit_at is not None
        assert first_leg.exit_price == pytest.approx(250.0)
        assert first_leg.realized_pnl == pytest.approx(
            (250.0 - 100.0) * LOT
        )
        assert first_trade.status == "closed"
        assert first_trade.realized_pnl == pytest.approx(
            first_leg.realized_pnl
        )
        assert second_leg.exit_at is None
        assert second_leg.exit_price is None
        assert second_trade.status == "open"
        assert session.get(Trade, unrelated_trade_id).status == "open"
        assert session.get(Leg, unrelated_leg_id).exit_at is None

        exit_position_service(
            user_id,
            position_id,
            ExitRequestIn(client_order_id="fifo-final-exit", quantity=2),
            session,
            260.0,
        )
        session.expire_all()

        position = session.get(Position, position_id)
        first_leg = session.get(Leg, first_leg_id)
        second_leg = session.get(Leg, second_leg_id)
        first_trade = session.get(Trade, first_trade_id)
        second_trade = session.get(Trade, second_trade_id)
        assert position.status == "closed"
        assert position.net_quantity == 0
        assert position.realized_pnl == pytest.approx(
            (250.0 - 150.0) * LOT + (260.0 - 150.0) * 2 * LOT
        )
        assert first_leg.exit_price == pytest.approx(250.0)
        assert first_leg.realized_pnl == pytest.approx(
            (250.0 - 100.0) * LOT
        )
        assert first_trade.status == "closed"
        assert second_leg.exit_at is not None
        assert second_leg.exit_price == pytest.approx(260.0)
        # FIFO consumes the first order's quantity again before covering the
        # second order, so this 2-lot leg closes with one covered lot realized.
        assert second_leg.realized_pnl == pytest.approx(
            (260.0 - 200.0) * LOT
        )
        assert second_trade.status == "closed"
        assert second_trade.realized_pnl == pytest.approx(
            second_leg.realized_pnl
        )
        assert session.get(Trade, unrelated_trade_id).status == "open"
        assert session.get(Leg, unrelated_leg_id).exit_at is None

        orders = session.scalars(
            select(PaperOrder).where(PaperOrder.user_id == user_id)
        ).all()
        assert len([order for order in orders if order.kind == "exit"]) == 2
        txns = session.scalars(
            select(PaperTransaction).where(
                PaperTransaction.user_id == user_id
            )
        ).all()
        assert len(txns) == 2
    finally:
        session.close()
        engine.dispose()


def test_standalone_position_exit_fails_closed_for_null_position_owner(
    tmp_path,
):
    """Legacy entry orders without position_id are never guessed or reassigned."""
    from datetime import datetime, timezone

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.models import Leg, PaperOrder, PaperTransaction, Position, Trade
    from app.schemas import ExitRequestIn
    from app.services.paper_execution import exit_position as exit_position_service

    engine = create_engine(
        f"sqlite:///{tmp_path / 'standalone-null-owner.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    now = datetime.now(timezone.utc)
    user_id = "standalone-null-owner"

    setup = Session()
    try:
        position = Position(
            user_id=user_id,
            symbol="NIFTY",
            expiry=EXPIRY,
            strike=25000,
            option_type="call",
            net_quantity=1,
            average_entry_price=100.0,
            lot_size=LOT,
            realized_pnl=0.0,
            status="open",
            strategy_execution_id=None,
            opened_at=now,
            updated_at=now,
        )
        setup.add(position)
        setup.flush()
        unowned_entry = _seed_journal_entry(
            setup,
            user_id=user_id,
            position_id=None,
            client_order_id="unowned-legacy-entry",
            symbol="NIFTY",
            expiry=EXPIRY,
            strike=25000,
            option_type="call",
            quantity=1,
            premium=100.0,
            lot_size=LOT,
            now=now,
            owned=False,
        )
        unrelated_trade = Trade(
            user_id=user_id,
            symbol="BANKNIFTY",
            strategy_tag="Unrelated",
            status="open",
            entry_net=100.0 * LOT,
            entry_at=now,
        )
        setup.add(unrelated_trade)
        setup.flush()
        unrelated_leg = Leg(
            trade_id=unrelated_trade.id,
            symbol="BANKNIFTY",
            expiration_date=EXPIRY,
            strike_price=25000,
            option_type="call",
            action="buy",
            premium=100.0,
            quantity=1,
            lot_size=LOT,
        )
        setup.add(unrelated_leg)
        setup.commit()
        position_id = position.id
        unowned_trade_id, unowned_leg_id = (
            unowned_entry[0].id,
            unowned_entry[1].id,
        )
        unowned_order_id = unowned_entry[2].id
        unrelated_trade_id, unrelated_leg_id = (
            unrelated_trade.id,
            unrelated_leg.id,
        )
    finally:
        setup.close()

    session = Session()
    try:
        exit_position_service(
            user_id,
            position_id,
            ExitRequestIn(client_order_id="null-owner-exit", quantity=1),
            session,
            70.0,
        )
        session.expire_all()

        position = session.get(Position, position_id)
        assert position.status == "closed"
        assert position.net_quantity == 0
        assert position.realized_pnl == pytest.approx((70.0 - 100.0) * LOT)

        unowned_trade = session.get(Trade, unowned_trade_id)
        unowned_leg = session.get(Leg, unowned_leg_id)
        unowned_order = session.get(PaperOrder, unowned_order_id)
        assert unowned_leg.exit_at is None
        assert unowned_leg.exit_price is None
        assert unowned_leg.realized_pnl is None
        assert unowned_trade.status == "open"
        assert unowned_trade.exit_at is None
        assert unowned_trade.realized_pnl is None
        assert unowned_order.position_id is None
        assert unowned_order.journal_leg_id == unowned_leg_id

        unrelated_trade = session.get(Trade, unrelated_trade_id)
        unrelated_leg = session.get(Leg, unrelated_leg_id)
        assert unrelated_trade.status == "open"
        assert unrelated_trade.exit_at is None
        assert unrelated_trade.realized_pnl is None
        assert unrelated_leg.exit_at is None
        assert unrelated_leg.exit_price is None
        assert unrelated_leg.realized_pnl is None

        orders = session.scalars(
            select(PaperOrder)
            .where(PaperOrder.user_id == user_id)
            .order_by(PaperOrder.id)
        ).all()
        assert [order.kind for order in orders] == ["entry", "exit"]
        assert orders[1].fill_price == pytest.approx(70.0)
        txns = session.scalars(
            select(PaperTransaction).where(
                PaperTransaction.user_id == user_id
            )
        ).all()
        assert len(txns) == 1
        assert len(session.scalars(select(Trade)).all()) == 2
        assert len(session.scalars(select(Leg)).all()) == 2
    finally:
        session.close()
        engine.dispose()
