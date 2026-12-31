"""Independent-audit regression: Upstox provider-error leakage boundary (PR #233).

Drives the REAL code path — ``upstox._request()`` -> ``UpstoxAdapter`` ->
``BrokerError`` -> auth callback redirect / API routes — against respx-mocked
provider responses whose bodies (and transport exceptions) embed credential
shaped sentinels. Asserts that:

  * raw provider response bodies are never stored on ``UpstoxError``, logged,
    chained into a traceback, or returned to a client;
  * raw network exception text is never stored, logged or chained;
  * the adapter maps real provider failures to the canonical code with a
    vetted static message only;
  * the OAuth callback redirect carries only a vetted static login-failure
    message selected by the canonical code;
  * API routes derive user-facing text from the canonical code only, even if a
    raw BrokerError.message were ever supplied.

No BrokerError is constructed directly in the provider/callback tests: the
failure always originates from a mocked HTTP response through ``_request()``.
"""

from __future__ import annotations

import logging
import traceback
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
import respx
from fastapi import HTTPException

import app.routers.auth as auth_mod
from app.brokers.adapters.upstox.adapter import UpstoxAdapter
from app.brokers.domain.errors import (
    BrokerError,
    BrokerErrorCode,
    user_message_for,
)
from app.config import settings
from app.services import upstox

from tests._auth_callback_harness import (  # noqa: F401  (fixtures)
    USER_A_KEY,
    USER_A_SECRET,
    TestSession,
    auth_db,
    bound_state,
    db,
    engine,
    make_bound_session,
    make_user,
    no_cli_token_cache,
    store_user_credentials,
    tmp_db_path,
)

# Credential-shaped sentinels placed inside provider bodies / transport text.
BODY_SENTINELS = (
    "UPSTOX_ACCESS_TOKEN_SENTINEL",
    "UPSTOX_REFRESH_TOKEN_SENTINEL",
    "UPSTOX_API_KEY_SENTINEL",
    "UPSTOX_API_SECRET_SENTINEL",
    "UPSTOX_AUTH_CODE_SENTINEL",
    "UPSTOX_CIPHERTEXT_SENTINEL",
)
PROVIDER_TEXT = "provider echoed: " + " ".join(BODY_SENTINELS)
TRANSPORT_SENTINEL = "UPSTOX_TRANSPORT_TEXT_SENTINEL"
NETWORK_URL_SENTINEL = (
    "https://network-url-sentinel.invalid/upstox-transport-path"
)
ALL_SENTINELS = (*BODY_SENTINELS, TRANSPORT_SENTINEL, NETWORK_URL_SENTINEL)
TOKEN_URL = f"{upstox.BASE_URL}/login/authorization/token"
PROFILE_URL = f"{upstox.BASE_URL}/user/profile"
CHAIN_URL = f"{upstox.BASE_URL}/option/chain"


def _error_body() -> dict:
    return {
        "status": "error",
        "errors": [
            {
                "errorCode": "UDAPI10000",
                "message": PROVIDER_TEXT,
                "data": {"echo": PROVIDER_TEXT},
            }
        ],
    }


def _assert_sentinels_absent(text: str, *, extra=()) -> None:
    for marker in (*ALL_SENTINELS, *extra):
        assert marker not in text, f"{marker} leaked"


def _assert_no_sentinels_in_logs(caplog, *, extra=()) -> None:
    _assert_sentinels_absent(caplog.text, extra=extra)
    for record in caplog.records:
        fields = repr(record.__dict__)
        _assert_sentinels_absent(fields, extra=extra)
        # No provider/transport exception is ever attached to our log records.
        if record.name in ("app.services.upstox", "app.routers.auth"):
            assert record.exc_info is None
            assert record.exc_text is None


def _assert_no_sentinels_in_all_log_records(
    caplog, *, extra=(), forbid_exc_info: bool = False
) -> None:
    """Check rendered text, every record field, and any attached traceback."""
    _assert_sentinels_absent(caplog.text, extra=extra)
    for record in caplog.records:
        _assert_sentinels_absent(repr(record.__dict__), extra=extra)
        _assert_sentinels_absent(record.getMessage(), extra=extra)
        if record.exc_info:
            rendered = "".join(traceback.format_exception(*record.exc_info))
            _assert_sentinels_absent(rendered, extra=extra)
        if forbid_exc_info:
            assert record.exc_info is None
            assert record.exc_text is None


def _assert_exception_graph_clean(exc: BaseException, *, extra=()) -> None:
    """Walk the complete exception graph and every payload it can expose.

    No sentinel may appear in the exception's string/repr, args, any
    attribute (including ``__dict__`` entries such as ``doc``/``message``),
    nested values, or the ``__cause__``/``__context__`` chain.
    """
    seen: set[int] = set()

    def _check_value(value, depth: int = 0) -> None:
        if value is None or depth > 12:
            return
        if isinstance(value, BaseException):
            _walk_exception(value)
            return
        if isinstance(value, str):
            _assert_sentinels_absent(value, extra=extra)
            return
        if isinstance(value, (bytes, bytearray)):
            _assert_sentinels_absent(
                bytes(value).decode("utf-8", errors="replace"), extra=extra
            )
            return
        if id(value) in seen:
            return
        if isinstance(value, dict):
            seen.add(id(value))
            for key, item in value.items():
                _check_value(key, depth + 1)
                _check_value(item, depth + 1)
            return
        if isinstance(value, (list, tuple, set, frozenset)):
            seen.add(id(value))
            for item in value:
                _check_value(item, depth + 1)
            return
        seen.add(id(value))
        try:
            rendered = repr(value)
        except Exception:  # pylint: disable=broad-exception-caught  # diagnostic helper only
            return
        _assert_sentinels_absent(rendered, extra=extra)

    def _walk_exception(current: BaseException) -> None:
        if id(current) in seen:
            return
        seen.add(id(current))
        _assert_sentinels_absent(type(current).__name__, extra=extra)
        _assert_sentinels_absent(str(current), extra=extra)
        _assert_sentinels_absent(repr(current), extra=extra)
        for arg in current.args:
            _check_value(arg)
        for attr_name in dir(current):
            if attr_name.startswith("__") and attr_name not in (
                "__cause__",
                "__context__",
                "__notes__",
                "__dict__",
            ):
                continue
            if attr_name == "__traceback__":
                continue
            try:
                attr_value = getattr(current, attr_name)
            except Exception:  # pylint: disable=broad-exception-caught  # diagnostic helper only
                continue
            if callable(attr_value):
                continue
            _check_value(attr_value)
        try:
            instance_dict = object.__getattribute__(current, "__dict__")
        except AttributeError:
            instance_dict = None
        if isinstance(instance_dict, dict):
            _check_value(instance_dict)
        notes = getattr(current, "__notes__", None)
        if notes:
            _check_value(notes)
        _walk_exception(current.__cause__) if current.__cause__ else None
        _walk_exception(current.__context__) if current.__context__ else None

    _walk_exception(exc)
    _assert_sentinels_absent(
        "".join(traceback.format_exception(exc)), extra=extra
    )


def _upstox_records(caplog):
    return [r for r in caplog.records if r.name == "app.services.upstox"]


# ---------------------------------------------------------------------------
# upstox._request: HTTP error bodies
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [400, 401, 403, 404, 409, 422, 423, 429, 500, 502, 503, 504],
)
async def test_request_http_error_never_stores_logs_or_chains_provider_body(
    status, caplog
):
    route = respx.get(PROFILE_URL).mock(
        return_value=httpx.Response(status, json=_error_body())
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")

    assert route.called
    exc = exc_info.value
    assert exc.status_code == status
    assert exc.message == upstox.error_message_for_status(status)
    assert exc.is_network_error is False
    # Nothing is chained that could resurface the body.
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent("".join(traceback.format_exception(exc)))
    _assert_sentinels_absent(str(exc))

    records = _upstox_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.event == "upstox.request.failed"
    assert record.method == "GET"
    assert record.path == "/user/profile"
    assert record.upstream_status == status
    assert record.error_code == upstox.error_code_for_status(status)
    assert record.getMessage() == "Upstox request failed"
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_request_plaintext_provider_body_never_leaks(caplog):
    body = f"<html><body>Bad gateway echoed {PROVIDER_TEXT}</body></html>"
    respx.get(PROFILE_URL).mock(return_value=httpx.Response(502, text=body))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")

    assert exc_info.value.status_code == 502
    assert exc_info.value.message == "Upstox is temporarily unavailable."
    _assert_sentinels_absent("".join(traceback.format_exception(exc_info.value)))
    records = _upstox_records(caplog)
    assert [r.event for r in records] == ["upstox.request.failed"]
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_request_network_error_text_is_never_stored_logged_or_chained(caplog):
    transport_error = httpx.ConnectError(
        f"dial failed for {NETWORK_URL_SENTINEL} "
        f"Authorization: Bearer {PROVIDER_TEXT} {TRANSPORT_SENTINEL}"
    )
    respx.get(PROFILE_URL).mock(side_effect=transport_error)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.message == upstox.UPSTOX_NETWORK_ERROR_MESSAGE
    assert exc.is_network_error is True
    assert exc.__cause__ is None
    # Raised outside the except block: no raw transport exception is attached
    # even as __context__, so nothing can resurface through exception graphs.
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    formatted = "".join(traceback.format_exception(exc))
    _assert_sentinels_absent(formatted)
    _assert_sentinels_absent(str(exc))

    records = _upstox_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.event == "upstox.request.network_error"
    assert record.error_code == "NETWORK_ERROR"
    assert record.upstream_status == 502
    assert record.getMessage() == "Could not reach Upstox"
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_request_non_json_success_body_is_never_stored_or_logged(caplog):
    respx.get(PROFILE_URL).mock(
        return_value=httpx.Response(200, text=f"<html>{PROVIDER_TEXT}</html>")
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.message == upstox.UPSTOX_UNREADABLE_RESPONSE_MESSAGE
    assert exc.__cause__ is None
    # JSONDecodeError.doc would otherwise carry the provider body via
    # __context__ even when raised with `from None`.
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent("".join(traceback.format_exception(exc)))
    records = _upstox_records(caplog)
    assert [r.event for r in records] == ["upstox.request.unreadable_response"]
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_request_unexpected_transport_exception_is_sanitized(caplog):
    # A non-httpx exception raised by the transport may carry raw URLs,
    # headers, or provider text. It must be reduced to a static UpstoxError
    # with no exception context attached.
    respx.get(PROFILE_URL).mock(
        side_effect=RuntimeError(
            f"{PROVIDER_TEXT} {TRANSPORT_SENTINEL} {NETWORK_URL_SENTINEL}"
        )
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.message == upstox.UPSTOX_DEFAULT_ERROR_MESSAGE
    assert exc.is_network_error is False
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent("".join(traceback.format_exception(exc)))
    records = _upstox_records(caplog)
    assert len(records) == 1
    assert records[0].event == "upstox.request.unexpected_error"
    assert records[0].error_code == "UNEXPECTED_ERROR"
    assert records[0].getMessage() == "Upstox request failed unexpectedly"
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_request_unexpected_json_decoder_exception_is_sanitized(
    caplog, monkeypatch
):
    def _breaking_json(_self, **_kwargs):
        raise RuntimeError(
            f"{PROVIDER_TEXT} {TRANSPORT_SENTINEL} {NETWORK_URL_SENTINEL}"
        )

    monkeypatch.setattr(httpx.Response, "json", _breaking_json)
    respx.get(PROFILE_URL).mock(
        return_value=httpx.Response(200, content=b"{}")
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.message == upstox.UPSTOX_UNREADABLE_RESPONSE_MESSAGE
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent("".join(traceback.format_exception(exc)))
    records = _upstox_records(caplog)
    assert [r.event for r in records] == ["upstox.request.unreadable_response"]
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_token_exchange_missing_access_token_does_not_log_keys_or_values(
    caplog,
):
    # A 200 response that echoes secrets in keys/values but lacks access_token.
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "error",
                "UPSTOX_ACCESS_TOKEN_SENTINEL": PROVIDER_TEXT,
                "echo": PROVIDER_TEXT,
            },
        )
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.exchange_code_for_token(
                "UPSTOX_AUTH_CODE_SENTINEL",
                client_id="UPSTOX_API_KEY_SENTINEL",
                client_secret="UPSTOX_API_SECRET_SENTINEL",
            )

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.message == "Upstox token response did not include an access token"
    _assert_sentinels_absent("".join(traceback.format_exception(exc)))
    records = _upstox_records(caplog)
    assert len(records) == 1
    assert records[0].event == "upstox.token.missing_access_token"
    assert records[0].getMessage() == "Upstox token response missing access token"
    _assert_no_sentinels_in_logs(caplog)


# ---------------------------------------------------------------------------
# Adapter: real UpstoxError -> canonical BrokerError with static message
# ---------------------------------------------------------------------------


ADAPTER_CASES = [
    (401, BrokerErrorCode.TOKEN_EXPIRED, "Upstox session expired or unauthorized."),
    (403, BrokerErrorCode.TOKEN_EXPIRED, "Upstox session expired or unauthorized."),
    (423, BrokerErrorCode.MAINTENANCE, "Upstox is in its daily maintenance window."),
    (429, BrokerErrorCode.RATE_LIMITED, "Upstox rate limit reached — try again shortly."),
    (400, BrokerErrorCode.UPSTREAM_ERROR, "Upstox request failed. Please try again later."),
    (500, BrokerErrorCode.UPSTREAM_ERROR, "Upstox request failed. Please try again later."),
    (502, BrokerErrorCode.UPSTREAM_ERROR, "Upstox request failed. Please try again later."),
]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected_code,expected_message", ADAPTER_CASES)
async def test_adapter_maps_real_provider_failure_to_static_canonical_error(
    status, expected_code, expected_message, caplog
):
    route = respx.get(CHAIN_URL).mock(
        return_value=httpx.Response(status, json=_error_body())
    )
    adapter = UpstoxAdapter(access_token="tok")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(BrokerError) as exc_info:
            await adapter.get_option_chain("NIFTY", "2026-01-08")

    assert route.called
    err = exc_info.value
    assert err.code is expected_code
    assert err.message == expected_message
    assert err.status_code == status
    # No sentinel in the error, its canonical user message, or the chained
    # traceback (BrokerError -> UpstoxError -> suppressed context).
    rendered = "".join(traceback.format_exception(err))
    _assert_sentinels_absent(rendered)
    _assert_sentinels_absent(str(err))
    _assert_sentinels_absent(user_message_for(err.code))
    _assert_sentinels_absent(user_message_for(err))
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_adapter_maps_real_network_failure_to_static_network_error(caplog):
    respx.get(CHAIN_URL).mock(
        side_effect=httpx.ConnectError(
            f"connect failed: {NETWORK_URL_SENTINEL} {PROVIDER_TEXT} "
            f"{TRANSPORT_SENTINEL}"
        )
    )
    adapter = UpstoxAdapter(access_token="tok")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(BrokerError) as exc_info:
            await adapter.get_option_chain("NIFTY", "2026-01-08")

    err = exc_info.value
    assert err.code is BrokerErrorCode.NETWORK_ERROR
    assert err.message == "Could not reach Upstox. Please try again."
    assert err.status_code == 502
    _assert_sentinels_absent("".join(traceback.format_exception(err)))
    assert "upstox.request.network_error" in [r.event for r in _upstox_records(caplog)]
    _assert_no_sentinels_in_logs(caplog)


@respx.mock
@pytest.mark.asyncio
async def test_adapter_maps_non_json_success_to_static_upstream_error(caplog):
    respx.get(CHAIN_URL).mock(
        return_value=httpx.Response(200, text=f"<html>{PROVIDER_TEXT}</html>")
    )
    adapter = UpstoxAdapter(access_token="tok")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(BrokerError) as exc_info:
            await adapter.get_option_chain("NIFTY", "2026-01-08")

    err = exc_info.value
    assert err.code is BrokerErrorCode.UPSTREAM_ERROR
    assert err.message == "Upstox request failed. Please try again later."
    _assert_sentinels_absent("".join(traceback.format_exception(err)))
    _assert_no_sentinels_in_logs(caplog)


# ---------------------------------------------------------------------------
# OAuth callback: real path (real adapter + real gateway) -> static redirect
# ---------------------------------------------------------------------------


CALLBACK_CASES = [
    (401, "Upstox authentication failed. Please try again."),
    (403, "Upstox authentication failed. Please try again."),
    (429, "Upstox rate limit reached. Please try again shortly."),
    (423, "Upstox is currently unavailable for maintenance. Please try again later."),
    (400, "Upstox login failed. Please try again later."),
    (500, "Upstox login failed. Please try again later."),
    (502, "Upstox login failed. Please try again later."),
]


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected_login_error", CALLBACK_CASES)
async def test_callback_real_token_exchange_failure_redirects_with_vetted_message(
    status, expected_login_error, db, auth_db, caplog
):
    user = make_user(db, f"leak-callback-{status}")
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    sid = make_bound_session(db, user, create_record=True)
    state = bound_state(sid)

    route = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(status, json=_error_body())
    )
    profile_route = respx.get(PROFILE_URL).mock(
        return_value=httpx.Response(500, json=_error_body())
    )
    with caplog.at_level(logging.DEBUG):
        resp = await auth_mod.callback(
            code="UPSTOX_AUTH_CODE_SENTINEL", state=state, broker="UPSTOX"
        )

    assert route.called
    assert not profile_route.called, "exchange failure must short-circuit"
    assert resp.status_code == 307
    location = resp.headers["location"]
    assert location == (
        f"{settings.FRONTEND_ORIGIN}?login_error={quote(expected_login_error)}"
    )
    _assert_sentinels_absent(location, extra=(USER_A_KEY, USER_A_SECRET))
    assert "provider echoed" not in location

    auth_recs = [
        r
        for r in caplog.records
        if getattr(r, "event", None) == "auth.callback.token_exchange_failed"
    ]
    assert len(auth_recs) == 1
    assert auth_recs[0].status_code == status
    assert "upstox.request.failed" in [r.event for r in _upstox_records(caplog)]
    _assert_no_sentinels_in_logs(caplog, extra=(USER_A_KEY, USER_A_SECRET))


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile_status,expected_login_error",
    [
        (401, "Upstox authentication failed. Please try again."),
        (429, "Upstox rate limit reached. Please try again shortly."),
        (423, "Upstox is currently unavailable for maintenance. Please try again later."),
        (502, "Upstox login failed. Please try again later."),
    ],
)
async def test_callback_real_profile_failure_redirects_with_vetted_message(
    profile_status, expected_login_error, db, auth_db, caplog
):
    user = make_user(db, f"leak-profile-{profile_status}")
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    sid = make_bound_session(db, user, create_record=True)
    state = bound_state(sid)

    token_route = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "access_token": "UPSTOX_ACCESS_TOKEN_SENTINEL",
            },
        )
    )
    profile_route = respx.get(PROFILE_URL).mock(
        return_value=httpx.Response(profile_status, json=_error_body())
    )
    with caplog.at_level(logging.DEBUG):
        resp = await auth_mod.callback(
            code="UPSTOX_AUTH_CODE_SENTINEL", state=state, broker="UPSTOX"
        )

    assert token_route.called and profile_route.called
    assert resp.status_code == 307
    location = resp.headers["location"]
    assert location == (
        f"{settings.FRONTEND_ORIGIN}?login_error={quote(expected_login_error)}"
    )
    _assert_sentinels_absent(location, extra=(USER_A_KEY, USER_A_SECRET))
    _assert_no_sentinels_in_logs(caplog, extra=(USER_A_KEY, USER_A_SECRET))


# ---------------------------------------------------------------------------
# Vetted user-message mapping
# ---------------------------------------------------------------------------


def test_user_message_for_is_vetted_static_and_code_keyed():
    for code in BrokerErrorCode:
        message = user_message_for(code)
        assert isinstance(message, str) and message
        assert "\n" not in message
        # Every canonical code resolves to the exact same vetted text whether
        # passed as code, str, or a BrokerError carrying arbitrary raw text.
        assert user_message_for(code.value) == message
        assert user_message_for(BrokerError(code, PROVIDER_TEXT)) == message
        _assert_sentinels_absent(message)

    assert user_message_for("NOT_A_CODE") == "Broker request failed. Please try again later."
    assert user_message_for("NOT_A_CODE") == user_message_for(None)


def test_callback_login_error_message_is_code_keyed_and_never_echoes_raw_text():
    cases = {
        BrokerErrorCode.AUTH_REQUIRED: "Upstox authentication failed. Please try again.",
        BrokerErrorCode.TOKEN_EXPIRED: "Upstox authentication failed. Please try again.",
        BrokerErrorCode.RATE_LIMITED: "Upstox rate limit reached. Please try again shortly.",
        BrokerErrorCode.MAINTENANCE: (
            "Upstox is currently unavailable for maintenance. Please try again later."
        ),
        BrokerErrorCode.NETWORK_ERROR: "Could not reach Upstox. Please try again.",
        BrokerErrorCode.UPSTREAM_ERROR: "Upstox login failed. Please try again later.",
    }
    for code, expected in cases.items():
        got = auth_mod._broker_login_error_message(code)
        assert got == expected
        _assert_sentinels_absent(got)
    assert auth_mod._broker_login_error_message("NOT_A_CODE") == (
        "Broker login failed. Please try again later."
    )
    assert auth_mod._broker_login_error_message(
        BrokerError(BrokerErrorCode.ORDER_REJECTED, PROVIDER_TEXT)
    ) == "Broker login failed. Please try again later."


# ---------------------------------------------------------------------------
# Route defense-in-depth: raw BrokerError.message is never reflected
# ---------------------------------------------------------------------------


class _RaisingAdapter:
    def __init__(self, exc: BrokerError):
        self._exc = exc

    async def get_option_chain(self, *_args, **_kwargs):
        raise self._exc


class _RaisingGateway:
    def __init__(self, exc: BrokerError):
        self._exc = exc

    def create(self, *_args, **_kwargs):
        return _RaisingAdapter(self._exc)


def _raw_broker_error(code=BrokerErrorCode.UPSTREAM_ERROR, status=502):
    return BrokerError(code, f"provider echoed {PROVIDER_TEXT}", status_code=status)


@pytest.mark.asyncio
async def test_chains_call_upstox_never_reflects_raw_broker_error_message():
    from app.routers.chains import call_upstox

    async def boom():
        raise _raw_broker_error()

    with pytest.raises(HTTPException) as exc_info:
        await call_upstox(boom())
    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == (
        "Upstox API error (502): Broker request failed. Please try again later."
    )
    _assert_sentinels_absent(str(exc_info.value.detail))


@pytest.mark.asyncio
async def test_live_gex_fetch_chain_never_reflects_raw_broker_error_message(
    monkeypatch,
):
    from app.routers import live_gex

    monkeypatch.setattr(live_gex, "gateway", _RaisingGateway(_raw_broker_error()))
    with pytest.raises(HTTPException) as exc_info:
        await live_gex._fetch_chain("NIFTY", "2026-01-08", "tok")
    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == (
        "Upstox API error (502): Broker request failed. Please try again later."
    )
    _assert_sentinels_absent(str(exc_info.value.detail))


@pytest.mark.asyncio
async def test_gex_trigger_capture_never_reflects_raw_broker_error_message(
    monkeypatch,
):
    from app.routers import gex

    # trigger_capture resolves the gateway singleton at call time via
    # ``from app.brokers.gateway import gateway``. The package attribute
    # ``app.brokers.gateway`` is the singleton itself, so patch the module.
    import sys

    gateway_module = sys.modules["app.brokers.gateway"]
    monkeypatch.setattr(
        gateway_module, "gateway", _RaisingGateway(_raw_broker_error())
    )
    monkeypatch.setattr(gex, "require_session", lambda _user: "user-1")
    with pytest.raises(HTTPException) as exc_info:
        await gex.trigger_capture(
            symbol="NIFTY",
            expiry_date="2026-01-08",
            session_id=None,
            user=SimpleNamespace(access_token="tok"),
            db=None,
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == (
        "Upstox API error: Broker request failed. Please try again later."
    )
    _assert_sentinels_absent(str(exc_info.value.detail))


@pytest.mark.asyncio
async def test_paper_price_resolvers_never_reflect_raw_broker_error_message(
    monkeypatch,
):
    from app.routers import paper

    leg = SimpleNamespace(
        expiration_date="2026-01-08", strike_price=25000.0, option_type="CE"
    )
    position = SimpleNamespace(
        symbol="NIFTY", expiry="2026-01-08", strike=25000.0, option_type="CE"
    )
    for code, status in (
        (BrokerErrorCode.UPSTREAM_ERROR, 502),
        (BrokerErrorCode.RATE_LIMITED, 429),
        (BrokerErrorCode.NETWORK_ERROR, 502),
    ):
        monkeypatch.setattr(
            paper, "gateway", _RaisingGateway(_raw_broker_error(code, status))
        )
        with pytest.raises(paper.PaperExecutionError) as single_exc:
            await paper.resolve_market_prices("tok", "NIFTY", [leg])
        assert single_exc.value.code == "EXECUTION_FAILED"
        assert single_exc.value.message == (
            f"Could not load market data for NIFTY: {user_message_for(code)}"
        )
        _assert_sentinels_absent(str(single_exc.value.message))

        with pytest.raises(paper.PaperExecutionError) as bulk_exc:
            await paper.resolve_bulk_market_prices("tok", [position])
        assert bulk_exc.value.code == "EXECUTION_FAILED"
        assert bulk_exc.value.message == (
            f"Could not load market data: {user_message_for(code)}"
        )
        _assert_sentinels_absent(str(bulk_exc.value.message))

# ---------------------------------------------------------------------------
# Complete exception graph: upstox.py HTTP errors also carry no context
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.asyncio
async def test_request_http_error_exception_graph_is_clean(caplog):
    respx.get(PROFILE_URL).mock(return_value=httpx.Response(400, json=_error_body()))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(upstox.UpstoxError) as exc_info:
            await upstox.get_broker_profile("tok")
    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_no_sentinels_in_logs(caplog)


# ---------------------------------------------------------------------------
# Legacy UpstoxClient (ingestion/backfill pipeline client)
# ---------------------------------------------------------------------------

LEGACY_EXPIRIES_URL = "https://api.upstox.com/v2/expired-instruments/expiries"


class _LegacyStaticTokenProvider:
    def __init__(self, token: str = "UPSTOX_ACCESS_TOKEN_SENTINEL"):
        self._token = token

    def get_token(self) -> str | None:
        return self._token


def _legacy_client(max_attempts: int = 1):
    from app.services.upstox_client import RetryPolicy, UpstoxClient

    async def _no_sleep(_delay: float) -> None:
        return None

    return UpstoxClient(
        token_provider=_LegacyStaticTokenProvider(),
        retry_policy=RetryPolicy(
            max_attempts=max_attempts,
            base_delay=0.01,
            max_delay=0.01,
            jitter=0.0,
        ),
        async_sleep_fn=_no_sleep,
    )


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, exc_type, category_name",
    [
        (400, "UpstoxValidationError", "BAD_REQUEST"),
        (401, "UpstoxAuthenticationError", "AUTH_EXPIRED"),
        (403, "UpstoxClientError", "FORBIDDEN"),
        (404, "UpstoxNotFoundError", "NOT_FOUND"),
        (422, "UpstoxClientError", "UNKNOWN"),
        (429, "UpstoxRateLimitError", "RATE_LIMIT"),
        (500, "UpstoxServerError", "SERVER_ERROR"),
        (503, "UpstoxServerError", "SERVER_ERROR"),
    ],
)
async def test_legacy_client_http_errors_never_expose_provider_text_or_context(
    status, exc_type, category_name, caplog
):
    from app.services import upstox_client as legacy

    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(status, json=_error_body())
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(getattr(legacy, exc_type)) as exc_info:
            await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert exc.category.value == category_name
    if status != 429:
        assert exc.status_code == status
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc, extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(str(exc), extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))
    for record in caplog.records:
        _assert_sentinels_absent(repr(record.__dict__), extra=(TRANSPORT_SENTINEL,))
        assert record.exc_info is None


@respx.mock
@pytest.mark.asyncio
async def test_legacy_client_preserves_udapi1149_entitlement_classification(caplog):
    from app.services import upstox_client as legacy

    body = {
        "status": "error",
        "errors": [
            {
                "errorCode": "UDAPI1149",
                "message": PROVIDER_TEXT,
                "data": {"echo": PROVIDER_TEXT},
            }
        ],
    }
    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(403, json=body)
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(legacy.UpstoxEntitlementError) as exc_info:
            await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert exc.category == legacy.ErrorCategory.ENTITLEMENT_REQUIRED
    assert exc.error_code == "UDAPI1149"
    assert exc.status_code == 403
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc, extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))


@respx.mock
@pytest.mark.asyncio
async def test_legacy_client_entitlement_heuristic_never_stores_provider_text(caplog):
    from app.services import upstox_client as legacy

    body = {
        "status": "error",
        "errors": [
            {
                "errorCode": "UDAPI9999",
                "message": f"Upstox Plus subscription required. {PROVIDER_TEXT}",
            }
        ],
    }
    respx.get(LEGACY_EXPIRIES_URL).mock(return_value=httpx.Response(400, json=body))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(legacy.UpstoxEntitlementError) as exc_info:
            await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert exc.error_code is None  # unvetted provider code is not retained
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc, extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport_error, expected_message",
    [
        (
            httpx.ConnectError(
                f"dial failed {PROVIDER_TEXT} {TRANSPORT_SENTINEL} "
                f"{NETWORK_URL_SENTINEL}"
            ),
            "Could not reach Upstox.",
        ),
        (
            httpx.ReadTimeout(
                f"timeout {PROVIDER_TEXT} {TRANSPORT_SENTINEL} "
                f"{NETWORK_URL_SENTINEL}"
            ),
            "Upstox request timed out.",
        ),
    ],
)
async def test_legacy_client_transport_errors_never_expose_transport_text(
    transport_error, expected_message, caplog
):
    from app.services import upstox_client as legacy

    respx.get(LEGACY_EXPIRIES_URL).mock(side_effect=transport_error)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(legacy.UpstoxNetworkError) as exc_info:
            await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert exc.category == legacy.ErrorCategory.NETWORK
    assert exc.message == expected_message
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc, extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(str(exc), extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))
    for record in caplog.records:
        assert record.exc_info is None


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, exc_type, category_name, expected_message",
    [
        (400, "UpstoxValidationError", "BAD_REQUEST", "Upstox rejected the request (HTTP 400)."),
        (401, "UpstoxAuthenticationError", "AUTH_EXPIRED", "Upstox authentication failed (HTTP 401)."),
        (403, "UpstoxClientError", "FORBIDDEN", "Upstox authorization failed (HTTP 403)."),
        (404, "UpstoxNotFoundError", "NOT_FOUND", "Upstox resource was not found (HTTP 404)."),
        (429, "UpstoxRateLimitError", "RATE_LIMIT", "Rate limit exceeded after 1 attempts"),
        (500, "UpstoxServerError", "SERVER_ERROR", "Server error 500 after 1 attempts"),
        (503, "UpstoxServerError", "SERVER_ERROR", "Server error 503 after 1 attempts"),
    ],
)
async def test_legacy_client_plaintext_html_error_bodies_never_leak(
    status, exc_type, category_name, expected_message, caplog
):
    from app.services import upstox_client as legacy

    body = (
        f"<html><body>gateway error {PROVIDER_TEXT} {TRANSPORT_SENTINEL} "
        f"{NETWORK_URL_SENTINEL}</body></html>"
    )
    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(status, text=body)
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(getattr(legacy, exc_type)) as exc_info:
            await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert exc.category.value == category_name
    assert exc.message == expected_message
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent(str(exc))
    _assert_no_sentinels_in_logs(caplog)
    for record in caplog.records:
        assert record.exc_info is None


@respx.mock
@pytest.mark.asyncio
async def test_legacy_client_unexpected_transport_exception_never_leaks(caplog):
    from app.services import upstox_client as legacy

    respx.get(LEGACY_EXPIRIES_URL).mock(
        side_effect=RuntimeError(
            f"unexpected transport failure {PROVIDER_TEXT} "
            f"{TRANSPORT_SENTINEL} {NETWORK_URL_SENTINEL}"
        )
    )
    client = _legacy_client()
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(legacy.UpstoxClientError) as exc_info:
            await client.get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert exc.category == legacy.ErrorCategory.UNKNOWN
    assert exc.message == "Unexpected Upstox client error."
    assert exc.status_code is None
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent(str(exc))
    _assert_no_sentinels_in_logs(caplog)
    for record in caplog.records:
        assert record.exc_info is None
    assert client.metrics.total_requests == 1
    assert client.metrics.failed_requests == 1
    assert client.metrics.successful_requests == 0


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, exc_type, category_name, expected_message",
    [
        (500, "UpstoxServerError", "SERVER_ERROR", "Server error 500 after 3 attempts"),
        (503, "UpstoxServerError", "SERVER_ERROR", "Server error 503 after 3 attempts"),
        (429, "UpstoxRateLimitError", "RATE_LIMIT", "Rate limit exceeded after 3 attempts"),
    ],
)
async def test_legacy_client_retry_exhaustion_stays_sanitized(
    status, exc_type, category_name, expected_message, caplog
):
    from app.services import upstox_client as legacy

    calls = {"count": 0}

    def _handler(_request):
        calls["count"] += 1
        return httpx.Response(
            status,
            text=f"<html>{PROVIDER_TEXT} {TRANSPORT_SENTINEL} {NETWORK_URL_SENTINEL}</html>",
            headers={"Retry-After": "7"} if status == 429 else None,
        )

    respx.get(LEGACY_EXPIRIES_URL).mock(side_effect=_handler)
    client = _legacy_client(max_attempts=3)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(getattr(legacy, exc_type)) as exc_info:
            await client.get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert calls["count"] == 3
    assert exc.category.value == category_name
    assert exc.message == expected_message
    if status == 429:
        assert exc.retry_after == 7.0
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent(str(exc))
    _assert_no_sentinels_in_logs(caplog)
    for record in caplog.records:
        assert record.exc_info is None
    assert client.metrics.total_requests == 3
    assert client.metrics.retry_count == 2
    assert client.metrics.failed_requests == 1
    assert client.metrics.successful_requests == 0


@respx.mock
@pytest.mark.asyncio
async def test_legacy_client_network_retry_exhaustion_stays_sanitized(caplog):
    from app.services import upstox_client as legacy

    calls = {"count": 0}

    def _handler(_request):
        calls["count"] += 1
        raise httpx.ConnectError(
            f"dial failed {NETWORK_URL_SENTINEL} {PROVIDER_TEXT} "
            f"{TRANSPORT_SENTINEL}"
        )

    respx.get(LEGACY_EXPIRIES_URL).mock(side_effect=_handler)
    client = _legacy_client(max_attempts=3)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(legacy.UpstoxNetworkError) as exc_info:
            await client.get_expiries("NSE_INDEX|Nifty 50")

    exc = exc_info.value
    assert calls["count"] == 3
    assert exc.category == legacy.ErrorCategory.NETWORK
    assert exc.message == "Could not reach Upstox."
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc)
    _assert_sentinels_absent(str(exc))
    _assert_no_sentinels_in_logs(caplog)
    for record in caplog.records:
        assert record.exc_info is None
    assert client.metrics.total_requests == 3
    assert client.metrics.network_failures == 3
    assert client.metrics.retry_count == 2
    assert client.metrics.failed_requests == 1
    assert client.metrics.successful_requests == 0


@respx.mock
@pytest.mark.asyncio
async def test_legacy_client_invalid_json_and_error_envelope_never_leak_body(caplog):
    from app.services import upstox_client as legacy

    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(200, text=f"<html>{PROVIDER_TEXT}</html>")
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(legacy.UpstoxResponseError) as exc_info:
            await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")
    exc = exc_info.value
    assert exc.category == legacy.ErrorCategory.MALFORMED_RESPONSE
    assert exc.__cause__ is None
    assert exc.__context__ is None
    _assert_exception_graph_clean(exc, extra=(TRANSPORT_SENTINEL,))
    _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))

    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(
            200,
            json={"status": "error", "errors": [{"message": PROVIDER_TEXT}]},
        )
    )
    with pytest.raises(legacy.UpstoxResponseError) as env_exc:
        await _legacy_client().get_expiries("NSE_INDEX|Nifty 50")
    assert env_exc.value.__context__ is None
    _assert_exception_graph_clean(env_exc.value, extra=(TRANSPORT_SENTINEL,))


# ---------------------------------------------------------------------------
# Downstream propagation: ScenarioMatrixService, BackfillOrchestrator,
# DailyIngestionPipeline results and persisted diagnostics
# ---------------------------------------------------------------------------


@respx.mock
@pytest.mark.asyncio
async def test_scenario_matrix_service_legacy_error_is_static_and_sanitized():
    from app.services.scenario_matrix_service import ScenarioMatrixService
    from app.services.upstox_client import RetryPolicy, UpstoxClient

    service = ScenarioMatrixService(
        client_factory=lambda token: UpstoxClient(
            token_provider=_LegacyStaticTokenProvider(token),
            retry_policy=RetryPolicy(
                max_attempts=1, base_delay=0.01, max_delay=0.01, jitter=0.0
            ),
        )
    )

    respx.get("https://api.upstox.com/v2/option/contract").mock(
        return_value=httpx.Response(400, json=_error_body())
    )
    payload = await service.get_matrix(
        "UPSTOX_ACCESS_TOKEN_SENTINEL", "NIFTY", "2026-12-30"
    )
    assert payload["status"] == "unavailable"
    assert payload["reason"] == "upstream_error"
    _assert_sentinels_absent(repr(payload), extra=(TRANSPORT_SENTINEL,))

    entitlement_body = {
        "status": "error",
        "errors": [{"errorCode": "UDAPI1149", "message": PROVIDER_TEXT}],
    }
    respx.get("https://api.upstox.com/v2/option/contract").mock(
        return_value=httpx.Response(400, json=entitlement_body)
    )
    payload = await service.get_matrix(
        "UPSTOX_ACCESS_TOKEN_SENTINEL", "NIFTY", "2026-12-30"
    )
    assert payload["reason"] == "entitlement_required"
    _assert_sentinels_absent(repr(payload), extra=(TRANSPORT_SENTINEL,))


def _sqlite_session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import Base

    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return Session()


@respx.mock
@pytest.mark.asyncio
async def test_backfill_orchestrator_result_and_ingestion_log_never_store_provider_text(
    caplog,
):
    from sqlalchemy import select

    from app.models import IngestionLog
    from app.services.backfill_orchestrator import BackfillOrchestrator

    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(400, json=_error_body())
    )
    db = _sqlite_session()
    try:
        with caplog.at_level(logging.DEBUG):
            result = await BackfillOrchestrator(db, _legacy_client()).run_contracts()
        assert result.status == "FAILED"
        assert result.errors
        _assert_sentinels_absent(" ".join(result.errors), extra=(TRANSPORT_SENTINEL,))
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert logs
        for log in logs:
            _assert_sentinels_absent(
                (log.error_message or "") + (log.metadata_json or ""),
                extra=(TRANSPORT_SENTINEL,),
            )
        _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))
    finally:
        db.close()


@respx.mock
@pytest.mark.asyncio
async def test_daily_ingestion_result_and_ingestion_log_never_store_provider_text(
    caplog,
):
    from datetime import date

    from sqlalchemy import select

    from app.models import IngestionLog
    from app.services.daily_ingestion import DailyIngestionPipeline

    respx.route(method="GET", host="api.upstox.com").mock(
        return_value=httpx.Response(400, json=_error_body())
    )
    db = _sqlite_session()
    try:
        pipeline = DailyIngestionPipeline(
            db,
            _legacy_client(),
            target_date=date(2026, 8, 24),
            skip_greeks=True,
            skip_gex=True,
        )
        with caplog.at_level(logging.DEBUG):
            result = await pipeline.run()
        assert result.errors
        _assert_sentinels_absent(" ".join(result.errors), extra=(TRANSPORT_SENTINEL,))
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert logs
        for log in logs:
            _assert_sentinels_absent(
                (log.error_message or "") + (log.metadata_json or ""),
                extra=(TRANSPORT_SENTINEL,),
            )
        _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))
    finally:
        db.close()



@respx.mock
@pytest.mark.asyncio
async def test_backfill_orchestrator_run_options_checkpoint_and_metadata_never_store_provider_text(
    caplog,
):
    """Real legacy client + real orchestrator: entitlement failure on the
    expired-candles path must not persist raw provider text in the checkpoint,
    IngestionLog, result metadata/errors, or logs."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.models import (
        ContractSpec,
        IngestionCheckpoint,
        IngestionLog,
    )
    from app.services.backfill_orchestrator import (
        PIPELINE_OPTIONS,
        BackfillOrchestrator,
    )
    from app.services.rate_limiter import GlobalRateLimiter, RateLimiterConfig

    ik = "NSE_FO|1|03-10-2024"
    db = _sqlite_session()
    db.add(
        ContractSpec(
            instrument_key=ik,
            underlying="NIFTY",
            underlying_key="NSE_INDEX|Nifty 50",
            expiry="2024-10-03",
            strike_price=25000,
            instrument_type="CE",
            lot_size=75,
            minimum_lot=75,
            trading_symbol="NIFTY25000CE",
            segment="NSE_FO",
            exchange="NSE",
            source="TEST",
            source_reference="test",
            fetched_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    entitlement_body = {
        "status": "error",
        "errors": [
            {
                "errorCode": "UDAPI1149",
                "message": PROVIDER_TEXT,
                "data": {"echo": PROVIDER_TEXT},
            }
        ],
    }
    respx.route(
        method="GET",
        url__regex=r"https://api\.upstox\.com/v2/expired-instruments/historical-candle/.*",
    ).mock(return_value=httpx.Response(403, json=entitlement_body))

    limiter = GlobalRateLimiter(
        config=RateLimiterConfig(
            initial_concurrency=1,
            min_concurrency=1,
            max_concurrency=1,
            initial_interval=0.0,
            min_interval=0.0,
            max_interval=0.0,
            cooldown_base=0.0,
            cooldown_max=0.0,
            cooldown_multiplier=1.0,
            recovery_step=0.0,
            recovery_success_threshold=10,
        )
    )
    try:
        with caplog.at_level(logging.DEBUG):
            result = await BackfillOrchestrator(
                db, _legacy_client(), rate_limiter=limiter
            ).run_options(concurrency=1)

        assert result.status == "BLOCKED"
        assert result.metadata["entitlement_required"] is True
        assert result.metadata["entitlement_error_code"] == "UDAPI1149"
        assert result.metadata["entitlement_error"] == (
            "[ENTITLEMENT_REQUIRED] Upstox plan entitlement required for this data"
        )
        assert result.errors == [
            "[ENTITLEMENT_REQUIRED] Upstox plan entitlement required for this data (UDAPI1149)"
        ]
        assert ik not in result.errors[0]
        _assert_sentinels_absent(
            repr(result.metadata) + " ".join(result.errors),
            extra=(TRANSPORT_SENTINEL,),
        )

        checkpoints = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalars().all()
        assert checkpoints
        assert any(cp.status == "ENTITLEMENT_REQUIRED" for cp in checkpoints)
        for cp in checkpoints:
            assert cp.error_message == (
                "[ENTITLEMENT_REQUIRED] Upstox plan entitlement required for this data"
            )
            _assert_sentinels_absent(
                cp.error_message or "", extra=(TRANSPORT_SENTINEL,)
            )

        logs = db.execute(select(IngestionLog)).scalars().all()
        assert logs
        for log in logs:
            _assert_sentinels_absent(
                (log.error_message or "") + (log.metadata_json or ""),
                extra=(TRANSPORT_SENTINEL,),
            )

        _assert_sentinels_absent(caplog.text, extra=(TRANSPORT_SENTINEL,))
        for record in caplog.records:
            _assert_sentinels_absent(
                repr(record.__dict__), extra=(TRANSPORT_SENTINEL,)
            )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Malformed-but-HTTP-200 provider payloads (backfill diagnostics boundary)
# ---------------------------------------------------------------------------

MALFORMED_SENTINEL = "PROVIDER_STRIKE_SENTINEL_7e19"
LEGACY_CONTRACT_URL = "https://api.upstox.com/v2/expired-instruments/option/contract"
MALFORMED_NIFTY_DIAGNOSTIC = (
    "NIFTY candles: [PROVIDER_DATA_INVALID] Upstox returned malformed data"
)
MALFORMED_OPTION_DIAGNOSTIC = (
    "option candles: [PROVIDER_DATA_INVALID] Upstox returned malformed data"
)


def _contract_payload(**overrides) -> dict:
    payload = {
        "instrument_key": "NSE_FO|43210|17-04-2025",
        "underlying_symbol": "NIFTY",
        "underlying_key": "NSE_INDEX|Nifty 50",
        "expiry": "2025-04-17",
        "strike_price": 25000.0,
        "instrument_type": "CE",
        "lot_size": 75,
        "minimum_lot": 75,
        "freeze_quantity": 1800,
        "tick_size": 5.0,
        "trading_symbol": "NIFTY 25000 CE 17 APR 25",
        "segment": "NSE_FO",
        "exchange": "NSE",
        "weekly": False,
    }
    payload.update(overrides)
    return payload


def _option_limiter():
    from app.services.rate_limiter import GlobalRateLimiter, RateLimiterConfig

    return GlobalRateLimiter(
        config=RateLimiterConfig(
            initial_concurrency=1,
            min_concurrency=1,
            max_concurrency=1,
            initial_interval=0.0,
            min_interval=0.0,
            max_interval=0.0,
            cooldown_base=0.0,
            cooldown_max=0.0,
            cooldown_multiplier=1.0,
            recovery_step=0.0,
            recovery_success_threshold=10,
        )
    )


def _add_option_spec(db) -> str:
    from datetime import datetime, timezone

    from app.models import ContractSpec

    ik = "NSE_FO|1|03-10-2024"
    db.add(
        ContractSpec(
            instrument_key=ik,
            underlying="NIFTY",
            underlying_key="NSE_INDEX|Nifty 50",
            expiry="2024-10-03",
            strike_price=25000,
            instrument_type="CE",
            lot_size=75,
            minimum_lot=75,
            trading_symbol="NIFTY25000CE",
            segment="NSE_FO",
            exchange="NSE",
            source="TEST",
            source_reference="test",
            fetched_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    return ik


@respx.mock
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed_field",
    ("strike_price", "tick_size", "lot_size", "minimum_lot", "freeze_quantity"),
)
async def test_run_contracts_malformed_numeric_success_field_never_leaks(
    malformed_field, caplog,
):
    """C1/C2: a 200 contract payload with a malformed numeric field must fail
    closed through the REAL UpstoxClient + BackfillOrchestrator path."""
    from dataclasses import asdict

    from sqlalchemy import select

    from app.models import ContractSpec, IngestionLog
    from app.services.backfill_orchestrator import BackfillOrchestrator

    expiry = "2025-04-17"
    contract = _contract_payload(**{malformed_field: MALFORMED_SENTINEL})
    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(
            200, json={"status": "success", "data": [expiry]}
        )
    )
    respx.get(LEGACY_CONTRACT_URL).mock(
        return_value=httpx.Response(
            200, json={"status": "success", "data": [contract]}
        )
    )

    expected_error = (
        "contract metadata: [PROVIDER_DATA_INVALID] "
        "Upstox returned malformed data "
        f"(field: {malformed_field})"
    )
    db = _sqlite_session()
    try:
        with caplog.at_level(logging.DEBUG):
            result = await BackfillOrchestrator(
                db, _legacy_client()
            ).run_contracts(expiry=expiry)

        assert result.status == "PARTIAL"
        assert result.errors == [expected_error]
        assert result.rows_fetched == 1
        assert result.rows_inserted == 0
        _assert_sentinels_absent(
            repr(asdict(result)), extra=(MALFORMED_SENTINEL,)
        )

        assert db.execute(select(ContractSpec)).scalars().all() == []
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "PROVIDER_DATA_INVALID"
        assert logs[0].error_message == expected_error
        _assert_sentinels_absent(
            (logs[0].error_message or "") + (logs[0].metadata_json or ""),
            extra=(MALFORMED_SENTINEL,),
        )
        _assert_no_sentinels_in_all_log_records(
            caplog, extra=(MALFORMED_SENTINEL,), forbid_exc_info=True
        )
    finally:
        db.close()


@respx.mock
@pytest.mark.asyncio
async def test_run_contracts_valid_success_payload_still_ingests(caplog):
    """C7: validation must not reject legitimate numeric provider values."""
    from unittest.mock import patch

    from sqlalchemy import select

    from app.models import ContractSpec, IngestionLog
    from app.services.backfill_orchestrator import BackfillOrchestrator

    async def _no_sleep(_delay):
        return None

    expiry = "2025-04-17"
    respx.get(LEGACY_EXPIRIES_URL).mock(
        return_value=httpx.Response(
            200, json={"status": "success", "data": [expiry]}
        )
    )
    respx.get(LEGACY_CONTRACT_URL).mock(
        return_value=httpx.Response(
            200, json={"status": "success", "data": [_contract_payload()]}
        )
    )
    db = _sqlite_session()
    try:
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ):
            result = await BackfillOrchestrator(
                db, _legacy_client()
            ).run_contracts(expiry=expiry)

        assert result.status == "SUCCESS"
        assert result.errors == []
        assert result.rows_fetched == 1
        assert result.rows_inserted == 1
        spec = db.execute(select(ContractSpec)).scalar_one()
        assert spec.strike_price == 25000.0
        assert spec.tick_size == 5.0
        assert spec.lot_size == 75
        assert spec.minimum_lot == 75
        assert spec.freeze_quantity == 1800
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "SUCCESS"
        assert logs[0].error_message is None
        _assert_no_sentinels_in_all_log_records(caplog)
    finally:
        db.close()


@respx.mock
@pytest.mark.asyncio
async def test_run_contracts_unexpected_stage_exception_is_sanitized(caplog):
    """C4 top-level: arbitrary exception text at stage discovery is discarded."""
    from dataclasses import asdict

    from sqlalchemy import select

    from app.models import IngestionLog
    from app.services.backfill_orchestrator import BackfillOrchestrator

    class _FailingClient:
        async def get_expiries(self, _instrument_key):
            raise RuntimeError(f"discovery failed: {MALFORMED_SENTINEL}")

    db = _sqlite_session()
    try:
        with caplog.at_level(logging.DEBUG):
            result = await BackfillOrchestrator(
                db, _FailingClient()
            ).run_contracts()

        expected = (
            "contract metadata: [UNEXPECTED_BACKFILL_ERROR] "
            "Unexpected backfill error"
        )
        assert result.status == "FAILED"
        assert result.errors == [expected]
        _assert_sentinels_absent(
            repr(asdict(result)), extra=(MALFORMED_SENTINEL,)
        )
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "FAILED"
        assert logs[0].error_category == "UNEXPECTED_BACKFILL_ERROR"
        assert logs[0].error_message == expected
        _assert_no_sentinels_in_all_log_records(
            caplog, extra=(MALFORMED_SENTINEL,), forbid_exc_info=True
        )
    finally:
        db.close()


@pytest.mark.asyncio
async def test_run_nifty_per_chunk_unexpected_exception_is_sanitized(caplog):
    """C4 per-chunk: one bad NIFTY chunk is isolated and sanitized."""
    from datetime import date
    from unittest.mock import AsyncMock, MagicMock, patch

    from sqlalchemy import select

    from app.models import IngestionLog
    from app.services.backfill_orchestrator import BackfillOrchestrator

    async def _no_sleep(_delay):
        return None

    calls = 0

    async def _get_chunk(_instrument_key, _to_date, _from_date):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(f"chunk failed: {MALFORMED_SENTINEL}")
        return []

    client = MagicMock()
    client.get_historical_candles = AsyncMock(side_effect=_get_chunk)
    db = _sqlite_session()
    try:
        orch = BackfillOrchestrator(db, client)
        orch.force = True
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ):
            result = await orch.run_nifty(
                start_date=date(2025, 1, 1), end_date=date(2025, 3, 1)
            )

        expected = (
            "NIFTY candles: [UNEXPECTED_BACKFILL_ERROR] "
            "Unexpected backfill error"
        )
        assert result.status == "PARTIAL"
        assert result.errors == [expected]
        assert result.metadata["total_chunks"] == 3
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "UNEXPECTED_BACKFILL_ERROR"
        assert logs[0].error_message == expected
        _assert_no_sentinels_in_all_log_records(
            caplog, extra=(MALFORMED_SENTINEL,), forbid_exc_info=True
        )
    finally:
        db.close()


@pytest.mark.asyncio
async def test_run_options_per_instrument_unexpected_exception_is_sanitized(
    caplog,
):
    """C4 per-instrument: arbitrary text on one instrument cannot reach
    result errors, checkpoints, ingestion logs, or application logs."""
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy import select

    from app.models import IngestionCheckpoint, IngestionLog
    from app.services.backfill_orchestrator import (
        PIPELINE_OPTIONS,
        BackfillOrchestrator,
    )

    client = MagicMock()
    client.get_expired_historical_candles = AsyncMock(
        side_effect=RuntimeError(f"instrument failed: {MALFORMED_SENTINEL}")
    )
    db = _sqlite_session()
    try:
        ik = _add_option_spec(db)
        with caplog.at_level(logging.DEBUG):
            result = await BackfillOrchestrator(
                db, client, rate_limiter=_option_limiter()
            ).run_options(expiry="2024-10-03", concurrency=1)

        expected = (
            "option candles: [UNEXPECTED_BACKFILL_ERROR] "
            "Unexpected backfill error"
        )
        assert result.status == "PARTIAL"
        assert result.errors == [expected]
        checkpoints = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalars().all()
        assert checkpoints
        failed = [cp for cp in checkpoints if cp.status == "FAILED"]
        assert len(failed) == 1
        assert failed[0].instrument_key == ik
        assert failed[0].error_message == expected
        _assert_sentinels_absent(
            failed[0].error_message or "", extra=(MALFORMED_SENTINEL,)
        )
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_message == expected
        _assert_no_sentinels_in_all_log_records(
            caplog, extra=(MALFORMED_SENTINEL,), forbid_exc_info=True
        )
    finally:
        db.close()


@respx.mock
@pytest.mark.asyncio
async def test_run_options_malformed_candle_success_payload_never_leaks(caplog):
    """C3: malformed candle fields from a 200 response are rejected and
    reported without ever leaking provider values into result diagnostics,
    checkpoints, ingestion logs, or application logs."""
    from unittest.mock import patch

    from sqlalchemy import select

    from app.models import IngestionCheckpoint, IngestionLog
    from app.services.backfill_orchestrator import (
        PIPELINE_OPTIONS,
        BackfillOrchestrator,
    )

    async def _no_sleep(_delay):
        return None

    respx.route(
        method="GET",
        url__regex=(
            r"https://api\.upstox\.com/v2/expired-instruments/"
            r"historical-candle/.*"
        ),
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "candles": [
                        [
                            MALFORMED_SENTINEL,
                            MALFORMED_SENTINEL,
                            100.0,
                            90.0,
                            95.0,
                            10.0,
                            1000.0,
                        ]
                    ]
                },
            },
        )
    )
    db = _sqlite_session()
    try:
        ik = _add_option_spec(db)
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ):
            result = await BackfillOrchestrator(
                db, _legacy_client(), rate_limiter=_option_limiter()
            ).run_options(expiry="2024-10-03", concurrency=1)

        assert result.status == "PARTIAL"
        assert result.errors == [MALFORMED_OPTION_DIAGNOSTIC]
        assert result.rows_fetched == 4
        assert result.rows_inserted == 0
        assert result.rows_rejected == 4
        _assert_sentinels_absent(
            repr(result) + " ".join(result.errors),
            extra=(MALFORMED_SENTINEL,),
        )
        checkpoints = db.execute(
            select(IngestionCheckpoint).where(
                IngestionCheckpoint.pipeline == PIPELINE_OPTIONS
            )
        ).scalars().all()
        assert len(checkpoints) == 1
        assert checkpoints[0].status == "FAILED"
        assert checkpoints[0].instrument_key == ik
        assert checkpoints[0].error_message == MALFORMED_OPTION_DIAGNOSTIC
        for cp in checkpoints:
            _assert_sentinels_absent(
                repr(cp.__dict__), extra=(MALFORMED_SENTINEL,)
            )
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "PROVIDER_DATA_INVALID"
        assert logs[0].error_message == MALFORMED_OPTION_DIAGNOSTIC
        assert '"rows_rejected": 4' in (logs[0].metadata_json or "")
        _assert_no_sentinels_in_all_log_records(
            caplog, extra=(MALFORMED_SENTINEL,), forbid_exc_info=True
        )
    finally:
        db.close()


@respx.mock
@pytest.mark.asyncio
async def test_run_nifty_malformed_candle_success_payload_never_leaks(caplog):
    """C3: malformed index-candle fields from a 200 response are rejected and
    reported without ever leaking provider values into result diagnostics,
    ingestion logs, or application logs."""
    from datetime import date
    from unittest.mock import patch

    from sqlalchemy import select

    from app.models import IngestionLog, NiftyCandle
    from app.services.backfill_orchestrator import BackfillOrchestrator

    async def _no_sleep(_delay):
        return None

    respx.route(
        method="GET",
        url__regex=r"https://api\.upstox\.com/v3/historical-candle/.*",
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "candles": [
                        [
                            MALFORMED_SENTINEL,
                            MALFORMED_SENTINEL,
                            100.0,
                            90.0,
                            95.0,
                            10.0,
                        ]
                    ]
                },
            },
        )
    )
    db = _sqlite_session()
    try:
        orch = BackfillOrchestrator(db, _legacy_client())
        orch.force = True
        with caplog.at_level(logging.DEBUG), patch(
            "app.services.backfill_orchestrator._async_sleep", _no_sleep
        ):
            result = await orch.run_nifty(
                start_date=date(2025, 1, 1), end_date=date(2025, 1, 2)
            )

        assert result.status == "PARTIAL"
        assert result.errors == [MALFORMED_NIFTY_DIAGNOSTIC]
        assert result.rows_fetched == 1
        assert result.rows_inserted == 0
        assert result.rows_rejected == 1
        _assert_sentinels_absent(
            repr(result) + " ".join(result.errors),
            extra=(MALFORMED_SENTINEL,),
        )
        assert db.query(NiftyCandle).count() == 0
        logs = db.execute(select(IngestionLog)).scalars().all()
        assert len(logs) == 1
        assert logs[0].status == "PARTIAL"
        assert logs[0].error_category == "PROVIDER_DATA_INVALID"
        assert logs[0].error_message == MALFORMED_NIFTY_DIAGNOSTIC
        assert '"rows_rejected": 1' in (logs[0].metadata_json or "")
        _assert_sentinels_absent(
            repr(logs[0].__dict__), extra=(MALFORMED_SENTINEL,),
        )
        _assert_no_sentinels_in_all_log_records(
            caplog, extra=(MALFORMED_SENTINEL,), forbid_exc_info=True
        )
    finally:
        db.close()


def test_diagnostic_classification_never_reads_exception_messages():
    """C6: classification is type/attribute based; raw exception text,
    including JSONDecodeError.doc, never enters the diagnostic."""
    import json

    from app.services.backfill_diagnostics import diagnose_exception

    cases = [
        (ValueError(MALFORMED_SENTINEL), "PROVIDER_DATA_INVALID", "backfill"),
        (
            RuntimeError(MALFORMED_SENTINEL),
            "UNEXPECTED_BACKFILL_ERROR",
            "candle fetch",
        ),
        (
            json.JSONDecodeError(MALFORMED_SENTINEL, MALFORMED_SENTINEL, 0),
            "MALFORMED_RESPONSE",
            "backfill",
        ),
    ]
    for exc, expected_category, stage in cases:
        diag = diagnose_exception(exc, stage=stage)
        assert diag.category == expected_category
        assert diag.message != ""
        _assert_sentinels_absent(
            diag.text + diag.message + repr(diag),
            extra=(MALFORMED_SENTINEL,),
        )
