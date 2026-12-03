import logging
from urllib.parse import urlencode

import httpx
from app.config import settings

logger = logging.getLogger(__name__)

BASE_URL = "https://api.upstox.com/v2"
# Upstox API version 3 host (used by the read-only Fund & Margin endpoint).
V3_BASE_URL = "https://api.upstox.com/v3"


class UpstoxError(Exception):
    """An Upstox API call failed. Carries the upstream HTTP status and message."""

    def __init__(self, status_code: int, message: str):
        super().__init__(f"Upstox API error ({status_code}): {message}")
        self.status_code = status_code
        self.message = message


def _error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text.strip()[:300] or f"HTTP {resp.status_code}"
    if not isinstance(body, dict):
        # A non-object JSON body (list, string, number) is not an Upstox error
        # envelope. Keep it as a message instead of calling ``.get`` on it and
        # losing the upstream status with an ``AttributeError``.
        return str(body)[:300] or f"HTTP {resp.status_code}"
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        message = errors[0].get("message")
        if message:
            return message
    return str(body)[:300]


async def _request(method: str, path: str, base_url: str = BASE_URL, **kwargs) -> dict:
    try:
        async with httpx.AsyncClient() as client:
            # Send WITHOUT buffering the body: the upstream STATUS is what
            # classifies the failure, and it is known before the body is read.
            resp = await client.send(
                client.build_request(method, f"{base_url}{path}", **kwargs),
                stream=True,
            )
            try:
                await resp.aread()
            except httpx.RequestError as e:
                # The response status arrived, so a body-read failure must not
                # be reclassified as "could not reach Upstox" (502): a known
                # 401/403 stays an authentication rejection.
                if resp.status_code >= 400:
                    logger.error(
                        "Upstox %s %s failed with %s (body unreadable: %s)",
                        method, path, resp.status_code, e,
                    )
                    raise UpstoxError(
                        resp.status_code,
                        f"Upstox returned HTTP {resp.status_code} with an unreadable body",
                    ) from e
                logger.error(
                    "Upstox %s %s response body could not be read: %s", method, path, e
                )
                raise UpstoxError(
                    502, f"Upstox response body could not be read: {e}"
                ) from e
            finally:
                await resp.aclose()
    except httpx.RequestError as e:
        # No response status was received at all: this is a transport failure,
        # never an authentication rejection.
        logger.error("Could not reach Upstox at %s: %s", path, e)
        raise UpstoxError(502, f"Could not reach Upstox: {e}") from e

    if resp.status_code >= 400:
        message = _error_message(resp)
        logger.error("Upstox %s %s failed with %s: %s", method, path, resp.status_code, message)
        raise UpstoxError(resp.status_code, message)

    try:
        return resp.json()
    except ValueError as e:
        logger.error("Upstox %s %s returned non-JSON response", method, path)
        raise UpstoxError(502, "Upstox returned an unreadable (non-JSON) response") from e


def get_login_url(
    state: str,
    *,
    client_id: str | None = None,
    redirect_uri: str | None = None,
) -> str:
    """Build the Upstox OAuth authorization URL.

    When client_id is provided (BYOB path), it is the user's own API key.
    When omitted, falls back to the platform-level settings.UPSTOX_API_KEY
    (backward compatible -- single-user deployments).

    Raises UpstoxError if no API key is available.
    """
    effective_client_id = client_id or settings.UPSTOX_API_KEY
    if not effective_client_id:
        raise UpstoxError(
            500,
            "No Upstox API key available. "
            "Either store your credentials via POST /auth/connect or "
            "set UPSTOX_API_KEY in the environment."
        )
    params = urlencode({
        "response_type": "code",
        "client_id": effective_client_id,
        "redirect_uri": redirect_uri or settings.UPSTOX_REDIRECT_URI,
        "state": state,
    })
    return f"{BASE_URL}/login/authorization/dialog?{params}"


async def exchange_code_for_token(
    code: str,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    redirect_uri: str | None = None,
) -> str:
    """Exchange an Upstox authorization code for an access token.

    When client_id/client_secret are provided (BYOB path), they are the
    user's own Developer App credentials.  When omitted, falls back to
    platform-level settings (backward compatible).

    Raises UpstoxError if no credentials are available.
    """
    effective_client_id = client_id or settings.UPSTOX_API_KEY
    effective_secret = client_secret or settings.UPSTOX_API_SECRET
    if not effective_client_id or not effective_secret:
        raise UpstoxError(
            500,
            "No Upstox credentials available for token exchange. "
            "Store your credentials via POST /auth/connect or "
            "set UPSTOX_API_KEY/UPSTOX_API_SECRET in the environment."
        )
    data = await _request(
        "POST",
        "/login/authorization/token",
        headers={
            "accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "code": code,
            "client_id": effective_client_id,
            "client_secret": effective_secret,
            "redirect_uri": redirect_uri or settings.UPSTOX_REDIRECT_URI,
            "grant_type": "authorization_code",
        },
    )
    access_token = data.get("access_token")
    if not access_token:
        logger.error("Upstox token response had no access_token (keys: %s)", list(data.keys()))
        raise UpstoxError(502, "Upstox token response did not include an access token")
    return access_token


async def get_option_chain(access_token: str, instrument_key: str, expiry_date: str) -> dict:
    return await _request(
        "GET",
        "/option/chain",
        params={"instrument_key": instrument_key, "expiry_date": expiry_date},
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_market_quotes(access_token: str, instrument_keys: list[str]) -> dict:
    """Full market quotes for one or more instruments (Upstox V2).

    ``GET /v2/market-quote/quotes`` accepts up to 500 comma-separated
    instrument keys. Returns the raw response body; the ``data`` object is
    keyed by the requested instrument key and each value is the quote
    object (``ohlc``, ``depth``, ``last_price``, ``volume``, ``oi``,
    ``last_trade_time``, ...). Raises :class:`UpstoxError` on failure.
    """
    return await _request(
        "GET",
        "/market-quote/quotes",
        params={"instrument_key": ",".join(instrument_keys)},
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_market_quote(access_token: str, instrument_key: str) -> dict:
    """Full market quote for a single instrument (Upstox V2)."""
    return await get_market_quotes(access_token, [instrument_key])


async def get_option_contracts(access_token: str, instrument_key: str) -> dict:
    """Returns available strikes/expiries for an instrument (used to list expiry dates)."""
    return await _request(
        "GET",
        "/option/contract",
        params={"instrument_key": instrument_key},
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_market_status(access_token: str, exchange: str = "NSE_FO") -> dict:
    """Market status for one exchange from Upstox's authoritative feed.

    ``exchange`` is the segment's feed (NSE_FO for index/stock derivatives,
    NSE_CASH for the equity cash segment, NSE_CD for currency, MCX_COMM for
    commodities). Returns the full response body; the ``data`` object
    carries ``exchange``, ``status`` (e.g. ``NORMAL_OPEN`` /
    ``NORMAL_CLOSE`` / ``CLOSING``) and ``last_updated``. Raises
    :class:`UpstoxError` when the exchange is unreachable or the request
    fails.
    """
    return await _request(
        "GET",
        f"/market/status/{exchange}",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_broker_profile(access_token: str) -> dict:
    """Read-only Upstox user profile (Phase 6.4.1).

    ``GET /v2/user/profile`` returns the authenticated customer's profile:
    ``data.user_name``, ``data.email``, ``data.user_id``, ``data.user_type``,
    ``data.is_active``, ``data.exchanges``, ``data.products``,
    ``data.order_types``, ``data.poa``, ``data.ddpi``. Raises
    :class:`UpstoxError` on failure. The raw payload is normalized by
    ``app.services.broker_profile`` — credentials are never exposed.
    """
    return await _request(
        "GET",
        "/user/profile",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_funds_and_margin(access_token: str) -> dict:
    """Read-only account funds & margin (Phase 6.1).

    ``GET /v3/user/get-funds-and-margin`` with ``Api-Version: 3.0`` returns
    the V3 breakdown: ``available_to_trade`` (cash + pledge) and
    ``unavailable_to_trade`` (unsettled profit / unavailable pledge). Raises
    :class:`UpstoxError` on failure — note the documented daily maintenance
    window (12:00 AM – 5:30 AM IST) returns HTTP 423 Locked, which callers
    must surface as an UNAVAILABLE broker status, never as a crash or a 0.
    """
    return await _request(
        "GET",
        "/user/get-funds-and-margin",
        base_url=V3_BASE_URL,
        headers={
            "Accept": "application/json",
            "Api-Version": "3.0",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_margin_details(access_token: str, instruments: list[dict]) -> dict:
    """Read-only broker margin for a basket of instruments (Phase 6.1).

    ``POST /v2/charges/margin`` accepts up to 20 instruments and returns the
    broker-computed margin for the WHOLE request (``data.required_margin``,
    ``data.final_margin``) plus per-instrument rows in ``data.margins``. The
    broker receives the complete multi-leg strategy set so its margin engine
    applies spread/combination logic — the platform never sums per-leg
    margins itself. Each instrument needs ``instrument_key``, ``quantity``
    (broker contract units), ``transaction_type`` (BUY/SELL) and
    ``product`` (I | D | CO | MTF). Raises :class:`UpstoxError` on failure.
    """
    return await _request(
        "POST",
        "/charges/margin",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"instruments": instruments},
    )


# ---------------------------------------------------------------------------
# Phase 7.8A — Historical Candle Data (V3)
# ---------------------------------------------------------------------------


async def get_historical_candles(
    access_token: str,
    instrument_key: str,
    to_date: str,
    from_date: str | None = None,
    unit: str = "minutes",
    interval: int = 3,
) -> dict:
    """Fetch historical candle data from Upstox V3.

    ``GET /v3/historical-candle/{instrument_key}/{unit}/{interval}/{to_date}[/{from_date}]``

    Returns the raw response dict with ``data.candles`` array.
    Each candle: ``[timestamp, open, high, low, close, volume, open_interest]``
    Timestamps are IST (UTC+5:30).

    For 3-minute candles the maximum retrieval window is 1 month.
    Raises :class:`UpstoxError` on failure.
    """
    path = f"/historical-candle/{instrument_key}/{unit}/{interval}/{to_date}"
    if from_date:
        path += f"/{from_date}"

    return await _request(
        "GET",
        path,
        base_url=V3_BASE_URL,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_intraday_candles(
    access_token: str,
    instrument_key: str,
    unit: str = "minutes",
    interval: int = 3,
) -> dict:
    """Fetch current trading day's intraday candle data from Upstox V3.

    ``GET /v3/historical-candle/intraday/{instrument_key}/{unit}/{interval}``

    Returns the raw response dict with ``data.candles`` array.
    Raises :class:`UpstoxError` on failure.
    """
    path = f"/historical-candle/intraday/{instrument_key}/{unit}/{interval}"

    return await _request(
        "GET",
        path,
        base_url=V3_BASE_URL,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


# ---------------------------------------------------------------------------
# Phase 7.8A — Expired Instruments (V2)
# ---------------------------------------------------------------------------


async def get_expired_expiries(
    access_token: str,
    instrument_key: str,
) -> dict:
    """Fetch all available expiry dates for expired instruments.

    ``GET /v2/expired-instruments/expiries?instrument_key={instrument_key}``

    Returns the raw response dict with ``data``: list of YYYY-MM-DD strings.
    Covers up to ~6 months of historical expiries.
    Requires Upstox Plus plan subscription.
    Raises :class:`UpstoxError` on failure.
    """
    return await _request(
        "GET",
        "/expired-instruments/expiries",
        params={"instrument_key": instrument_key},
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


async def get_expired_option_contracts(
    access_token: str,
    instrument_key: str,
    expiry_date: str,
) -> dict:
    """Fetch expired option contract metadata for a given expiry date.

    ``GET /v2/expired-instruments/option/contract?instrument_key={instrument_key}&expiry_date={expiry_date}``

    Returns the raw response dict with ``data``: list of contract objects.
    Each contract includes authoritative per-instrument metadata:
    ``instrument_key``, ``trading_symbol``, ``lot_size``, ``minimum_lot``,
    ``freeze_quantity``, ``tick_size``, ``strike_price``, ``instrument_type``,
    ``expiry``, ``underlying_key``, ``underlying_type``,
    ``underlying_symbol``, ``segment``, ``exchange``, ``weekly``.

    Historical ``lot_size`` is the authoritative value for that specific
    instrument — it must be stored exactly as returned and never inferred
    from the current lot size or from an effective-date table.

    Requires Upstox Plus plan subscription (error UDAPI1149 if not subscribed).
    Raises :class:`UpstoxError` on failure.
    """
    return await _request(
        "GET",
        "/expired-instruments/option/contract",
        params={"instrument_key": instrument_key, "expiry_date": expiry_date},
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )


# ---------------------------------------------------------------------------
# Phase 7.11 -- Expired Historical Candle Data (V2)
# ---------------------------------------------------------------------------


async def get_expired_historical_candles(
    access_token: str,
    expired_instrument_key: str,
    interval: str,
    to_date: str,
    from_date: str,
) -> dict:
    """Fetch historical candle data for an expired option/future contract.

    ``GET /v2/expired-instruments/historical-candle/{expired_key}/{interval}/{to_date}/{from_date}``

    Returns the raw response dict with ``data.candles`` array.
    Each candle: ``[timestamp, open, high, low, close, volume, open_interest]``
    Timestamps are IST (UTC+5:30).

    ``expired_instrument_key`` is the instrument_key from the expired contracts
    API (e.g. ``NSE_FO|47983|17-04-2025``).

    ``interval`` is one of: 1minute, 3minute, 5minute, 15minute, 30minute, day.

    Requires Upstox Plus plan subscription.
    Raises :class:`UpstoxError` on failure.
    """
    path = (
        f"/expired-instruments/historical-candle/{expired_instrument_key}"
        f"/{interval}/{to_date}/{from_date}"
    )

    return await _request(
        "GET",
        path,
        base_url=BASE_URL,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
    )
