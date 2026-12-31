import logging
from urllib.parse import urlencode

import httpx
from app.config import settings

logger = logging.getLogger(__name__)

BASE_URL = "https://api.upstox.com/v2"
# Upstox API version 3 host (used by the read-only Fund & Margin endpoint).
V3_BASE_URL = "https://api.upstox.com/v3"


# ---------------------------------------------------------------------------
# Provider error boundary — vetted static messages only
# ---------------------------------------------------------------------------
#
# Upstox error bodies are untrusted provider content: they may echo request
# headers, tokens, API keys, auth codes or arbitrary HTML/text. Transport
# exception text may embed URLs and headers too. Neither is ever stored on
# UpstoxError, logged, or returned to a client. Failures carry only:
#   * the upstream HTTP status (safe metadata),
#   * a canonical error-class code (safe metadata, used in logs), and
#   * a vetted static message selected from the mapping below.

UPSTOX_NETWORK_ERROR_MESSAGE = "Could not reach Upstox."
UPSTOX_UNREADABLE_RESPONSE_MESSAGE = "Upstox returned an unreadable (non-JSON) response."
UPSTOX_DEFAULT_ERROR_MESSAGE = "Upstox request failed."

_UPSTOX_STATUS_MESSAGES = {
    400: "Upstox rejected the request.",
    401: "Upstox authentication failed.",
    403: "Upstox authorization failed.",
    404: "Upstox resource was not found.",
    409: "Upstox reported a conflict.",
    422: "Upstox rejected the request parameters.",
    423: "Upstox is in its daily maintenance window.",
    429: "Upstox rate limit reached — try again shortly.",
    500: "Upstox reported an internal error.",
    502: "Upstox is temporarily unavailable.",
    503: "Upstox is temporarily unavailable.",
    504: "Upstox is temporarily unavailable.",
}


def error_code_for_status(status_code: int) -> str:
    """Stable canonical error class for a provider HTTP status (safe metadata)."""
    if status_code in (401, 403):
        return "AUTH_FAILED"
    if status_code == 423:
        return "MAINTENANCE"
    if status_code == 429:
        return "RATE_LIMITED"
    if status_code == 400:
        return "BAD_REQUEST"
    if status_code == 404:
        return "NOT_FOUND"
    if status_code in (500, 502, 503, 504):
        return "UPSTREAM_UNAVAILABLE"
    return "UPSTREAM_ERROR"


def error_message_for_status(status_code: int) -> str:
    """Vetted static message for a provider HTTP status."""
    return _UPSTOX_STATUS_MESSAGES.get(status_code, UPSTOX_DEFAULT_ERROR_MESSAGE)


class UpstoxError(Exception):
    """An Upstox API call failed.

    Carries the upstream HTTP status and a *vetted static* message. Raw
    provider response bodies and raw network exception text are never stored
    here (log the stable event code + status instead).

    ``is_network_error`` marks transport failures; the legacy message-prefix
    check is kept for callers that construct ``UpstoxError(502, "Could not
    reach Upstox: ...")`` directly.
    """

    def __init__(self, status_code: int, message: str, *, network_error: bool = False):
        super().__init__(f"Upstox API error ({status_code}): {message}")
        self.status_code = status_code
        self.message = message
        self.is_network_error = bool(network_error) or (
            status_code == 502 and str(message).startswith("Could not reach Upstox")
        )


async def _request(method: str, path: str, base_url: str = BASE_URL, **kwargs) -> dict:
    resp: httpx.Response | None = None
    network_error = False
    unexpected_transport_error = False
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.request(method, f"{base_url}{path}", **kwargs)
    except httpx.RequestError:
        # The transport exception must not remain attached to the raised error
        # (not even as __context__): raising happens OUTSIDE the except block
        # so no implicit exception context is created.
        network_error = True
    except Exception:  # pylint: disable=broad-exception-caught  # provider boundary: never expose an unexpected transport exception
        # Any other transport/provider exception may carry raw request URLs,
        # headers, or provider text. Reduce it to a static error after leaving
        # the handler so no exception context is attached.
        unexpected_transport_error = True

    if network_error:
        logger.error(
            "Could not reach Upstox",
            extra={
                "event": "upstox.request.network_error",
                "method": method,
                "path": path,
                "upstream_status": 502,
                "error_code": "NETWORK_ERROR",
            },
        )
        raise UpstoxError(502, UPSTOX_NETWORK_ERROR_MESSAGE, network_error=True)

    if unexpected_transport_error:
        logger.error(
            "Upstox request failed unexpectedly",
            extra={
                "event": "upstox.request.unexpected_error",
                "method": method,
                "path": path,
                "upstream_status": 502,
                "error_code": "UNEXPECTED_ERROR",
            },
        )
        raise UpstoxError(502, UPSTOX_DEFAULT_ERROR_MESSAGE)

    assert resp is not None

    if resp.status_code >= 400:
        # Never log or propagate the provider response body.
        logger.error(
            "Upstox request failed",
            extra={
                "event": "upstox.request.failed",
                "method": method,
                "path": path,
                "upstream_status": resp.status_code,
                "error_code": error_code_for_status(resp.status_code),
            },
        )
        raise UpstoxError(
            resp.status_code, error_message_for_status(resp.status_code)
        )

    unreadable = False
    data: dict = {}
    try:
        data = resp.json()
    except Exception:  # pylint: disable=broad-exception-caught  # provider boundary: any response-decoding failure is treated as unreadable
        # JSONDecodeError.doc contains the raw provider body (and other
        # decoding failures may carry provider text). Leave the except block
        # before raising so that exception cannot become __context__.
        unreadable = True

    if unreadable:
        logger.error(
            "Upstox returned a non-JSON response",
            extra={
                "event": "upstox.request.unreadable_response",
                "method": method,
                "path": path,
                "upstream_status": resp.status_code,
                "error_code": "UNREADABLE_RESPONSE",
            },
        )
        raise UpstoxError(502, UPSTOX_UNREADABLE_RESPONSE_MESSAGE)

    return data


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
        # Do not log provider response keys or values.
        logger.error(
            "Upstox token response missing access token",
            extra={"event": "upstox.token.missing_access_token"},
        )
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
