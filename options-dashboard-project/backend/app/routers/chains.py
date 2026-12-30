import asyncio
import logging
import time
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from app.brokers.adapters.upstox.mapper import (
    UPSTOX_INSTRUMENT_KEYS as INSTRUMENT_KEYS,  # compat re-export (adapter mapping)
)
from app.brokers.domain.enums import BROKER_ID_UPSTOX
from app.brokers.domain.errors import BrokerError, BrokerErrorCode, user_message_for
from app.brokers.gateway import gateway
from app.routers.deps import AuthenticatedUser, CurrentUser, get_session_id
from app.services import token_store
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


def _raise_missing_broker_token_http(token: str | None, platform_session: bool):
    """Shared 401/403 decision for the sync and async require_token helpers."""
    # A cached email:/google: identity marker is not a broker access token.
    # Reject it without clearing the platform session; for a cache miss, check
    # whether the session itself is a valid platform-only session.
    if token or platform_session:
        # Valid platform session exists but no broker token
        raise HTTPException(
            status_code=403,
            detail="No broker token available. Connect your broker to view market data.",
        )

    # No valid session at all
    raise HTTPException(status_code=401, detail="Not logged in. Visit /auth/login first.")


def require_token(session_id: str | None) -> str:
    """Return the broker access token for the session.

    Raises 401 if session is invalid/expired (not logged in).
    Raises 403 if session is valid but no broker token is available
    (Google/email session without broker connection).

    Sync helper for tests and threadpool callers. Async routes must await
    require_token_async so a cold DB-backed token decryption never blocks
    the event loop.
    """
    # get_broker_token() rejects cached platform identity markers
    # (email:/google:) so they can never be used as broker credentials.
    token = token_store.get_broker_token(session_id)
    if token:
        return token

    from app.services.token_store import has_platform_session
    _raise_missing_broker_token_http(None, has_platform_session(session_id))


async def require_token_async(session_id: str | None) -> str:
    """Async variant of require_token for event-loop callers.

    A warm cache hit resolves inline; a cold cache miss performs the durable
    session check + token decryption in a worker thread (see
    token_store.get_token_async).
    """
    token = await token_store.get_broker_token_async(session_id)
    if token:
        return token

    from app.services.token_store import has_platform_session
    platform_session = await asyncio.to_thread(has_platform_session, session_id)
    _raise_missing_broker_token_http(None, platform_session)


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


async def call_upstox(coro, *, session_id: str | None = None):
    """Awaits a broker-gateway call, translating session failures into a 401
    that also clears the stored token (broker tokens expire daily at 3:30 AM).

    The coroutine comes from a broker ADAPTER, so failures arrive as
    canonical BrokerError — never a provider exception.
    """
    try:
        return await coro
    except BrokerError as e:
        if e.code in BrokerErrorCode.SESSION_CODES:
            if session_id:
                token_store.clear_token(session_id)
            raise HTTPException(status_code=401, detail="Upstox session expired. Please log in again.") from e
        # Only the canonical code's vetted message crosses the API boundary;
        # provider bodies / transport text never reach the client.
        raise HTTPException(
            status_code=502,
            detail=f"Upstox API error ({e.status_code}): {user_message_for(e.code)}",
        ) from e


@router.get("/{symbol}/expiries")
async def list_expiries(symbol: str, session_id: str | None = Depends(get_session_id)):
    symbol = resolve_symbol(symbol)
    token = await require_token_async(session_id)
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
    return await call_upstox(adapter.get_option_contracts(symbol), session_id=session_id)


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
    token = await require_token_async(session_id)
    rate_limiter.check(session_id, "/chains/scenario-matrix")
    try:
        return await _scenario_matrix_service.get_matrix(token, symbol, expiry_date)
    except UpstoxAuthenticationError as exc:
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
    token = await require_token_async(session_id)
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
    return await call_upstox(adapter.get_option_chain(symbol, expiry_date), session_id=session_id)


async def _ws_close_missing_broker_token(
    websocket: WebSocket, session_id: str | None
) -> None:
    """Close a chain socket when no broker token is available.

    4403 — the StrikeNova session is valid but has no broker connected
           (platform-only email/Google session), mirroring HTTP 403.
    4401 — the session is missing, unknown, expired or revoked, mirroring
           HTTP 401.
    """
    platform_session = bool(session_id) and await asyncio.to_thread(
        token_store.has_platform_session, session_id
    )
    await websocket.close(code=4403 if platform_session else 4401)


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
      4401 — auth issues (missing/expired session or expired broker token)
      4403 — valid platform session, but no broker token connected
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

    # Get the broker token. get_broker_token_async() rejects platform
    # identity markers (email:/google:) and returns None for platform-only
    # sessions; a cold cache miss offloads the DB lookup + decryption to a
    # worker thread so this socket's event loop stays responsive.
    token = await token_store.get_broker_token_async(session_id)
    if not token:
        await _ws_close_missing_broker_token(websocket, session_id)
        return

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
        if use_websocket_feed and feed and feed.state.value not in ("disconnected", "auth_failed"):
            # WebSocket feed mode: push live ticks as they arrive
            logger.info(
                "WebSocket feed active for client",
                extra={"symbol": symbol, "expiry": expiry_date},
            )

            last_push = 0.0
            while True:
                # Check if client is still connected
                try:
                    # Send a ping to check connection
                    await asyncio.wait_for(websocket.send_text(""), timeout=0.1)
                except Exception:  # pylint: disable=broad-exception-caught  # client-liveness probe: any failure means the socket is gone
                    break

                # Check token validity periodically (platform markers are
                # never accepted as broker tokens).
                current_token = await token_store.get_broker_token_async(session_id)
                if not current_token:
                    await _ws_close_missing_broker_token(websocket, session_id)
                    return

                # Push chain data at configured interval
                now = time.time()
                if now - last_push >= WS_LIVE_PUSH_INTERVAL_SECONDS:
                    try:
                        chain = feed.get_option_chain(symbol, expiry_date)
                        if chain.get("chain"):  # Only push if we have data
                            await websocket.send_json(chain)
                            last_push = now
                    except Exception as e:  # pylint: disable=broad-exception-caught  # one push failing must not tear down the live stream
                        logger.debug(
                            "Error getting chain from feed",
                            extra={"error": str(e)},
                        )

                # If feed is stale, try to recover
                if feed.is_stale() and feed.state.value == "live":
                    logger.warning(
                        "Feed data stale, attempting recovery",
                        extra={"symbol": symbol},
                    )
                    # Try HTTP fallback for this push
                    try:
                        adapter = gateway.create(BROKER_ID_UPSTOX, access_token=current_token)
                        chain = await adapter.get_option_chain(symbol, expiry_date)
                        await websocket.send_json(chain)
                        last_push = time.time()
                    except BrokerError as e:
                        if e.code in BrokerErrorCode.SESSION_CODES:
                            token_store.clear_token(session_id)
                            await websocket.close(code=4401)
                            return

                await asyncio.sleep(0.1)  # Small sleep to prevent busy-waiting

        else:
            # HTTP polling fallback (original behavior)
            logger.info(
                "HTTP polling mode for client",
                extra={"symbol": symbol, "expiry": expiry_date},
            )
            while True:
                token = await token_store.get_broker_token_async(session_id)
                if not token:
                    await _ws_close_missing_broker_token(websocket, session_id)
                    return
                try:
                    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
                    chain = await adapter.get_option_chain(symbol, expiry_date)
                except BrokerError as e:
                    if e.code in BrokerErrorCode.SESSION_CODES:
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
