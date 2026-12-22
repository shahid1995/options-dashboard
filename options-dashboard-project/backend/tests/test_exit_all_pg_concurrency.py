"""PostgreSQL concurrency verification for account-wide Exit All.

Real PostgreSQL only (TEST_DATABASE_URL). SQLite cannot exercise FOR UPDATE
row locking, so this module skips on non-PostgreSQL URLs.
"""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import Base, get_db
from app.main import app
from app.models import (
    BulkExitRecord,
    ExitExposureAllocation,
    Leg,
    PaperAccount,
    PaperOrder,
    PaperTransaction,
    Position,
    StrategyExecution,
    StrategyLegExposure,
    Trade,
)
from app.services import paper_execution as pe
from tests.day34_seeding import day34_gated_seeding  # noqa: F401

DB_URL = os.getenv("TEST_DATABASE_URL", "")
if not DB_URL or not DB_URL.startswith(("postgresql+psycopg://", "postgresql://")):
    pytest.skip("TEST_DATABASE_URL must point to PostgreSQL", allow_module_level=True)

ENGINE = create_engine(DB_URL, pool_pre_ping=True, poolclass=NullPool)
TestSession = sessionmaker(bind=ENGINE, autocommit=False, autoflush=False)


@pytest.fixture(autouse=True)
def _gated(day34_gated_seeding):
    yield


@pytest.fixture(scope="module", autouse=True)
def pg_tables():
    Base.metadata.create_all(bind=ENGINE)
    yield
    Base.metadata.drop_all(bind=ENGINE)


@pytest.fixture()
def client(monkeypatch):
    import app.db as _db_mod

    monkeypatch.setattr(_db_mod, "SessionLocal", TestSession)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def market_open_gate():
    from types import SimpleNamespace

    status = SimpleNamespace(
        status="open", source="test", trade_date="2026-08-14",
        checked_at="2026-08-14T10:00:00+05:30", message="open", error=None,
    )
    with patch("app.routers.paper.get_market_status", new=AsyncMock(return_value=status)):
        yield


@pytest.fixture(autouse=True)
def chain_mock():
    async def fake(token, instrument_key, expiry):
        return {"data": [{"strike_price": 24350, "underlying_spot_price": 24000.0,
                          "call_options": {"market_data": {"ltp": 125.25}, "option_greeks": {}},
                          "put_options": {"market_data": {"ltp": 90.0}, "option_greeks": {}}}]}

    with patch("app.services.upstox.get_option_chain", new=AsyncMock(side_effect=fake)):
        yield


@contextmanager
def _db_session():
    """Always roll back on error and close the session, even on test failure."""
    session = TestSession()
    try:
        yield session
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def _seed(client):
    from tests.test_helpers import create_test_identity

    with _db_session() as s:
        session_id, user_id = create_test_identity(s, "tok-pg")
    payload = {
        "client_order_id": "pg-seed-12345678",
        "symbol": "NIFTY",
        "strategy_tag": "Custom",
        "legs": [
            {"symbol": "NIFTY", "expiration_date": "2026-08-27", "strike_price": 24350,
             "option_type": "call", "action": "buy", "quantity": 1, "lot_size": 65},
        ],
    }
    r = client.post("/paper/executions", json=payload, headers={"X-Session-Id": session_id})
    assert r.status_code == 200, r.text
    return session_id, user_id


def _seed_two(client):
    """Seed an account with at least two open positions (call + put)."""
    from tests.test_helpers import create_test_identity

    with _db_session() as s:
        session_id, user_id = create_test_identity(s, "tok-pg2")
    payload = {
        "client_order_id": "pg-seed2-12345678",
        "symbol": "NIFTY",
        "strategy_tag": "Custom",
        "legs": [
            {"symbol": "NIFTY", "expiration_date": "2026-08-27", "strike_price": 24350,
             "option_type": "call", "action": "buy", "quantity": 1, "lot_size": 65},
            {"symbol": "NIFTY", "expiration_date": "2026-08-27", "strike_price": 24350,
             "option_type": "put", "action": "buy", "quantity": 1, "lot_size": 65},
        ],
    }
    r = client.post("/paper/executions", json=payload, headers={"X-Session-Id": session_id})
    assert r.status_code == 200, r.text
    return session_id, user_id


def _position_state(p):
    return {
        "id": p.id,
        "user_id": p.user_id,
        "symbol": p.symbol,
        "expiry": p.expiry,
        "strike": p.strike,
        "option_type": p.option_type,
        "net_quantity": p.net_quantity,
        "average_entry_price": p.average_entry_price,
        "lot_size": p.lot_size,
        "realized_pnl": p.realized_pnl,
        "status": p.status,
        "strategy_execution_id": p.strategy_execution_id,
        "opened_at": p.opened_at,
        "closed_at": p.closed_at,
        "updated_at": p.updated_at,
    }


def _order_state(o):
    return {
        "id": o.id,
        "user_id": o.user_id,
        "client_order_id": o.client_order_id,
        "execution_id": o.execution_id,
        "position_id": o.position_id,
        "kind": o.kind,
        "symbol": o.symbol,
        "expiry": o.expiry,
        "strike": o.strike,
        "option_type": o.option_type,
        "action": o.action,
        "quantity": o.quantity,
        "lot_size": o.lot_size,
        "status": o.status,
        "filled_quantity": o.filled_quantity,
        "fill_price": o.fill_price,
        "price_source": o.price_source,
        "realized_pnl": o.realized_pnl,
        "rejected_reason": o.rejected_reason,
        "journal_leg_id": o.journal_leg_id,
        "created_at": o.created_at,
        "updated_at": o.updated_at,
    }


def _transaction_state(t):
    return {
        "id": t.id,
        "user_id": t.user_id,
        "execution_id": t.execution_id,
        "order_id": t.order_id,
        "type": t.type,
        "amount": t.amount,
        "created_at": t.created_at,
    }


def _trade_state(t):
    return {
        "id": t.id,
        "user_id": t.user_id,
        "symbol": t.symbol,
        "strategy_tag": t.strategy_tag,
        "status": t.status,
        "entry_net": t.entry_net,
        "realized_pnl": t.realized_pnl,
        "entry_at": t.entry_at,
        "exit_at": t.exit_at,
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "strategy_execution_id": t.strategy_execution_id,
        "client_order_id": t.client_order_id,
    }


def _leg_state(leg):
    return {
        "id": leg.id,
        "trade_id": leg.trade_id,
        "symbol": leg.symbol,
        "expiration_date": leg.expiration_date,
        "strike_price": leg.strike_price,
        "option_type": leg.option_type,
        "action": leg.action,
        "premium": leg.premium,
        "quantity": leg.quantity,
        "lot_size": leg.lot_size,
        "entry_at": leg.entry_at,
        "exit_at": leg.exit_at,
        "exit_price": leg.exit_price,
        "realized_pnl": leg.realized_pnl,
    }


def _execution_state(e):
    return {
        "id": e.id,
        "user_id": e.user_id,
        "execution_id": e.execution_id,
        "client_order_id": e.client_order_id,
        "strategy_id": e.strategy_id,
        "strategy_tag": e.strategy_tag,
        "symbol": e.symbol,
        "status": e.status,
        "entry_net": e.entry_net,
        "realized_pnl": e.realized_pnl,
        "entry_at": e.entry_at,
        "exit_at": e.exit_at,
        "created_at": e.created_at,
        "updated_at": e.updated_at,
        "execution_metadata": e.execution_metadata,
        "tags": e.tags,
        "notes": e.notes,
    }


def _exposure_state(e):
    return {
        "id": e.id,
        "user_id": e.user_id,
        "execution_id": e.execution_id,
        "position_id": e.position_id,
        "order_id": e.order_id,
        "symbol": e.symbol,
        "expiry": e.expiry,
        "strike": e.strike,
        "option_type": e.option_type,
        "action": e.action,
        "original_quantity": e.original_quantity,
        "remaining_quantity": e.remaining_quantity,
        "status": e.status,
        "created_at": e.created_at,
        "updated_at": e.updated_at,
    }


def _allocation_state(a):
    return {
        "id": a.id,
        "user_id": a.user_id,
        "exit_order_id": a.exit_order_id,
        "exposure_id": a.exposure_id,
        "quantity": a.quantity,
        "created_at": a.created_at,
    }


def _bulk_record_state(b):
    return {
        "id": b.id,
        "user_id": b.user_id,
        "client_order_id": b.client_order_id,
        "scope": b.scope,
        "strategy_execution_id": b.strategy_execution_id,
        "status": b.status,
        "requested_count": b.requested_count,
        "exited_count": b.exited_count,
        "failed_count": b.failed_count,
        "total_realized_pnl": b.total_realized_pnl,
        "cash_change": b.cash_change,
        "positions_json": b.positions_json,
        "groups_json": b.groups_json,
        "errors_json": b.errors_json,
        "created_at": b.created_at,
    }


def _account_state(a):
    return {
        "id": a.id,
        "user_id": a.user_id,
        "starting_capital": a.starting_capital,
        "created_at": a.created_at,
        "updated_at": a.updated_at,
    }


def _snapshot_user_state(user_id):
    """Read all relevant user state in one fresh session and return plain data."""
    with _db_session() as s:
        positions = s.scalars(
            select(Position).where(Position.user_id == user_id).order_by(Position.id)
        ).all()
        orders = s.scalars(
            select(PaperOrder).where(PaperOrder.user_id == user_id).order_by(PaperOrder.id)
        ).all()
        transactions = s.scalars(
            select(PaperTransaction)
            .where(PaperTransaction.user_id == user_id)
            .order_by(PaperTransaction.id)
        ).all()
        trades = s.scalars(
            select(Trade).where(Trade.user_id == user_id).order_by(Trade.id)
        ).all()
        trade_ids = [t.id for t in trades]
        legs = (
            s.scalars(
                select(Leg).where(Leg.trade_id.in_(trade_ids)).order_by(Leg.id)
            ).all()
            if trade_ids
            else []
        )
        executions = s.scalars(
            select(StrategyExecution)
            .where(StrategyExecution.user_id == user_id)
            .order_by(StrategyExecution.id)
        ).all()
        exposures = s.scalars(
            select(StrategyLegExposure)
            .where(StrategyLegExposure.user_id == user_id)
            .order_by(StrategyLegExposure.id)
        ).all()
        allocations = s.scalars(
            select(ExitExposureAllocation)
            .where(ExitExposureAllocation.user_id == user_id)
            .order_by(ExitExposureAllocation.id)
        ).all()
        bulk_records = s.scalars(
            select(BulkExitRecord)
            .where(BulkExitRecord.user_id == user_id)
            .order_by(BulkExitRecord.id)
        ).all()
        accounts = s.scalars(
            select(PaperAccount)
            .where(PaperAccount.user_id == user_id)
            .order_by(PaperAccount.id)
        ).all()

        return {
            "positions": [_position_state(p) for p in positions],
            "orders": [_order_state(o) for o in orders],
            "transactions": [_transaction_state(t) for t in transactions],
            "trades": [_trade_state(t) for t in trades],
            "legs": [_leg_state(leg) for leg in legs],
            "strategy_executions": [_execution_state(e) for e in executions],
            "strategy_leg_exposures": [_exposure_state(e) for e in exposures],
            "exit_exposure_allocations": [_allocation_state(a) for a in allocations],
            "bulk_exit_records": [_bulk_record_state(b) for b in bulk_records],
            "paper_accounts": [_account_state(a) for a in accounts],
        }


def _assert_two_open_positions(user_id):
    with _db_session() as s:
        positions = s.scalars(
            select(Position)
            .where(Position.user_id == user_id)
            .order_by(Position.id.asc())
        ).all()
        assert len(positions) == 2, [(p.id, p.option_type, p.status) for p in positions]
        assert all(p.status == "open" and p.net_quantity != 0 for p in positions)
        return [(p.id, p.option_type) for p in positions]


def _run_concurrent_requests(requests, *, timeout=30.0):
    """Run one request per worker after a shared barrier and collect results."""
    results = {label: {"done": False} for label in requests}
    barrier = threading.Barrier(len(requests))

    def run(label, request_factory, record):
        try:
            barrier.wait(timeout=10.0)
            response = request_factory()
            record["status_code"] = response.status_code
            record["body"] = response.json()
        except Exception as exc:  # surfaced in the main test thread
            record["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            record["done"] = True

    threads = [
        threading.Thread(
            target=run,
            args=(label, factory, results[label]),
            name=f"pg-exit-worker-{label}",
            daemon=True,
        )
        for label, factory in requests.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)

    alive = [thread.name for thread in threads if thread.is_alive()]
    assert not alive, f"worker thread(s) still alive after {timeout}s: {alive}"
    return results


def _assert_worker_results(results, labels):
    for label in labels:
        assert label in results, f"missing worker result entry: {label}"
        record = results[label]
        assert record.get("done") is True, f"worker {label} did not finish: {record}"
        assert "error" not in record, f"worker {label} raised: {record['error']}"
        assert "status_code" in record, f"worker {label} has no response: {record}"


@contextmanager
def _synchronize_position_locks(timeout=10.0):
    """Make the first two PostgreSQL position row locks arrive together.

    The requests still execute their own real SELECT ... FOR UPDATE and all
    later queries. The barrier only makes the race deterministic: it prevents
    one request from finishing before the other reaches its position lock.
    """
    import sqlalchemy.orm as _orm

    original_scalar = _orm.Session.scalar
    original_scalars = _orm.Session.scalars
    barrier = threading.Barrier(2)
    gate = threading.Lock()
    state = {"position_lock_queries": 0}

    def wait_for_peer(statement):
        sql = str(statement)
        if "FOR UPDATE" not in sql.upper() or "positions" not in sql.lower():
            return
        with gate:
            state["position_lock_queries"] += 1
            call_number = state["position_lock_queries"]
        if call_number <= 2:
            barrier.wait(timeout=timeout)

    def patched_scalar(self, statement, *args, **kwargs):
        wait_for_peer(statement)
        return original_scalar(self, statement, *args, **kwargs)

    def patched_scalars(self, statement, *args, **kwargs):
        wait_for_peer(statement)
        return original_scalars(self, statement, *args, **kwargs)

    with patch.object(_orm.Session, "scalar", patched_scalar), patch.object(
        _orm.Session, "scalars", patched_scalars
    ):
        yield state


def _entry_order_for_position(state, position_id):
    matches = [
        o
        for o in state["orders"]
        if o["kind"] == "entry" and o["position_id"] == position_id
    ]
    assert len(matches) == 1, f"expected one entry order for position {position_id}: {matches}"
    return matches[0]


def _journal_leg_for_position(state, position_id):
    entry = _entry_order_for_position(state, position_id)
    leg_id = entry["journal_leg_id"]
    assert leg_id is not None
    matches = [leg for leg in state["legs"] if leg["id"] == leg_id]
    assert len(matches) == 1, f"expected one journal leg for position {position_id}: {matches}"
    return matches[0]


def _assert_cash_ledger_matches_orders(state):
    orders_by_id = {o["id"]: o for o in state["orders"]}
    assert len(orders_by_id) == len(state["orders"])
    positions_by_id = {p["id"]: p for p in state["positions"]}
    transactions = state["transactions"]
    assert len(transactions) == len(orders_by_id)
    assert sorted(t["order_id"] for t in transactions if t["order_id"] is not None) == sorted(
        orders_by_id
    )
    for transaction in transactions:
        order = orders_by_id[transaction["order_id"]]
        direction = -1 if order["action"] == "buy" else 1
        expected_amount = round(
            direction * order["fill_price"] * order["quantity"] * order["lot_size"], 2
        )
        assert transaction["amount"] == pytest.approx(expected_amount)
        if order["kind"] == "entry":
            expected_type = "ENTRY_DEBIT" if order["action"] == "buy" else "ENTRY_CREDIT"
            assert transaction["execution_id"] == order["execution_id"]
        else:
            expected_type = "EXIT_DEBIT" if order["action"] == "buy" else "EXIT_CREDIT"
            position = positions_by_id[order["position_id"]]
            assert transaction["execution_id"] == position["strategy_execution_id"]
        assert transaction["type"] == expected_type


def _assert_exit_order_links(state, exit_orders, position_ids):
    positions_by_id = {p["id"]: p for p in state["positions"]}
    exit_position_ids = []
    for exit_order in exit_orders:
        assert exit_order["kind"] == "exit"
        assert exit_order["status"] == "FILLED"
        assert exit_order["filled_quantity"] == exit_order["quantity"] == 1
        assert exit_order["lot_size"] == 65
        assert exit_order["action"] == "sell"
        assert exit_order["fill_price"] is not None
        assert exit_order["realized_pnl"] is not None
        position_id = exit_order["position_id"]
        exit_position_ids.append(position_id)
        position = positions_by_id[position_id]
        assert position["status"] == "closed"
        assert position["net_quantity"] == 0
        assert position["closed_at"] is not None
        assert position["realized_pnl"] == pytest.approx(exit_order["realized_pnl"])
        leg = _journal_leg_for_position(state, position_id)
        assert leg["exit_at"] is not None
        assert leg["exit_price"] == pytest.approx(exit_order["fill_price"])
        assert leg["realized_pnl"] == pytest.approx(exit_order["realized_pnl"])
    assert sorted(exit_position_ids) == sorted(position_ids)
    assert len(exit_position_ids) == len(set(exit_position_ids))


def _assert_trade_closed(state, exit_orders, position_ids):
    assert len(state["trades"]) == 1
    trade = state["trades"][0]
    legs = [_journal_leg_for_position(state, position_id) for position_id in position_ids]
    assert len(state["legs"]) == len(position_ids)
    assert all(leg["exit_at"] is not None for leg in legs)
    assert trade["status"] == "closed"
    assert trade["exit_at"] == max(leg["exit_at"] for leg in legs)
    assert trade["realized_pnl"] == pytest.approx(
        round(sum(order["realized_pnl"] for order in exit_orders), 2)
    )
    assert len(state["strategy_executions"]) == 1
    execution = state["strategy_executions"][0]
    assert execution["exit_at"] is not None
    assert execution["realized_pnl"] == pytest.approx(
        round(sum(order["realized_pnl"] for order in exit_orders), 2)
    )


def _assert_success_bulk_record(record, key, position_ids):
    assert record["client_order_id"] == key
    assert record["scope"] == "ACCOUNT"
    assert record["strategy_execution_id"] is None
    assert record["status"] == "SUCCESS"
    assert record["requested_count"] == len(position_ids)
    assert record["exited_count"] == len(position_ids)
    assert record["failed_count"] == 0
    positions = json.loads(record["positions_json"])
    assert {p["position_id"] for p in positions} == set(position_ids)
    assert all(p["status"] == "EXITED" for p in positions)
    assert json.loads(record["errors_json"]) == []


def test_pg_concurrent_exit_all_serializes(client):
    session_id, user_id = _seed_two(client)
    _assert_two_open_positions(user_id)

    key_a = "pg-exit-a-12345678"
    key_b = "pg-exit-b-12345678"
    with _db_session() as s:
        pos_ids = [
            p.id
            for p in s.scalars(
                select(Position)
                .where(Position.user_id == user_id)
                .order_by(Position.id.asc())
            ).all()
        ]
    assert len(pos_ids) == 2

    with _synchronize_position_locks() as sync_state:
        results = _run_concurrent_requests(
            {
                "a": lambda: client.post(
                    "/paper/positions/exit-all",
                    json={"client_order_id": key_a},
                    headers={"X-Session-Id": session_id},
                ),
                "b": lambda: client.post(
                    "/paper/positions/exit-all",
                    json={"client_order_id": key_b},
                    headers={"X-Session-Id": session_id},
                ),
            }
        )

    _assert_worker_results(results, ("a", "b"))
    assert sync_state["position_lock_queries"] >= 2
    assert all(record["status_code"] < 500 for record in results.values()), results

    successful = [label for label, record in results.items() if record["status_code"] == 200]
    rejected = [label for label, record in results.items() if record["status_code"] != 200]
    assert len(successful) == 1, {k: v["status_code"] for k, v in results.items()}
    assert len(rejected) == 1, {k: v["status_code"] for k, v in results.items()}

    winner_label = successful[0]
    loser_label = rejected[0]
    keys = {"a": key_a, "b": key_b}
    winner_key = keys[winner_label]
    loser_key = keys[loser_label]

    winner_body = results[winner_label]["body"]
    assert winner_body["status"] == "SUCCESS"
    assert winner_body["scope"] == "ACCOUNT"
    assert winner_body["duplicated"] is False
    assert winner_body["requested_count"] == 2
    assert winner_body["exited_count"] == 2
    assert winner_body["failed_count"] == 0
    assert all(p["status"] == "EXITED" for p in winner_body["positions"])

    loser_response = results[loser_label]
    assert loser_response["status_code"] == 400
    assert "INSUFFICIENT_POSITION" in loser_response["body"]["detail"]

    after = _snapshot_user_state(user_id)
    assert len(after["positions"]) == 2
    assert {p["id"] for p in after["positions"]} == set(pos_ids)
    assert all(p["status"] == "closed" and p["net_quantity"] == 0 for p in after["positions"])
    assert all(p["closed_at"] is not None for p in after["positions"])

    assert len(after["orders"]) == 4  # two entries + two exits
    assert len([o for o in after["orders"] if o["kind"] == "entry"]) == 2
    exit_orders = [o for o in after["orders"] if o["kind"] == "exit"]
    assert len(exit_orders) == 2
    assert all(o["client_order_id"].startswith(f"{winner_key}:pos-") for o in exit_orders)
    assert {o["client_order_id"] for o in exit_orders} == {
        f"{winner_key}:pos-{position_id}" for position_id in pos_ids
    }
    assert not any(o["client_order_id"].startswith(loser_key) for o in after["orders"])
    _assert_cash_ledger_matches_orders(after)
    _assert_exit_order_links(after, exit_orders, pos_ids)
    _assert_trade_closed(after, exit_orders, pos_ids)

    assert len(after["bulk_exit_records"]) == 1
    record = after["bulk_exit_records"][0]
    _assert_success_bulk_record(record, winner_key, pos_ids)
    assert len(after["exit_exposure_allocations"]) == 2
    assert {a["exit_order_id"] for a in after["exit_exposure_allocations"]} == {
        o["id"] for o in exit_orders
    }
    assert all(e["status"] == "closed" and e["remaining_quantity"] == 0 for e in after["strategy_leg_exposures"])


def test_pg_exit_all_rollback_on_late_failure(client):
    session_id, user_id = _seed_two(client)
    _assert_two_open_positions(user_id)
    before = _snapshot_user_state(user_id)

    real_exit = pe.exit_position
    state = {
        "calls": 0,
        "first_commit": None,
        "first_tx_position": None,
        "first_tx_exit_orders": None,
    }

    def flaky(user_id_arg, position_id, request, db, fill_price, *, commit=True,
              exit_side=None, target_exposure_id=None):
        state["calls"] += 1
        if state["calls"] == 1:
            state["first_commit"] = commit
            result = real_exit(
                user_id_arg,
                position_id,
                request,
                db,
                fill_price,
                commit=commit,
                exit_side=exit_side,
                target_exposure_id=target_exposure_id,
            )
            row = db.execute(
                select(Position.status, Position.net_quantity).where(
                    Position.id == position_id
                )
            ).one()
            state["first_tx_position"] = (row.status, row.net_quantity)
            state["first_tx_exit_orders"] = db.scalar(
                select(func.count(PaperOrder.id)).where(
                    PaperOrder.user_id == user_id_arg,
                    PaperOrder.position_id == position_id,
                    PaperOrder.kind == "exit",
                )
            )
            return result
        if state["calls"] == 2:
            raise pe.PaperExecutionError(
                "EXECUTION_FAILED", "simulated late exit failure"
            )
        raise AssertionError(f"unexpected exit_position call #{state['calls']}")

    with patch.object(pe, "exit_position", new=flaky):
        r = client.post(
            "/paper/positions/exit-all",
            json={"client_order_id": "pg-fail-12345678"},
            headers={"X-Session-Id": session_id},
        )

    assert r.status_code == 502
    assert "EXECUTION_FAILED" in r.json()["detail"]
    assert state["calls"] == 2
    assert state["first_commit"] is False
    # The first real exit ran with commit=False and had already mutated the
    # open transaction before the second invocation raised.
    assert state["first_tx_position"] == ("closed", 0)
    assert state["first_tx_exit_orders"] == 1

    after = _snapshot_user_state(user_id)
    assert len(after["positions"]) == 2
    assert all(p["status"] == "open" and p["net_quantity"] == 1 for p in after["positions"])
    assert all(p["closed_at"] is None for p in after["positions"])
    assert len(after["orders"]) == 2  # entry orders only
    assert all(o["kind"] == "entry" for o in after["orders"])
    assert len(after["transactions"]) == 2  # entry ledger rows only
    assert all(t["type"].startswith("ENTRY_") for t in after["transactions"])
    assert len(after["trades"]) == 1 and after["trades"][0]["status"] == "open"
    assert len(after["legs"]) == 2
    assert all(leg["exit_at"] is None and leg["exit_price"] is None for leg in after["legs"])
    assert after["bulk_exit_records"] == []
    assert after == before


def test_pg_individual_exit_races_exit_all(client):
    session_id, user_id = _seed_two(client)
    _assert_two_open_positions(user_id)

    with _db_session() as s:
        positions = s.scalars(
            select(Position)
            .where(Position.user_id == user_id)
            .order_by(Position.id.asc())
        ).all()
        assert len(positions) == 2
        target = positions[0]
        other = positions[1]
        target_id = target.id
        other_id = other.id

    before = _snapshot_user_state(user_id)
    other_before = next(p for p in before["positions"] if p["id"] == other_id)
    other_leg_before = _journal_leg_for_position(before, other_id)
    trade_before = before["trades"][0]
    entry_orders_before = [o for o in before["orders"] if o["kind"] == "entry"]
    entry_txns_before = [t for t in before["transactions"] if t["type"].startswith("ENTRY_")]

    one_key = "pg-one-12345678"
    all_key = "pg-all-12345678"

    with _synchronize_position_locks():
        results = _run_concurrent_requests(
            {
                "one": lambda: client.post(
                    f"/paper/positions/{target_id}/exit",
                    json={"client_order_id": one_key},
                    headers={"X-Session-Id": session_id},
                ),
                "all": lambda: client.post(
                    "/paper/positions/exit-all",
                    json={"client_order_id": all_key},
                    headers={"X-Session-Id": session_id},
                ),
            }
        )

    _assert_worker_results(results, ("one", "all"))
    assert all(record["status_code"] < 500 for record in results.values()), results

    one_ok = results["one"]["status_code"] == 200
    all_ok = results["all"]["status_code"] == 200
    assert one_ok != all_ok, results

    after = _snapshot_user_state(user_id)
    assert len(after["positions"]) == 2

    if one_ok:
        # Outcome A: individual exit wins; Exit All rejects; only target closes.
        assert results["one"]["body"]["duplicated"] is False
        assert results["all"]["status_code"] == 400
        assert "INSUFFICIENT_POSITION" in results["all"]["body"]["detail"]

        target_after = next(p for p in after["positions"] if p["id"] == target_id)
        other_after = next(p for p in after["positions"] if p["id"] == other_id)
        assert target_after["status"] == "closed"
        assert target_after["net_quantity"] == 0
        assert target_after["closed_at"] is not None
        assert other_after == other_before

        exit_orders = [o for o in after["orders"] if o["kind"] == "exit"]
        assert len(exit_orders) == 1
        exit_order = exit_orders[0]
        assert exit_order["position_id"] == target_id
        assert exit_order["client_order_id"] == one_key
        assert [o for o in after["orders"] if o["kind"] == "entry"] == entry_orders_before
        assert [t for t in after["transactions"] if t["type"].startswith("ENTRY_")] == entry_txns_before
        _assert_cash_ledger_matches_orders(after)
        _assert_exit_order_links(after, exit_orders, [target_id])

        target_leg_after = _journal_leg_for_position(after, target_id)
        assert target_leg_after["exit_at"] is not None
        assert target_leg_after["exit_price"] == pytest.approx(exit_order["fill_price"])
        assert _journal_leg_for_position(after, other_id) == other_leg_before
        assert after["trades"][0] == trade_before
        assert after["trades"][0]["status"] == "open"
        assert after["trades"][0]["exit_at"] is None
        assert len(after["strategy_executions"]) == 1
        execution_after = after["strategy_executions"][0]
        assert execution_after["exit_at"] is None
        assert execution_after["realized_pnl"] == pytest.approx(exit_order["realized_pnl"])
        assert after["bulk_exit_records"] == []
        other_exposure = [
            e for e in after["strategy_leg_exposures"] if e["position_id"] == other_id
        ]
        assert len(other_exposure) == 1
        assert other_exposure[0] == next(
            e for e in before["strategy_leg_exposures"] if e["position_id"] == other_id
        )
    else:
        # Outcome B: Exit All wins; individual exit rejects; all positions close.
        assert results["one"]["status_code"] == 400
        assert "INSUFFICIENT_POSITION" in results["one"]["body"]["detail"]
        body = results["all"]["body"]
        assert body["status"] == "SUCCESS"
        assert body["scope"] == "ACCOUNT"
        assert body["duplicated"] is False
        assert body["requested_count"] == 2
        assert body["exited_count"] == 2
        assert body["failed_count"] == 0
        assert all(p["status"] == "EXITED" for p in body["positions"])

        assert all(p["status"] == "closed" and p["net_quantity"] == 0 for p in after["positions"])
        assert all(p["closed_at"] is not None for p in after["positions"])
        assert {p["id"] for p in after["positions"]} == {target_id, other_id}

        exit_orders = [o for o in after["orders"] if o["kind"] == "exit"]
        assert len(exit_orders) == 2
        assert {o["client_order_id"] for o in exit_orders} == {
            f"{all_key}:pos-{target_id}",
            f"{all_key}:pos-{other_id}",
        }
        assert not any(o["client_order_id"] == one_key for o in after["orders"])
        assert [o for o in after["orders"] if o["kind"] == "entry"] == entry_orders_before
        assert [t for t in after["transactions"] if t["type"].startswith("ENTRY_")] == entry_txns_before
        _assert_cash_ledger_matches_orders(after)
        _assert_exit_order_links(after, exit_orders, [target_id, other_id])
        _assert_trade_closed(after, exit_orders, [target_id, other_id])

        assert len(after["bulk_exit_records"]) == 1
        _assert_success_bulk_record(after["bulk_exit_records"][0], all_key, [target_id, other_id])
        assert not any(
            b["client_order_id"] == one_key for b in after["bulk_exit_records"]
        )


def test_pg_position_revalidation_aborts(client):
    session_id, user_id = _seed_two(client)
    _assert_two_open_positions(user_id)

    with _db_session() as s:
        positions = s.scalars(
            select(Position)
            .where(Position.user_id == user_id)
            .order_by(Position.id.asc())
        ).all()
        assert len(positions) == 2
        assert all(p.status == "open" for p in positions)
        target = positions[0]
        other = positions[1]
        target_id = target.id
        other_id = other.id

    before = _snapshot_user_state(user_id)
    target_before = next(p for p in before["positions"] if p["id"] == target_id)
    other_before = next(p for p in before["positions"] if p["id"] == other_id)

    import sqlalchemy.orm as _orm

    fired = {
        "count": 0,
        "saw_initial_fetch": False,
        "fired_after_initial_fetch": False,
        "target_status_before_injection": None,
        "target_net_before_injection": None,
        "injected_closed_at": None,
    }
    original_scalars = _orm.Session.scalars

    def patched_scalars(self, statement, *args, **kwargs):
        sql = str(statement)
        lowered = sql.lower()
        is_positions = "from positions" in lowered
        is_for_update = "for update" in lowered
        if is_positions and not is_for_update:
            fired["saw_initial_fetch"] = True
        if fired["count"] == 0 and is_positions and is_for_update:
            fired["count"] += 1
            fired["fired_after_initial_fetch"] = fired["saw_initial_fetch"]
            # Independent PostgreSQL session closes exactly one target position
            # between Exit All's initial fetch and this locking query.
            with _db_session() as s2:
                p2 = s2.get(Position, target_id)
                assert p2 is not None
                fired["target_status_before_injection"] = p2.status
                fired["target_net_before_injection"] = p2.net_quantity
                p2.status = "closed"
                p2.net_quantity = 0
                p2.closed_at = p2.updated_at
                s2.commit()
                fired["injected_closed_at"] = s2.execute(
                    select(Position.closed_at).where(Position.id == target_id)
                ).scalar_one()
        return original_scalars(self, statement, *args, **kwargs)

    with patch.object(_orm.Session, "scalars", patched_scalars):
        r = client.post(
            "/paper/positions/exit-all",
            json={"client_order_id": "pg-reval-12345678"},
            headers={"X-Session-Id": session_id},
        )

    assert r.status_code == 400
    assert r.status_code < 500
    assert "INSUFFICIENT_POSITION" in r.json()["detail"]
    assert fired["count"] == 1
    assert fired["fired_after_initial_fetch"] is True
    assert fired["target_status_before_injection"] == "open"
    assert fired["target_net_before_injection"] == target_before["net_quantity"]
    assert fired["injected_closed_at"] is not None

    after = _snapshot_user_state(user_id)
    assert len(after["positions"]) == 2
    target_after = next(p for p in after["positions"] if p["id"] == target_id)
    other_after = next(p for p in after["positions"] if p["id"] == other_id)
    assert target_after["status"] == "closed"
    assert target_after["net_quantity"] == 0
    assert target_after["closed_at"] == fired["injected_closed_at"]
    assert target_after["realized_pnl"] == target_before["realized_pnl"]
    assert target_after["average_entry_price"] == target_before["average_entry_price"]
    assert other_after == other_before

    assert len(after["orders"]) == 2
    assert all(o["kind"] == "entry" for o in after["orders"])
    assert all(not o["client_order_id"].startswith("pg-reval-12345678") for o in after["orders"])
    assert after["transactions"] == before["transactions"]
    assert after["trades"] == before["trades"]
    assert after["legs"] == before["legs"]
    assert after["strategy_executions"] == before["strategy_executions"]
    assert after["strategy_leg_exposures"] == before["strategy_leg_exposures"]
    assert after["exit_exposure_allocations"] == before["exit_exposure_allocations"]
    assert after["bulk_exit_records"] == []
    assert len(after["bulk_exit_records"]) == 0
