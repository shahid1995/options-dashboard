"""PostgreSQL concurrency verification for account-wide Exit All.

Real PostgreSQL only (TEST_DATABASE_URL). SQLite cannot exercise FOR UPDATE
row locking, so this module skips on non-PostgreSQL URLs.
"""
from __future__ import annotations

import os
import threading
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import Base, get_db
from app.main import app
from app.models import BulkExitRecord, PaperOrder, PaperTransaction, Position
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


def _seed(client):
    from tests.test_helpers import create_test_identity

    s = TestSession()
    session_id, user_id = create_test_identity(s, "tok-pg")
    s.commit()
    s.close()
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

    s = TestSession()
    session_id, user_id = create_test_identity(s, "tok-pg2")
    s.commit()
    s.close()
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


def _fresh():
    return TestSession()


def test_pg_concurrent_exit_all_serializes(client):
    session_id, user_id = _seed(client)

    s0 = _fresh()
    pos_ids = [p.id for p in s0.scalars(select(Position).where(Position.user_id == user_id)).all()]
    s0.close()
    assert len(pos_ids) == 1

    results = {}

    def worker(label, cid):
        r = client.post("/paper/positions/exit-all",
                        json={"client_order_id": cid},
                        headers={"X-Session-Id": session_id})
        results[label] = r

    t1 = threading.Thread(target=worker, args=("a", "pg-exit-a-12345678"))
    t2 = threading.Thread(target=worker, args=("b", "pg-exit-b-12345678"))
    t1.start(); t2.start()
    t1.join(timeout=30); t2.join(timeout=30)

    succ = [r for r in results.values() if r.status_code == 200]
    fail = [r for r in results.values() if r.status_code != 200]
    assert len(succ) == 1, {k: v.status_code for k, v in results.items()}
    assert len(fail) == 1, {k: v.status_code for k, v in results.items()}
    assert all(r.status_code < 500 for r in results.values())

    # Database-state verification.
    s = _fresh()
    positions = s.scalars(select(Position).where(Position.user_id == user_id)).all()
    assert len(positions) == 1
    assert positions[0].status == "closed"
    assert positions[0].closed_at is not None

    exit_orders = s.scalars(select(PaperOrder).where(PaperOrder.user_id == user_id, PaperOrder.kind == "exit")).all()
    assert len(exit_orders) == 1

    bulk_records = s.scalars(select(BulkExitRecord).where(BulkExitRecord.user_id == user_id, BulkExitRecord.scope == "ACCOUNT")).all()
    assert len(bulk_records) == 1
    assert bulk_records[0].status in ("SUCCESS",)
    s.close()


def test_pg_exit_all_rollback_on_late_failure(client):
    session_id, user_id = _seed(client)

    s0 = _fresh()
    before_positions = s0.scalars(select(Position).where(Position.user_id == user_id)).all()
    before_pos_count = len(before_positions)
    before_closed = sum(1 for p in before_positions if p.status == "closed")
    before_orders = len(s0.scalars(select(PaperOrder).where(PaperOrder.user_id == user_id)).all())
    before_txns = len(s0.scalars(select(PaperTransaction).where(PaperTransaction.user_id == user_id)).all())
    before_bulk = len(s0.scalars(select(BulkExitRecord).where(BulkExitRecord.user_id == user_id)).all())
    s0.close()

    real_exit = pe.exit_position
    state = {"n": 0}

    def flaky(user_id, position_id, request, db, fill_price, *, commit=True,
              exit_side=None, target_exposure_id=None):
        state["n"] += 1
        if state["n"] == 1:
            raise pe.PaperExecutionError("EXECUTION_FAILED", "simulated")
        return real_exit(user_id, position_id, request, db, fill_price, commit=commit,
                         exit_side=exit_side, target_exposure_id=target_exposure_id)

    with patch.object(pe, "exit_position", new=flaky):
        r = client.post("/paper/positions/exit-all",
                        json={"client_order_id": "pg-fail-12345678"},
                        headers={"X-Session-Id": session_id})
    assert r.status_code != 200

    s = _fresh()
    after_positions = s.scalars(select(Position).where(Position.user_id == user_id)).all()
    assert len(after_positions) == before_pos_count
    assert sum(1 for p in after_positions if p.status == "closed") == before_closed
    assert len(s.scalars(select(PaperOrder).where(PaperOrder.user_id == user_id)).all()) == before_orders
    assert len(s.scalars(select(PaperTransaction).where(PaperTransaction.user_id == user_id)).all()) == before_txns
    assert len(s.scalars(select(BulkExitRecord).where(BulkExitRecord.user_id == user_id)).all()) == before_bulk
    s.close()


def test_pg_individual_exit_races_exit_all(client):
    session_id, user_id = _seed(client)

    s0 = _fresh()
    pos = s0.scalars(select(Position).where(Position.user_id == user_id)).first()
    pos_id = pos.id
    s0.close()

    results = {}

    def worker_exit_one():
        r = client.post(f"/paper/positions/{pos_id}/exit",
                        json={"client_order_id": "pg-one-12345678"},
                        headers={"X-Session-Id": session_id})
        results["one"] = r

    def worker_exit_all():
        r = client.post("/paper/positions/exit-all",
                        json={"client_order_id": "pg-all-12345678"},
                        headers={"X-Session-Id": session_id})
        results["all"] = r

    t1 = threading.Thread(target=worker_exit_one)
    t2 = threading.Thread(target=worker_exit_all)
    t1.start(); t2.start()
    t1.join(timeout=30); t2.join(timeout=30)

    assert all(r.status_code < 500 for r in results.values()), results

    s = _fresh()
    positions = s.scalars(select(Position).where(Position.user_id == user_id)).all()
    closed = [p for p in positions if p.status == "closed"]
    exit_orders = s.scalars(select(PaperOrder).where(PaperOrder.user_id == user_id, PaperOrder.kind == "exit")).all()
    bulk_records = s.scalars(select(BulkExitRecord).where(BulkExitRecord.user_id == user_id, BulkExitRecord.scope == "ACCOUNT")).all()

    one_ok = results["one"].status_code == 200
    all_ok = results["all"].status_code == 200
    assert one_ok != all_ok, results  # exactly one winner

    if one_ok:
        # Outcome A: individual wins; exit-all rejects; only the one position closes.
        assert len(closed) == 1
        assert len(exit_orders) == 1
        assert len(bulk_records) == 0
    else:
        # Outcome B: exit-all wins; individual rejected; all positions close.
        assert len(closed) == len(positions)
        assert len(exit_orders) == len(positions)
        assert len(bulk_records) == 1
    s.close()


def test_pg_position_revalidation_aborts(client):
    session_id, user_id = _seed(client)

    s0 = _fresh()
    positions = s0.scalars(select(Position).where(Position.user_id == user_id).order_by(Position.id.asc())).all()
    assert len(positions) >= 2
    target = positions[0]
    others = positions[1:]
    other_before = [(p.id, p.net_quantity, p.status, p.updated_at, p.closed_at) for p in others]
    s0.close()

    import sqlalchemy.orm as _orm
    fired = {"n": 0}

    original_scalars = _orm.Session.scalars

    def patched_scalars2(self, statement, *a, **kw):
        sql = str(statement)
        if fired["n"] == 0 and "FOR UPDATE" in sql and "positions" in sql.lower():
            fired["n"] += 1
            s2 = TestSession()
            p2 = s2.get(Position, target.id)
            p2.status = "closed"
            p2.net_quantity = 0
            p2.closed_at = p2.updated_at
            s2.commit()
            s2.close()
        return original_scalars(self, statement, *a, **kw)

    with patch.object(_orm.Session, "scalars", patched_scalars2):
        r = client.post("/paper/positions/exit-all",
                        json={"client_order_id": "pg-reval-12345678"},
                        headers={"X-Session-Id": session_id})

    assert r.status_code != 200
    assert r.status_code < 500

    s = _fresh()
    all_positions = s.scalars(select(Position).where(Position.user_id == user_id)).all()
    target_row = s.get(Position, target.id)
    assert target_row.status == "closed"
    # target closed exactly once (closed_at set)
    assert target_row.closed_at is not None
    # others unchanged and open
    for pid, nq, status, upd, closed in other_before:
        row = s.get(Position, pid)
        assert row.status == "open", (pid, row.status)
        assert row.net_quantity == nq
        assert row.updated_at == upd
        assert row.closed_at == closed
    # no exit orders, no bulk record for this request
    exit_orders = s.scalars(select(PaperOrder).where(PaperOrder.user_id == user_id, PaperOrder.kind == "exit")).all()
    assert len(exit_orders) == 0
    bulk = s.scalars(select(BulkExitRecord).where(BulkExitRecord.user_id == user_id, BulkExitRecord.scope == "ACCOUNT")).all()
    assert len(bulk) == 0
    s.close()
