import asyncio
import logging
import time
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from app.brokers.adapters.upstox.mapper import (
    UPSTOX_INSTRUMENT_KEYS as INSTRUMENT_KEYS,  # compat re-export (adapter mapping)
)
from app.brokers.domain.enums import BROKER_ID_UPSTOX
from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.brokers.gateway import gateway
from app.routers.deps import AuthenticatedUser, CurrentUser, get_session_id
from app.services import token_store
from app.services.analytics_token_validation import (
    analytics_token_rejection_detail,
    provider_restriction_detail,
)
from app.services.market_data_access import (
    SOURCE_ANALYTICS_TOKEN,
    SOURCE_BROKER_OAUTH,
    MarketDataAccess,
    resolve_market_data_access,
)
from app.services.rate_limiter import rate_limiter
from app.services.scenario_matrix_service import ScenarioMatrixService
from app.services.upstox_client import UpstoxAuthenticationError

logger = logging.getLogger(__name__)

# Stateless service: on-demand read-only matrix (ADR-023).
_scenario_matrix_service = ScenarioMatrixService()

router = APIRouter()

# Index option chains available via Upstox (NSE + BSE). The instrument keys
# are the canonical mapping table living in the Upstox adapter
# (app/brokers/adapters/upstox/mapper.py); this re-export keeps the
# pre-existing import path working.

WS_PUSH_INTERVAL_SECONDS = 3
WS_LIVE_PUSH_INTERVAL_SECONDS = 1  # Push live ticks more frequently
# Bounded wait before treating a live feed that never delivers option-chain
# data as failed and falling back to HTTP polling.  Index ticks alone are not
# proof of a functioning option chain.
WS_NO_OPTION_DATA_TIMEOUT_SECONDS = 8

WS_SESSION_PROTOCOL = "options-dashboard-session"


def ws_session(websocket: WebSocket) -> tuple[str | None, str | None]:
    """Extracts the session ID from the websocket handshake.

    Browsers can't set custom headers on websockets, so the frontend sends the
    session ID as the second entry of the Sec-WebSocket-Protocol list (falling
    back to the session cookie). Returns (session_id, subprotocol_to_accept)."""
    requested = websocket.headers.get("sec-websocket-protocol")
    if requested:
        parts = [p.strip() for p in requested.split(",")]
        if len(parts) == 2 and parts[0] == WS_SESSION_PROTOCOL:
            return parts[1], WS_SESSION_PROTOCOL
    return websocket.cookies.get("session_id"), None


def require_market_data_access(session_id: str | None) -> MarketDataAccess:
    """Resolve read-only market-data access for the session.

    Broker OAuth token first; otherwise the signed-in platform user's own
    active read-only Analytics Token. Raises 401 when not logged in and 403
    when an active session has no market-data access.
    """
    return resolve_market_data_access(
        session_id,
        broker_token=token_store.get_token(session_id) if session_id else None,
    )


def require_token(session_id: str | None) -> str:
    """Return the read-only market-data token for the session.

    Raises 401 if session is invalid/expired (not logged in).
    Raises 403 if session is valid but no broker token or Analytics Token
    is available.
    """
    return require_market_data_access(session_id).token


def resolve_symbol(symbol: str) -> str:
    symbol = symbol.upper()
    if symbol not in INSTRUMENT_KEYS:
        raise HTTPException(status_code=404, detail=f"Unknown symbol '{symbol}'")
    return symbol


def validate_expiry_date(expiry_date: str) -> str:
    try:
        date.fromisoformat(expiry_date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="expiry_date must be YYYY-MM-DD") from exc
    return expiry_date


async def call_upstox(
    coro,
    *,
    session_id: str | None = None,
    source: str = SOURCE_BROKER_OAUTH,
):
    """Awaits a broker-gateway call and maps auth failures by token source.

    Broker OAuth failures clear the session token and return 401 (broker
    tokens expire daily at 3:30 AM).  An Analytics Token rejection returns
    403 so a Google/email platform session is never treated as expired.

    The coroutine comes from a broker ADAPTER, so failures arrive as
    canonical BrokerError — never a provider exception.
    """
    try:
        return await coro
    except BrokerError as e:
        if e.code in BrokerErrorCode.SESSION_CODES:
            if source == SOURCE_ANALYTICS_TOKEN:
                raise HTTPException(
                    status_code=403,
                    detail=analytics_token_rejection_detail(
                        e.status_code,
                        e.message,
                        e.metadata.get("provider_error_code"),
                    ),
                ) from e
            if session_id:
                token_store.clear_token(session_id)
            raise HTTPException(status_code=401, detail="Upstox session expired. Please log in again.") from e
        if e.code in (BrokerErrorCode.FORBIDDEN, BrokerErrorCode.ENTITLEMENT_REQUIRED):
            raise HTTPException(
                status_code=403,
                detail=provider_restriction_detail(
                    e.status_code,
                    e.message,
                    e.metadata.get("provider_error_code"),
                    analytics_token=source == SOURCE_ANALYTICS_TOKEN,
                ),
            ) from e
        raise HTTPException(status_code=502, detail=f"Upstox API error ({e.status_code}): {e.message}") from e


@router.get("/{symbol}/expiries")
async def list_expiries(symbol: str, session_id: str | None = Depends(get_session_id)):
    symbol = resolve_symbol(symbol)
    access = require_market_data_access(session_id)
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access.token)
    return await call_upstox(
        adapter.get_option_contracts(symbol),
        session_id=session_id,
        source=access.source,
    )


@router.get("/{symbol}/scenario-matrix")
async def get_scenario_matrix(
    symbol: str,
    expiry_date: str = Query(..., description="YYYY-MM-DD"),
    _user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
):
    """Top two-row x six-column scenario matrix (ADR-023).

    Read-only, on-demand, uses only the caller's broker token. Auth/session
    failures return 401/403; unavailable market data returns an explicit
    ``status: unavailable`` payload (HTTP 200) rather than partial numbers.
    """
    symbol = resolve_symbol(symbol)
    expiry_date = validate_expiry_date(expiry_date)
    access = require_market_data_access(session_id)
    rate_limiter.check(session_id, "/chains/scenario-matrix")
    try:
        return await _scenario_matrix_service.get_matrix(access.token, symbol, expiry_date)
    except UpstoxAuthenticationError as exc:
        if access.source == SOURCE_ANALYTICS_TOKEN:
            raise HTTPException(
                status_code=403,
                detail=analytics_token_rejection_detail(
                    getattr(exc, "status_code", None),
                    str(exc),
                    getattr(exc, "error_code", None),
                ),
            ) from exc
        if session_id:
            token_store.clear_token(session_id)
        raise HTTPException(
            status_code=401,
            detail="Upstox session expired. Please log in again.",
        ) from exc


@router.get("/{symbol}")
async def get_chain(
    symbol: str,
    expiry_date: str = Query(..., description="YYYY-MM-DD"),
    session_id: str | None = Depends(get_session_id),
):
    symbol = resolve_symbol(symbol)
    expiry_date = validate_expiry_date(expiry_date)
    access = require_market_data_access(session_id)
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=access.token)
    return await call_upstox(
        adapter.get_option_chain(symbol, expiry_date),
        session_id=session_id,
        source=access.source,
    )


@router.websocket("/ws/{symbol}")
async def chain_ws(websocket: WebSocket, symbol: str, expiry_date: str = Query(...)):
    """Pushes the canonical option chain to the client.

    **Phase 8C**: Uses the Upstox V3 WebSocket market-data feed as the
    primary data source, falling back to HTTP polling if the WebSocket
    connection fails.

    The frontend receives the same canonical chain format regardless of
    the data source — it does not need to know whether the source is
    HTTP polling or WebSocket.

    Close codes:
      4401 — platform session missing/expired, or broker token expired
      4403 — platform session has no market-data access, or its Analytics
             Token was rejected/removed (client falls back to polling)
      4404 — unknown symbol
      4422 — malformed expiry date
      4502 — broker/API error
    """
    session_id, subprotocol = ws_session(websocket)
    await websocket.accept(subprotocol=subprotocol)

    symbol = symbol.upper()
    if symbol not in INSTRUMENT_KEYS:
        await websocket.close(code=4404)
        return

    try:
        date.fromisoformat(expiry_date)
    except ValueError:
        await websocket.close(code=4422)
        return

    # Resolve read-only market-data access: broker OAuth token first, else the
    # platform user's own active Analytics Token.
    try:
        access = require_market_data_access(session_id)
    except HTTPException as exc:
        await websocket.close(code=4401 if exc.status_code == 401 else 4403)
        return
    token = access.token

    # Phase 8C: Try Upstox V3 WebSocket feed first
    feed = None
    use_websocket_feed = True

    try:
        from app.services.upstox_market_feed import UpstoxMarketFeed
        feed = UpstoxMarketFeed(access_token=token)

        # Get option contracts to discover instrument keys
        adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
        contracts = await adapter.get_option_contracts(symbol)
        expiries = contracts.get("expiries", [])

        if expiry_date not in expiries:
            # Expiry not available — fall back to HTTP
            logger.warning(
                "Expiry not found in contracts, falling back to HTTP",
                extra={"symbol": symbol, "expiry": expiry_date},
            )
            use_websocket_feed = False
        else:
            # Fetch the chain once so the expiry/token pair is proven reachable
            # before subscribing; the payload itself is not needed yet.
            _chain_data = await adapter.get_option_chain(symbol, expiry_date)

            # contract_specs stays empty until instrument keys are extracted from
            # the RAW chain: transform_chain() strips instrument_key, so there is
            # nothing to map here yet. The WebSocket feed updates the snapshot
            # incrementally from the HTTP chain fetched above.
            contract_specs = {}

            # Connect to the WebSocket feed
            # Use a background task to keep the feed running
            await feed.connect(
                symbol=symbol,
                expiry_date=expiry_date,
                instrument_keys=[],  # Will be populated by subscribe
                contract_specs=contract_specs,
            )

    except Exception as e:  # pylint: disable=broad-exception-caught  # WebSocket is an optimization; ANY init failure must fall back to HTTP
        logger.warning(
            "WebSocket feed initialization failed, falling back to HTTP",
            extra={"symbol": symbol, "error": str(e)},
        )
        use_websocket_feed = False
        if feed:
            try:
                await feed.disconnect()
            except Exception:  # pylint: disable=broad-exception-caught  # best-effort teardown must not mask the original failure
                pass
            feed = None

    try:
        live_failed = False
        client_gone = False
        if use_websocket_feed and feed and feed.state.value not in ("disconnected", "auth_failed"):
            # WebSocket feed mode: push live ticks as they arrive
            logger.info(
                "WebSocket feed active for client",
                extra={"symbol": symbol, "expiry": expiry_date},
            )

            last_push = 0.0
            chain_pushed = False
            last_auth_check = 0.0
            last_stale_recovery = 0.0
            current_access = access
            current_token = token
            no_data_deadline = time.time() + WS_NO_OPTION_DATA_TIMEOUT_SECONDS
            while True:
                # Check if client is still connected
                try:
                    # Send a ping to check connection
                    await asyncio.wait_for(websocket.send_text(""), timeout=0.1)
                except Exception:  # pylint: disable=broad-exception-caught  # client-liveness probe: any failure means the socket is gone
                    client_gone = True
                    break

                now = time.time()

                # Terminal feed state (auth_failed/disconnected/error) means the
                # live feed cannot deliver data; fall back to HTTP instead of
                # leaving an unusable socket open.  CONNECTING is NOT treated as
                # proof of a usable feed, but we keep waiting briefly.
                feed_state = getattr(feed.state, "value", str(feed.state))
                if feed_state in ("auth_failed", "disconnected", "error", "stopping"):
                    live_failed = True
                    break

                # Re-resolve market-data access periodically so removed tokens
                # or expired sessions stop the stream.
                if now - last_auth_check >= WS_LIVE_PUSH_INTERVAL_SECONDS:
                    try:
                        current_access = require_market_data_access(session_id)
                    except HTTPException as exc:
                        await websocket.close(
                            code=4401 if exc.status_code == 401 else 4403
                        )
                        return
                    current_token = current_access.token
                    last_auth_check = now

                # Push chain data at configured interval
                if now - last_push >= WS_LIVE_PUSH_INTERVAL_SECONDS:
                    try:
                        chain = feed.get_option_chain(symbol, expiry_date)
                        if isinstance(chain, dict) and isinstance(chain.get("chain"), list) and chain.get("chain"):
                            await websocket.send_json(chain)
                            last_push = now
                            chain_pushed = True
                            no_data_deadline = now + WS_NO_OPTION_DATA_TIMEOUT_SECONDS
                    except Exception as e:  # pylint: disable=broad-exception-caught  # one push failing must not tear down the live stream
                        logger.debug(
                            "Error getting chain from feed",
                            extra={"error": str(e)},
                        )

                # If feed is stale, try to recover, but throttle provider calls
                # to the live push interval so the 100 ms loop does not hammer
                # the broker HTTP endpoint.
                if feed.is_stale() and feed_state == "live":
                    now_recovery = time.time()
                    if now_recovery - last_stale_recovery >= WS_LIVE_PUSH_INTERVAL_SECONDS:
                        last_stale_recovery = now_recovery
                        logger.warning(
                            "Feed data stale, attempting recovery",
                            extra={"symbol": symbol},
                        )
                        # Try HTTP fallback for this push
                        try:
                            adapter = gateway.create(BROKER_ID_UPSTOX, access_token=current_token)
                            chain = await adapter.get_option_chain(symbol, expiry_date)
                            # Only treat a response with usable option-chain
                            # rows as a successful recovery push. Empty or
                            # malformed responses do not reset the no-data
                            # timeout.
                            if isinstance(chain, dict) and isinstance(chain.get("chain"), list) and chain.get("chain"):
                                await websocket.send_json(chain)
                                last_push = time.time()
                                chain_pushed = True
                                no_data_deadline = time.time() + WS_NO_OPTION_DATA_TIMEOUT_SECONDS
                        except BrokerError as e:
                            if e.code in BrokerErrorCode.SESSION_CODES:
                                if current_access.source == SOURCE_ANALYTICS_TOKEN:
                                    await websocket.close(code=4403)
                                else:
                                    token_store.clear_token(session_id)
                                    await websocket.close(code=4401)
                                return

                # Bounded no-option-data fallback: an open socket with fresh
                # index ticks but no option-chain data is not a healthy feed.
                if not chain_pushed and now > no_data_deadline:
                    logger.warning(
                        "No option-chain data received within timeout, falling back to HTTP",
                        extra={"symbol": symbol},
                    )
                    live_failed = True
                    break

                await asyncio.sleep(0.1)  # Small sleep to prevent busy-waiting

        # Fall back to HTTP polling when the live feed never delivered option
        # data, hit a terminal state, or was not initialised.
        if client_gone:
            pass
        elif live_failed or not (use_websocket_feed and feed and feed.state.value not in ("disconnected", "auth_failed")):
            # Disconnect any live feed before indefinite HTTP polling so it
            # does not keep consuming resources.
            if feed is not None:
                try:
                    await feed.disconnect()
                except Exception:  # pylint: disable=broad-exception-caught  # best-effort teardown
                    pass
                feed = None
            # HTTP polling fallback (original behavior)
            logger.info(
                "HTTP polling mode for client",
                extra={"symbol": symbol, "expiry": expiry_date},
            )
            while True:
                try:
                    access = require_market_data_access(session_id)
                except HTTPException as exc:
                    await websocket.close(
                        code=4401 if exc.status_code == 401 else 4403
                    )
                    return
                token = access.token
                try:
                    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
                    chain = await adapter.get_option_chain(symbol, expiry_date)
                except BrokerError as e:
                    if e.code in BrokerErrorCode.SESSION_CODES:
                        if access.source == SOURCE_ANALYTICS_TOKEN:
                            await websocket.close(code=4403)
                        else:
                            token_store.clear_token(session_id)
                            await websocket.close(code=4401)
                    else:
                        await websocket.close(code=4502)
                    return
                await websocket.send_json(chain)
                await asyncio.sleep(WS_PUSH_INTERVAL_SECONDS)

    except WebSocketDisconnect:
        pass
    finally:
        # Clean up the WebSocket feed
        if feed:
            try:
                await feed.disconnect()
            except Exception:  # pylint: disable=broad-exception-caught  # best-effort teardown of the live feed
                pass
