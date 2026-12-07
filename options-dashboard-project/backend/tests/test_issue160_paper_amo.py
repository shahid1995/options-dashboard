"""Issue #160 — StrikeNova paper After Market Orders (AMO).

A paper AMO is a DURABLE, StrikeNova-only queue record. It is never an
exchange order and is never sent to Upstox. Nothing is executed while it is
queued: no PaperOrder, no Position, no cash transaction, no journal record.
At its verified session the scheduler claims it atomically, fetches FRESH
read-only chain data, applies the per-leg LIMIT conditions, and only then
calls the one authoritative engine (``execute_strategy``).

The suite is deterministic: every session timestamp is fixed, the calendar is
the static NSE list, market status/credentials/chain data are injected at the
module seams, and no network or broker order-placement call is possible.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import (
    Leg,
    PaperAmoOrder,
    PaperOrder,
    PaperTransaction,
    Position,
    StrategyExecution,
    Trade,
)
from app.schemas import AmoLegIn, AmoOrderIn, ExecutionRequestIn
from app.services import amo_calendar, market_status, paper_amo
from app.services.amo_calendar import (
    CALENDAR_COVERAGE_END,
    CALENDAR_COVERAGE_YEARS,
    CALENDAR_UNAVAILABLE_CODE,
    AmoCalendarUnavailable,
    resolve_next_session,
)
from app.services.market_data_authorization import ANALYTICS_SOURCE
from app.services.market_status import INDEX_DERIVATIVES
from app.services.paper_execution import (
    PaperExecutionError,
    execute_strategy,
)
from tests.day34_seeding import _genuine_candidate_for
from tests.test_day33_central_risk import EXPIRY, NIFTY, _evaluation, _opportunity
from tests.test_day34_paper_risk import _request_legs

IST = timezone(timedelta(hours=5, minutes=30))

#: Friday 2026-09-04 after the close -> the next session is Monday 2026-09-07.
QUEUE_NOW = datetime(2026, 9, 4, 18, 0, tzinfo=IST)
SESSION_DATE = "2026-09-07"
#: Monday 2026-09-07, 10:00 IST — inside the scheduled session.
SESSION_NOW = datetime(2026, 9, 7, 10, 0, tzinfo=IST)
#: After that session's close (15:30 IST) — DAY validity ended.
SESSION_CLOSED = datetime(2026, 9, 7, 16, 0, tzinfo=IST)


# ---------------------------------------------------------------------------
# DB / HTTP fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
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
def user_id(client, db_session):
    from tests.test_helpers import create_test_identity

    session_id, _ = create_test_identity(db_session, "tok-amo")
    return session_id


def _headers(session_id):
    return {"X-Session-Id": session_id}


def _counts(db):
    """Every paper mutation surface: all must stay at zero while queued."""
    return {
        "executions": db.query(StrategyExecution).count(),
        "orders": db.query(PaperOrder).count(),
        "positions": db.query(Position).count(),
        "transactions": db.query(PaperTransaction).count(),
        "trades": db.query(Trade).count(),
        "journal_legs": db.query(Leg).count(),
    }


def _legs(*, limit_price: float = 200.0, evaluation=None) -> list[AmoLegIn]:
    """Genuine execution legs (from the real Day-31 evaluation) + LIMIT prices."""
    ev = evaluation if evaluation is not None else _evaluation(
        opportunity=_opportunity("opp-amo-legs")
    )
    return [
        AmoLegIn(**{**leg.model_dump(), "limit_price": limit_price})
        for leg in _request_legs(ev)
    ]


def _request(legs, *, client_order_id: str = "amo-cid-0001", **over) -> AmoOrderIn:
    payload = dict(
        client_order_id=client_order_id,
        symbol=NIFTY,
        strategy_tag="Custom",
        legs=legs,
    )
    payload.update(over)
    return AmoOrderIn(**payload)


def _queue(db, user, legs, *, client_order_id="amo-cid-0001", now=QUEUE_NOW, **over):
    return paper_amo.queue_amo_order(
        db, user, _request(legs, client_order_id=client_order_id, **over), now=now
    )


def _prices(legs, *, ltp: float = 125.28) -> dict:
    return {(leg.expiration_date, leg.strike_price, leg.option_type): ltp for leg in legs}


def _claim(db, *, now=SESSION_NOW):
    return paper_amo.claim_next_due_order(db, now=now)


def _status(open_: bool = True):
    return SimpleNamespace(open=open_, message="open" if open_ else "closed")


def _credential(*, source: str = "oauth"):
    return SimpleNamespace(token="readonly-token", source=source)


@contextmanager
def _fill_seams(*, prices=None, market_open=True, credential=_credential()):
    """Inject the fill-time seams: credential, market status, fresh prices."""
    with patch.object(
        paper_amo, "_resolve_amo_market_data", return_value=credential
    ), patch.object(
        paper_amo, "get_market_status", new=AsyncMock(return_value=_status(market_open))
    ), patch.object(
        paper_amo,
        "resolve_amo_market_prices",
        new=AsyncMock(return_value=prices if prices is not None else {}),
    ):
        yield


@pytest.fixture
def candidate_supplied(monkeypatch):
    """Supply the genuine Day-32 candidate the PRODUCT flow cannot yet produce.

    ``paper_amo`` deliberately has NO candidate seam: production must not be
    able to inject or fabricate a candidate, so the module calls
    ``execute_strategy`` with no candidate exactly like the manual-entry
    router does. These fill tests therefore replace the module's imported
    engine with a delegate that adds the genuine candidate built by the real
    Day-28 -> Day-32 chain and then calls the REAL ``execute_strategy`` — the
    Day-33 central risk gate and every accounting write still run unchanged.
    They are NOT evidence of production wiring; the fail-closed tests below
    are.
    """
    real = paper_amo.execute_strategy
    seen: list = []

    def _delegate(user_id, request, db, prices, *, risk_candidate=None, **kw):
        candidate = risk_candidate or _genuine_candidate_for(request)
        seen.append(candidate)
        return real(user_id, request, db, prices, risk_candidate=candidate, **kw)

    monkeypatch.setattr(paper_amo, "execute_strategy", _delegate)
    return seen


def _seed_oauth_connection(
    db, user_id: str, *, broker: str, token: str, is_default: bool = True
):
    """Seed a connected broker connection + active OAuth authorization."""
    from uuid import uuid4

    from app.crypto import encrypt
    from app.identity import BrokerAuthorization, BrokerConnection

    now = datetime.now(timezone.utc)
    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user_id,
        broker=broker,
        broker_account_id=f"acct-{uuid4().hex[:8]}",
        status="connected",
        is_default=is_default,
        connected_at=now,
        data_status="inactive",
    )
    db.add(conn)
    db.flush()
    db.add(
        BrokerAuthorization(
            id=str(uuid4()),
            connection_id=conn.id,
            access_token_encrypted=encrypt(token),
            access_token_expires_at=now + timedelta(days=1),
            status="active",
            method="oauth_callback",
            issued_at=now,
        )
    )
    db.commit()
    return conn


# ---------------------------------------------------------------------------
# 1. Next-session scheduling (IST + the static exchange calendar)
# ---------------------------------------------------------------------------


class TestNextSession:
    def test_after_close_on_friday_schedules_monday(self):
        session = resolve_next_session(
            datetime(2026, 12, 4, 18, 0, tzinfo=IST), INDEX_DERIVATIVES
        )
        assert session.session_date == "2026-12-07"
        assert session.opens_at.hour == 9 and session.opens_at.minute == 15
        assert session.closes_at.hour == 15 and session.closes_at.minute == 30
        assert session.segment == INDEX_DERIVATIVES

    def test_weekend_schedules_next_monday(self):
        for day in (5, 6):  # Saturday 2026-12-05, Sunday 2026-12-06
            session = resolve_next_session(
                datetime(2026, 12, day, 12, 0, tzinfo=IST), INDEX_DERIVATIVES
            )
            assert session.session_date == "2026-12-07"

    def test_before_open_same_day_schedules_that_session(self):
        session = resolve_next_session(
            datetime(2026, 12, 3, 8, 0, tzinfo=IST), INDEX_DERIVATIVES
        )
        assert session.session_date == "2026-12-03"

    def test_known_holiday_is_skipped(self):
        # 2026-12-25 (Christmas, Friday) is a listed NSE holiday.
        session = resolve_next_session(
            datetime(2026, 12, 24, 18, 0, tzinfo=IST), INDEX_DERIVATIVES
        )
        assert session.session_date == "2026-12-28"

    def test_republic_day_2026_is_skipped(self):
        # 2026-01-26 (Republic Day, Monday) is a listed NSE holiday.
        session = resolve_next_session(
            datetime(2026, 1, 23, 18, 0, tzinfo=IST), INDEX_DERIVATIVES
        )
        assert session.session_date == "2026-01-27"

    def test_coverage_limit_fails_closed(self):
        with pytest.raises(AmoCalendarUnavailable) as excinfo:
            resolve_next_session(
                datetime(2026, 12, 31, 18, 0, tzinfo=IST), INDEX_DERIVATIVES
            )
        assert excinfo.value.code == CALENDAR_UNAVAILABLE_CODE
        assert "2027-01-01" in str(excinfo.value)
        assert CALENDAR_COVERAGE_END == date(2026, 12, 31)
        assert CALENDAR_COVERAGE_YEARS == (2026,)

    def test_coverage_years_come_from_the_explicit_declaration(self):
        """The holiday list may not be used as a proxy for full-year coverage."""
        assert market_status.NSE_CALENDAR_COVERED_YEARS == (2026,)
        assert CALENDAR_COVERAGE_YEARS == market_status.NSE_CALENDAR_COVERED_YEARS
        assert CALENDAR_COVERAGE_YEARS == (2026,)
        assert CALENDAR_COVERAGE_END == date(2026, 12, 31)
        # 2025 has holiday entries in the static list but is NOT declared, so
        # the presence of holidays does not make the year covered.
        assert any(d.year == 2025 for d in market_status.NSE_TRADING_HOLIDAYS)
        with pytest.raises(AmoCalendarUnavailable):
            amo_calendar._require_coverage(date(2025, 12, 1))

    def test_future_year_holiday_does_not_expand_coverage(self, monkeypatch):
        """One new-year holiday must not authorize a whole undeclared year.

        Reload the real module with a 2027 holiday injected: coverage still
        follows the 2026 declaration and every 2027 date fails closed.
        """
        monkeypatch.setattr(
            market_status,
            "NSE_TRADING_HOLIDAYS",
            frozenset(
                {
                    date(2026, 12, 25),
                    date(2027, 1, 26),  # Republic Day
                    date(2027, 3, 23),  # a later "added" holiday
                }
            ),
        )
        spec = importlib.util.spec_from_file_location(
            "amo_calendar_with_future_holiday", amo_calendar.__file__
        )
        assert spec is not None and spec.loader is not None
        calendar_with_future_holiday = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(
            sys.modules, spec.name, calendar_with_future_holiday
        )
        spec.loader.exec_module(calendar_with_future_holiday)

        assert calendar_with_future_holiday.CALENDAR_COVERAGE_YEARS == (2026,)
        assert calendar_with_future_holiday.CALENDAR_COVERAGE_END == date(
            2026, 12, 31
        )
        # A date after the declared boundary fails closed even though the
        # holiday list now contains 2027 entries.
        with pytest.raises(calendar_with_future_holiday.AmoCalendarUnavailable):
            calendar_with_future_holiday._require_coverage(date(2027, 1, 4))
        with pytest.raises(calendar_with_future_holiday.AmoCalendarUnavailable) as excinfo:
            calendar_with_future_holiday.resolve_next_session(
                datetime(2026, 12, 31, 18, 0, tzinfo=IST), INDEX_DERIVATIVES
            )
        assert "2027-01-01" in str(excinfo.value)

    def test_2026_year_end_is_covered_through_december_31(self):
        # NSE/FAOP/71777 lists 2026-12-25 as the final 2026 holiday; the last
        # three weekdays of the year are normal sessions, not a boundary.
        assert CALENDAR_COVERAGE_END == date(2026, 12, 31)
        before_close = resolve_next_session(
            datetime(2026, 12, 30, 18, 0, tzinfo=IST), INDEX_DERIVATIVES
        )
        assert before_close.session_date == "2026-12-31"
        before_open = resolve_next_session(
            datetime(2026, 12, 31, 9, 0, tzinfo=IST), INDEX_DERIVATIVES
        )
        assert before_open.session_date == "2026-12-31"

    def test_queue_fails_closed_outside_calendar_coverage(self, db_session):
        legs = _legs()
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(
                db_session,
                "user-1",
                legs,
                now=datetime(2026, 12, 31, 18, 0, tzinfo=IST),
            )
        assert excinfo.value.code == CALENDAR_UNAVAILABLE_CODE
        assert db_session.query(PaperAmoOrder).count() == 0
        assert _counts(db_session)["executions"] == 0

    def test_next_session_info_reports_coverage(self):
        info = paper_amo.next_session_info(
            datetime(2026, 12, 4, 18, 0, tzinfo=IST)
        )
        assert info["session_date"] == "2026-12-07"
        assert info["covered_years"] == [2026]
        assert info["covers_until"] == "2026-12-31"

    def test_calendar_coverage_reports_the_static_calendar(self):
        coverage = amo_calendar.calendar_coverage()
        assert coverage["covered_years"] == [2026]
        assert coverage["covers_until"] == "2026-12-31"
        assert coverage["segment"] == INDEX_DERIVATIVES

    def test_date_outside_supported_coverage_fails_closed(self):
        # Friday 2027-01-01 would look like a trading weekday; only the
        # coverage check may stop it becoming a scheduled session.
        with pytest.raises(AmoCalendarUnavailable) as excinfo:
            amo_calendar._require_coverage(date(2027, 1, 1))
        assert "2027-01-01" in str(excinfo.value)

    def test_import_survives_an_empty_coverage_declaration(self, monkeypatch):
        """Import the module with NO declared coverage and prove it fails closed.

        ``CALENDAR_COVERAGE_*`` are resolved at import time. Executing the real
        module file (not a mocked helper) with an empty declaration exercises
        that import path in isolation, so the live module used by the rest of
        the suite keeps its normal 2026 coverage.
        """
        monkeypatch.setattr(market_status, "NSE_CALENDAR_COVERED_YEARS", ())
        spec = importlib.util.spec_from_file_location(
            "amo_calendar_without_coverage", amo_calendar.__file__
        )
        assert spec is not None and spec.loader is not None
        calendar_without_data = importlib.util.module_from_spec(spec)
        # ``@dataclass`` resolves string annotations through sys.modules, so the
        # fresh module must be visible there while it executes. monkeypatch
        # removes it again at teardown, leaving the live module untouched.
        monkeypatch.setitem(sys.modules, spec.name, calendar_without_data)
        spec.loader.exec_module(calendar_without_data)

        assert calendar_without_data.CALENDAR_COVERAGE_YEARS == ()
        assert calendar_without_data.CALENDAR_COVERAGE_END is None
        coverage = calendar_without_data.calendar_coverage()
        assert coverage["covered_years"] == []
        assert coverage["covers_until"] is None
        message = calendar_without_data.CALENDAR_UNAVAILABLE_MESSAGE
        assert "no verified years" in message

        # EVERY date is unverifiable, not merely dates outside a range.
        with pytest.raises(calendar_without_data.AmoCalendarUnavailable):
            calendar_without_data._require_coverage(date(2026, 6, 1))
        with pytest.raises(calendar_without_data.AmoCalendarUnavailable) as excinfo:
            calendar_without_data.resolve_next_session(QUEUE_NOW, INDEX_DERIVATIVES)
        assert excinfo.value.code == CALENDAR_UNAVAILABLE_CODE
        # QUEUE_NOW is Friday after the close, so the first target is Saturday.
        assert "2026-09-05" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 2. LIMIT conditions (BUY at/below, SELL at/above, all-or-none)
# ---------------------------------------------------------------------------


def _plain_leg(action: str, strike: float, limit: float, option_type="call"):
    return {
        "symbol": NIFTY,
        "expiration_date": EXPIRY,
        "strike_price": strike,
        "option_type": option_type,
        "action": action,
        "quantity": 1,
        "lot_size": 50,
        "limit_price": limit,
    }


class TestLimitConditions:
    def test_buy_at_limit_qualifies(self):
        leg = _plain_leg("buy", 20000.0, 125.30)
        prices = {(EXPIRY, 20000.0, "call"): 125.30}
        ok, why = paper_amo.check_limit_conditions([leg], prices, symbol=NIFTY)
        assert ok is True and why is None

    def test_buy_below_limit_qualifies(self):
        leg = _plain_leg("buy", 20000.0, 130.0)
        prices = {(EXPIRY, 20000.0, "call"): 125.30}
        ok, _ = paper_amo.check_limit_conditions([leg], prices, symbol=NIFTY)
        assert ok is True

    def test_buy_above_limit_does_not_qualify(self):
        leg = _plain_leg("buy", 20000.0, 120.0)
        prices = {(EXPIRY, 20000.0, "call"): 125.30}
        ok, why = paper_amo.check_limit_conditions([leg], prices, symbol=NIFTY)
        assert ok is False
        assert "above your limit of 120" in why

    def test_sell_at_limit_qualifies(self):
        leg = _plain_leg("sell", 20000.0, 125.30)
        prices = {(EXPIRY, 20000.0, "call"): 125.30}
        ok, _ = paper_amo.check_limit_conditions([leg], prices, symbol=NIFTY)
        assert ok is True

    def test_sell_above_limit_qualifies(self):
        leg = _plain_leg("sell", 20000.0, 120.0)
        prices = {(EXPIRY, 20000.0, "call"): 125.30}
        ok, _ = paper_amo.check_limit_conditions([leg], prices, symbol=NIFTY)
        assert ok is True

    def test_sell_below_limit_does_not_qualify(self):
        leg = _plain_leg("sell", 20000.0, 130.0)
        prices = {(EXPIRY, 20000.0, "call"): 125.30}
        ok, why = paper_amo.check_limit_conditions([leg], prices, symbol=NIFTY)
        assert ok is False
        assert "below your limit of 130" in why

    def test_missing_price_blocks_the_whole_order(self):
        leg = _plain_leg("buy", 20000.0, 130.0)
        ok, why = paper_amo.check_limit_conditions([leg], {}, symbol=NIFTY)
        assert ok is False
        assert "No executable price" in why

    def test_one_failing_leg_blocks_every_leg(self):
        legs = [
            _plain_leg("buy", 20000.0, 200.0),
            _plain_leg("sell", 20100.0, 500.0),
        ]
        prices = {
            (EXPIRY, 20000.0, "call"): 125.30,
            (EXPIRY, 20100.0, "call"): 25.10,
        }
        ok, why = paper_amo.check_limit_conditions(legs, prices, symbol=NIFTY)
        assert ok is False
        assert "20100" in why


# ---------------------------------------------------------------------------
# 3. Durable queue, idempotency, validation, zero mutation
# ---------------------------------------------------------------------------


class TestQueue:
    def test_queue_writes_one_record_and_nothing_else(self, db_session):
        row, duplicated = _queue(db_session, "user-1", _legs())
        assert duplicated is False and row.status == "QUEUED"
        assert row.session_date == SESSION_DATE
        assert row.order_type == "LIMIT" and row.time_in_force == "DAY"
        assert row.segment == INDEX_DERIVATIVES
        assert row.attempt_count == 0 and row.error_count == 0
        assert row.execution_id is None
        db_session.expire_all()
        assert db_session.query(PaperAmoOrder).count() == 1
        assert all(v == 0 for v in _counts(db_session).values())

        legs = json.loads(row.request_payload)["legs"]
        assert legs[0]["limit_price"] == 200.0
        assert legs[0]["symbol"] == NIFTY

    def test_queue_is_idempotent_on_client_order_id(self, db_session):
        first, dup1 = _queue(db_session, "user-1", _legs())
        second, dup2 = _queue(db_session, "user-1", _legs())
        assert dup1 is False and dup2 is True
        assert first.amo_id == second.amo_id
        assert db_session.query(PaperAmoOrder).count() == 1

    def test_client_order_id_used_by_regular_execution_is_rejected(self, db_session):
        ev = _evaluation(opportunity=_opportunity("opp-amo-used"))
        legs_in = _request_legs(ev)
        regular = ExecutionRequestIn(
            client_order_id="regular-cid-1",
            symbol=NIFTY,
            strategy_tag="Custom",
            legs=legs_in,
        )
        candidate = _genuine_candidate_for(regular)
        assert candidate is not None
        execute_strategy(
            "user-1",
            regular,
            db_session,
            _prices(legs_in),
            risk_candidate=candidate,
        )
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(
                db_session,
                "user-1",
                _legs(evaluation=ev),
                client_order_id="regular-cid-1",
            )
        assert excinfo.value.code == "AMO_CLIENT_ORDER_ID_ALREADY_USED"
        assert db_session.query(PaperAmoOrder).count() == 0

    def test_instrument_expiring_before_the_session_is_rejected(self, db_session):
        legs = _legs()  # every leg expires 2026-09-24
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(
                db_session,
                "user-1",
                legs,
                now=datetime(2026, 9, 24, 18, 0, tzinfo=IST),
            )
        assert excinfo.value.code == "AMO_INSTRUMENT_EXPIRES_BEFORE_SESSION"
        assert "2026-09-25" in excinfo.value.message
        assert db_session.query(PaperAmoOrder).count() == 0

    def test_unparseable_expiration_date_is_rejected_at_queue_time(self, db_session):
        """A malformed expiry must fail now, not requeue as CHAIN_DATA_MISSING."""
        legs = _legs()
        legs[0] = legs[0].model_copy(update={"expiration_date": "not-a-date"})
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", legs)
        assert excinfo.value.code == "AMO_EXPIRATION_DATE_INVALID"
        assert "not-a-date" in excinfo.value.message
        assert db_session.query(PaperAmoOrder).count() == 0

    def test_concurrent_duplicate_client_order_id_replays_the_winner(
        self, db_session, monkeypatch
    ):
        """The unique constraint is the arbiter, not the pre-insert lookup."""
        first, _ = _queue(db_session, "user-1", _legs())
        real_scalar = db_session.scalar
        lookups = {"left": 1}  # the racing request cannot see the winner yet

        def racing_scalar(*args, **kwargs):
            if lookups["left"]:
                lookups["left"] -= 1
                return None
            return real_scalar(*args, **kwargs)

        monkeypatch.setattr(db_session, "scalar", racing_scalar)
        replay, duplicated = _queue(db_session, "user-1", _legs())
        assert duplicated is True
        assert replay.amo_id == first.amo_id
        assert db_session.query(PaperAmoOrder).count() == 1

    @pytest.mark.parametrize("terminal", ["CANCELLED", "EXPIRED", "REJECTED", "FILLED"])
    def test_replay_of_a_terminal_record_returns_that_record(self, db_session, terminal):
        """One key = one logical order: the replay reports the REAL state."""
        first, duplicated = _queue(db_session, "user-1", _legs())
        assert duplicated is False
        first.status = terminal
        db_session.commit()

        replay, duplicated = _queue(db_session, "user-1", _legs())
        assert duplicated is True
        assert replay.amo_id == first.amo_id
        assert replay.status == terminal  # not fabricated back to QUEUED
        assert db_session.query(PaperAmoOrder).count() == 1

    def test_replay_reports_the_committed_state_not_a_cached_row(self, db_session):
        """A replay must never answer from a stale identity-map snapshot."""
        first, _ = _queue(db_session, "user-1", _legs())
        # Another writer (a cancel from a different worker/session) moves the
        # row on; this session still caches it as QUEUED.
        db_session.execute(
            update(PaperAmoOrder)
            .where(PaperAmoOrder.id == first.id)
            .values(status="CANCELLED")
            .execution_options(synchronize_session=False)
        )
        replay, duplicated = _queue(db_session, "user-1", _legs())
        assert duplicated is True
        assert replay.amo_id == first.amo_id
        assert replay.status == "CANCELLED"
        assert db_session.query(PaperAmoOrder).count() == 1

    @pytest.mark.parametrize(
        "overrides",
        [
            {"symbol": "BANKNIFTY"},
            {"strategy_tag": "Iron Condor"},
            {"strategy_id": "strat-material-change"},
            {"starting_capital": 100000.0},
        ],
    )
    def test_same_key_with_a_materially_different_request_is_rejected(
        self, db_session, overrides
    ):
        first, _ = _queue(db_session, "user-1", _legs())
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", _legs(), **overrides)
        assert excinfo.value.code == "AMO_CLIENT_ORDER_ID_REUSED"
        assert "new client order id" in excinfo.value.message
        # The original order is untouched and nothing new was written.
        assert db_session.query(PaperAmoOrder).count() == 1
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, first.id)
        assert stored.status == "QUEUED"
        assert stored.amo_id == first.amo_id

    def test_same_key_with_a_changed_leg_is_rejected(self, db_session):
        first, _ = _queue(db_session, "user-1", _legs())
        changed_price = _legs(limit_price=210.0)
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", changed_price)
        assert excinfo.value.code == "AMO_CLIENT_ORDER_ID_REUSED"

        changed_quantity = [
            leg.model_copy(update={"quantity": leg.quantity + 1}) for leg in _legs()
        ]
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", changed_quantity)
        assert excinfo.value.code == "AMO_CLIENT_ORDER_ID_REUSED"

        # A reordered leg list is a different material request too.
        spread = _legs()
        spread.append(
            spread[0].model_copy(
                update={"strike_price": spread[0].strike_price + 100}
            )
        )
        _queue(db_session, "user-1", spread, client_order_id="amo-cid-spread")
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(
                db_session,
                "user-1",
                list(reversed(spread)),
                client_order_id="amo-cid-spread",
            )
        assert excinfo.value.code == "AMO_CLIENT_ORDER_ID_REUSED"
        assert db_session.query(PaperAmoOrder).count() == 2

    def test_material_mismatch_is_rejected_on_the_unique_constraint_path(
        self, db_session, monkeypatch
    ):
        """A concurrent duplicate with a different payload cannot replay either."""
        first, _ = _queue(db_session, "user-1", _legs())
        real_scalar = db_session.scalar
        lookups = {"left": 1}  # the racing request cannot see the winner yet

        def racing_scalar(*args, **kwargs):
            if lookups["left"]:
                lookups["left"] -= 1
                return None
            return real_scalar(*args, **kwargs)

        monkeypatch.setattr(db_session, "scalar", racing_scalar)
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", _legs(), starting_capital=250000.0)
        assert excinfo.value.code == "AMO_CLIENT_ORDER_ID_REUSED"
        assert db_session.query(PaperAmoOrder).count() == 1
        db_session.expire_all()
        assert db_session.get(PaperAmoOrder, first.id).status == "QUEUED"

    def test_off_tick_limit_price_is_rejected_before_the_queue_row_exists(
        self, db_session
    ):
        """NSE index options tick in 0.05, so 200.03 is not orderable."""
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", _legs(limit_price=200.03))
        assert excinfo.value.code == "AMO_LIMIT_PRICE_INVALID_TICK"
        assert "0.05" in excinfo.value.message
        assert "200.03" in excinfo.value.message
        assert db_session.query(PaperAmoOrder).count() == 0
        assert all(v == 0 for v in _counts(db_session).values())

    def test_off_tick_limit_price_on_a_second_leg_is_rejected(self, db_session):
        legs = _legs(limit_price=200.05)
        legs.append(
            legs[0].model_copy(
                update={"strike_price": legs[0].strike_price + 100, "limit_price": 150.07}
            )
        )
        with pytest.raises(PaperExecutionError) as excinfo:
            _queue(db_session, "user-1", legs)
        assert excinfo.value.code == "AMO_LIMIT_PRICE_INVALID_TICK"
        assert db_session.query(PaperAmoOrder).count() == 0

    def test_limit_prices_on_the_tick_grid_are_accepted(self, db_session):
        for price in (200.0, 199.95, 200.05, 200.1):
            row, _ = _queue(
                db_session,
                "user-1",
                _legs(limit_price=price),
                client_order_id=f"tick-{price}",
            )
            assert row.status == "QUEUED"
            stored = json.loads(row.request_payload)["legs"]
            assert stored[0]["limit_price"] == price
        assert db_session.query(PaperAmoOrder).count() == 4

    def test_ownership_scoped_listing_and_lookup(self, db_session):
        row, _ = _queue(db_session, "user-a", _legs())
        assert [r.amo_id for r in paper_amo.list_amo_orders(db_session, "user-a")] == [
            row.amo_id
        ]
        assert paper_amo.list_amo_orders(db_session, "user-b") == []
        assert paper_amo.get_amo_order(db_session, "user-b", row.amo_id) is None
        with pytest.raises(PaperExecutionError) as excinfo:
            paper_amo.cancel_amo_order(db_session, "user-b", row.amo_id)
        assert excinfo.value.code == "AMO_NOT_FOUND"

    def test_cancel_queued_order(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        cancelled = paper_amo.cancel_amo_order(db_session, "user-1", row.amo_id)
        assert cancelled.status == "CANCELLED"
        # Cancelling again is idempotent: the order is already cancelled, so
        # no second event/state change is produced.
        again = paper_amo.cancel_amo_order(db_session, "user-1", row.amo_id)
        assert again.status == "CANCELLED"
        assert all(v == 0 for v in _counts(db_session).values())

    def test_cancel_clears_the_claim_bookkeeping(self, db_session):
        """A cancelled row keeps no trace of an earlier (recovered) lease."""
        row, _ = _queue(db_session, "user-1", _legs())
        _claim(db_session)
        paper_amo.recover_stale_claims(
            db_session, now=SESSION_NOW + timedelta(minutes=10)
        )
        db_session.expire_all()
        recovered = db_session.get(PaperAmoOrder, row.id)
        # Recovery requeues the row AND releases the lease it recovered: no
        # claim metadata may survive into the QUEUED state.
        assert recovered.status == "QUEUED"
        assert recovered.claim_token is None
        assert recovered.claim_expires_at is None
        assert recovered.claimed_at is None
        cancelled = paper_amo.cancel_amo_order(db_session, "user-1", row.amo_id)
        assert cancelled.status == "CANCELLED"
        assert cancelled.claim_token is None
        assert cancelled.claim_expires_at is None
        assert cancelled.claimed_at is None


# ---------------------------------------------------------------------------
# 3b. Fill-time gates: requeue vs reject, no mutation on any failure
# ---------------------------------------------------------------------------


class TestFillTimeGates:
    def test_market_closed_requeues_without_spending_the_error_budget(
        self, db_session
    ):
        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with _fill_seams(market_open=False):
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "QUEUED"
        assert stored.error_count == 0
        assert stored.failure_code == "AMO_MARKET_CLOSED"
        assert stored.claim_token is None
        assert all(v == 0 for v in _counts(db_session).values())
        assert out is not None

    def test_unverifiable_market_status_cannot_dispatch_an_order(self, db_session):
        """Fail closed: no order is priced or dispatched on an unknown state."""
        from app.brokers.domain.errors import BrokerError, BrokerErrorCode

        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with patch.object(
            paper_amo, "_resolve_amo_market_data", return_value=_credential()
        ), patch.object(
            paper_amo,
            "get_market_status",
            new=AsyncMock(
                side_effect=BrokerError(
                    BrokerErrorCode.NETWORK_ERROR, "market status timed out"
                )
            ),
        ), patch.object(
            paper_amo, "resolve_amo_market_prices", new=AsyncMock()
        ) as prices, patch.object(paper_amo, "execute_strategy") as execute:
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        # An unverified market state never reaches execution: nothing is
        # priced, dispatched or written, and the AMO returns to the queue.
        assert prices.call_count == 0
        assert execute.call_count == 0
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "QUEUED"
        assert stored.failure_code == "AMO_MARKET_STATUS_UNAVAILABLE"
        assert stored.error_count == 1
        assert stored.claim_token is None and stored.claim_expires_at is None
        assert all(v == 0 for v in _counts(db_session).values())
        assert out is not None

    def test_limit_not_met_requeues_the_whole_multi_leg_order(self, db_session):
        legs = [
            AmoLegIn(
                symbol=NIFTY, expiration_date=EXPIRY, strike_price=20000.0,
                option_type="call", action="buy", quantity=1, lot_size=50,
                limit_price=200.0,
            ),
            AmoLegIn(
                symbol=NIFTY, expiration_date=EXPIRY, strike_price=20100.0,
                option_type="call", action="sell", quantity=1, lot_size=50,
                limit_price=500.0,
            ),
        ]
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        prices = {
            (EXPIRY, 20000.0, "call"): 125.30,
            (EXPIRY, 20100.0, "call"): 25.10,
        }
        with _fill_seams(prices=prices):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "QUEUED"
        assert stored.error_count == 0
        assert stored.failure_code == "AMO_LIMIT_NOT_MET"
        # All-or-none: the qualifying BUY leg produced NOTHING either.
        assert all(v == 0 for v in _counts(db_session).values())

    def test_missing_credential_keeps_the_order_queued_without_spending_budget(
        self, db_session
    ):
        """Not connected yet is retryable, not terminal, and costs no budget."""
        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with _fill_seams(credential=None):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "QUEUED"
        assert stored.failure_code == "AMO_MARKET_DATA_CREDENTIAL_PENDING"
        assert stored.error_count == 0
        assert stored.claim_token is None and stored.claim_expires_at is None
        assert stored.attempt_count == 1
        assert all(v == 0 for v in _counts(db_session).values())

        # It is still claimable inside the session: connecting later fills it.
        again = _claim(db_session)
        assert again is not None and again.amo_id == row.amo_id

    def test_credential_connected_before_expiry_then_fills(
        self, db_session, candidate_supplied
    ):
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        with _fill_seams(credential=None):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        assert db_session.get(PaperAmoOrder, row.id).status == "QUEUED"
        assert all(v == 0 for v in _counts(db_session).values())

        # The user connects a read-only Upstox credential before the close.
        later = SESSION_NOW + timedelta(minutes=30)
        claimed = _claim(db_session, now=later)
        with _fill_seams(prices=_prices(legs)):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=later)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "FILLED"
        assert stored.error_count == 0
        assert stored.attempt_count == 2
        counts = _counts(db_session)
        assert counts["executions"] == 1 and counts["orders"] == 1
        assert counts["positions"] == 1 and counts["transactions"] == 1

    def test_other_brokers_default_connection_never_reaches_the_upstox_adapter(
        self, db_session
    ):
        """A non-Upstox default connection must not supply a market-data token.

        The queue module has no broker-neutral fallback of its own: it asks the
        canonical resolver for UPSTOX. Another provider's OAuth token is a real
        credential for that provider, so the resolver can return it when asked
        for that provider — proving the isolation this test asserts is worth
        something.
        """
        from app.services.market_data_authorization import resolve_market_data_token

        other_token = "ZERODHA-ONLY-TOKEN"
        _seed_oauth_connection(
            db_session, "user-1", broker="ZERODHA", token=other_token
        )
        # The other broker IS resolvable — for that broker only.
        assert (
            resolve_market_data_token(db_session, "user-1", "ZERODHA").token
            == other_token
        )
        # ... and is NEVER returned for Upstox.
        assert paper_amo._resolve_amo_market_data(db_session, "user-1") is None

        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with patch.object(
            paper_amo.gateway,
            "create",
            side_effect=AssertionError("upstox adapter must not be constructed"),
        ):
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        assert out.status == "QUEUED"
        assert out.failure_code == "AMO_MARKET_DATA_CREDENTIAL_PENDING"
        assert all(v == 0 for v in _counts(db_session).values())
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert other_token not in json.dumps(
            paper_amo.serialize_amo(stored), default=str
        )
        assert other_token not in (stored.failure_reason or "")

    def test_rejected_analytics_token_is_rejected_without_leaking_it(
        self, db_session
    ):
        from app.brokers.domain.errors import BrokerError, BrokerErrorCode

        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        secret = "analytics-token-that-must-never-appear"
        credential = SimpleNamespace(token=secret, source=ANALYTICS_SOURCE)
        with patch.object(
            paper_amo, "_resolve_amo_market_data", return_value=credential
        ), patch.object(
            paper_amo,
            "get_market_status",
            new=AsyncMock(
                side_effect=BrokerError(BrokerErrorCode.TOKEN_EXPIRED, "rejected")
            ),
        ):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "REJECTED"
        assert stored.failure_code == "AMO_MARKET_DATA_UNAUTHORIZED"
        # The serialized row (datetimes aside) must never carry the token.
        assert secret not in json.dumps(paper_amo.serialize_amo(stored), default=str)
        assert secret not in (stored.failure_reason or "")
        assert all(v == 0 for v in _counts(db_session).values())

    def test_transient_failures_stay_queued_until_the_session_deadline(
        self, db_session
    ):
        """Issue #160: retryable until the DAY deadline, never capped early.

        The old five-error cap rejected the AMO hours before ``expires_at``.
        Failures now only accumulate diagnostically; DAY validity (the
        scheduled session close) is the single terminal bound.
        """
        row, _ = _queue(db_session, "user-1", _legs())
        failure = PaperExecutionError("CHAIN_DATA_MISSING", "no fresh quotes")
        failures = 8  # well past the removed five-error cap
        for attempt in range(1, failures + 1):
            claimed = _claim(db_session)
            assert claimed is not None
            with patch.object(
                paper_amo,
                "resolve_amo_market_prices",
                new=AsyncMock(side_effect=failure),
            ), patch.object(
                paper_amo, "_resolve_amo_market_data", return_value=_credential()
            ), patch.object(
                paper_amo, "get_market_status", new=AsyncMock(return_value=_status())
            ):
                out = asyncio.run(
                    paper_amo.process_claimed_order(
                        db_session, claimed, now=SESSION_NOW
                    )
                )
            assert out.status == "QUEUED"
            assert out.failure_code == "CHAIN_DATA_MISSING"
            db_session.expire_all()
            stored = db_session.get(PaperAmoOrder, row.id)
            assert stored.status == "QUEUED"
            assert stored.error_count == attempt
            assert stored.attempt_count == attempt
            # Every release (including a requeue) drops the whole lease.
            assert stored.claim_token is None
            assert stored.claim_expires_at is None
            assert stored.claimed_at is None
        # Still inside DAY validity: after the deadline it expires, no fills.
        assert paper_amo.expire_due_orders(
            db_session, now=SESSION_CLOSED
        ) == [row.amo_id]
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "EXPIRED"
        assert stored.failure_code == "AMO_DAY_VALIDITY_EXPIRED"
        assert stored.error_count == failures
        assert all(v == 0 for v in _counts(db_session).values())


# ---------------------------------------------------------------------------
# 3c. Notifications: one per committed transition, deduplicated, transactional
# ---------------------------------------------------------------------------


class TestNotifications:
    def test_queue_publishes_exactly_one_queued_event(self, db_session):
        from app.identity import NotificationEvent

        row, _ = _queue(db_session, "user-1", _legs())
        events = (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.queued")
            .all()
        )
        assert len(events) == 1
        assert "never sent to Upstox" in events[0].summary
        # Re-publishing the same transition is deduplicated (idempotent key).
        paper_amo._notify(
            db_session,
            row,
            transition="QUEUED",
            event_type="paper.amo.queued",
            severity="info",
            summary="duplicate attempt",
        )
        db_session.commit()
        assert (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.queued")
            .count()
            == 1
        )

    def test_rolled_back_transition_publishes_nothing(self, db_session):
        from app.identity import NotificationEvent

        row, _ = _queue(db_session, "user-1", _legs())
        paper_amo._notify(
            db_session,
            row,
            transition="PROBE",
            event_type="paper.amo.probe",
            severity="info",
            summary="staged but rolled back",
        )
        db_session.rollback()
        assert (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.probe")
            .count()
            == 0
        )


class TestTerminalNotificationPayload:
    """OCR 4810827885 — a terminal notification must describe the transition it
    committed, never the pre-transition PROCESSING snapshot.

    ``_transition`` writes through an ORM-enabled ``Session.execute(update(...))``
    whose default ``synchronize_session="auto"`` updates matching instances in
    the identity map. These tests keep the claimed row loaded in the SAME
    Session ``_finalize`` receives, so ``db.get`` returns that very object —
    exactly the production path — and then assert the serialized notification
    payload against the durable row rather than only counting events.
    """

    @pytest.mark.parametrize(
        ("terminal", "event_type", "code"),
        [
            ("FILLED", "paper.amo.filled", None),
            ("REJECTED", "paper.amo.rejected", "AMO_TEST_TERMINAL"),
        ],
    )
    def test_terminal_notification_carries_the_committed_state(
        self, db_session, terminal, event_type, code
    ):
        from app.identity import NotificationEvent

        row, _ = _queue(db_session, "user-1", _legs(limit_price=200.0))
        claimed = _claim(db_session)
        assert claimed.status == "PROCESSING"
        assert claimed.claim_token
        # The identity-map instance `_finalize` both receives and re-reads.
        assert db_session.get(PaperAmoOrder, row.id) is claimed
        execution_id = f"amo-exec-{terminal.lower()}-0001"

        assert paper_amo._finalize(
            db_session,
            order=claimed,
            claim=claimed.claim_token,
            status=terminal,
            code=code,
            reason=None if code is None else "synthetic terminal outcome",
            now_utc=paper_amo.utc_naive(SESSION_NOW),
            event_type=event_type,
            severity="info",
            summary=f"Paper AMO {terminal.lower()} for {claimed.symbol}.",
            execution_id=execution_id,
        )

        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        events = (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == event_type)
            .all()
        )
        assert len(events) == 1
        details = events[0].details
        if isinstance(details, str):
            details = json.loads(details)

        # The notification describes the transition that was committed...
        assert events[0].correlation_id == row.amo_id
        assert details["status"] == terminal
        assert details["execution_id"] == execution_id
        # ...and matches the durable row exactly.
        assert stored.status == terminal
        assert stored.execution_id == execution_id
        assert stored.failure_code == code
        assert stored.claim_token is None
        assert stored.claim_expires_at is None
        assert stored.claimed_at is None

    def test_lost_terminal_cas_publishes_nothing(self, db_session):
        """The notification is transactional with the transition: a lost CAS
        rolls back, so the transition and its event appear together or not at
        all."""
        from app.identity import NotificationEvent

        leg_list = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", leg_list)
        claimed = _claim(db_session)
        token = claimed.claim_token
        assert paper_amo._finalize(
            db_session,
            order=claimed,
            claim=token,
            status="FILLED",
            code=None,
            reason=None,
            now_utc=paper_amo.utc_naive(SESSION_NOW),
            event_type="paper.amo.filled",
            severity="info",
            summary="Paper AMO filled.",
            execution_id="amo-exec-filled-0001",
        )
        # The same claim can never finalize twice (claim_token was released).
        assert not paper_amo._finalize(
            db_session,
            order=claimed,
            claim=token,
            status="FILLED",
            code=None,
            reason=None,
            now_utc=paper_amo.utc_naive(SESSION_NOW),
            event_type="paper.amo.filled",
            severity="info",
            summary="Paper AMO filled.",
            execution_id="amo-exec-filled-0002",
        )
        db_session.expire_all()
        assert (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.filled")
            .count()
            == 1
        )
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "FILLED"
        assert stored.execution_id == "amo-exec-filled-0001"


# ---------------------------------------------------------------------------
# 3d. Successful fill + crash replay + no broker order placement
# ---------------------------------------------------------------------------


class TestFill:
    def test_production_wiring_supplies_no_candidate_and_fails_closed(
        self, db_session
    ):
        """The PRODUCTION wiring: no seam, no candidate, no writes.

        Nothing in the product composes opportunity -> ranked strikes -> Day-31
        evaluation for a queued AMO (or for a manual entry), so there is no
        persisted Day-32 candidate to hand the engine. This test proves the AMO
        path therefore fails closed through the real expensive gate instead of
        fabricating one; see the PR evidence report for the missing
        integration.
        """
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        with _fill_seams(prices=_prices(legs)):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "REJECTED"
        assert stored.failure_code == "STRATEGY_CANDIDATE_REQUIRED"
        assert stored.execution_id is None
        assert all(v == 0 for v in _counts(db_session).values())

    def test_amo_fill_runs_the_existing_day33_risk_gate(
        self, db_session, candidate_supplied
    ):
        """The Day-33 central risk gate still runs for an AMO fill."""
        from app.central_risk import engine as risk_engine
        from app.central_risk.contracts import CentralRiskStatus

        real_assess = risk_engine.assess_candidate_risk
        seen = []

        def _spy(candidate, policy, **kw):
            decision = real_assess(candidate, policy, **kw)
            seen.append((candidate, policy, decision))
            return decision

        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        with patch.object(
            risk_engine, "assess_candidate_risk", side_effect=_spy
        ), _fill_seams(prices=_prices(legs)):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "FILLED"
        assert len(seen) == 1
        candidate, policy, decision = seen[0]
        assert candidate is candidate_supplied[0]
        assert decision.status is CentralRiskStatus.PASS
        execution = db_session.query(StrategyExecution).one()
        assert candidate.candidate_id in execution.execution_metadata
        assert policy.policy_version in execution.execution_metadata

    def test_qualifying_amo_fills_atomically_through_the_real_engine(
        self, db_session, candidate_supplied
    ):
        from app.identity import NotificationEvent

        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        assert all(v == 0 for v in _counts(db_session).values())
        claimed = _claim(db_session)
        with _fill_seams(prices=_prices(legs)):
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "FILLED"
        assert stored.execution_id and stored.failure_code is None
        counts = _counts(db_session)
        assert counts["executions"] == 1
        assert counts["orders"] == 1
        assert counts["positions"] == 1
        assert counts["transactions"] == 1
        assert counts["trades"] == 1
        assert counts["journal_legs"] == 1
        order = db_session.query(PaperOrder).one()
        assert order.status == "FILLED"
        assert order.fill_price == 125.30  # tick-rounded 125.28
        assert out is not None
        assert (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.filled")
            .count()
            == 1
        )

    def test_crash_between_fill_and_finalize_replays_instead_of_filling_twice(
        self, db_session, candidate_supplied
    ):
        """Crash recovery: the SAME client_order_id replays its execution."""
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        prices = _prices(legs)
        request = paper_amo.ExecutionRequestIn(
            client_order_id=row.client_order_id,
            symbol=row.symbol,
            legs=legs,
        )
        original = execute_strategy(
            row.user_id,
            request,
            db_session,
            prices,
            risk_candidate=_genuine_candidate_for(request),
        )
        # The worker died before finalizing; the recovery claim replays.
        with _fill_seams(prices=prices):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "FILLED"
        assert stored.execution_id == original.execution_id
        assert _counts(db_session)["executions"] == 1
        assert db_session.query(PaperOrder).count() == 1

    def test_no_broker_order_placement_is_ever_touched(
        self, db_session, candidate_supplied
    ):
        """Only the read-only chain call is allowed on the broker adapter."""

        class _ChainOnlyAdapter:
            def __init__(self):
                self.calls = []
                self.chain = [
                    {"strike": 20000.0, "call": {"ltp": 125.28}, "put": {"ltp": 80.0}}
                ]

            async def get_option_chain(self, symbol, expiry):
                self.calls.append((symbol, expiry))
                return {"chain": self.chain}

            def __getattr__(self, name):
                raise AssertionError(
                    f"broker adapter attribute {name!r} must never be touched"
                )

        adapter = _ChainOnlyAdapter()
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        with patch.object(paper_amo.gateway, "create", return_value=adapter), patch.object(
            paper_amo, "_resolve_amo_market_data", return_value=_credential()
        ), patch.object(
            paper_amo, "get_market_status", new=AsyncMock(return_value=_status())
        ):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        assert db_session.get(PaperAmoOrder, row.id).status == "FILLED"
        assert adapter.calls == [(NIFTY, EXPIRY)]
        assert db_session.query(PaperOrder).one().fill_price == 125.30


# ---------------------------------------------------------------------------
# 3e. Fill boundary: claim ownership + DAY validity re-read immediately
#     before the authoritative execution
# ---------------------------------------------------------------------------


class TestFillBoundaryRevalidation:
    def test_delayed_market_data_past_the_session_close_expires_without_mutation(
        self, db_session, candidate_supplied
    ):
        """A slow chain fetch that crosses the close must not fill."""
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        claimed = _claim(db_session)
        real_utc = paper_amo.utc_naive
        reads = {"n": 0}

        def _crossing_clock(value=None):
            # First read = claim time; every later read = after the close.
            reads["n"] += 1
            return real_utc(SESSION_NOW if reads["n"] == 1 else SESSION_CLOSED)

        with patch.object(paper_amo, "utc_naive", _crossing_clock), _fill_seams(
            prices=_prices(legs)
        ):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "EXPIRED"
        assert stored.failure_code == "AMO_DAY_VALIDITY_EXPIRED"
        assert stored.claim_token is None
        # The engine was never reached: the deferred market data changed the
        # answer, so there is no consolation fill of any kind.
        assert candidate_supplied == []
        assert all(v == 0 for v in _counts(db_session).values())
        assert db_session.query(PaperOrder).count() == 0
        assert db_session.query(PaperTransaction).count() == 0

    def test_old_worker_after_reclaim_cannot_fill(self, db_session, candidate_supplied):
        """A resumed stale worker loses to the reclaimed claim, writing nothing."""
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        stale = _claim(db_session)
        stale_token = stale.claim_token
        # The old worker keeps its own snapshot while its lease lapses and
        # another scheduler pass recovers + re-claims the row.
        db_session.expunge(stale)
        later = SESSION_NOW + timedelta(minutes=10)
        recovered = paper_amo.recover_stale_claims(db_session, now=later)
        assert recovered["recovered"] == 1
        new_claim = _claim(db_session, now=later)
        assert new_claim is not None and new_claim.claim_token != stale_token

        with _fill_seams(prices=_prices(legs)):
            out = asyncio.run(
                paper_amo.process_claimed_order(
                    db_session, stale, now=SESSION_NOW + timedelta(minutes=5)
                )
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert out.status == "PROCESSING"  # the NEW claim, untouched
        assert stored.status == "PROCESSING"
        assert stored.claim_token == new_claim.claim_token
        assert stored.execution_id is None
        assert candidate_supplied == []
        assert all(v == 0 for v in _counts(db_session).values())

    def test_old_worker_after_the_order_was_expired_cannot_fill(
        self, db_session, candidate_supplied
    ):
        """An old worker resuming after the row became EXPIRED writes nothing."""
        legs = _legs(limit_price=200.0)
        row, _ = _queue(db_session, "user-1", legs)
        stale = _claim(db_session)
        db_session.expunge(stale)
        # The lease is considered dead after the session close, so recovery
        # expires the row terminally.
        paper_amo.recover_stale_claims(db_session, now=SESSION_CLOSED)
        db_session.expire_all()
        assert db_session.get(PaperAmoOrder, row.id).status == "EXPIRED"

        # The old worker still believes it is inside the session.
        with _fill_seams(prices=_prices(legs)):
            out = asyncio.run(
                paper_amo.process_claimed_order(
                    db_session, stale, now=SESSION_NOW + timedelta(minutes=5)
                )
            )
        assert out.status == "EXPIRED"
        assert candidate_supplied == []
        assert all(v == 0 for v in _counts(db_session).values())


# ---------------------------------------------------------------------------
# 4. Durable scheduler: claims, leases, restart recovery, races, DAY expiry
# ---------------------------------------------------------------------------


class TestSchedulerSafety:
    def test_claim_is_atomic_and_sets_lease(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        assert paper_amo.claim_next_due_order(db_session, now=QUEUE_NOW) is None
        claimed = _claim(db_session)
        assert claimed is not None and claimed.amo_id == row.amo_id
        assert claimed.status == "PROCESSING"
        assert claimed.attempt_count == 1
        assert claimed.claim_token
        assert claimed.claim_expires_at is not None

    def test_second_worker_cannot_claim_the_same_order(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        first = _claim(db_session)
        assert first is not None
        # A concurrent instance runs the same CAS: it must lose, not duplicate.
        second = paper_amo.claim_next_due_order(db_session, now=SESSION_NOW)
        assert second is None
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.attempt_count == 1
        assert stored.status == "PROCESSING"

    def test_restart_recovery_requeues_a_lapsed_claim(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        stale_at = SESSION_NOW + timedelta(minutes=10)  # lease (120s) lapsed
        result = paper_amo.recover_stale_claims(db_session, now=stale_at)
        assert result == {"recovered": 1, "expired": 0}
        db_session.expire_all()
        recovered = db_session.get(PaperAmoOrder, row.id)
        assert recovered.status == "QUEUED"
        assert recovered.claim_token is None and recovered.claim_expires_at is None
        assert recovered.claimed_at is None
        # The restarted worker can claim it again (a retry, not a duplicate).
        again = paper_amo.claim_next_due_order(db_session, now=stale_at)
        assert again is not None and again.attempt_count == 2
        assert claimed.claim_token is not None

    def test_live_lease_is_not_recovered(self, db_session):
        _queue(db_session, "user-1", _legs())
        _claim(db_session)
        result = paper_amo.recover_stale_claims(
            db_session, now=SESSION_NOW + timedelta(seconds=30)
        )
        assert result == {"recovered": 0, "expired": 0}

    def test_each_genuine_recovery_notifies_within_the_dedup_window(self, db_session):
        """Two real recoveries of one order inside the window both announce."""
        from app.identity import NotificationEvent
        from app.services.notifications import DEDUP_WINDOW_SECONDS

        def requeued():
            return (
                db_session.query(NotificationEvent)
                .filter(NotificationEvent.event_type == "paper.amo.requeued")
                .all()
            )

        row, _ = _queue(db_session, "user-1", _legs())
        first = _claim(db_session)
        assert first is not None and first.claim_token is not None
        first_token = first.claim_token
        first_at = SESSION_NOW + timedelta(seconds=130)  # 120s lease lapsed
        assert paper_amo.recover_stale_claims(db_session, now=first_at) == {
            "recovered": 1,
            "expired": 0,
        }
        second = _claim(db_session, now=first_at)
        assert second is not None and second.attempt_count == 2
        second_token = second.claim_token
        assert second_token is not None and second_token != first_token
        second_at = first_at + timedelta(seconds=130)
        assert second_at - first_at < timedelta(seconds=DEDUP_WINDOW_SECONDS)
        assert paper_amo.recover_stale_claims(db_session, now=second_at) == {
            "recovered": 1,
            "expired": 0,
        }
        events = requeued()
        assert len(events) == 2
        assert {event.dedup_key for event in events} == {
            f"paper.amo:{row.amo_id}:REQUEUED:{first_token}",
            f"paper.amo:{row.amo_id}:REQUEUED:{second_token}",
        }
        # Replaying the SAME recovery event stays idempotent: the claim lease is
        # the identity, so the transition re-runs but nothing is republished.
        db_session.execute(
            update(PaperAmoOrder)
            .where(PaperAmoOrder.id == row.id)
            .values(
                status="PROCESSING",
                claim_token=second_token,
                claim_expires_at=paper_amo.utc_naive(second_at),
            )
            .execution_options(synchronize_session=False)
        )
        db_session.expire_all()  # the replay must see the re-armed lease itself
        assert paper_amo.recover_stale_claims(db_session, now=second_at) == {
            "recovered": 1,
            "expired": 0,
        }
        assert len(requeued()) == 2

    def test_stale_claim_after_session_close_expires(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        _claim(db_session)
        result = paper_amo.recover_stale_claims(db_session, now=SESSION_CLOSED)
        assert result == {"recovered": 0, "expired": 1}
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "EXPIRED"
        # A terminal recovery releases the complete lease, claimed_at included.
        assert stored.claim_token is None
        assert stored.claim_expires_at is None
        assert stored.claimed_at is None
        assert all(v == 0 for v in _counts(db_session).values())

    def test_terminal_transition_after_processing_releases_the_lease(
        self, db_session
    ):
        """A PROCESSING -> REJECTED exit clears every claim column."""
        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        assert claimed.claimed_at is not None
        with _fill_seams(prices=_prices(_legs())):
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        # The authoritative engine fails closed without a Day-32 candidate.
        assert out.status == "REJECTED"
        assert out.failure_code == "STRATEGY_CANDIDATE_REQUIRED"
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "REJECTED"
        assert stored.claim_token is None
        assert stored.claim_expires_at is None
        assert stored.claimed_at is None
        assert all(v == 0 for v in _counts(db_session).values())

    def test_cancel_is_refused_while_processing(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        _claim(db_session)
        with pytest.raises(PaperExecutionError) as excinfo:
            paper_amo.cancel_amo_order(db_session, "user-1", row.amo_id)
        assert excinfo.value.code == "AMO_NOT_CANCELLABLE"
        assert "processed for a simulated fill" in excinfo.value.message
        db_session.expire_all()
        assert db_session.get(PaperAmoOrder, row.id).status == "PROCESSING"

    def test_cancelled_order_is_never_claimed_or_filled(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        paper_amo.cancel_amo_order(db_session, "user-1", row.amo_id)
        assert paper_amo.claim_next_due_order(db_session, now=SESSION_NOW) is None
        with _fill_seams(prices=_prices(_legs())):
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, row, now=SESSION_NOW)
            )
        assert out.status == "CANCELLED"
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "CANCELLED"
        assert all(v == 0 for v in _counts(db_session).values())

    def test_stale_worker_cannot_fill_after_recovery_and_cancel(self, db_session):
        """The recovery/cancel race: a stale worker's handle is refused."""
        row, _ = _queue(db_session, "user-1", _legs())
        stale = _claim(db_session)
        # Detach the worker's own snapshot: it still thinks it owns a lease.
        # (Any later state change in this session must not update it.)
        db_session.expunge(stale)
        paper_amo.recover_stale_claims(db_session, now=SESSION_NOW + timedelta(minutes=10))
        paper_amo.cancel_amo_order(db_session, "user-1", row.amo_id)
        assert stale.status == "PROCESSING"  # the stale worker's detached view
        with _fill_seams(prices=_prices(_legs())):
            out = asyncio.run(
                paper_amo.process_claimed_order(
                    db_session, stale, now=SESSION_NOW + timedelta(minutes=11)
                )
            )
        assert out.status == "CANCELLED"
        assert all(v == 0 for v in _counts(db_session).values())

    def test_day_validity_expiry_publishes_one_notification(self, db_session):
        from app.identity import NotificationEvent

        row, _ = _queue(db_session, "user-1", _legs())
        expired = paper_amo.expire_due_orders(db_session, now=SESSION_CLOSED)
        assert expired == [row.amo_id]
        db_session.expire_all()
        assert db_session.get(PaperAmoOrder, row.id).status == "EXPIRED"
        assert (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.expired")
            .count()
            == 1
        )
        # Terminal: a second pass cannot expire or notify it again.
        assert paper_amo.expire_due_orders(db_session, now=SESSION_CLOSED) == []
        assert (
            db_session.query(NotificationEvent)
            .filter(NotificationEvent.event_type == "paper.amo.expired")
            .count()
            == 1
        )
        assert all(v == 0 for v in _counts(db_session).values())


# ---------------------------------------------------------------------------
# 5c. One scheduler pass: an order is attempted at most ONCE per pass
# ---------------------------------------------------------------------------
#
# ``process_due_orders`` opens its own sessions, so these tests point its
# ``SessionLocal`` at the fixture's connection (StaticPool) to keep one schema
# and one set of committed rows across those sessions.


@contextmanager
def _scheduler_sessions(db):
    import app.db as app_db

    factory = sessionmaker(bind=db.get_bind(), autocommit=False, autoflush=False)
    with patch.object(app_db, "SessionLocal", factory):
        yield


def _transient_failure():
    return PaperExecutionError("CHAIN_DATA_MISSING", "no fresh quotes")


class TestSchedulerPass:
    def test_limit_not_met_order_is_attempted_once_per_pass(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs(limit_price=100.0))
        with _scheduler_sessions(db_session), _fill_seams(
            prices=_prices(_legs(), ltp=125.28)
        ):
            summary = asyncio.run(
                paper_amo.process_due_orders(limit=4, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert summary == {
            "recovered": 0,
            "expired": 0,
            "processed": 1,
            "failed": 0,
        }
        # Requeued (unchanged scheduled_for) but NOT reclaimed in this pass.
        assert stored.status == "QUEUED"
        assert stored.attempt_count == 1
        assert stored.failure_code == "AMO_LIMIT_NOT_MET"
        assert stored.error_count == 0
        assert all(v == 0 for v in _counts(db_session).values())

    def test_transient_failure_consumes_one_attempt_per_pass(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        with _scheduler_sessions(db_session), _fill_seams(), patch.object(
            paper_amo,
            "resolve_amo_market_prices",
            new=AsyncMock(side_effect=_transient_failure()),
        ):
            summary = asyncio.run(
                paper_amo.process_due_orders(limit=4, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert summary["processed"] == 1
        assert stored.status == "QUEUED"
        assert stored.attempt_count == 1
        assert stored.error_count == 1

    def test_a_second_due_order_is_still_processed_in_the_same_pass(
        self, db_session
    ):
        first, _ = _queue(
            db_session,
            "user-1",
            _legs(limit_price=100.0),
            client_order_id="amo-cid-a",
        )
        second, _ = _queue(
            db_session,
            "user-1",
            _legs(limit_price=100.0),
            client_order_id="amo-cid-b",
        )
        with _scheduler_sessions(db_session), _fill_seams(
            prices=_prices(_legs(), ltp=125.28)
        ):
            summary = asyncio.run(
                paper_amo.process_due_orders(limit=4, now=SESSION_NOW)
            )
        assert summary["processed"] == 2
        for row in (first, second):
            db_session.expire_all()
            stored = db_session.get(PaperAmoOrder, row.id)
            assert stored.status == "QUEUED"
            assert stored.attempt_count == 1  # attempted, never starved

    def test_transient_failures_survive_every_pass_until_the_session_close(
        self, db_session
    ):
        """No pass count rejects the AMO; only the DAY deadline ends it."""
        row, _ = _queue(db_session, "user-1", _legs())
        passes = 8  # well past the removed five-error cap
        with _scheduler_sessions(db_session), _fill_seams(), patch.object(
            paper_amo,
            "resolve_amo_market_prices",
            new=AsyncMock(side_effect=_transient_failure()),
        ):
            for expected in range(1, passes + 1):
                summary = asyncio.run(
                    paper_amo.process_due_orders(limit=4, now=SESSION_NOW)
                )
                assert summary["processed"] == 1
                assert summary["failed"] == 0
                db_session.expire_all()
                stored = db_session.get(PaperAmoOrder, row.id)
                assert stored.status == "QUEUED"
                assert stored.error_count == expected  # one attempt per pass
                assert stored.attempt_count == expected
                assert stored.failure_code == "CHAIN_DATA_MISSING"
                assert stored.claim_token is None
                assert stored.claim_expires_at is None
                assert stored.claimed_at is None

            # The pass after the session close expires it instead of rejecting.
            summary = asyncio.run(
                paper_amo.process_due_orders(limit=4, now=SESSION_CLOSED)
            )
        assert summary == {
            "recovered": 0,
            "expired": 1,
            "processed": 0,
            "failed": 0,
        }
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "EXPIRED"
        assert stored.failure_code == "AMO_DAY_VALIDITY_EXPIRED"
        assert stored.error_count == passes
        assert all(v == 0 for v in _counts(db_session).values())


# ---------------------------------------------------------------------------
# 6. HTTP surface: queue / list / cancel / next session / fail-closed
# ---------------------------------------------------------------------------
#
# These exercise the real router + auth dependency. The clock is frozen so the
# asserted session date never depends on the wall clock, and no market-data or
# broker call is reachable from any of these endpoints (queueing is pure DB).


@contextmanager
def _frozen_queue_clock():
    """Freeze "now" to QUEUE_NOW for the no-argument call sites."""
    real_resolve = paper_amo.resolve_next_session
    real_utc = paper_amo.utc_naive

    def frozen_utc(value=None):
        return real_utc(QUEUE_NOW if value is None else value)

    def frozen_resolve(now, segment):
        return real_resolve(QUEUE_NOW if now is None else now, segment)

    with patch.object(paper_amo, "utc_naive", frozen_utc), patch.object(
        paper_amo, "resolve_next_session", frozen_resolve
    ):
        yield


def _post_amo(client, session_id, request):
    return client.post(
        "/paper/amo-orders",
        headers=_headers(session_id),
        json=request.model_dump(mode="json"),
    )


class TestHttpApi:
    def test_amo_endpoints_require_login(self, client):
        assert client.get("/paper/amo-orders/next-session").status_code == 401
        assert client.get("/paper/amo-orders").status_code == 401
        assert client.post("/paper/amo-orders", json={}).status_code == 401
        assert client.post("/paper/amo-orders/amo-x/cancel").status_code == 401

    def test_next_session_endpoint_reports_the_scheduled_session(
        self, client, user_id
    ):
        with _frozen_queue_clock():
            resp = client.get(
                "/paper/amo-orders/next-session", headers=_headers(user_id)
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["session_date"] == SESSION_DATE
        assert body["segment"] == INDEX_DERIVATIVES
        assert body["timezone"] == "Asia/Kolkata"
        assert body["covered_years"] == [2026]
        assert body["covers_until"] == "2026-12-31"

    def test_queue_then_list_then_cancel_and_stay_idempotent(
        self, client, user_id, db_session
    ):
        request = _request(_legs(limit_price=200.0))
        with _frozen_queue_clock():
            queued = _post_amo(client, user_id, request)
        assert queued.status_code == 200
        body = queued.json()
        assert body["status"] == "QUEUED"
        assert body["order_type"] == "LIMIT"  # Stage 1: limit-only AMO
        assert body["time_in_force"] == "DAY"
        assert body["session_date"] == SESSION_DATE
        assert body["segment"] == INDEX_DERIVATIVES
        assert body["attempt_count"] == 0 and body["error_count"] == 0
        assert body["execution_id"] is None and body["failure_code"] is None
        assert body["legs"][0]["limit_price"] == 200.0
        # Queued means queued: no order/position/cash/journal row exists yet.
        assert all(v == 0 for v in _counts(db_session).values())
        assert db_session.query(PaperAmoOrder).count() == 1

        listing = client.get("/paper/amo-orders", headers=_headers(user_id))
        assert listing.status_code == 200
        assert listing.json()["count"] == 1
        assert listing.json()["orders"][0]["amo_id"] == body["amo_id"]

        cancel = client.post(
            f"/paper/amo-orders/{body['amo_id']}/cancel", headers=_headers(user_id)
        )
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "CANCELLED"

        # Cancelling an already-cancelled AMO is a no-op, not an error.
        again = client.post(
            f"/paper/amo-orders/{body['amo_id']}/cancel", headers=_headers(user_id)
        )
        assert again.status_code == 200
        assert again.json()["status"] == "CANCELLED"

        scheduled = client.get(
            "/paper/amo-orders?status=queued", headers=_headers(user_id)
        )
        assert scheduled.json()["count"] == 0

    def test_queue_is_idempotent_on_client_order_id(self, client, user_id, db_session):
        request = _request(_legs())
        with _frozen_queue_clock():
            first = _post_amo(client, user_id, request)
            second = _post_amo(client, user_id, request)
        assert first.status_code == 200 and second.status_code == 200
        assert first.json()["amo_id"] == second.json()["amo_id"]
        assert db_session.query(PaperAmoOrder).count() == 1

    def test_queue_rejects_a_reused_key_with_a_materially_different_payload(
        self, client, user_id
    ):
        with _frozen_queue_clock():
            queued = _post_amo(client, user_id, _request(_legs()))
            reused = _post_amo(
                client, user_id, _request(_legs(), starting_capital=100000.0)
            )
        assert queued.status_code == 200
        assert reused.status_code == 409
        assert "AMO_CLIENT_ORDER_ID_REUSED" in reused.json()["detail"]

    def test_list_rejects_an_unknown_status_filter(self, client, user_id):
        resp = client.get("/paper/amo-orders?status=done", headers=_headers(user_id))
        assert resp.status_code == 400
        assert "Unknown AMO status filter" in resp.json()["detail"]
        assert (
            client.get(
                "/paper/amo-orders?status=queued", headers=_headers(user_id)
            ).status_code
            == 200
        )

    def test_queue_rejects_non_limit_and_other_time_in_force(self, client, user_id):
        payload = _request(_legs()).model_dump(mode="json")
        payload["order_type"] = "MARKET"
        assert (
            client.post(
                "/paper/amo-orders", headers=_headers(user_id), json=payload
            ).status_code
            == 422
        )
        payload["order_type"] = "LIMIT"
        payload["time_in_force"] = "GTC"
        assert (
            client.post(
                "/paper/amo-orders", headers=_headers(user_id), json=payload
            ).status_code
            == 422
        )

    def test_caller_validation_errors_are_400_not_409(
        self, client, user_id, db_session
    ):
        """A bad request body is a client error, not a state conflict."""
        bad_date = _request(_legs()).model_dump(mode="json")
        bad_date["legs"][0]["expiration_date"] = "not-a-date"
        with _frozen_queue_clock():
            date_resp = client.post(
                "/paper/amo-orders", headers=_headers(user_id), json=bad_date
            )
        assert date_resp.status_code == 400
        assert date_resp.json()["detail"].startswith("AMO_EXPIRATION_DATE_INVALID")

        off_tick = _request(_legs(limit_price=200.03)).model_dump(mode="json")
        with _frozen_queue_clock():
            tick_resp = client.post(
                "/paper/amo-orders", headers=_headers(user_id), json=off_tick
            )
        assert tick_resp.status_code == 400
        assert tick_resp.json()["detail"].startswith("AMO_LIMIT_PRICE_INVALID_TICK")
        assert db_session.query(PaperAmoOrder).count() == 0

    def test_list_and_cancel_are_ownership_scoped(self, client, user_id, db_session):
        from tests.test_helpers import create_test_identity

        other_session, _ = create_test_identity(db_session, "tok-amo-other")
        with _frozen_queue_clock():
            queued = _post_amo(client, user_id, _request(_legs()))
        amo_id = queued.json()["amo_id"]

        other_list = client.get("/paper/amo-orders", headers=_headers(other_session))
        assert other_list.status_code == 200
        assert other_list.json()["count"] == 0
        other_cancel = client.post(
            f"/paper/amo-orders/{amo_id}/cancel", headers=_headers(other_session)
        )
        assert other_cancel.status_code == 404
        assert other_cancel.json()["detail"].startswith("AMO_NOT_FOUND")
        # Untouched: the owner's order is still queued.
        db_session.expire_all()
        assert db_session.query(PaperAmoOrder).one().status == "QUEUED"

    def test_unknown_amo_cancel_is_404(self, client, user_id):
        resp = client.post(
            "/paper/amo-orders/amo-does-not-exist/cancel", headers=_headers(user_id)
        )
        assert resp.status_code == 404
        assert resp.json()["detail"].startswith("AMO_NOT_FOUND")

    def test_calendar_gap_fails_closed_over_http(self, client, user_id, db_session):
        """Outside calendar coverage: a clear 409, never a guessed session."""
        message = (
            "The static NSE holiday calendar covers 2025-2026 only and cannot "
            "authoritatively resolve the next session for 2027-01-01. Update "
            "the calendar data to schedule this AMO."
        )
        with patch.object(
            paper_amo,
            "resolve_next_session",
            side_effect=AmoCalendarUnavailable(message),
        ):
            for resp in (
                client.get(
                    "/paper/amo-orders/next-session", headers=_headers(user_id)
                ),
                _post_amo(client, user_id, _request(_legs())),
            ):
                assert resp.status_code == 409
                detail = resp.json()["detail"]
                assert detail.startswith(f"{CALENDAR_UNAVAILABLE_CODE}: ")
                assert "2027-01-01" in detail
        assert db_session.query(PaperAmoOrder).count() == 0


# ---------------------------------------------------------------------------
# 7. Regular-order regression (AMO must not disturb the existing path)
# ---------------------------------------------------------------------------


class TestRegularOrderRegression:
    def test_regular_execution_still_fills_while_an_amo_is_queued(self, db_session):
        amo, _ = _queue(db_session, "user-1", _legs())
        assert all(v == 0 for v in _counts(db_session).values())

        regular = ExecutionRequestIn(
            client_order_id="regular-cid-0001", symbol=NIFTY, legs=_legs()
        )
        execution = execute_strategy(
            "user-1",
            regular,
            db_session,
            _prices(_legs()),
            risk_candidate=_genuine_candidate_for(regular),
        )
        assert execution.execution_id
        counts = _counts(db_session)
        assert counts["executions"] == 1
        assert counts["orders"] == 1
        assert counts["positions"] == 1
        # The regular fill created nothing for the AMO, which stays queued.
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, amo.id)
        assert stored.status == "QUEUED"
        assert stored.execution_id is None
        assert stored.attempt_count == 0


# ---------------------------------------------------------------------------
# Fresh fill-time pricing: the chain's strike key must never decide whether a
# valid leg gets priced.
# ---------------------------------------------------------------------------


class TestFreshPriceResolution:
    @staticmethod
    def _adapter(rows):
        return SimpleNamespace(
            get_option_chain=AsyncMock(return_value={"chain": rows})
        )

    async def test_matches_int_and_numeric_string_strikes_to_their_own_legs(self):
        # The canonical mapper passes the broker strike through unchanged, so
        # the same chain can mix "24350" and 24550. Both legs must resolve.
        rows = [
            {"strike": "24350", "call": {"ltp": 125.30}, "put": {"ltp": 60.10}},
            {"strike": 24550, "call": {"ltp": 80.00}, "put": {"ltp": 33.30}},
        ]
        legs = [
            {"expiration_date": EXPIRY, "strike_price": 24350.0, "option_type": "call"},
            {"expiration_date": EXPIRY, "strike_price": "24550", "option_type": "put"},
        ]
        with patch.object(
            paper_amo.gateway, "create", return_value=self._adapter(rows)
        ):
            prices = await paper_amo.resolve_amo_market_prices(
                "readonly-token", NIFTY, legs
            )
        assert prices[(EXPIRY, 24350.0, "call")] == 125.3
        assert prices[(EXPIRY, 24550.0, "put")] == 33.3

    async def test_a_strike_absent_from_the_chain_blocks_instead_of_guessing(self):
        rows = [{"strike": 24550, "call": {"ltp": 80.0}, "put": {"ltp": 33.3}}]
        legs = [
            {"expiration_date": EXPIRY, "strike_price": 24350, "option_type": "call"}
        ]
        with patch.object(
            paper_amo.gateway, "create", return_value=self._adapter(rows)
        ):
            with pytest.raises(PaperExecutionError) as exc:
                await paper_amo.resolve_amo_market_prices("readonly-token", NIFTY, legs)
        assert exc.value.code == "CHAIN_DATA_MISSING"


# ---------------------------------------------------------------------------
# 12. Requeue is fenced on THIS worker's original claim (review 4811091448)
# ---------------------------------------------------------------------------


class TestRequeueClaimOwnership:
    """A worker whose lease lapsed must never release its successor's claim."""

    @pytest.fixture
    def workers(self, tmp_path):
        engine = create_engine(
            f"sqlite:///{tmp_path / 'amo-race.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
        worker_a, worker_b = factory(), factory()
        try:
            yield worker_a, worker_b
        finally:
            worker_a.close()
            worker_b.close()
            engine.dispose()

    def test_stale_worker_requeue_cannot_release_a_reclaimed_lease(self, workers):
        from app.identity import NotificationEvent

        worker_a, worker_b = workers
        row, _ = _queue(worker_a, "user-1", _legs())
        stale = _claim(worker_a)
        assert stale is not None
        original_claim = stale.claim_token
        assert original_claim

        # Worker A stalls past its 120 s lease: recovery requeues the row and
        # worker B claims it with a DIFFERENT token.
        lapsed = SESSION_NOW + timedelta(minutes=10)
        assert paper_amo.recover_stale_claims(worker_b, now=lapsed) == {
            "recovered": 1,
            "expired": 0,
        }
        live = _claim(worker_b, now=lapsed)
        assert live is not None and live.id == row.id
        assert live.claim_token and live.claim_token != original_claim
        live_claim, live_lease = live.claim_token, live.claim_expires_at
        live_code, live_reason = live.failure_code, live.failure_reason
        live_processed_at = live.processed_at
        published = worker_b.query(NotificationEvent).count()

        # Worker A resumes holding ONLY the token it captured at claim time.
        with _fill_seams(credential=None):
            asyncio.run(paper_amo.process_claimed_order(worker_a, stale, now=lapsed))

        worker_b.expire_all()
        stored = worker_b.get(PaperAmoOrder, row.id)
        assert stored.status == "PROCESSING"
        assert stored.claim_token == live_claim
        assert stored.claim_expires_at == live_lease
        assert stored.claimed_at is not None
        # A's requeue wrote nothing: B's recovery diagnostic is not overwritten.
        assert stored.failure_code == live_code
        assert stored.failure_reason == live_reason
        assert stored.error_count == 0
        assert stored.processed_at == live_processed_at
        assert stored.attempt_count == 2
        # ... and it published no transition it did not perform.
        assert worker_b.query(NotificationEvent).count() == published

    def test_requeue_without_a_claim_token_fails_closed(self, workers):
        worker_a, _ = workers
        row, _ = _queue(worker_a, "user-1", _legs())
        claimed = _claim(worker_a)
        original_claim = claimed.claim_token

        paper_amo._requeue(
            worker_a,
            claimed,
            claim=None,
            code="AMO_MARKET_CLOSED",
            reason="must never be written",
            now_utc=paper_amo.utc_naive(SESSION_NOW),
            count_error=True,
        )

        worker_a.expire_all()
        stored = worker_a.get(PaperAmoOrder, row.id)
        assert stored.status == "PROCESSING"
        assert stored.claim_token == original_claim
        assert stored.failure_code is None and stored.failure_reason is None
        assert stored.error_count == 0


# ---------------------------------------------------------------------------
# 13. BrokerError transitions use the post-await clock (reviews 4811091465/72)
# ---------------------------------------------------------------------------


class TestPostAwaitTimestamp:
    """The status call is awaited, so both branches read the clock afterwards."""

    @staticmethod
    def _staged_clock(monkeypatch, *, start):
        events: list = []
        clock = {"now": start}

        def _fake_utc_naive(value=None):
            events.append(("read", value))
            return clock["now"]

        monkeypatch.setattr(paper_amo, "utc_naive", _fake_utc_naive)
        return clock, events

    def test_transient_status_failure_requeues_on_the_post_await_clock(
        self, db_session, monkeypatch
    ):
        from app.brokers.domain.errors import BrokerError, BrokerErrorCode

        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        start = paper_amo.utc_naive(SESSION_NOW)
        advanced = start + timedelta(minutes=4)
        clock, events = self._staged_clock(monkeypatch, start=start)

        async def _slow_status(*args, **kwargs):
            events.append(("status", None))
            clock["now"] = advanced  # time passes during the awaited call
            raise BrokerError(BrokerErrorCode.NETWORK_ERROR, "status timed out")

        with patch.object(
            paper_amo, "_resolve_amo_market_data", return_value=_credential()
        ), patch.object(paper_amo, "get_market_status", new=AsyncMock(side_effect=_slow_status)):
            asyncio.run(paper_amo.process_claimed_order(db_session, claimed, now=None))

        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "QUEUED"
        assert stored.failure_code == "AMO_MARKET_STATUS_UNAVAILABLE"
        assert stored.updated_at == advanced
        assert stored.error_count == 1
        # Production (now=None) reads the clock after the await, not before it.
        assert events == [("read", None), ("status", None), ("read", None)]

    def test_rejected_analytics_token_is_stamped_after_the_await(
        self, db_session, monkeypatch
    ):
        from app.brokers.domain.errors import BrokerError, BrokerErrorCode

        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        start = paper_amo.utc_naive(SESSION_NOW)
        advanced = start + timedelta(minutes=4)
        clock, events = self._staged_clock(monkeypatch, start=start)

        async def _slow_status(*args, **kwargs):
            events.append(("status", None))
            clock["now"] = advanced
            raise BrokerError(BrokerErrorCode.TOKEN_EXPIRED, "rejected")

        credential = _credential(source=ANALYTICS_SOURCE)
        with patch.object(
            paper_amo, "_resolve_amo_market_data", return_value=credential
        ), patch.object(paper_amo, "get_market_status", new=AsyncMock(side_effect=_slow_status)):
            asyncio.run(paper_amo.process_claimed_order(db_session, claimed, now=None))

        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "REJECTED"
        assert stored.failure_code == "AMO_MARKET_DATA_UNAUTHORIZED"
        assert stored.updated_at == advanced
        assert stored.processed_at == advanced
        assert events == [("read", None), ("status", None), ("read", None)]

    def test_pinned_clock_stamps_a_transient_requeue(self, db_session):
        """With an explicit ``now`` the requeue stays deterministic."""
        from app.brokers.domain.errors import BrokerError, BrokerErrorCode

        pinned = paper_amo.utc_naive(SESSION_NOW)
        transient, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with patch.object(
            paper_amo, "_resolve_amo_market_data", return_value=_credential()
        ), patch.object(
            paper_amo,
            "get_market_status",
            new=AsyncMock(
                side_effect=BrokerError(BrokerErrorCode.NETWORK_ERROR, "timed out")
            ),
        ):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, transient.id)
        assert stored.status == "QUEUED" and stored.updated_at == pinned

    def test_pinned_clock_stamps_an_analytics_rejection(self, db_session):
        """With an explicit ``now`` the rejection stays deterministic."""
        from app.brokers.domain.errors import BrokerError, BrokerErrorCode

        pinned = paper_amo.utc_naive(SESSION_NOW)
        rejected, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with patch.object(
            paper_amo,
            "_resolve_amo_market_data",
            return_value=_credential(source=ANALYTICS_SOURCE),
        ), patch.object(
            paper_amo,
            "get_market_status",
            new=AsyncMock(
                side_effect=BrokerError(BrokerErrorCode.TOKEN_EXPIRED, "rejected")
            ),
        ):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, rejected.id)
        assert stored.status == "REJECTED"
        assert stored.updated_at == pinned and stored.processed_at == pinned


# ---------------------------------------------------------------------------
# 14. Broker selection for the read-only market-data credential (4811091447)
# ---------------------------------------------------------------------------


class TestMarketDataAuthorizationSelection:
    def test_non_upstox_default_never_lends_its_token_to_the_upstox_adapter(
        self, db_session
    ):
        """No cross-provider token handoff, even with a non-default Upstox link.

        The default connection belongs to another provider, so the canonical
        resolver's broker guard drops it for UPSTOX instead of handing that
        provider's credential to the Upstox adapter. This also pins the current
        (documented) fallback contract: the resolver does not reach for a
        NON-default Upstox connection, so the AMO simply stays credential-
        pending rather than borrowing anything.
        """
        from app.services.market_data_authorization import resolve_market_data_token

        other_token = "ZERODHA-DEFAULT-TOKEN"
        upstox_token = "UPSTOX-NON-DEFAULT-TOKEN"
        _seed_oauth_connection(
            db_session, "user-1", broker="ZERODHA", token=other_token, is_default=True
        )
        _seed_oauth_connection(
            db_session, "user-1", broker="UPSTOX", token=upstox_token, is_default=False
        )

        # Each token resolves only for its own provider.
        assert (
            resolve_market_data_token(db_session, "user-1", "ZERODHA").token
            == other_token
        )
        # The Upstox request gets NOTHING: neither the other provider's token
        # nor the non-default Upstox connection.
        assert resolve_market_data_token(db_session, "user-1", "UPSTOX") is None
        assert paper_amo._resolve_amo_market_data(db_session, "user-1") is None

        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with patch.object(
            paper_amo.gateway,
            "create",
            side_effect=AssertionError("upstox adapter must not be constructed"),
        ):
            out = asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        assert out.status == "QUEUED"
        assert out.failure_code == "AMO_MARKET_DATA_CREDENTIAL_PENDING"
        assert out.error_count == 0
        assert all(v == 0 for v in _counts(db_session).values())
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        serialized = json.dumps(paper_amo.serialize_amo(stored), default=str)
        for token in (other_token, upstox_token):
            assert token not in serialized
            assert token not in (stored.failure_reason or "")
