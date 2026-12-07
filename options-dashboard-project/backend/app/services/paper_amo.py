"""Paper After Market Orders (Issue #160) — durable queue, limits, scheduler.

A paper AMO is an ORDER TIMING, not an order: nothing is executed at request
time. The request writes ONE durable queue row (:class:`PaperAmoOrder`) and
returns. At the next verified ``INDEX_DERIVATIVES`` session the scheduler
claims the row with a conditional UPDATE, reads a FRESH option chain with the
user's existing read-only market-data credential, applies the per-leg LIMIT
conditions, and only then calls the EXISTING authoritative paper execution
engine (``execute_strategy``) with the same ``client_order_id``.

Guarantees this module is responsible for:

- **Nothing before a fill.** No ``PaperOrder``, ``Position``,
  ``PaperTransaction``, journal ``Trade``/``Leg`` or P&L row exists while the
  order is QUEUED; only the AMO queue row does.
- **All-or-none.** The fill is one ``execute_strategy`` call for every leg, so
  a partially-qualifying AMO never creates a partial position.
- **No duplicate fills.** Every cross-process transition is a conditional
  UPDATE on ``status`` (+ ``claim_token`` for leased claims) — a compare-and-
  swap that is portable to SQLite, PostgreSQL and CockroachDB. No
  ``SELECT … FOR UPDATE``. A crash between the engine's commit and the status
  update is recovered by the engine's own replay branch (same
  ``client_order_id`` → original execution, no new writes).
- **Cancelled/expired never fill.** Claim and cancel/expiry both CAS from
  QUEUED, so exactly one of them can win. Immediately before the
  authoritative engine call the row is re-read from the database: only the
  worker whose claim token is still authoritative, inside the DAY validity
  window, may fill. A worker whose lease lapsed, whose claim was recovered or
  whose order was expired by another scheduler pass writes nothing.
- **Fresh data only.** The chain is fetched at fill time from the broker with
  the credential resolver; no after-hours price is ever reused.

KNOWN LIMITATION (documented, not hidden): the option-chain mapper exposes
``ltp`` only — no bid/ask. A paper AMO therefore simulates against the tick-
rounded LTP once the LIMIT condition is satisfied. LTP is NOT a guaranteed
executable quote and this module never describes it as one; when a validated
bid/ask becomes available the mapping should prefer it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.brokers.domain.enums import BROKER_ID_UPSTOX
from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.brokers.gateway import gateway
from app.models import PaperAmoOrder, StrategyExecution
from app.schemas import AmoOrderIn, ExecutionRequestIn
from app.services.amo_calendar import (
    CALENDAR_UNAVAILABLE_CODE,
    AmoCalendarUnavailable,
    calendar_coverage,
    resolve_next_session,
)
from app.services.market_data_authorization import (
    ANALYTICS_SOURCE,
    MarketDataCredential,
    resolve_market_data_token,
)
from app.services.market_status import INDEX_DERIVATIVES, get_market_status
from app.services.notifications import publish
from app.services.paper_execution import (
    DEFAULT_OPTION_TICK_SIZE,
    PaperExecutionError,
    execute_strategy,
    round_option_price,
)

logger = logging.getLogger(__name__)

# ---- Lifecycle --------------------------------------------------------------
QUEUED = "QUEUED"
PROCESSING = "PROCESSING"
FILLED = "FILLED"
REJECTED = "REJECTED"
EXPIRED = "EXPIRED"
CANCELLED = "CANCELLED"

AMO_STATUSES = (QUEUED, PROCESSING, FILLED, REJECTED, EXPIRED, CANCELLED)

# DAY validity is the ONLY terminal bound on a transient failure. A temporary
# chain/quote outage requeues the order and it stays retryable until
# ``expires_at`` (the scheduled session close), which then expires it. There is
# deliberately no attempt cap: Issue #160 promises a transient credential or
# market-data failure is "safely queued/retryable until a clearly defined
# session deadline", and a five-error cap rejected the order hours before that
# deadline. Scheduler load stays bounded because a pass attempts each due order
# at most once (``process_due_orders``'s ``claimed`` set).

# A claim lease longer than a chain fetch, short enough to recover a crashed
# worker well inside one session.
DEFAULT_CLAIM_LEASE_SECONDS = 120
DEFAULT_SCHEDULER_INTERVAL_SECONDS = 60

# Errors that mean "try again later" rather than "this order is invalid".
TRANSIENT_CODES = frozenset({"CHAIN_DATA_MISSING", "EXECUTION_FAILED"})

# No candidate seam: an AMO is filled through the ONE authoritative engine
# exactly like a manual entry, so it must resolve its Day-32 candidate the same
# way that path does. There is no process-global hook a scheduler (or a test)
# could install to hand the engine a candidate, and no candidate is fabricated
# here. See the module-level note in `process_claimed_order`: with no producer
# of a persisted candidate wired into the product flow, the engine fails closed
# with STRATEGY_CANDIDATE_REQUIRED before any write.


# ---- Time helpers (naive UTC, the scheduler's comparison convention) --------


def utc_naive(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_or_none(value) -> str | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except (TypeError, ValueError):
        return None


def new_amo_id() -> str:
    return f"amo_{uuid.uuid4().hex[:24]}"


# ---- Serialization ---------------------------------------------------------


def _serialize_leg(leg: dict) -> dict:
    return {
        "symbol": leg["symbol"],
        "expiration_date": leg["expiration_date"],
        "strike_price": float(leg["strike_price"]),
        "option_type": leg["option_type"],
        "action": leg["action"],
        "quantity": int(leg["quantity"]),
        "lot_size": int(leg["lot_size"]),
        "limit_price": float(leg["limit_price"]),
    }


def order_legs(order: PaperAmoOrder) -> list[dict]:
    return [_serialize_leg(leg) for leg in json.loads(order.request_payload)["legs"]]


def _material_price(value) -> float | None:
    return None if value is None else round(float(value), 6)


def _material_leg(leg: dict) -> tuple:
    """Every persisted leg field, normalized the way the queue row stores it."""
    return (
        str(leg["symbol"]).strip().upper(),
        _iso_or_none(leg["expiration_date"]) or str(leg["expiration_date"]).strip(),
        _material_price(leg["strike_price"]),
        str(leg["option_type"]).strip().upper(),
        str(leg["action"]).strip().lower(),
        int(leg["quantity"]),
        int(leg["lot_size"]),
        _material_price(leg["limit_price"]),
    )


def request_material(request: AmoOrderIn) -> tuple:
    """The material identity of an incoming AMO request.

    A ``client_order_id`` names ONE logical order: a replay with any of these
    fields changed (symbol, strategy, capital, order type, validity, any leg
    field or the leg order) is a DIFFERENT order and must not be answered with
    the previously persisted row.
    """
    return (
        request.symbol.strip().upper(),
        request.strategy_tag or "Custom",
        request.strategy_id,
        _material_price(request.starting_capital),
        request.order_type,
        request.time_in_force,
        tuple(_material_leg(leg.model_dump()) for leg in request.legs),
    )


def stored_material(order: PaperAmoOrder) -> tuple:
    """The material identity of an already-persisted AMO row (same shape)."""
    return (
        str(order.symbol).strip().upper(),
        order.strategy_tag or "Custom",
        order.strategy_id,
        _material_price(order.starting_capital),
        order.order_type,
        order.time_in_force,
        tuple(_material_leg(leg) for leg in order_legs(order)),
    )


def replay_existing_amo(
    order: PaperAmoOrder, request: AmoOrderIn
) -> tuple[PaperAmoOrder, bool]:
    """Idempotent replay of the ONE logical order behind a client_order_id.

    Same key + same material request -> the persisted record, in whatever
    lifecycle state it now is (terminal states included: the caller learns the
    real state instead of a fabricated re-queue). Same key + a materially
    different request -> an explicit conflict, never the old record.
    """
    if stored_material(order) != request_material(request):
        raise PaperExecutionError(
            "AMO_CLIENT_ORDER_ID_REUSED",
            "This client order id already identifies a different paper AMO "
            "(its symbol, strategy, capital, order type, validity or legs "
            "differ). Use a new client order id for the new order.",
        )
    return order, True


def serialize_amo(order: PaperAmoOrder) -> dict:
    return {
        "amo_id": order.amo_id,
        "client_order_id": order.client_order_id,
        "symbol": order.symbol,
        "strategy_tag": order.strategy_tag,
        "status": order.status,
        "order_type": order.order_type,
        "time_in_force": order.time_in_force,
        "segment": order.segment,
        "session_date": order.session_date,
        "scheduled_for": order.scheduled_for,
        "expires_at": order.expires_at,
        "legs": order_legs(order),
        "attempt_count": order.attempt_count,
        "error_count": order.error_count,
        "execution_id": order.execution_id,
        "failure_code": order.failure_code,
        "failure_reason": order.failure_reason,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


# ---- Notifications ---------------------------------------------------------


def _notify(
    db: Session,
    order: PaperAmoOrder,
    *,
    transition: str,
    event_type: str,
    severity: str,
    summary: str,
    details: dict | None = None,
) -> None:
    """Publish ONE lifecycle notification for a COMMITTED transition.

    The dedup key is tied to (amo_id, transition), so a retried scheduler tick
    or a replayed recovery can never double-notify a committed transition.
    """
    payload = {
        "amo_id": order.amo_id,
        "client_order_id": order.client_order_id,
        "symbol": order.symbol,
        "session_date": order.session_date,
        "status": order.status,
        "order_type": order.order_type,
        "time_in_force": order.time_in_force,
        "paper_only": True,
    }
    payload.update(details or {})
    publish(
        db,
        event_type=event_type,
        severity=severity,
        source="paper_amo",
        summary=summary,
        details=payload,
        user_scope=order.user_id,
        correlation_id=order.amo_id,
        dedup_key=f"paper.amo:{order.amo_id}:{transition}",
    )


# ---- Queue-time validation & write ----------------------------------------


def _credential_error_code(exc: BrokerError, source: str | None) -> str:
    if exc.code in BrokerErrorCode.SESSION_CODES and source == ANALYTICS_SOURCE:
        return "AMO_MARKET_DATA_UNAUTHORIZED"
    return "AMO_MARKET_DATA_UNAVAILABLE"


def queue_amo_order(
    db: Session, user_id: str, request: AmoOrderIn, *, now: datetime | None = None
) -> tuple[PaperAmoOrder, bool]:
    """Durably queue a paper AMO. Returns ``(row, duplicated)``.

    Nothing is executed here. The next verified session open is resolved with
    the exchange calendar; dates outside its coverage FAIL CLOSED with
    ``AMO_CALENDAR_UNAVAILABLE`` rather than guessing a trading day.
    """
    now_utc = utc_naive(now)

    existing = db.scalar(
        select(PaperAmoOrder).where(
            PaperAmoOrder.user_id == user_id,
            PaperAmoOrder.client_order_id == request.client_order_id,
        )
    )
    if existing is not None:
        # Drop any cached copy first: another process (the scheduler, or a
        # concurrent submit) may have moved the row on since this session last
        # loaded it, and a replay must report the COMMITTED state — never a
        # stale identity-map snapshot (e.g. still QUEUED when it was cancelled).
        db.expire(existing)
        return replay_existing_amo(existing, request)

    # A client_order_id already used by a regular paper execution is not a
    # valid AMO key: the fill would replay someone else's execution.
    used = db.scalar(
        select(StrategyExecution.id).where(
            StrategyExecution.user_id == user_id,
            StrategyExecution.client_order_id == request.client_order_id,
        )
    )
    if used is not None:
        raise PaperExecutionError(
            "AMO_CLIENT_ORDER_ID_ALREADY_USED",
            "This client order id was already used for a regular paper "
            "execution. Use a new client order id for the AMO.",
        )

    try:
        session = resolve_next_session(now, INDEX_DERIVATIVES)
    except AmoCalendarUnavailable as exc:
        raise PaperExecutionError(CALENDAR_UNAVAILABLE_CODE, exc.message) from exc

    for leg in request.legs:
        expires = _iso_or_none(leg.expiration_date)
        # A date that does not parse is NOT silently skipped: without this
        # rejection an obviously invalid AMO would be queued, then requeued as
        # CHAIN_DATA_MISSING on every tick until its session closed.
        if expires is None:
            raise PaperExecutionError(
                "AMO_EXPIRATION_DATE_INVALID",
                f"Leg {leg.option_type.upper()} {leg.strike_price:g} has an "
                f"expiration date of {leg.expiration_date!r}, which is not a "
                "valid ISO date (YYYY-MM-DD). The AMO was not queued.",
            )
        if expires < session.session_date:
            raise PaperExecutionError(
                "AMO_INSTRUMENT_EXPIRES_BEFORE_SESSION",
                f"Leg {leg.option_type.upper()} {leg.strike_price:g} expires "
                f"{expires}, before the scheduled session "
                f"({session.session_date}). It could never fill at that "
                "session, so the AMO was not queued.",
            )
        # Server-side tick validation: reject an off-tick LIMIT before the
        # queue row (and therefore before any scheduling/fill attempt) exists.
        validate_amo_limit_price(leg, symbol=request.symbol)

    row = PaperAmoOrder(
        user_id=user_id,
        amo_id=new_amo_id(),
        client_order_id=request.client_order_id,
        symbol=request.symbol.upper(),
        strategy_tag=request.strategy_tag or "Custom",
        strategy_id=request.strategy_id,
        starting_capital=request.starting_capital,
        order_type=request.order_type,
        time_in_force=request.time_in_force,
        segment=session.segment,
        status=QUEUED,
        session_date=session.session_date,
        scheduled_for=utc_naive(session.opens_at),
        expires_at=utc_naive(session.closes_at),
        request_payload=json.dumps(
            {"legs": [_serialize_leg(leg.model_dump()) for leg in request.legs]}
        ),
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        # Two concurrent submissions with the same client_order_id can both
        # pass the lookup above. The unique (user_id, client_order_id)
        # constraint is the real arbiter, so replay the existing row instead
        # of turning the documented idempotent endpoint into a 500.
        db.rollback()
        existing = db.scalar(
            select(PaperAmoOrder).where(
                PaperAmoOrder.user_id == user_id,
                PaperAmoOrder.client_order_id == request.client_order_id,
            )
        )
        if existing is not None:
            return replay_existing_amo(existing, request)
        raise

    _notify(
        db,
        row,
        transition=QUEUED,
        event_type="paper.amo.queued",
        severity="info",
        summary=(
            f"Paper AMO queued for {row.symbol} on {row.session_date} "
            f"(StrikeNova simulation only — never sent to Upstox)."
        ),
        details={
            "scheduled_for": row.scheduled_for.isoformat(),
            "limit_prices": [leg.limit_price for leg in request.legs],
        },
    )
    db.commit()
    db.refresh(row)
    return row, False


def list_amo_orders(
    db: Session, user_id: str, *, status: str | None = None, limit: int = 100
) -> list[PaperAmoOrder]:
    """The caller's OWN AMO queue records, newest first (ownership-scoped)."""
    query = select(PaperAmoOrder).where(PaperAmoOrder.user_id == user_id)
    if status:
        query = query.where(PaperAmoOrder.status == status.upper())
    rows = db.scalars(query.order_by(PaperAmoOrder.id.desc()).limit(limit)).all()
    return list(rows)


def get_amo_order(db: Session, user_id: str, amo_id: str) -> PaperAmoOrder | None:
    return db.scalar(
        select(PaperAmoOrder).where(
            PaperAmoOrder.user_id == user_id,
            PaperAmoOrder.amo_id == amo_id,
        )
    )


def next_session_info(now: datetime | None = None) -> dict:
    try:
        session = resolve_next_session(now, INDEX_DERIVATIVES)
    except AmoCalendarUnavailable as exc:
        raise PaperExecutionError(CALENDAR_UNAVAILABLE_CODE, exc.message) from exc
    coverage = calendar_coverage()
    return {
        "session_date": session.session_date,
        "segment": session.segment,
        "opens_at": utc_naive(session.opens_at),
        "closes_at": utc_naive(session.closes_at),
        "timezone": "Asia/Kolkata",
        "covered_years": coverage["covered_years"],
        "covers_until": coverage["covers_until"],
    }


def cancel_amo_order(
    db: Session, user_id: str, amo_id: str, *, now: datetime | None = None
) -> PaperAmoOrder:
    """Cancel a QUEUED AMO (race-safe, ownership-scoped, idempotent).

    Only a QUEUED order can be cancelled: a conditional UPDATE is the same
    compare-and-swap the scheduler claims with, so a cancellation and a claim
    can never both succeed — a cancelled order can never fill. An order the
    scheduler is already PROCESSING cannot be cancelled (the caller is told),
    because the fill decision is in flight.
    """
    now_utc = utc_naive(now)
    row = get_amo_order(db, user_id, amo_id)
    if row is None:
        raise PaperExecutionError("AMO_NOT_FOUND", "AMO order not found.")
    if row.status == CANCELLED:
        return row
    if row.status != QUEUED:
        raise PaperExecutionError(
            "AMO_NOT_CANCELLABLE",
            f"AMO is {row.status} and can no longer be cancelled. "
            + (
                "It is being processed for a simulated fill right now."
                if row.status == PROCESSING
                else "Only queued AMO orders can be cancelled."
            ),
        )

    result = db.execute(
        update(PaperAmoOrder)
        .where(
            PaperAmoOrder.id == row.id,
            PaperAmoOrder.user_id == user_id,
            PaperAmoOrder.status == QUEUED,
        )
        .values(
            status=CANCELLED,
            claim_token=None,
            claimed_at=None,
            claim_expires_at=None,
            processed_at=now_utc,
            failure_code="AMO_CANCELLED_BY_USER",
            failure_reason="Cancelled by the user before the scheduled session.",
            updated_at=now_utc,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise PaperExecutionError(
            "AMO_ALREADY_PROCESSING",
            "The AMO was claimed for processing at the scheduled session and "
            "can no longer be cancelled. Refresh to see its final state.",
        )
    db.refresh(row)
    _notify(
        db,
        row,
        transition=CANCELLED,
        event_type="paper.amo.cancelled",
        severity="warning",
        summary=(
            f"Paper AMO cancelled for {row.symbol} "
            f"(session {row.session_date}). No simulated fill will occur."
        ),
    )
    db.commit()
    db.refresh(row)
    return row


# ---- Fill-time market data -------------------------------------------------


@dataclass(frozen=True)
class _LegView:
    """The subset of a leg the price resolver reads."""

    expiration_date: str
    strike_price: float
    option_type: str


async def resolve_amo_market_prices(
    access_token: str, symbol: str, legs: list[dict], *, source: str | None = None
) -> dict:
    """Fresh, fill-time price for every leg from the broker's option chain.

    Same Phase-2.1 rules as the regular paper path: each expiry's chain is
    fetched ONCE at fill time, every leg maps to its OWN strike/side, a
    missing chain/strike/quote blocks the whole AMO (no fallback pricing, no
    stale client value), and the fill price is tick-rounded.

    LIMITATION (explicit): the chain mapper exposes only ``ltp`` today, so
    this is the latest traded price — not a validated ask/bid quote. The
    simulation treats it as the executable price once the LIMIT condition is
    met; it is never described to the user as a guaranteed quote.
    """
    symbol = symbol.upper()
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access_token)
    by_expiry: dict[str, list[_LegView]] = {}
    for leg in legs:
        view = _LegView(
            expiration_date=leg["expiration_date"],
            strike_price=float(leg["strike_price"]),
            option_type=leg["option_type"],
        )
        by_expiry.setdefault(view.expiration_date, []).append(view)

    prices: dict[tuple, float] = {}
    try:
        for expiry, views in by_expiry.items():
            chain = (await adapter.get_option_chain(symbol, expiry))["chain"]
            # The canonical mapper passes the broker's strike through unchanged,
            # so it may arrive as int, float or a numeric string. Key the lookup
            # numerically and compare numerically: a string key would silently
            # miss a valid strike and block the AMO as CHAIN_DATA_MISSING.
            by_strike: dict[float, dict] = {}
            for row in chain:
                try:
                    by_strike[float(row["strike"])] = row
                except (KeyError, TypeError, ValueError):
                    continue  # unusable strike row; its legs stay priceless
            for view in views:
                row = by_strike.get(view.strike_price)
                side = row.get(view.option_type) if row else None
                ltp = side.get("ltp") if side else None
                if ltp is None or ltp <= 0:
                    raise PaperExecutionError(
                        "CHAIN_DATA_MISSING",
                        f"Fresh market data is unavailable for {symbol} "
                        f"{view.strike_price:g} {view.option_type.upper()} "
                        f"({expiry}). The paper AMO was not filled.",
                    )
                prices[(expiry, view.strike_price, view.option_type)] = round_option_price(
                    ltp
                )
    except BrokerError as exc:
        raise PaperExecutionError(
            _credential_error_code(exc, source),
            f"Could not load fresh market data for {symbol} at the scheduled "
            f"session: {exc.message}",
        ) from exc
    return prices


def check_limit_conditions(
    legs: list[dict], prices: dict, *, symbol: str = ""
) -> tuple[bool, str | None]:
    """Per-leg LIMIT conditions for the whole (all-or-none) AMO.

    BUY fills only at or below its limit, SELL only at or above it. Every leg
    must qualify; the caller requeues the whole order otherwise, so a
    partially-qualifying AMO never creates a partial position.
    """
    for leg in legs:
        key = (
            leg["expiration_date"],
            float(leg["strike_price"]),
            leg["option_type"],
        )
        price = prices.get(key)
        limit = float(leg["limit_price"])
        label = (
            f"{leg['action'].upper()} {symbol} {float(leg['strike_price']):g} "
            f"{leg['option_type'].upper()}"
        )
        if price is None:
            return False, f"No executable price is available for {label}."
        if leg["action"] == "buy" and price > limit:
            return False, (
                f"{label} is offered at {price:g} (tick-rounded LTP), above "
                f"your limit of {limit:g}."
            )
        if leg["action"] == "sell" and price < limit:
            return False, (
                f"{label} is bid at {price:g} (tick-rounded LTP), below your "
                f"limit of {limit:g}."
            )
    return True, None


def validate_amo_limit_price(leg, *, symbol: str = "") -> None:
    """Reject a LIMIT price that is not a valid option tick multiple.

    Enforced server-side at queue time using the repository's own option tick
    increment (``DEFAULT_OPTION_TICK_SIZE`` — the same tick the authoritative
    engine tick-rounds fills with). An off-tick limit is not a price the
    simulation could ever quote, so it is refused BEFORE the queue row exists.

    A pure validator: an on-tick price is stored exactly as submitted, so
    there is no normalised value to return and nothing for a caller to
    discard.
    """
    price = float(leg.limit_price)
    aligned = round_option_price(price, DEFAULT_OPTION_TICK_SIZE)
    if aligned is None or abs(aligned - price) > 1e-9:
        label = (
            f"{leg.action.upper()} {symbol} {float(leg.strike_price):g} "
            f"{leg.option_type.upper()}"
        )
        raise PaperExecutionError(
            "AMO_LIMIT_PRICE_INVALID_TICK",
            f"{label} has a LIMIT price of {price:g}, which is not a multiple "
            f"of the {DEFAULT_OPTION_TICK_SIZE:g} option tick. Use a valid tick "
            "price.",
        )


def _resolve_amo_market_data(
    db: Session, user_id: str
) -> MarketDataCredential | None:
    """The user's existing READ-ONLY Upstox market-data credential.

    One canonical resolver only: ``resolve_market_data_token`` scoped to
    Upstox (Analytics Token first, then that same broker's stored OAuth
    authorization). Returning a token that was authorized for a DIFFERENT
    broker would hand the Upstox adapter another provider's credential — the
    resolver's own broker check is the single authority here, so this module
    adds no default-connection fallback of its own. No platform/browser
    session is involved, so an AMO queued before logout can still read market
    data at its session.
    """
    return resolve_market_data_token(db, user_id, BROKER_ID_UPSTOX.value)


# ---- Durable state transitions (portable compare-and-swap) -----------------


def _transition(
    db: Session,
    order_id: int,
    *,
    from_status: str,
    to_status: str,
    claim_token: str | None,
    now_utc: datetime,
    failure_code: str | None = None,
    failure_reason: str | None = None,
    execution_id: str | None = None,
) -> bool:
    """Atomic CAS transition. Returns True only for the single winner.

    No ``SELECT … FOR UPDATE``: the WHERE clause carries the expected state,
    so SQLite, PostgreSQL and CockroachDB all serialize the winner through the
    row's own write conflict. ``rowcount != 1`` means another worker (or a
    restart recovery) already moved the row — the caller must do nothing.
    """
    values = {
        "status": to_status,
        "processed_at": now_utc,
        "updated_at": now_utc,
        "failure_code": failure_code,
        "failure_reason": failure_reason,
    }
    if execution_id is not None:
        values["execution_id"] = execution_id
    # Every transition OUT of a lease releases it; other transitions have
    # no claim to release. (There is no caller-supplied override.)
    if from_status == PROCESSING:
        values["claim_token"] = None
        values["claim_expires_at"] = None
        values["claimed_at"] = None
    where = [
        PaperAmoOrder.id == order_id,
        PaperAmoOrder.status == from_status,
    ]
    if claim_token is not None:
        where.append(PaperAmoOrder.claim_token == claim_token)
    result = db.execute(update(PaperAmoOrder).where(*where).values(**values))
    return result.rowcount == 1


def expire_due_orders(
    db: Session, *, now: datetime | None = None, limit: int = 200
) -> list[str]:
    """DAY validity: a queued AMO that reached session close EXPIRES.

    Cancelled/expired orders never fill, and expiry is a CAS from QUEUED, so
    it cannot race a claim into a fill.
    """
    now_utc = utc_naive(now)
    rows = db.scalars(
        select(PaperAmoOrder)
        .where(PaperAmoOrder.status == QUEUED, PaperAmoOrder.expires_at <= now_utc)
        .order_by(PaperAmoOrder.id)
        .limit(limit)
    ).all()
    expired: list[str] = []
    for row in rows:
        if not _transition(
            db,
            row.id,
            from_status=QUEUED,
            to_status=EXPIRED,
            claim_token=None,
            now_utc=now_utc,
            failure_code="AMO_DAY_VALIDITY_EXPIRED",
            failure_reason=(
                "DAY validity ended at the scheduled session close without a "
                "qualifying fill."
            ),
        ):
            continue
        db.refresh(row)
        expired.append(row.amo_id)
        _notify(
            db,
            row,
            transition=EXPIRED,
            event_type="paper.amo.expired",
            severity="warning",
            summary=(
                f"Paper AMO expired for {row.symbol}: DAY validity ended at the "
                f"{row.session_date} session close without a qualifying fill."
            ),
        )
    if expired:
        db.commit()
    return expired


def recover_stale_claims(
    db: Session,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> dict:
    """Recover claims held by a crashed/restarted worker.

    A PROCESSING row whose lease lapsed (or whose timestamps are missing) is
    either expired (its session already closed) or returned to QUEUED so any
    live instance can claim it again. The CAS on ``claim_token`` guarantees a
    worker that is merely slow — not dead — cannot be double-processed
    silently: only one of the two transition attempts wins.
    """
    now_utc = utc_naive(now)
    rows = db.scalars(
        select(PaperAmoOrder)
        .where(
            PaperAmoOrder.status == PROCESSING,
            (PaperAmoOrder.claim_expires_at.is_(None))
            | (PaperAmoOrder.claim_expires_at <= now_utc),
        )
        .order_by(PaperAmoOrder.id)
        .limit(limit)
    ).all()
    summary = {"recovered": 0, "expired": 0}
    for row in rows:
        token = row.claim_token
        if row.expires_at <= now_utc:
            if _transition(
                db,
                row.id,
                from_status=PROCESSING,
                to_status=EXPIRED,
                claim_token=token,
                now_utc=now_utc,
                failure_code="AMO_DAY_VALIDITY_EXPIRED",
                failure_reason="Session closed while the claim was being recovered.",
            ):
                db.refresh(row)
                summary["expired"] += 1
                _notify(
                    db,
                    row,
                    transition=EXPIRED,
                    event_type="paper.amo.expired",
                    severity="warning",
                    summary=(
                        f"Paper AMO expired for {row.symbol}: the scheduled "
                        f"session ({row.session_date}) closed before it filled."
                    ),
                )
            continue
        if _transition(
            db,
            row.id,
            from_status=PROCESSING,
            to_status=QUEUED,
            claim_token=token,
            now_utc=now_utc,
            failure_code="AMO_CLAIM_RECOVERED",
            failure_reason="Recovered a stale processing claim; requeued.",
        ):
            db.refresh(row)
            summary["recovered"] += 1
            # Identity of THIS recovery event. The CAS above consumed exactly
            # one claim lease, so its token is unique per claim; a recovery
            # never increments ``attempt_count``, so keying the notification on
            # the attempt would collide for two genuinely different recoveries
            # inside the notification dedup window. A timestamp would instead
            # make a replayed recovery notify twice, so the claim token (stable
            # for this recovery, unusable by any other) is the dedup identity.
            recovery_key = token or f"attempt:{row.attempt_count}"
            _notify(
                db,
                row,
                transition=f"REQUEUED:{recovery_key}",
                event_type="paper.amo.requeued",
                severity="info",
                summary=(
                    f"Paper AMO for {row.symbol} was requeued after an "
                    "interrupted processing attempt; it stays queued for its "
                    f"{row.session_date} session."
                ),
            )
    if summary["recovered"] or summary["expired"]:
        db.commit()
    return summary


def claim_next_due_order(
    db: Session,
    *,
    now: datetime | None = None,
    lease_seconds: int = DEFAULT_CLAIM_LEASE_SECONDS,
    limit: int = 20,
    exclude: set[int] | None = None,
) -> PaperAmoOrder | None:
    """Claim exactly ONE due order with an atomic conditional UPDATE.

    Two backend instances running this at the same instant produce one
    ``rowcount == 1`` winner and one ``rowcount == 0`` loser; the loser moves
    to the next candidate, so an order is never processed twice.

    ``exclude`` drops those row ids from the candidate query. One scheduler
    pass uses it to guarantee each order is attempted at most once per pass: a
    requeued row becomes QUEUED again with its ``scheduled_for`` unchanged, so
    without the exclusion the very next iteration could reclaim it.
    """
    now_utc = utc_naive(now)
    excluded = tuple(exclude or ())
    due = select(PaperAmoOrder.id).where(
        PaperAmoOrder.status == QUEUED,
        PaperAmoOrder.scheduled_for <= now_utc,
        PaperAmoOrder.expires_at > now_utc,
    )
    if excluded:
        due = due.where(PaperAmoOrder.id.notin_(excluded))
    candidates = db.scalars(
        # Widened by the exclusion size so a client that asks for N candidates
        # still looks past the rows already attempted in this pass.
        due.order_by(PaperAmoOrder.scheduled_for, PaperAmoOrder.id).limit(
            limit + len(excluded)
        )
    ).all()
    for order_id in candidates:
        token = uuid.uuid4().hex
        result = db.execute(
            update(PaperAmoOrder)
            .where(
                PaperAmoOrder.id == order_id,
                PaperAmoOrder.status == QUEUED,
                PaperAmoOrder.scheduled_for <= now_utc,
                PaperAmoOrder.expires_at > now_utc,
            )
            .values(
                status=PROCESSING,
                claim_token=token,
                claimed_at=now_utc,
                claim_expires_at=now_utc + timedelta(seconds=lease_seconds),
                attempt_count=PaperAmoOrder.attempt_count + 1,
                updated_at=now_utc,
            )
        )
        if result.rowcount != 1:
            db.rollback()
            continue
        row = db.get(PaperAmoOrder, order_id)
        if row is None:  # pragma: no cover - row cannot vanish mid-claim
            db.rollback()
            continue
        _notify(
            db,
            row,
            transition=f"PROCESSING:{row.attempt_count}",
            event_type="paper.amo.processing",
            severity="info",
            summary=(
                f"Paper AMO for {row.symbol} is being checked against fresh "
                f"market data for the {row.session_date} session."
            ),
        )
        db.commit()
        db.refresh(row)
        return row
    return None


def _requeue(
    db: Session,
    order: PaperAmoOrder,
    *,
    claim: str | None,
    code: str,
    reason: str,
    now_utc: datetime,
    count_error: bool,
) -> None:
    """Return a leased claim to QUEUED without losing the queue slot.

    A condition that may still become true inside the session (market not open
    yet, LIMIT not met) is retried WITHOUT spending the error count; a real
    upstream failure spends it purely as a diagnostic. Neither kind of requeue
    is terminal: DAY validity is the only bound, so a transient outage stays
    retryable until the scheduled session close, which expires the order.

    ``claim`` is THIS worker's original lease token, captured when the row was
    claimed and never re-read: a lapsed claim may already have been recovered
    and re-claimed by another worker, and the CAS below must lose to that newer
    owner instead of releasing its live claim.
    """
    if not claim:
        # Fail closed: without a recorded lease token this worker cannot prove
        # it owns the row, so it must not write to it at all.
        logger.warning(
            "Paper AMO %s requeue has no claim token; leaving the row untouched",
            order.amo_id,
        )
        db.rollback()
        return
    order_id = order.id
    amo_id = order.amo_id
    # Drop cached state first: another worker may have requeued, expired,
    # cancelled or re-claimed this row since this Session last read it. The CAS
    # below re-checks that state in the WHERE clause, so no cached value (and
    # in particular no freshly read claim token) is trusted as ownership.
    db.expire_all()
    result = db.execute(
        update(PaperAmoOrder)
        .where(
            PaperAmoOrder.id == order_id,
            PaperAmoOrder.status == PROCESSING,
            PaperAmoOrder.claim_token == claim,
        )
        .values(
            status=QUEUED,
            claim_token=None,
            claim_expires_at=None,
            claimed_at=None,
            failure_code=code,
            failure_reason=reason[:255],
            error_count=PaperAmoOrder.error_count + (1 if count_error else 0),
            updated_at=now_utc,
        )
    )
    if result.rowcount == 1:
        db.commit()
    else:  # lost the claim between the read and this CAS; nothing to requeue
        logger.warning(
            "Paper AMO %s lost its claim while requeuing (status/claim CAS "
            "matched no row); leaving it to the current owner",
            amo_id,
        )
        db.rollback()


def _revalidate_fill_authority(
    db: Session, order: PaperAmoOrder, *, claim: str, now_utc: datetime
) -> str:
    """Re-read the queue row at the authoritative-fill boundary.

    Returns ``"ok"`` only when this worker still owns a live claim:

    - ``"lost"`` — the row is gone, no longer PROCESSING, was reclaimed by
      another scheduler pass (different ``claim_token``) or cancelled, or this
      worker's own lease lapsed (recovery owns it now). Nothing may be written.
    - ``"expired"`` — the claim is still ours but DAY validity ended; the
      caller expires the row through the same claim-token CAS, so a reclaimed
      row is never trampled.

    ``expire_all`` forces the read to come from the database instead of the
    identity map, so a pending state change made by another process (or by a
    recovery pass) is actually observed before any paper accounting happens.
    """
    db.expire_all()
    fresh = db.get(PaperAmoOrder, order.id)
    if fresh is None:
        return "lost"
    if fresh.status != PROCESSING or fresh.claim_token != claim:
        return "lost"
    if fresh.expires_at <= now_utc:
        return "expired"
    lease = fresh.claim_expires_at
    if lease is None or lease <= now_utc:
        return "lost"
    return "ok"


def _finalize(
    db: Session,
    *,
    order: PaperAmoOrder,
    claim: str | None,
    status: str,
    code: str | None,
    reason: str | None,
    now_utc: datetime,
    event_type: str,
    severity: str,
    summary: str,
    execution_id: str | None = None,
) -> bool:
    """CAS a leased order into a TERMINAL state and notify once."""
    if not _transition(
        db,
        order.id,
        from_status=PROCESSING,
        to_status=status,
        claim_token=claim,
        now_utc=now_utc,
        failure_code=code,
        failure_reason=(reason[:255] if reason else None),
        execution_id=execution_id,
    ):
        db.rollback()
        return False
    fresh = db.get(PaperAmoOrder, order.id)
    if fresh is not None:
        _notify(
            db,
            fresh,
            transition=status,
            event_type=event_type,
            severity=severity,
            summary=summary,
            details={"execution_id": fresh.execution_id, "failure_code": code},
        )
    db.commit()
    return True


async def process_claimed_order(
    db: Session, order: PaperAmoOrder, *, now: datetime | None = None
) -> PaperAmoOrder:
    """Simulate ONE claimed AMO at its verified session.

    Order of checks is deliberate: the DAY deadline is re-checked, then a
    fresh read-only credential, live market status, fresh chain prices, the
    per-leg LIMIT conditions, and only then the authoritative engine (which
    revalidates quantity/candidate/risk/instrument before any write). Any
    failure before the fill leaves ZERO order/position/cash/journal rows.
    """
    now_utc = utc_naive(now)
    claim = order.claim_token
    if order.status != PROCESSING or claim is None:  # pragma: no cover - defensive
        return order

    if order.expires_at <= now_utc:
        _finalize(
            db,
            order=order,
            claim=claim,
            status=EXPIRED,
            code="AMO_DAY_VALIDITY_EXPIRED",
            reason="DAY validity ended before the order could be processed.",
            now_utc=now_utc,
            event_type="paper.amo.expired",
            severity="warning",
            summary=(
                f"Paper AMO expired for {order.symbol}: DAY validity ended at "
                f"the {order.session_date} session close."
            ),
        )
        return db.get(PaperAmoOrder, order.id)

    credential = _resolve_amo_market_data(db, order.user_id)
    if credential is None:
        # "Not connected yet" is NOT an upstream failure: the order stays
        # QUEUED (retryable) until its DAY expiry and the transient-error
        # budget is untouched, so a credential connected later in the session
        # can still fill it. A credential that EXISTS but is rejected by
        # Upstox stays terminal (AMO_MARKET_DATA_UNAUTHORIZED below).
        _requeue(
            db,
            order,
            claim=claim,
            code="AMO_MARKET_DATA_CREDENTIAL_PENDING",
            reason=(
                "No read-only Upstox market-data credential is available yet; "
                "the AMO stays queued until its DAY expiry."
            ),
            now_utc=now_utc,
            count_error=False,
        )
        return db.get(PaperAmoOrder, order.id)

    analytics = credential.source == ANALYTICS_SOURCE
    try:
        market = await get_market_status(
            credential.token, surface_auth_rejection=analytics
        )
    except BrokerError as exc:
        # The awaited status call above can take seconds, so neither branch may
        # be stamped with the pre-await clock: read it once, here, before either
        # transition. Production (``now is None``) reads the wall clock now;
        # tests pin ``now`` so both branches stay deterministic.
        now_utc = utc_naive(now)
        if exc.code in BrokerErrorCode.SESSION_CODES and analytics:
            _finalize(
                db,
                order=order,
                claim=claim,
                status=REJECTED,
                code="AMO_MARKET_DATA_UNAUTHORIZED",
                reason=(
                    "Upstox rejected the saved Analytics Token at the scheduled "
                    "session (revoked, expired or not authorized for this "
                    "data). Save a new Analytics Token and queue the AMO again."
                ),
                now_utc=now_utc,
                event_type="paper.amo.rejected",
                severity="error",
                summary=(
                    f"Paper AMO rejected for {order.symbol}: Upstox rejected "
                    "the saved Analytics Token."
                ),
            )
            return db.get(PaperAmoOrder, order.id)
        _requeue(
            db,
            order,
            claim=claim,
            code="AMO_MARKET_STATUS_UNAVAILABLE",
            reason=f"Market status could not be verified: {exc.message}",
            now_utc=now_utc,
            count_error=True,
        )
        return db.get(PaperAmoOrder, order.id)

    # The awaited market-status check above can take seconds, so it must not
    # stamp the transitions below: re-read the clock after every await and
    # elsewhere use the value read closest to the write. ``utc_naive(None)``
    # reads the wall clock in production; tests pin ``now`` so this stays
    # deterministic.
    now_utc = utc_naive(now)

    if not market.open:
        _requeue(
            db,
            order,
            claim=claim,
            code="AMO_MARKET_CLOSED",
            reason=(
                f"The {order.session_date} session is not open yet "
                f"({market.message}); the AMO stays queued for it."
            ),
            now_utc=now_utc,
            count_error=False,
        )
        return db.get(PaperAmoOrder, order.id)

    legs = order_legs(order)
    try:
        prices = await resolve_amo_market_prices(
            credential.token, order.symbol, legs, source=credential.source
        )
    except PaperExecutionError as exc:
        # Same post-await rule: the chain fetch just returned (or failed).
        now_utc = utc_naive(now)
        # ``_credential_error_code`` yields AMO_MARKET_DATA_UNAUTHORIZED only
        # for an Analytics-Token rejection (terminal, matching the
        # get_market_status rule above) and AMO_MARKET_DATA_UNAVAILABLE for an
        # OAuth/token failure (retryable), so this branch is the same rule
        # expressed for the chain fetch, not a second policy.
        if exc.code in TRANSIENT_CODES or exc.code == "AMO_MARKET_DATA_UNAVAILABLE":
            _requeue(
                db,
                order,
                claim=claim,
                code=exc.code,
                reason=exc.message,
                now_utc=now_utc,
                count_error=True,
            )
        else:
            _finalize(
                db,
                order=order,
                claim=claim,
                status=REJECTED,
                code=exc.code,
                reason=exc.message,
                now_utc=now_utc,
                event_type="paper.amo.rejected",
                severity="error",
                summary=(
                    f"Paper AMO rejected for {order.symbol}: {exc.message}"
                ),
            )
        return db.get(PaperAmoOrder, order.id)

    now_utc = utc_naive(now)
    qualifies, why = check_limit_conditions(legs, prices, symbol=order.symbol)
    if not qualifies:
        _requeue(
            db,
            order,
            claim=claim,
            code="AMO_LIMIT_NOT_MET",
            reason=why or "Limit condition not met.",
            now_utc=now_utc,
            count_error=False,
        )
        return db.get(PaperAmoOrder, order.id)

    # Fill boundary revalidation (Issue #160 remediation): a delayed market-data
    # request can cross the session close, and a lapsed lease can let another
    # scheduler pass recover/expire this row while this worker is still running.
    # Re-read the CLOCK and the ROW now: only the worker holding the
    # still-authoritative claim, inside DAY validity, may call the authoritative
    # engine. Every other outcome returns without writing any paper row.
    # ``utc_naive(None)`` (the production scheduler path: ``now`` is not
    # pinned) reads the wall clock HERE, after the market-status and chain
    # awaits; tests pass a pinned ``now`` so this stays deterministic.
    fill_now_utc = utc_naive(now)
    authority = _revalidate_fill_authority(
        db, order, claim=claim, now_utc=fill_now_utc
    )
    if authority == "expired":
        _finalize(
            db,
            order=order,
            claim=claim,
            status=EXPIRED,
            code="AMO_DAY_VALIDITY_EXPIRED",
            reason="DAY validity ended while the order was being processed.",
            now_utc=fill_now_utc,
            event_type="paper.amo.expired",
            severity="warning",
            summary=(
                f"Paper AMO expired for {order.symbol}: DAY validity ended at "
                f"the {order.session_date} session close."
            ),
        )
        return db.get(PaperAmoOrder, order.id)
    if authority != "ok":
        return db.get(PaperAmoOrder, order.id)

    request = ExecutionRequestIn(
        client_order_id=order.client_order_id,
        symbol=order.symbol,
        strategy_tag=order.strategy_tag,
        strategy_id=order.strategy_id,
        starting_capital=order.starting_capital,
        legs=legs,
    )
    try:
        # The ONE authoritative entry path, with no candidate injection: it
        # replays an existing client_order_id (crash recovery) instead of
        # executing twice, and revalidates quantity/candidate/risk/instrument/
        # expiry here. It resolves the Day-32 candidate from the product's own
        # flow — a scheduler cannot supply or fabricate one.
        #
        # LIMIT semantics (explicit): the checks above decide ELIGIBILITY; the
        # engine fills at the tick-rounded LTP it is given (``prices``), not at
        # ``limit_price`` — the chain mapper exposes LTP only. A BUY therefore
        # fills at or below its limit and a SELL at or above it, which is what
        # the queue-time and fill-time limit checks guarantee.
        result = execute_strategy(order.user_id, request, db, prices)
    except PaperExecutionError as exc:
        now_utc = utc_naive(now)
        if exc.code in TRANSIENT_CODES:
            _requeue(
                db,
                order,
                claim=claim,
                code=exc.code,
                reason=exc.message,
                now_utc=now_utc,
                count_error=True,
            )
        else:
            _finalize(
                db,
                order=order,
                claim=claim,
                status=REJECTED,
                code=exc.code,
                reason=exc.message,
                now_utc=now_utc,
                event_type="paper.amo.rejected",
                severity="error",
                summary=(
                    f"Paper AMO rejected for {order.symbol}: {exc.message}"
                ),
            )
        return db.get(PaperAmoOrder, order.id)
    except Exception as exc:  # pragma: no cover - unexpected engine failure
        logger.exception("Paper AMO execution failed for %s", order.amo_id)
        db.rollback()
        now_utc = utc_naive(now)
        _requeue(
            db,
            order,
            claim=claim,
            code="AMO_EXECUTION_FAILED",
            reason=f"Unexpected execution failure: {type(exc).__name__}",
            now_utc=now_utc,
            count_error=True,
        )
        return db.get(PaperAmoOrder, order.id)

    # The fill is stamped at COMPLETION: the engine call above is synchronous
    # but not instantaneous, so re-read the clock rather than reuse the entry
    # value.
    now_utc = utc_naive(now)
    _finalize(
        db,
        order=order,
        claim=claim,
        status=FILLED,
        code=None,
        reason=None,
        now_utc=now_utc,
        event_type="paper.amo.filled",
        severity="info",
        summary=(
            f"Paper AMO filled for {order.symbol} in the StrikeNova simulation "
            f"at the {order.session_date} session (limits met)."
        ),
        execution_id=result.execution_id,
    )
    return db.get(PaperAmoOrder, order.id)


async def process_due_orders(
    *, limit: int = 10, now: datetime | None = None, lease_seconds: int | None = None
) -> dict:
    """One scheduler pass: recover, expire, then claim+process due orders.

    Each step opens its OWN short-lived session, so a crash in one order never
    poisons the rest of the pass and every claim is committed (durable) before
    any work starts.
    """
    from app.db import SessionLocal

    if lease_seconds is None:
        from app.config import settings

        lease_seconds = int(
            getattr(settings, "PAPER_AMO_CLAIM_LEASE_SECONDS", DEFAULT_CLAIM_LEASE_SECONDS)
        )
    summary = {"recovered": 0, "expired": 0, "processed": 0, "failed": 0}

    def _sweep() -> dict:
        """Sync expiry/recovery sweep; runs off the event loop."""
        sweep_db = SessionLocal()
        out = {"recovered": 0, "expired": 0}
        try:
            out["expired"] = len(expire_due_orders(sweep_db, now=now))
            recovery = recover_stale_claims(sweep_db, now=now)
            out["recovered"] = recovery["recovered"]
            out["expired"] += recovery["expired"]
        finally:
            sweep_db.close()
        return out

    # This pass shares the FastAPI event loop with request handling, so the
    # synchronous SQLAlchemy sweep runs in a worker thread rather than blocking
    # it. (The network calls in process_claimed_order are already awaited.)
    sweep = await asyncio.to_thread(_sweep)
    summary["recovered"] = sweep["recovered"]
    summary["expired"] = sweep["expired"]

    claimed: set[int] = set()
    for _ in range(limit):
        # Yield between claimed orders so a burst of due AMOs cannot starve the
        # rest of the loop's coroutines. (Yielding alone does NOT prevent a
        # requeued row being picked again — ``claimed`` does.)
        await asyncio.sleep(0)
        db = SessionLocal()
        try:
            order = claim_next_due_order(
                db, now=now, lease_seconds=lease_seconds, exclude=claimed
            )
            if order is None:
                break
            # One attempt per order per pass. A not-yet-eligible or transiently
            # failing order is retried on a later pass until its session close,
            # so a single order can neither starve the other due AMOs nor be
            # attempted several times within one tick.
            claimed.add(order.id)
            try:
                await process_claimed_order(db, order, now=now)
                summary["processed"] += 1
            except Exception:  # pragma: no cover - isolate one bad order
                logger.exception("Paper AMO processing failed for %s", order.amo_id)
                db.rollback()
                summary["failed"] += 1
        finally:
            db.close()
    return summary


async def run_amo_scheduler(stop_event=None, *, interval: float | None = None) -> None:
    """Background loop: every tick, durably claim and simulate due AMOs.

    There is no per-process timer per order: the DATABASE row plus the CAS
    claim is the source of truth, so any number of backend instances can run
    this loop concurrently and restarts resume naturally.
    """
    if interval is None:
        from app.config import settings

        interval = float(
            getattr(
                settings,
                "PAPER_AMO_SCHEDULER_INTERVAL_SECONDS",
                DEFAULT_SCHEDULER_INTERVAL_SECONDS,
            )
        )
    logger.info("Paper AMO scheduler started (interval=%ss)", interval)
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        try:
            result = await process_due_orders()
            if result["processed"] or result["expired"] or result["recovered"]:
                logger.info("Paper AMO scheduler pass: %s", result)
        except asyncio.CancelledError:  # pragma: no cover - shutdown
            raise
        except Exception:  # pragma: no cover - never kill the loop
            logger.exception("Paper AMO scheduler pass failed")
        if stop_event is None:
            await asyncio.sleep(interval)
            continue
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
