from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import Request as FastAPIRequest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.brokers.domain.enums import BROKER_ID_UPSTOX
from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.brokers.gateway import gateway
from app.routers.deps import AuthenticatedUser, CurrentUser
from app.schemas import (
    AnalyticsOut,
    BrokerProfileOut,
    BulkExitOut,
    BulkExitRequestIn,
    CapitalOut,
    ExecutionOut,
    AcknowledgementRequestIn,
    ExecutionRequestIn,
    ExitIntentOut,
    ExitIntentPreviewOut,
    ExitIntentRequestIn,
    ExitIntentTargetOut,
    ExitOut,
    ExitRequestIn,
    LegCloseIn,
    MarketStatusOut,
    OrderFillIn,
    PortfolioOut,
    PositionOut,
    PositionValuationResponseOut,
    ReconcileOut,
    TradeOut,
)
from app.services import token_store
from app.services.journal import (
    LegClosedError,
    LegNotFoundError,
    TradeClosedError,
    TradeNotFoundError,
    close_leg,
    get_journal,
    handlePaperOrderFill,
)
from app.services.capital import get_capital_summary
from app.services.market_data_authorization import (
    ANALYTICS_SOURCE,
    LEGACY_SESSION_SOURCE,
    MarketDataCredential,
    resolve_market_data_token,
    resolve_market_data_token_async,
)
from app.services.market_status import get_market_status, segment_for_symbol
from app.services.platform_session import is_platform_session_token
from app.services.performance import get_analytics
from app.services.paper_execution import (
    PaperExecutionError,
    bulk_exit,
    execute_strategy,
    exit_position,
    find_bulk_exit_replay,
    find_execution_replay,
    find_exit_replay,
    get_open_positions,
    get_order_history,
    get_portfolio,
    reconcile,
    reset_portfolio,
    round_option_price,
)
router = APIRouter()

MARKET_CLOSED_MSG = "Market is closed. Paper order was not executed."
MARKET_UNKNOWN_MSG = "Unable to verify market status. Order was not executed."
MARKET_DATA_NOT_CONNECTED_MSG = (
    "Market data is not connected. Save your Upstox Analytics Token in the "
    "broker connection settings (or log in with Upstox) to load paper-trading "
    "market data."
)


def require_session(user: AuthenticatedUser) -> tuple[str, str | None]:
    """Establish canonical identity and expose the optional legacy token.

    Returns ``(user_id, session_token)``. ``user_id`` is the canonical
    ``users.id`` (UUID) and the only identity used for ownership checks; the
    session value is transport-only and never used for data isolation.

    The second element is the RAW session value: ``None`` for platform
    sessions (email/Google/account), which prove WHO the user is but carry no
    broker credential, and ``None`` for any session without a stored token.

    Callers that need READ-ONLY MARKET DATA MUST NOT send this value to the
    broker: they must resolve the user's own stored Analytics Token through
    :func:`require_paper_market_data` (or
    :func:`optional_market_data_credential` for read-only best-effort
    endpoints). Only the broker ACCOUNT diagnostics/profile paths may keep
    using the raw session value.
    """
    return user.user_id, user.access_token


def _market_data_not_connected() -> HTTPException:
    """403 for a valid platform session with no market-data credential.

    A platform-only session proves WHO the user is but is not a broker
    credential. Paper market data needs the saved Analytics Token (preferred)
    or an authorized OAuth credential; neither is present here, so the request
    fails closed instead of sending a platform session identifier to Upstox.
    """
    # The code rides the detail string, exactly like every other paper error
    # produced by _paper_error (e.g. "CHAIN_DATA_MISSING: ..."): the /paper
    # routes are mounted UNVERSIONED, so the /api/v1 envelope -- the only
    # reader of exc.error_code -- never sees them, and a bare prose detail
    # would leave the client without the specified machine-readable code.
    exc = HTTPException(
        status_code=403,
        detail=f"MARKET_DATA_NOT_CONNECTED: {MARKET_DATA_NOT_CONNECTED_MSG}",
    )
    exc.error_code = "MARKET_DATA_NOT_CONNECTED"
    return exc


def optional_market_data_credential(
    db: Session, user: AuthenticatedUser
) -> MarketDataCredential | None:
    """Resolve the user-scoped READ-ONLY Upstox market-data credential.

    Priority (identity still comes from the platform session):

      1. The user's stored Upstox Analytics Token — the preferred read-only
         market-data credential, resolved through the canonical
         ``resolve_market_data_token`` path (encrypted at rest, decrypted in
         memory only, ``user_id``-scoped, requires an authorized
         ``connected`` + ``data_status == 'active'`` connection).
      2. The user's default OAuth ``BrokerAuthorization`` — the intentionally
         supported market-data fallback when no Analytics Token exists.
      3. The legacy session-scoped broker token (pre-architecture sessions
         only; recognized platform prefixes are never treated as one).

    Returns ``None`` when the caller has no market-data credential at all.
    Callers that need broker data must use
    :func:`require_market_data_credential` and fail closed.

    The returned token is server-side only: it is never logged, returned by an
    endpoint, or attached to an error, and it is never sent to an
    order-placement endpoint — the paper adapter does not wire one.
    """
    credential = resolve_market_data_token(db, user.user_id, BROKER_ID_UPSTOX.value)
    if credential is not None:
        return credential

    session_token = user.access_token
    if session_token and not is_platform_session_token(session_token):
        # KNOWN LIMITATION (legacy compatibility): this is a NEGATIVE check.
        # The data model has no positive marker for a pre-architecture legacy
        # broker token, so an opaque non-platform value keeps being accepted to
        # avoid breaking existing sessions. The recognized platform prefixes in
        # ``app.services.platform_session`` are the only discriminator.
        return MarketDataCredential(
            token=session_token,
            source=LEGACY_SESSION_SOURCE,
            connection_id=None,
            broker=BROKER_ID_UPSTOX.value,
        )
    return None


def require_market_data_credential(
    db: Session, user: AuthenticatedUser
) -> MarketDataCredential:
    """Fail closed when no market-data credential is available (403)."""
    credential = optional_market_data_credential(db, user)
    if credential is None:
        raise _market_data_not_connected()
    return credential


def require_paper_market_data(
    db: Session, user: AuthenticatedUser
) -> tuple[str, MarketDataCredential]:
    """Resolve (user_id, market-data credential) for an authenticated paper request."""
    return user.user_id, require_market_data_credential(db, user)


async def optional_market_data_credential_async(
    db: Session, user: AuthenticatedUser
) -> MarketDataCredential | None:
    """Async-safe :func:`optional_market_data_credential` (finding C).

    DB reads stay on the caller's session/thread; only decryption is
    offloaded. Same precedence and legacy fallback as the sync helper.
    """
    credential = await resolve_market_data_token_async(db, user.user_id, BROKER_ID_UPSTOX.value)
    if credential is not None:
        return credential

    session_token = user.access_token
    if session_token and not is_platform_session_token(session_token):
        return MarketDataCredential(
            token=session_token,
            source=LEGACY_SESSION_SOURCE,
            connection_id=None,
            broker=BROKER_ID_UPSTOX.value,
        )
    return None


async def require_market_data_credential_async(
    db: Session, user: AuthenticatedUser
) -> MarketDataCredential:
    """Async-safe fail-closed credential (finding C)."""
    credential = await optional_market_data_credential_async(db, user)
    if credential is None:
        raise _market_data_not_connected()
    return credential


async def require_paper_market_data_async(
    db: Session, user: AuthenticatedUser
) -> tuple[str, MarketDataCredential]:
    """Async-safe :func:`require_paper_market_data` (finding C)."""
    return user.user_id, await require_market_data_credential_async(db, user)


def _market_data_error(
    exc: BrokerError, context: str, source: str | None
) -> PaperExecutionError:
    """Map a broker market-data failure to a paper execution error.

    An explicitly configured Analytics Token that Upstox rejects produces a
    dedicated, actionable diagnostic: the failure is NOT concealed by silently
    retrying with another credential. Neither branch includes token material —
    only the credential's provenance is named.
    """
    if exc.code in BrokerErrorCode.SESSION_CODES and source == ANALYTICS_SOURCE:
        return PaperExecutionError(
            "MARKET_DATA_UNAUTHORIZED",
            f"{context}: Upstox rejected your saved Analytics Token (it may be "
            "revoked or expired, or not authorized for this data). Save a new "
            "Analytics Token in the broker connection settings. No OAuth "
            "credential was substituted.",
        )
    return PaperExecutionError("EXECUTION_FAILED", f"{context}: {exc.message}")


async def require_market_open(
    access_token: str | None,
    *,
    surface_auth_rejection: bool = False,
    symbol: str | None = None,
    segment: str | None = None,
    expiries=None,
    contracts=None,
) -> None:
    """Centralized market-hours execution gate (contract-aware).

    Every paper order — manual BUY/SELL, strategy-generated, or automated —
    must pass through here before anything is executed, and the check runs at
    the exact moment of execution. A closed or unverifiable market rejects the
    order; an unknown status is never treated as open.

    ``symbol``/``expiries``/``contracts`` carry the authoritative contract
    expiry for every leg so an expiring index contract is blocked after its
    15:30 IST expiry-day cutoff. A multi-leg group is rejected if any leg is
    ineligible.

    ``surface_auth_rejection`` forwards to :func:`get_market_status` so a
    caller that pinned an explicit Analytics Token reports the rejected token
    instead of a calendar-derived "market closed". The gate stays fail-closed
    either way.
    """
    resolved_segment = segment
    if resolved_segment is None:
        resolved_segment = segment_for_symbol(symbol) if symbol else "INDEX_DERIVATIVES"
    status = await get_market_status(
        access_token,
        segment=resolved_segment,
        expiries=expiries,
        contracts=contracts,
        surface_auth_rejection=surface_auth_rejection,
    )
    if status.status == "open":
        return
    detail = MARKET_UNKNOWN_MSG if status.status == "unknown" else MARKET_CLOSED_MSG
    raise HTTPException(status_code=409, detail=detail)


async def require_paper_market_open(
    credential: MarketDataCredential,
    *,
    symbol: str | None = None,
    segment: str | None = None,
    expiries=None,
    contracts=None,
) -> None:
    """Credential-aware market-hours gate for every paper execution/mutation.

    The caller has already resolved the READ-ONLY market-data credential
    through :func:`require_paper_market_data`; this gate delegates the
    market-hours decision to the centralized :func:`require_market_open`.

    Only an explicitly pinned Analytics Token opts into authentication-rejection
    propagation: if Upstox rejects that token (401/403), the local-calendar
    fallback must not disguise the rejection as "market closed". The
    propagated :class:`BrokerError` is mapped to ``MARKET_DATA_UNAUTHORIZED``
    before anything can execute or mutate. OAuth and legacy credentials keep
    the historical fallback, and a non-authentication failure (network,
    timeout, maintenance) still falls back to the calendar. The gate stays
    fail-closed: closed/unknown statuses raise 409 as before.

    Never includes token material — only the credential's provenance.
    """
    try:
        await require_market_open(
            credential.token,
            surface_auth_rejection=credential.source == ANALYTICS_SOURCE,
            symbol=symbol,
            segment=segment,
            expiries=expiries,
            contracts=contracts,
        )
    except BrokerError as exc:
        raise _paper_error(
            _market_data_error(exc, "Could not verify market status", credential.source)
        ) from exc


@router.get("/broker/profile", response_model=BrokerProfileOut)
async def broker_profile(
    user: AuthenticatedUser = Depends(CurrentUser()),
    refresh: bool = False,
):
    """GET /paper/broker/profile — broker connection diagnostics (Phase 6.4.1).

    Read-only: verifies the authenticated customer's Upstox connection via
    the broker's profile endpoint (server-side, reusing the existing session
    and Upstox HTTP client) and returns the NORMALIZED safe profile. No
    mutation; user-scoped; never returns credentials or raw broker payloads.
    ``refresh=true`` bypasses the short user-scoped TTL cache (manual
    refresh). Profile is NOT tick data — the page never polls it.

    Always available regardless of market status: connection diagnostics
    must work even while the market is closed.
    """
    from app.services.broker_profile import get_broker_profile_summary

    user_id, access_token = require_session(user)
    return await get_broker_profile_summary(user_id, access_token, refresh=refresh)


@router.get("/market-status", response_model=MarketStatusOut)
async def market_status(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
    segment: str = "INDEX_DERIVATIVES",
):
    """Current market status for the paper-trading UI badge (segment-aware).

    Phase 5.2.1: the status is resolved for ONE segment (default
    INDEX_DERIVATIVES — the product's NIFTY index-options segment), so a
    cash-segment closing auction can never be mistaken for index-options
    trading. The badge is informational; the execution gate re-resolves the
    same segment at the exact moment of execution. The badge is informational,
    so it does not require a credential: without one it resolves from the local
    calendar, the same fallback ``get_market_status`` applies when Upstox is
    unreachable.
    """
    require_session(user)
    market_data = await optional_market_data_credential_async(db, user)
    status = await get_market_status(
        market_data.token if market_data else None, segment=segment
    )
    return MarketStatusOut(
        status=status.status,
        source=status.source,
        trade_date=status.trade_date,
        checked_at=status.checked_at,
        message=status.message,
        open=status.status == "open",
        segment=status.segment,
        session_state=status.session_state,
        timezone=status.timezone,
        trading_allowed=status.trading_allowed,
    )


async def _require_journal_market_open(
    db: Session,
    user: AuthenticatedUser,
    *,
    symbol: str | None = None,
    expiries=None,
    contracts=None,
) -> None:
    """Market-hours gate for the LEGACY journal routes (`/fills`, leg close).

    These endpoints predate the server-authoritative execution flow: they
    record journal entries from CLIENT-SUPPLIED prices and must keep that
    journal semantics. What they must share with the execution path is only
    the CREDENTIAL rule — a platform session identifier is never presented to
    Upstox as a broker credential.

    Resolution (the canonical resolver; no second implementation):

    * A saved Analytics Token / default OAuth / legacy session credential,
      when present, verifies market status upstream.
    * With NO market-data credential the gate is called with ``None``, so
      :func:`get_market_status` never constructs an Upstox adapter and the
      local exchange calendar decides — the long-standing legacy fallback,
      unchanged.

    Error policy: an explicitly saved Analytics Token that Upstox rejects is
    reported as ``MARKET_DATA_UNAUTHORIZED`` and is never silently replaced by
    another credential — the same rule the execution path enforces. Every
    other failure (OAuth/legacy credential rejected, network, timeout,
    maintenance) keeps the historical calendar fallback.

    The gate stays fail-closed: a closed or unknown status raises 409 before
    any journal write.
    """
    credential = await optional_market_data_credential_async(db, user)
    try:
        await require_market_open(
            credential.token if credential is not None else None,
            surface_auth_rejection=(
                credential is not None and credential.source == ANALYTICS_SOURCE
            ),
            symbol=symbol,
            expiries=expiries,
            contracts=contracts,
        )
    except BrokerError as exc:
        raise _paper_error(
            _market_data_error(
                exc,
                "Could not verify market status",
                credential.source if credential is not None else None,
            )
        ) from exc


@router.post("/fills", status_code=201, response_model=TradeOut)
async def submit_fill(
    order: OrderFillIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """LEGACY journal path: auto-logs an executed paper order into trades+legs.

    Phase 5.0 supersedes this with ``POST /paper/executions`` (the
    server-authoritative execution layer). This endpoint is retained for
    backward compatibility with existing clients and tests; it writes only
    the journal tables, never the authoritative orders/positions/ledger.

    Market hours are verified with the user's READ-ONLY market-data
    credential (the same canonical resolver the execution path uses), never
    with the platform session identifier. With no credential at all the gate
    falls back to the local exchange calendar without constructing an Upstox
    adapter. The caller-supplied fill values are journal semantics and are
    preserved: this route does not become a server-authoritative fill.
    """
    user_id, _session_token = require_session(user)
    await _require_journal_market_open(
        db,
        user,
        symbol=order.symbol,
        contracts=[
            {"symbol": leg.symbol, "expiry": leg.expiration_date}
            for leg in order.legs
        ],
    )
    trade = handlePaperOrderFill(user_id, order, db)
    return trade


@router.post("/trades/{trade_id}/legs/{leg_id}/close", response_model=TradeOut)
async def submit_leg_close(
    trade_id: int,
    leg_id: int,
    body: LegCloseIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """LEGACY journal path: records a leg's exit; closes the trade once every
    leg has exited. Phase 5.0 positions exit via ``POST /paper/positions/{id}/exit``.

    Uses the same read-only market-data credential resolution as
    :func:`submit_fill`; the caller-supplied ``exit_price`` is journal data
    and is preserved unchanged.

    This route finalizes an EXISTING journal record; it is not a new market
    execution. The stored leg's symbol selects the current exchange segment,
    but its original expiry is not passed to the market gate: an expired
    contract must not prevent closing a historical journal leg during a valid
    current exchange session. New fills and authoritative executions keep
    enforcing per-leg expiry eligibility.
    """
    user_id, _session_token = require_session(user)
    # Read-only lookup for the stored leg's symbol only (segment selection).
    # close_leg still validates ownership/state afterwards.
    from app.models import Trade as TradeModel

    existing_trade = db.get(TradeModel, trade_id)
    gate_symbol = None
    if existing_trade is not None and existing_trade.user_id == user_id:
        existing_leg = next((leg for leg in existing_trade.legs if leg.id == leg_id), None)
        if existing_leg is not None:
            gate_symbol = existing_leg.symbol
    await _require_journal_market_open(db, user, symbol=gate_symbol)
    try:
        trade = close_leg(user_id, trade_id, leg_id, body.exit_price, db)
    except TradeNotFoundError:
        raise HTTPException(status_code=404, detail="Trade not found")
    except LegNotFoundError:
        raise HTTPException(status_code=404, detail="Leg not found")
    except TradeClosedError:
        raise HTTPException(status_code=400, detail="Trade already closed")
    except LegClosedError:
        raise HTTPException(status_code=409, detail="Leg already closed")
    return trade


# ---- Phase 5.0: server-authoritative paper trading -------------------------


async def resolve_market_prices(
    access_token: str, symbol: str, legs, *, source: str | None = None
) -> dict:
    """Resolve the authoritative fill price for every leg from market data.

    ``access_token`` is the READ-ONLY market-data credential resolved by
    :func:`require_market_data_credential` (Analytics Token first, OAuth
    fallback); ``source`` names its provenance so a rejected Analytics Token is
    reported as such instead of being masked as a generic failure.

    Fetches each required (leg symbol, expiry) chain ONCE and maps each leg
    to the LTP of its own symbol/strike/side (Phase 2.1 rule: every expiry uses
    its own chain; a missing chain, strike or quote blocks execution — no
    fallback pricing from another expiry or symbol, no stale client values).

    Each leg's own symbol is authoritative; ``symbol`` is only a fallback for
    leg-like objects without a ``symbol`` attribute (for example a position
    exit pseudo-leg, which also carries its symbol).

    Returns ``{(symbol, expiry, strike, option_type): ltp}`` where ``symbol``
    is upper-cased.
    """
    fallback_symbol = symbol.upper()
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access_token)
    by_chain: dict[tuple[str, str], list] = {}
    for leg in legs:
        leg_symbol = (getattr(leg, "symbol", None) or fallback_symbol).upper()
        by_chain.setdefault((leg_symbol, leg.expiration_date), []).append(leg)

    prices: dict[tuple, float] = {}
    leg_symbol = fallback_symbol
    try:
        for (leg_symbol, expiry), leg_list in by_chain.items():
            chain = (await adapter.get_option_chain(leg_symbol, expiry))["chain"]
            by_strike = {row["strike"]: row for row in chain}
            for leg in leg_list:
                row = by_strike.get(leg.strike_price)
                side = row.get(leg.option_type) if row else None
                ltp = side.get("ltp") if side else None
                if ltp is None or ltp <= 0:
                    raise PaperExecutionError(
                        "CHAIN_DATA_MISSING",
                        f"Market data unavailable for {leg_symbol} {leg.strike_price:g} "
                        f"{leg.option_type.upper()} ({expiry}). Paper order was not executed.",
                    )
                # Phase 5.2.1: the authoritative FILL price is normalized to
                # the option's tick size (NIFTY index options: ₹0.05). The raw
                # broker LTP is kept for analytics; only the tradable price
                # crosses the fill boundary tick-aligned.
                prices[(leg_symbol, expiry, leg.strike_price, leg.option_type)] = round_option_price(ltp)
    except BrokerError as exc:
        raise _market_data_error(
            exc, f"Could not load market data for {leg_symbol}", source
        ) from exc
    return prices


async def resolve_bulk_market_prices(
    access_token: str, positions, *, source: str | None = None
) -> dict:
    """Resolve the authoritative fill price for every open position (bulk).

    ``access_token`` is the same READ-ONLY market-data credential the caller
    resolved for the market-hours gate, and ``source`` its provenance.

    Fetches each required (symbol, expiry) chain ONCE and maps every position
    to the LTP of its OWN strike/side (Phase 2.1 rule: every expiry uses its
    own chain; no fallback from another expiry, no stale client values). A
    missing chain, strike or quote raises ``BULK_EXIT_CHAIN_DATA_MISSING``
    BEFORE any mutation — the whole bulk request is rejected, never a
    partial closure.

    Returns ``{(symbol, expiry, strike, option_type): ltp}``.
    """
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access_token)
    by_chain: dict[tuple[str, str], list] = {}
    for p in positions:
        by_chain.setdefault((p.symbol.upper(), p.expiry), []).append(p)

    prices: dict[tuple, float] = {}
    try:
        for (symbol, expiry), leg_list in by_chain.items():
            chain = (await adapter.get_option_chain(symbol, expiry))["chain"]
            by_strike = {row["strike"]: row for row in chain}
            for p in leg_list:
                row = by_strike.get(p.strike)
                side = row.get(p.option_type) if row else None
                ltp = side.get("ltp") if side else None
                if ltp is None or ltp <= 0:
                    raise PaperExecutionError(
                        "BULK_EXIT_CHAIN_DATA_MISSING",
                        f"Market data unavailable for {symbol} {p.strike:g} "
                        f"{p.option_type.upper()} ({expiry}). No position was closed.",
                    )
                # Phase 5.2.1: authoritative bulk-exit fill prices are
                # normalized to the option tick size (NIFTY: ₹0.05), matching
                # the single-position exit boundary exactly.
                prices[(symbol, p.expiry, p.strike, p.option_type)] = round_option_price(ltp)
    except BrokerError as exc:
        raise _market_data_error(exc, "Could not load market data", source) from exc
    return prices


def _paper_error(
    exc: PaperExecutionError,
    db: Session | None = None,
    user_id: str | None = None,
) -> HTTPException:
    """Map a structured execution error to an HTTP response.

    The detail string carries the error CODE plus a human-readable message
    (e.g. ``CHAIN_DATA_MISSING: ...``) so the UI can show a useful message
    without exposing internal stack traces.
    """
    # Day 46 (F13): the REAL execution failure boundary emits the
    # operational alert — observational only, the mapped HTTP error below
    # is unchanged. The authenticated actor comes from the request's
    # resolved identity facts (safe durable user id — never session or
    # token material). TRANSACTION OWNERSHIP (post-merge follow-up): the
    # alert OWNS its transaction — it NEVER joins, commits, or rolls back
    # the caller's session, so the business operation remains the only
    # authority over its own unit of work (a helper commit here would
    # pre-empt the caller's rollback authority and could fragment an
    # atomic operation like the bulk exit into a partial commit). The
    # alert's short-lived session is bound to the CALLER'S ENGINE when
    # one is supplied (same database — request fixtures in tests, the
    # production engine in prod) so the alert is durable immediately on
    # error paths, where the request lifecycle never commits the DI
    # session. A background/ad-hoc caller with no session gets
    # SessionLocal().
    try:
        from sqlalchemy.orm import Session

        from app.routers.deps import current_request_user_facts
        from app.services.operations import record_execution_failure
        from app.db import SessionLocal

        # The endpoint's already-resolved canonical identity is
        # authoritative; the request-facts fallback covers indirect paths
        # (sync dependencies run in the threadpool, so ContextVar writes
        # from them do not propagate into the endpoint's context).
        actor = user_id or current_request_user_facts().get("user_id")
        if actor:
            # This helper creates, commits, and closes ONLY the alert's
            # own session. The caller's session (if any) is untouched.
            alert_db = SessionLocal() if db is None else Session(bind=db.get_bind())
            try:
                record_execution_failure(
                    alert_db,
                    user_scope=actor,
                    order_family="paper",
                    reason=f"{exc.code}: {exc.message}",
                )
                alert_db.commit()
            finally:
                alert_db.close()
    except Exception:  # alert recording must never change the outcome
        pass
    status = {
        "CHAIN_DATA_MISSING": 409,
        "BULK_EXIT_CHAIN_DATA_MISSING": 409,
        # The same client_order_id was already used for a DIFFERENT bulk-exit
        # scope/strategy: a reuse conflict, never a replay of another result.
        "BULK_EXIT_IDEMPOTENCY_CONFLICT": 409,
        "INVALID_QUANTITY": 400,
        "POSITION_NOT_FOUND": 404,
        "INSUFFICIENT_POSITION": 400,
        "INVALID_STATE_TRANSITION": 400,
        "EXECUTION_FAILED": 502,
        # An explicitly configured Analytics Token was rejected by Upstox for
        # read-only market data (no silent credential switch).
        "MARKET_DATA_UNAUTHORIZED": 502,
        # Day 34: candidate provenance / acknowledgement rejections.
        "MANUAL_ACKNOWLEDGEMENT_REQUIRED": 409,
        "RISK_ACKNOWLEDGEMENT_REQUIRED": 409,
        "CANDIDATE_NOT_ELIGIBLE": 409,
        "CANDIDATE_LEG_MISMATCH": 409,
        "RISK_INVALID": 409,
    }.get(exc.code, 409)
    return HTTPException(status_code=status, detail=f"{exc.code}: {exc.message}")


def _acknowledgement_signing_unavailable() -> HTTPException:
    """Controlled 503 for missing acknowledgement signing configuration."""
    return HTTPException(
        status_code=503,
        detail="ACKNOWLEDGEMENT_SIGNING_UNAVAILABLE: acknowledgement "
               "signing is not configured on this server.",
    )


@router.post("/executions", response_model=ExecutionOut)
async def submit_execution(
    request: ExecutionRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Execute a strategy as a group of paper orders (idempotent).

    Guards, in order: session, idempotent replay (a retried
    ``client_order_id`` returns the ORIGINAL execution without touching
    market data), THEN the market-data credential and the market OPEN
    re-check at execution time, required chain data for every leg, then an
    atomic write of execution + orders + positions + ledger + journal record.

    Replay deliberately precedes the credential/market guards, matching the
    exit surfaces: an execution that committed while its response was lost
    stays retrievable by the same ``client_order_id`` even after the saved
    Analytics Token has been revoked or the market has closed. The lookup is
    scoped to the authenticated user, so no other user can read the result
    this way, and nothing is re-executed or re-priced.
    """
    from app.services.paper_acknowledgement import SigningUnavailableError

    user_id, _session_token = require_session(user)
    try:
        replay = find_execution_replay(user_id, request.client_order_id, db)
        if replay is not None:
            return replay
    except PaperExecutionError as exc:
        raise _paper_error(exc, db=db, user_id=user_id) from exc
    market_data = await require_market_data_credential_async(db, user)
    await require_paper_market_open(
        market_data,
        contracts=[
            {"symbol": leg.symbol, "expiry": leg.expiration_date}
            for leg in request.legs
        ],
    )
    try:
        prices = await resolve_market_prices(
            market_data.token, request.symbol, request.legs, source=market_data.source
        )
        return execute_strategy(
            user_id, request, db, prices,
            acknowledgement_token=request.acknowledgement_token,
        )
    except SigningUnavailableError:
        raise _acknowledgement_signing_unavailable()
    except PaperExecutionError as exc:
        raise _paper_error(exc, db=db, user_id=user_id) from exc


@router.post("/executions/assess")
def assess_execution(
    request: ExecutionRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
):
    """Assess a paper execution request and issue an assessment token.

    The backend is the sole authority on warnings.  This HTTP route has no
    genuine candidate/Day-32/Day-33 source, so it reports manual origin and
    unavailable assessments.  It returns an UNACKNOWLEDGED assessment
    token plus the server-authoritative ``acknowledgement_required`` flag.
    The user must call ``/executions/acknowledge`` with explicit consent to
    obtain an execution token.
    """
    from app.services.paper_acknowledgement import (
        SigningUnavailableError, canonical_warnings, issue_acknowledgement)

    user_id = user.user_id
    origin = "manual"
    candidate_id = None
    risk_status = "MISSING"
    warnings = canonical_warnings(origin="manual")
    try:
        token = issue_acknowledgement(
            user_id=user_id,
            request=request,
            origin=origin,
            candidate_id=candidate_id,
            risk_status=risk_status,
            warnings=warnings,
            acknowledged=False,
        )
    except SigningUnavailableError:
        raise _acknowledgement_signing_unavailable()
    return {
        "origin": origin,
        "candidate_id": candidate_id,
        "candidate_backed": False,
        "opportunity_available": False,
        "day32_status": "UNAVAILABLE",
        "day33_status": "UNAVAILABLE",
        "risk_status": risk_status,
        "warnings": warnings,
        "acknowledgement_required": True,
        "assessment_token": token,
        "acknowledgement_token": None,
    }


@router.post("/executions/acknowledge")
def acknowledge_execution(
    body: AcknowledgementRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
):
    """Record explicit acknowledgement and issue an execution token.

    The typed request requires ``acknowledged: Literal[True]``, so a missing,
    false or invalid value is rejected with 422 before this handler runs.
    """
    from app.schemas import ExecutionRequestIn
    from app.services.paper_acknowledgement import (
        SigningUnavailableError,
        canonical_warnings,
        issue_acknowledgement,
        verify_acknowledgement,
    )

    assessment_token = body.assessment_token
    request = ExecutionRequestIn(
        client_order_id=body.client_order_id,
        symbol=body.symbol,
        strategy_tag=body.strategy_tag,
        strategy_id=body.strategy_id,
        starting_capital=body.starting_capital,
        legs=body.legs,
    )
    user_id = user.user_id
    warnings = canonical_warnings(origin="manual")
    # Verify the assessment token (it is not execution consent by itself).
    try:
        ok = verify_acknowledgement(
            assessment_token,
            user_id=user_id,
            request=request,
            origin="manual",
            candidate_id=None,
            risk_status="MISSING",
            warnings=warnings,
            require_acknowledged=False,
        )
    except SigningUnavailableError:
        raise _acknowledgement_signing_unavailable()
    if not ok:
        raise HTTPException(status_code=409, detail="INVALID_ACKNOWLEDGEMENT")
    try:
        token = issue_acknowledgement(
            user_id=user_id,
            request=request,
            origin="manual",
            candidate_id=None,
            risk_status="MISSING",
            warnings=warnings,
            acknowledged=True,
        )
    except SigningUnavailableError:
        raise _acknowledgement_signing_unavailable()
    return {"acknowledgement_token": token}


@router.post("/positions/{position_id}/exit", response_model=ExitOut)
async def submit_position_exit(
    position_id: int,
    request: ExitRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Exit a paper position (full or partial) at the authoritative market price.

    Order of guards: session, ownership, idempotent replay (a retried
    ``client_order_id`` returns the ORIGINAL result even after the position
    closed, without needing market data), THEN the market-data credential and
    the market OPEN re-check, open-position check, required chain data,
    current market price, then an atomic position/order/ledger/journal update.

    Replay is resolved before the credential/market guards on purpose: an exit
    that committed while its response was lost must stay retrievable by the
    same ``client_order_id`` even if the user has since revoked the saved
    Analytics Token or the market has closed. Ownership is still verified
    first, so no other user can read the result this way.
    """
    user_id, _session_token = require_session(user)
    try:
        from app.models import Position as PositionModel

        position = db.get(PositionModel, position_id)
        if position is None or position.user_id != user_id:
            raise PaperExecutionError("POSITION_NOT_FOUND", "Position not found.")
        replay = find_exit_replay(user_id, position, request.client_order_id, db)
        if replay is not None:
            return replay
    except PaperExecutionError as exc:
        db.rollback()
        raise _paper_error(exc, db=db, user_id=user_id) from exc

    market_data = await require_market_data_credential_async(db, user)
    await require_paper_market_open(
        market_data, symbol=position.symbol, expiries=[position.expiry]
    )
    try:
        if position.status != "open" or position.net_quantity == 0:
            raise PaperExecutionError(
                "INSUFFICIENT_POSITION", "Position is closed — no quantity available to exit."
            )
        pseudo_leg = type(
            "ExitLeg",
            (),
            {
                "symbol": position.symbol,
                "expiration_date": position.expiry,
                "strike_price": position.strike,
                "option_type": position.option_type,
            },
        )
        prices = await resolve_market_prices(
            market_data.token, position.symbol, [pseudo_leg], source=market_data.source
        )
        fill_price = prices[
            (position.symbol.upper(), position.expiry, position.strike, position.option_type)
        ]
        return exit_position(user_id, position_id, request, db, fill_price)
    except PaperExecutionError as exc:
        db.rollback()
        raise _paper_error(exc, db=db, user_id=user_id) from exc


@router.post("/executions/{strategy_execution_id}/exit-all", response_model=BulkExitOut)
async def submit_execution_exit_all(
    strategy_execution_id: str,
    request: BulkExitRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """EXIT STRATEGY — close every open position of ONE strategy execution.

    Guards, in order: session, the strategy execution exists + belongs to the
    user, idempotent replay (a retried ``client_order_id`` returns the
    ORIGINAL result without touching market data), THEN the market-data
    credential and the market OPEN re-check at execution time, then all
    required chain data is resolved BEFORE any mutation. Every position exits
    through the same trusted position-exit path in ONE transaction.

    Replay deliberately precedes the credential/market guards: a bulk exit
    that committed while its response was lost must stay retrievable after
    the saved Analytics Token is revoked or the market closes. The ownership
    check above still runs first, so no other user can read the result, and
    the replay is matched on scope + strategy execution so an id reused for a
    different operation cannot surface an incompatible result.
    """
    from app.models import Position as PositionModel
    from app.models import StrategyExecution as StrategyExecutionModel

    user_id, _session_token = require_session(user)
    execution = db.scalar(
        select(StrategyExecutionModel).where(
            StrategyExecutionModel.user_id == user_id,
            StrategyExecutionModel.execution_id == strategy_execution_id,
        )
    )
    if execution is None:
        raise HTTPException(status_code=404, detail="Strategy execution not found.")
    try:
        replay = find_bulk_exit_replay(
            user_id, "STRATEGY", strategy_execution_id, request.client_order_id, db
        )
    except PaperExecutionError as exc:
        # A reused client_order_id for a DIFFERENT operation is a 409 conflict,
        # reported before the credential/market/price guards can mask it.
        db.rollback()
        raise _paper_error(exc, db=db, user_id=user_id) from exc
    if replay is not None:
        return replay
    market_data = await require_market_data_credential_async(db, user)
    positions = db.scalars(
        select(PositionModel)
        .where(
            PositionModel.user_id == user_id,
            PositionModel.strategy_execution_id == strategy_execution_id,
            PositionModel.status == "open",
        )
        .order_by(PositionModel.id.asc())
    ).all()
    await require_paper_market_open(
        market_data,
        contracts=[{"symbol": p.symbol, "expiry": p.expiry} for p in positions],
    )
    try:
        prices = await resolve_bulk_market_prices(
            market_data.token, positions, source=market_data.source
        )
        return bulk_exit(user_id, "STRATEGY", strategy_execution_id, request, db, prices)
    except PaperExecutionError as exc:
        db.rollback()
        raise _paper_error(exc, db=db, user_id=user_id) from exc


@router.post("/positions/exit-all", response_model=BulkExitOut)
async def submit_exit_all(
    request: BulkExitRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """EXIT ALL — close every open paper position of the authenticated user.

    The backend owns the bulk operation (the frontend never loops over
    positions): session, idempotent replay (a retried ``client_order_id``
    returns the ORIGINAL result without touching market data), THEN the
    market OPEN re-check at execution time, then all required chain data is
    resolved BEFORE any mutation, then every position exits through the same
    trusted position-exit path in ONE transaction.

    Replay deliberately precedes the credential/market guards so a committed
    bulk exit stays retrievable after the saved Analytics Token is revoked or
    the market closes. The lookup is scoped to the authenticated user and to
    the ACCOUNT scope only.
    """
    from app.models import Position as PositionModel

    user_id, _session_token = require_session(user)
    try:
        replay = find_bulk_exit_replay(
            user_id, "ACCOUNT", None, request.client_order_id, db
        )
    except PaperExecutionError as exc:
        db.rollback()
        raise _paper_error(exc, db=db, user_id=user_id) from exc
    if replay is not None:
        return replay
    market_data = await require_market_data_credential_async(db, user)
    positions = db.scalars(
        select(PositionModel)
        .where(PositionModel.user_id == user_id, PositionModel.status == "open")
        .order_by(PositionModel.id.asc())
    ).all()
    await require_paper_market_open(
        market_data,
        contracts=[{"symbol": p.symbol, "expiry": p.expiry} for p in positions],
    )
    try:
        prices = await resolve_bulk_market_prices(
            market_data.token, positions, source=market_data.source
        )
        return bulk_exit(user_id, "ACCOUNT", None, request, db, prices)
    except PaperExecutionError as exc:
        db.rollback()
        raise _paper_error(exc, db=db, user_id=user_id) from exc


@router.get("/positions", response_model=list[PositionOut])
def positions(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
    status: str | None = Query(default=None, description="Filter: open, closed, or omit for all"),
    symbol: str | None = Query(default=None, description="Filter by symbol (case-insensitive)"),
    option_type: str | None = Query(default=None, description="Filter by option type (call, put)"),
    strategy_execution_id: str | None = Query(default=None, description="Filter by strategy execution ID"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _all: bool = Query(default=False, alias="all", description="Include closed positions (Positions module)"),
):
    """The user's paper positions (server-authoritative).

    Phase 6.6.4: enriched with strategy_leg_exposures, orders, side, lots.
    Backward-compatible: no params returns open positions (same as before).
    ``all=true`` activates the enriched path without a status filter,
    returning both open and closed positions.
    """
    user_id, _access_token = require_session(user)
    use_enriched = _all or any([status, symbol, option_type, strategy_execution_id])
    if use_enriched:
        from app.services.paper_execution import get_positions_enriched
        return get_positions_enriched(
            user_id, db,
            status=status, symbol=symbol, option_type=option_type,
            strategy_execution_id=strategy_execution_id,
            limit=limit, offset=offset,
            include_closed=_all,
        )
    return get_open_positions(user_id, db)


@router.get("/orders")
def orders(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
    status: str | None = Query(default=None, description="Filter by status (PENDING, FILLED, REJECTED, etc.)"),
    symbol: str | None = Query(default=None, description="Filter by symbol (case-insensitive)"),
    action: str | None = Query(default=None, description="Filter by side (buy, sell)"),
    option_type: str | None = Query(default=None, description="Filter by option type (call, put)"),
    kind: str | None = Query(default=None, description="Filter by kind (entry, exit)"),
    strategy_execution_id: str | None = Query(default=None, description="Filter by strategy execution ID"),
    limit: int = Query(default=200, ge=1, le=500, description="Max orders to return"),
    offset: int = Query(default=0, ge=0, description="Offset for pagination"),
):
    """The user's paper order history with optional server-side filters.

    Backward-compatible: no parameters returns the same data as before.
    ``status`` is uppercase (PENDING, FILLED, REJECTED, etc.).
    ``symbol`` is case-insensitive.
    ``action`` is lowercase (buy, sell).
    ``option_type`` is lowercase (call, put).
    ``kind`` is lowercase (entry, exit).
    ``strategy_execution_id`` filters to one strategy execution.
    ``limit`` / ``offset`` bound the result set.
    """
    user_id, _access_token = require_session(user)
    return get_order_history(
        user_id,
        db,
        status=status,
        symbol=symbol,
        action=action,
        option_type=option_type,
        kind=kind,
        strategy_execution_id=strategy_execution_id,
        limit=limit,
        offset=offset,
    )


@router.get("/portfolio", response_model=PortfolioOut)
def portfolio(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Portfolio summary + strategy-grouped view (server-authoritative)."""
    user_id, _access_token = require_session(user)
    return get_portfolio(user_id, db)


@router.post("/portfolio/reset", response_model=PortfolioOut)
def portfolio_reset(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Clear the user's paper portfolio (executions, orders, positions, ledger)."""
    user_id, _access_token = require_session(user)
    return reset_portfolio(user_id, db)


@router.get("/reconcile", response_model=ReconcileOut)
def portfolio_reconcile(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Verify orders, positions, cash and executions agree; report discrepancies."""
    user_id, _access_token = require_session(user)
    return reconcile(user_id, db)


@router.get("/analytics", response_model=AnalyticsOut)
def analytics(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
    date_from: str | None = None,
    date_to: str | None = None,
    strategy: str | None = None,
):
    """ONE authoritative analytics response: summary + performance + equity
    curve + drawdown + strategy performance + positions + journal.

    Read-only (never mutates trading state) and always available regardless
    of market status. ``date_from`` / ``date_to`` (YYYY-MM-DD) and
    ``strategy`` filter the completed-trade set used for performance, equity
    curve, drawdown, strategy groups and journal; the canonical summary
    always reflects the full portfolio.
    """
    user_id, _access_token = require_session(user)
    return get_analytics(
        user_id, db, date_from=date_from, date_to=date_to, strategy=strategy
    )


@router.get("/journal")
def journal(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Account, performance stats, and the full trade log for the journal UI.

    Read-only: always available, regardless of market status, so users can
    review positions, P&L and history after the market closes.
    """
    user_id, _access_token = require_session(user)
    return get_journal(user_id, db)


@router.get("/capital", response_model=CapitalOut)
async def capital(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """GET /paper/capital — server-authoritative capital summary (Phase 6.0/6.1).

    Read-only and always available regardless of market status. Every figure
    carries its source (BROKER_REPORTED | ESTIMATED | CALCULATED) and
    availability status; missing values are null, never 0. Phase 6.1: with an
    authenticated Upstox session the broker's read-only funds + whole-strategy
    margin APIs back the broker figures; on any broker failure (including the
    daily funds maintenance window) they stay UNAVAILABLE with a structured
    code — never estimated, never paper cash, never 0. Paper capital is
    exposed as paper values, never renamed as broker funds. No Return-on-
    Capital metric is computed; only its future inputs are returned.
    """
    user_id, access_token = require_session(user)
    return await get_capital_summary(user_id, db, access_token=access_token)


# ---- Phase 6.6.5: Exit preview + Phase 6.5.0.4: exit intent -------------


@router.post("/exit-intent/preview", response_model=ExitIntentPreviewOut)
def preview_exit_intent(
    request: ExitIntentRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """POST /paper/exit-intent/preview — Server-authoritative exit preview (Phase 6.6.5).

    Resolves the exit selector against the authenticated user's current
    StrategyLegExposure and Position data and returns the resolved targets
    WITHOUT mutating any state. The frontend uses this to display the
    confirmation dialog before the user confirms the exit.

    Does NOT:
    - create orders
    - mutate positions
    - change cash or P&L
    - update journal
    - resolve market prices (price_override is None in preview)
    """
    from app.services.exit_selector import ExitSelectorError, resolve_server_exit_targets

    user_id, _access_token = require_session(user)

    try:
        targets = resolve_server_exit_targets(
            db=db,
            user_id=user_id,
            scope=request.scope,
            strategy_execution_id=request.strategy_execution_id,
            position_id=request.position_id,
            exposure_id=request.exposure_id,
            option_type=request.option_type,
            action=request.action,
            quantity_mode=request.quantity_mode,
            quantity=request.quantity,
        )
    except ExitSelectorError as exc:
        return ExitIntentPreviewOut(
            status="NO_MATCHING_TARGETS" if exc.code == "NO_MATCHING_TARGETS" else "REJECTED",
            errors=[f"{exc.code}: {exc.message}"],
        )

    # Build preview targets with full details (no mutation)
    target_outs = []
    for t in targets:
        target_outs.append(ExitIntentTargetOut(
            position_id=t.position_id,
            strategy_leg_exposure_id=t.strategy_leg_exposure_id,
            strategy_execution_id=t.strategy_execution_id,
            symbol=t.symbol, expiry=t.expiry, strike=t.strike,
            option_type=t.option_type, source_action=t.source_action,
            exit_side=t.exit_side, quantity=t.quantity,
            remaining_quantity=t.remaining_quantity, lot_size=t.lot_size,
        ))

    warnings = []
    warnings.append("Preview only — no execution has occurred. Market prices will be resolved at execution time.")

    return ExitIntentPreviewOut(
        status="PREVIEW",
        targets=target_outs,
        warnings=warnings,
    )


#: Exit-intent error codes that must surface as an HTTP error rather than a
#: 200 structured FAILED payload — an upstream credential rejection.
_EXIT_INTENT_ERROR_STATUS = frozenset({"MARKET_DATA_UNAUTHORIZED"})


@router.post("/exit-intent", response_model=ExitIntentOut)
async def submit_exit_intent(
    request: ExitIntentRequestIn,
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """POST /paper/exit-intent — Server-authoritative exit intent (Phase 6.5.0.4).

    The server independently resolves the exit selector against the
    authenticated user's current StrategyLegExposure and Position data, then
    executes through the existing paper engine. The client does NOT dictate
    which exposure is actually targeted.

    Flow:
        authenticate user
        ↓
        validate selector
        ↓
        resolve StrategyLegExposure (server-authoritative)
        ↓
        create ExecutionTarget[]
        ↓
        create ExecutionIntent
        ↓
        ExecutionRouter → PAPER
        ↓
        existing paper execution engine
        ↓
        transactional state update
    """
    from app.services.exit_selector import ExitSelectorError, resolve_server_exit_targets
    from app.services.execution_intent import (
        ExecutionIntent,
        ExecutionMode,
        ExecutionRouter,
        ExecutionSource,
        ExecutionStatus,
    )

    user_id, market_data = await require_paper_market_data_async(db, user)

    # Resolve server-authoritative targets (read-only) before the gate so each
    # target contract's own expiry is evaluated. A selector failure still
    # passes the market gate before returning, preserving the previous order.
    targets = None
    selector_error: ExitSelectorError | None = None
    try:
        # 1. Server-side resolution against authoritative DB state
        targets = resolve_server_exit_targets(
            db=db,
            user_id=user_id,
            scope=request.scope,
            strategy_execution_id=request.strategy_execution_id,
            position_id=request.position_id,
            exposure_id=request.exposure_id,
            option_type=request.option_type,
            action=request.action,
            quantity_mode=request.quantity_mode,
            quantity=request.quantity,
        )
    except ExitSelectorError as exc:
        selector_error = exc

    await require_paper_market_open(
        market_data,
        contracts=(
            [{"symbol": t.symbol, "expiry": t.expiry} for t in targets]
            if targets else None
        ),
    )
    if selector_error is not None:
        return ExitIntentOut(
            status=(
                "NO_MATCHING_TARGETS"
                if selector_error.code == "NO_MATCHING_TARGETS"
                else "REJECTED"
            ),
            targets_resolved=0,
            errors=[f"{selector_error.code}: {selector_error.message}"],
        )

    # 2. Create ExecutionIntent from server-resolved targets
    import secrets as _secrets
    from datetime import datetime as _dt, timezone as _tz
    strategy_exec_id = targets[0].strategy_execution_id if len(targets) == 1 else None
    intent = ExecutionIntent(
        intent_id=_secrets.token_hex(16),
        user_id=user_id,
        execution_mode=ExecutionMode.PAPER,
        source=ExecutionSource.EXIT_SELECTOR,
        targets=targets,
        idempotency_key=request.client_order_id,
        created_at=_dt.now(_tz.utc).isoformat(),
        strategy_execution_id=strategy_exec_id,
    )

    # 3. Resolve market prices for all target positions
    try:
        # Build pseudo-legs for the existing market-price resolver
        from app.models import Position as PositionModel
        from app.routers.paper import resolve_bulk_market_prices

        # Collect unique positions
        seen_positions: set[int] = set()
        position_objects: list = []
        for t in targets:
            if t.position_id not in seen_positions:
                pos = db.get(PositionModel, t.position_id)
                if pos is not None:
                    position_objects.append(pos)
                    seen_positions.add(t.position_id)

        prices = await resolve_bulk_market_prices(
            market_data.token, position_objects, source=market_data.source
        )
    except PaperExecutionError as exc:
        if exc.code in _EXIT_INTENT_ERROR_STATUS:
            # The explicit Analytics Token was rejected: that is an upstream
            # authorization failure, not a selector outcome. It must surface as
            # an HTTP error (502) exactly like every other paper market-data
            # rejection, instead of a well-formed 200 "FAILED" payload that a
            # client could mistake for a normal, retryable result.
            raise _paper_error(exc, db=db, user_id=user_id) from exc
        return ExitIntentOut(
            status="FAILED",
            intent_id=intent.intent_id,
            targets_resolved=len(targets),
            targets=[ExitIntentTargetOut(
                position_id=t.position_id,
                strategy_leg_exposure_id=t.strategy_leg_exposure_id,
                strategy_execution_id=t.strategy_execution_id,
                symbol=t.symbol, expiry=t.expiry, strike=t.strike,
                option_type=t.option_type, source_action=t.source_action,
                exit_side=t.exit_side, quantity=t.quantity,
                remaining_quantity=t.remaining_quantity, lot_size=t.lot_size,
            ) for t in targets],
            errors=[f"{exc.code}: {exc.message}"],
        )
    except BrokerError as exc:
        return ExitIntentOut(
            status="FAILED",
            intent_id=intent.intent_id,
            targets_resolved=len(targets),
            errors=[f"MARKET_DATA_ERROR: {exc.message}"],
        )

    # 4. Set fill prices on targets and execute via ExecutionRouter
    priced_targets = []
    for t in targets:
        price_key = (t.symbol.upper(), t.expiry, t.strike, t.option_type)
        price = prices.get(price_key)
        if price is None:
            return ExitIntentOut(
                status="FAILED",
                intent_id=intent.intent_id,
                targets_resolved=len(targets),
                errors=[f"CHAIN_DATA_MISSING: Market data unavailable for {t.symbol} {t.strike:g} {t.option_type.upper()} ({t.expiry})."],
            )
        from dataclasses import replace
        priced_targets.append(replace(t, price_override=price))

    intent.targets = priced_targets

    # 5. Execute through the ExecutionRouter
    router = ExecutionRouter(db=db)
    result = await router.execute_intent(intent, access_token=market_data.token)

    # 6. Build response
    target_outs = []
    order_outs = []
    position_outs = []
    for r in result.results:
        if "order" in r and r["order"]:
            order_outs.append(r["order"])
        if "position" in r and r["position"]:
            position_outs.append(r["position"])
    for t in priced_targets:
        target_outs.append(ExitIntentTargetOut(
            position_id=t.position_id,
            strategy_leg_exposure_id=t.strategy_leg_exposure_id,
            strategy_execution_id=t.strategy_execution_id,
            symbol=t.symbol, expiry=t.expiry, strike=t.strike,
            option_type=t.option_type, source_action=t.source_action,
            exit_side=t.exit_side, quantity=t.quantity,
            remaining_quantity=t.remaining_quantity, lot_size=t.lot_size,
        ))

    return ExitIntentOut(
        status=result.status.value,
        intent_id=result.intent_id,
        duplicated=result.duplicated,
        targets_resolved=len(targets),
        targets_executed=result.targets_succeeded,
        targets=target_outs,
        orders=order_outs,
        positions=position_outs,
        errors=result.errors,
    )


# ---- Phase 6.6.6: live position valuation -----------------------------------


@router.get("/positions/valuation", response_model=PositionValuationResponseOut)
async def positions_valuation(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """GET /paper/positions/valuation — server-authoritative live valuation.

    Resolves current LTP for every open position via the broker adapter and
    computes live/unrealized P&L, market value, and P&L %. Strategy-level
    and leg-level aggregation is included when StrategyLegExposure exists.

    Always available regardless of market status (read-only).
    Missing/stale LTP is explicit (None), never zero.
    LIVE execution is NOT triggered.
    """
    from app.services.valuation import resolve_live_valuation

    # Read-only best effort: valuation still renders positions with no
    # market-data credential (prices are then explicitly unavailable), so it
    # never sends a platform session identifier to the broker.
    user_id, _session_token = require_session(user)
    valuation_data = await optional_market_data_credential_async(db, user)
    positions, summary = await resolve_live_valuation(
        db, user_id, valuation_data.token if valuation_data else None
    )

    from app.services.valuation import (
        LegValuation,
        PositionValuation,
        StrategyValuation,
    )

    def _lv_out(lv: LegValuation) -> dict:
        return {
            "exposure_id": lv.exposure_id,
            "execution_id": lv.execution_id,
            "action": lv.action,
            "remaining_quantity": lv.remaining_quantity,
            "lot_size": lv.lot_size,
            "entry_price": lv.entry_price,
            "current_price": lv.current_price,
            "market_value": lv.market_value,
            "live_pnl": lv.live_pnl,
            "price_status": lv.price_status,
        }

    def _sv_out(sv: StrategyValuation) -> dict:
        return {
            "execution_id": sv.execution_id,
            "strategy_tag": sv.strategy_tag,
            "live_pnl": sv.live_pnl,
            "market_value": sv.market_value,
            "legs": [_lv_out(lv) for lv in sv.legs],
            "price_status": sv.price_status,
        }

    position_outs = []
    for pv in positions:
        position_outs.append({
            "position_id": pv.position_id,
            "symbol": pv.symbol,
            "expiry": pv.expiry,
            "strike": pv.strike,
            "option_type": pv.option_type,
            "side": pv.side,
            "net_quantity": pv.net_quantity,
            "average_entry_price": pv.average_entry_price,
            "lot_size": pv.lot_size,
            "realized_pnl": pv.realized_pnl,
            "current_price": pv.current_price,
            "market_value": pv.market_value,
            "live_pnl": pv.live_pnl,
            "live_pnl_pct": pv.live_pnl_pct,
            "price_status": pv.price_status,
            "strategies": [_sv_out(sv) for sv in pv.strategies],
        })

    summary_out = {
        "total_live_pnl": summary.total_live_pnl,
        "total_market_value": summary.total_market_value,
        "total_realized_pnl": summary.total_realized_pnl,
        "open_position_count": summary.open_position_count,
        "positions_with_price": summary.positions_with_price,
        "positions_unavailable": summary.positions_unavailable,
        "generated_at": summary.generated_at,
        "status": summary.status,
        "chain_errors": list(summary.chain_errors),
    }

    return PositionValuationResponseOut(positions=position_outs, summary=summary_out)
