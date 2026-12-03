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
import json
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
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
from app.services import paper_amo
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


@pytest.fixture(autouse=True)
def _clear_candidate_resolver():
    paper_amo.set_amo_candidate_resolver(None)
    yield
    paper_amo.set_amo_candidate_resolver(None)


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
        assert CALENDAR_COVERAGE_YEARS == (2025, 2026)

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
        assert info["covered_years"] == [2025, 2026]
        assert info["covers_until"] == "2026-12-31"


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

    def test_missing_credential_rejects_without_mutation(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        claimed = _claim(db_session)
        with _fill_seams(credential=None):
            asyncio.run(
                paper_amo.process_claimed_order(db_session, claimed, now=SESSION_NOW)
            )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "REJECTED"
        assert stored.failure_code == "AMO_MARKET_DATA_CREDENTIAL_REQUIRED"
        assert all(v == 0 for v in _counts(db_session).values())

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

    def test_transient_failures_are_capped_and_end_rejected(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        failure = PaperExecutionError("CHAIN_DATA_MISSING", "no fresh quotes")
        for _ in range(paper_amo.MAX_ERROR_RETRIES + 1):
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
                asyncio.run(
                    paper_amo.process_claimed_order(
                        db_session, claimed, now=SESSION_NOW
                    )
                )
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "REJECTED"
        assert stored.failure_code == "AMO_RETRY_EXHAUSTED"
        assert stored.error_count == paper_amo.MAX_ERROR_RETRIES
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


# ---------------------------------------------------------------------------
# 3d. Successful fill + crash replay + no broker order placement
# ---------------------------------------------------------------------------


def _install_genuine_candidate():
    paper_amo.set_amo_candidate_resolver(
        lambda db, uid, request: _genuine_candidate_for(request)
    )


class TestFill:
    def test_qualifying_amo_fills_atomically_through_the_real_engine(
        self, db_session
    ):
        from app.identity import NotificationEvent

        _install_genuine_candidate()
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
        self, db_session
    ):
        """Crash recovery: the SAME client_order_id replays its execution."""
        _install_genuine_candidate()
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

    def test_no_broker_order_placement_is_ever_touched(self, db_session):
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

        _install_genuine_candidate()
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

    def test_stale_claim_after_session_close_expires(self, db_session):
        row, _ = _queue(db_session, "user-1", _legs())
        _claim(db_session)
        result = paper_amo.recover_stale_claims(db_session, now=SESSION_CLOSED)
        assert result == {"recovered": 0, "expired": 1}
        db_session.expire_all()
        stored = db_session.get(PaperAmoOrder, row.id)
        assert stored.status == "EXPIRED"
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
        assert body["covered_years"] == [2025, 2026]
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
        _install_genuine_candidate()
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
