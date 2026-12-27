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
from app.routers.deps import get_session_id
from app.services import token_store

logger = logging.getLogger(__name__)

router = APIRouter()

# Index option chains available via Upstox (NSE + BSE). The instrument keys
# are the canonical mapping table living in the Upstox adapter
# (app/brokers/adapters/upstox/mapper.py); this re-export keeps the
# pre-existing import path working.

WS_PUSH_INTERVAL_SECONDS = 3
WS_LIVE_PUSH_INTERVAL_SECONDS = 1  # Push live ticks more frequently
# F-03: an open WebSocket revalidates its DB session/user status/token at this
# interval.  Revocation is therefore enforced within at most this window; a
# WebSocket is not re-checked per pushed message.
WS_AUTH_REVALIDATE_SECONDS = 5.0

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


def require_token(session_id: str | None) -> str:
    """Return the broker access token for the session (DB-backed, F-03).

    The database is authoritative: the session must be non-expired, non-revoked,
    the owning user must be active, and the broker token must be attached to a
    BrokerConnection owned by that user.  Platform identity markers are never
    returned as broker tokens.

    Raises 401 if session is invalid/expired (not logged in).
    Raises 403 if the account is inactive, or the session is valid but no
    owned broker token is available (platform-only session).
    """
    from app.identity import resolve_session_by_id

    resolved = resolve_session_by_id(session_id)
    if resolved is None:
        raise HTTPException(status_code=401, detail="Not logged in. Visit /auth/login first.")
    if not resolved.user_active:
        raise HTTPException(status_code=403, detail="StrikeNova account is not active.")
    if resolved.broker_token:
        return resolved.broker_token
    raise HTTPException(
        status_code=403,
        detail="No broker token available. Connect your broker to view market data.",
    )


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
        raise HTTPException(status_code=502, detail=f"Upstox API error ({e.status_code}): {e.message}") from e


@router.get("/{symbol}/expiries")
async def list_expiries(symbol: str, session_id: str | None = Depends(get_session_id)):
    symbol = resolve_symbol(symbol)
    token = require_token(session_id)
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
    return await call_upstox(adapter.get_option_contracts(symbol), session_id=session_id)


@router.get("/{symbol}")
async def get_chain(
    symbol: str,
    expiry_date: str = Query(..., description="YYYY-MM-DD"),
    session_id: str | None = Depends(get_session_id),
):
    symbol = resolve_symbol(symbol)
    expiry_date = validate_expiry_date(expiry_date)
    token = require_token(session_id)
    adapter = gateway.create(BROKER_ID_UPSTOX, access_token=token)
    return await call_upstox(adapter.get_option_chain(symbol, expiry_date), session_id=session_id)


@router.websocket("/ws/{symbol}")
async def chain_ws(websocket: WebSocket, symbol: str, expiry_date: str = Query(...)):
    """Pushes the canonical option chain to the client.

    **Phase 8C**: Uses the Upstox V3 WebSocket market-data feed as the
    primary data source, falling back to HTTP polling if the WebSocket
    connection fails.

    The frontend receives the same canonical chain format regardless of
    the data source — it does not need to know whether the source is
    HTTP polling or WebSocket.

    F-03: authentication and authorization are DB-backed at handshake and
    revalidated periodically (WS_AUTH_REVALIDATE_SECONDS) thereafter.  Platform
    markers are never accepted as broker tokens, and revoked sessions,
    suspended users, or cross-user token rows close the socket with 4401.
    Revalidation limit: a revocation can take up to WS_AUTH_REVALIDATE_SECONDS
    to terminate an already-open stream; messages between checks are not
    individually re-authorized.

    Close codes:
      4401 — auth issues (invalid/revoked session or no owned broker token)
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

    # F-03: DB-backed auth at handshake (session + active user + owned broker
    # token).  Platform-only sessions and invalid/revoked sessions are rejected.
    from app.identity import resolve_session_by_id

    resolved = resolve_session_by_id(session_id)
    token = (
        resolved.broker_token
        if resolved is not None and resolved.user_active
        else None
    )
    if not token:
        await websocket.close(code=4401)
        return
    last_auth_check = time.monotonic()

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

                # F-03: periodically revalidate DB session/user/token validity
                # (bounded by WS_AUTH_REVALIDATE_SECONDS).
                now_mono = time.monotonic()
                if now_mono - last_auth_check >= WS_AUTH_REVALIDATE_SECONDS:
                    last_auth_check = now_mono
                    revalidated = resolve_session_by_id(session_id)
                    current_token = (
                        revalidated.broker_token
                        if revalidated is not None and revalidated.user_active
                        else None
                    )
                    if not current_token:
                        await websocket.close(code=4401)
                        return
                    token = current_token
                else:
                    current_token = token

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
                # F-03: DB-backed revalidation before every polling fetch.
                revalidated = resolve_session_by_id(session_id)
                token = (
                    revalidated.broker_token
                    if revalidated is not None and revalidated.user_active
                    else None
                )
                if not token:
                    await websocket.close(code=4401)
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
