from datetime import date, datetime

import httpx
import pytest
import respx

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.services import market_status, upstox

IST = market_status.IST


def ist(year, month, day, hour, minute, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=IST)


def _fresh_ms(when):
    return int(when.timestamp() * 1000)


def _body(exchange, status_value, *, last_updated=None, **extra_data):
    data = {"exchange": exchange, "status": status_value, **extra_data}
    if last_updated is not None:
        data["last_updated"] = last_updated
    return {"status": "success", "data": data}


def _mock_status(exchange: str, status_value: str, *, http_status: int = 200,
                 fresh_at=None, **extra_data):
    if http_status == 200:
        if "last_updated" not in extra_data:
            extra_data["last_updated"] = _fresh_ms(fresh_at or ist(2026, 8, 14, 9, 59))
        payload = _body(exchange, status_value, **extra_data)
    else:
        payload = {"status": "error", "errors": [{"message": status_value}]}
    return respx.get(f"{upstox.BASE_URL}/market/status/{exchange}").mock(
        return_value=httpx.Response(http_status, json=payload)
    )


# ---------------- Local calendar fallback ----------------

def test_calendar_open_during_market_hours():
    # Friday 2026-08-14 10:00 IST.
    st = market_status.calendar_status(ist(2026, 8, 14, 10, 0))
    assert st.status == "open"
    assert st.source == "calendar"


def test_calendar_closed_before_open():
    assert market_status.calendar_status(ist(2026, 8, 14, 9, 14, 59)).status == "closed"


def test_calendar_open_at_exact_open_boundary():
    assert market_status.calendar_status(ist(2026, 8, 14, 9, 15, 0)).status == "open"


def test_calendar_open_at_old_1530_boundary_for_ordinary_index_contract():
    assert market_status.calendar_status(ist(2026, 8, 14, 15, 30, 0)).status == "open"


def test_calendar_open_at_154459_and_closed_at_154500():
    assert market_status.calendar_status(ist(2026, 8, 14, 15, 44, 59)).status == "open"
    assert market_status.calendar_status(ist(2026, 8, 14, 15, 45, 0)).status == "closed"


def test_calendar_closed_on_saturday():
    # 2026-08-15 is a Saturday.
    st = market_status.calendar_status(ist(2026, 8, 15, 10, 0))
    assert st.status == "closed"
    assert "Weekend" in st.message


def test_calendar_closed_on_sunday():
    assert market_status.calendar_status(ist(2026, 8, 16, 10, 0)).status == "closed"


def test_calendar_closed_on_holiday():
    # Republic Day 2026-01-26 is a Monday.
    st = market_status.calendar_status(ist(2026, 1, 26, 10, 0))
    assert st.status == "closed"
    assert "holiday" in st.message.lower()


# ---------------- Expiry-aware NSE F&O schedule (effective 2026-12-07) ------

def test_expiring_index_contract_1530_boundary():
    expiry = ["2026-08-27"]
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 29, 59), segment=market_status.INDEX_DERIVATIVES, expiries=expiry
    ).status == "open"
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 30, 0), segment=market_status.INDEX_DERIVATIVES, expiries=expiry
    ).status == "closed"


def test_nonexpiring_index_contract_same_expiry_day_stays_open_until_1545():
    # Another index contract expires today; this leg expires later.
    expiries = ["2026-09-24"]
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 30, 0), segment=market_status.INDEX_DERIVATIVES, expiries=expiries
    ).status == "open"
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 44, 59), segment=market_status.INDEX_DERIVATIVES, expiries=expiries
    ).status == "open"
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 45, 0), segment=market_status.INDEX_DERIVATIVES, expiries=expiries
    ).status == "closed"


def test_stock_derivative_on_expiry_day_stays_open_until_1545():
    expiries = ["2026-08-27"]
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 30, 0), segment=market_status.STOCK_DERIVATIVES, expiries=expiries
    ).status == "open"
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 44, 59), segment=market_status.STOCK_DERIVATIVES, expiries=expiries
    ).status == "open"
    assert market_status.calendar_status(
        ist(2026, 8, 27, 15, 45, 0), segment=market_status.STOCK_DERIVATIVES, expiries=expiries
    ).status == "closed"


def test_multi_leg_group_rejected_when_any_leg_is_expiring_after_1530():
    # One leg expires today, another does not: the whole group must be closed.
    with_expiring_leg = market_status.calendar_status(
        ist(2026, 8, 27, 15, 30, 0),
        segment=market_status.INDEX_DERIVATIVES,
        expiries=["2026-08-27", "2026-09-24"],
    )
    assert with_expiring_leg.status == "closed"
    # Mixed contracts (authoritative per-leg symbol/expiry) also reject.
    contracts = [
        {"symbol": "NIFTY", "expiry": "2026-08-27"},
        {"symbol": "NIFTY", "expiry": "2026-09-24"},
    ]
    mixed = market_status.calendar_status(
        ist(2026, 8, 27, 15, 30, 0),
        segment=market_status.INDEX_DERIVATIVES,
        contracts=contracts,
    )
    assert mixed.status == "closed"


def test_per_leg_contract_symbols_override_stock_root_at_index_cutoff():
    contracts = [
        {"symbol": "RELIANCE", "expiry": "2026-08-27"},
        {"symbol": "NIFTY", "expiry": "2026-08-27"},
    ]
    st = market_status.calendar_status(
        ist(2026, 8, 27, 15, 30, 0),
        segment=market_status.STOCK_DERIVATIVES,
        contracts=contracts,
    )
    assert st.status == "closed"
    assert "Expiring index derivative" in st.message


def test_expired_contract_is_ineligible():
    st = market_status.calendar_status(
        ist(2026, 8, 27, 10, 0),
        segment=market_status.INDEX_DERIVATIVES,
        expiries=["2026-08-20"],
    )
    assert st.status == "closed"
    assert "before the trade date" in st.message


@pytest.mark.parametrize("bad_expiry", [None, "", "27-08-2026", "2026-02-30", "not-a-date"])
def test_missing_or_malformed_expiry_fails_closed_unknown(bad_expiry):
    st = market_status.calendar_status(
        ist(2026, 8, 27, 10, 0),
        segment=market_status.INDEX_DERIVATIVES,
        expiries=[bad_expiry],
    )
    assert st.status == "unknown"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


# ---------------- Upstox exchange mapping and contract ---------------------

def test_upstox_allowlist_matches_official_exchange_appendix():
    assert upstox.MARKET_STATUS_EXCHANGES == frozenset({
        "NSE", "NFO", "BSE", "BFO", "CDS", "BCD", "MCX", "NSCOM",
    })
    assert "NCDEX" not in upstox.MARKET_STATUS_EXCHANGES
    assert "NSE_FO" not in upstox.MARKET_STATUS_EXCHANGES


@respx.mock
@pytest.mark.parametrize("exchange", sorted(upstox.MARKET_STATUS_EXCHANGES))
async def test_raw_client_uses_documented_exchange_paths(exchange):
    route = respx.get(f"{upstox.BASE_URL}/market/status/{exchange}").mock(
        return_value=httpx.Response(
            200, json=_body(exchange, "NORMAL_OPEN", last_updated=_fresh_ms(ist(2026, 8, 14, 9, 59)))
        )
    )
    body = await upstox.get_market_status("tok-123", exchange=exchange)
    assert body["data"]["exchange"] == exchange
    assert route.called


async def test_invalid_exchange_path_is_never_emitted_by_raw_client():
    for invalid in ("NSE_FO", "NCDEX", "nse_fo", ""):
        with respx.mock(assert_all_called=False) as mock:
            route = mock.get(f"{upstox.BASE_URL}/market/status/{invalid.upper()}").mock(
                return_value=httpx.Response(200, json=_body(invalid, "NORMAL_OPEN"))
            )
            with pytest.raises(upstox.UpstoxError) as exc:
                await upstox.get_market_status("tok-123", exchange=invalid)
            assert exc.value.status_code == 400
            assert route.call_count == 0


# ---------------- Upstox is authoritative for actual sessions --------------

@respx.mock
async def test_upstox_open_is_authoritative_and_uses_documented_nfo_path():
    route = _mock_status("NFO", "NORMAL_OPEN")
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "open"
    assert st.source == "upstox"
    assert st.trade_date == "2026-08-14"
    assert route.called


@respx.mock
async def test_upstox_closed_is_authoritative_even_during_calendar_hours():
    _mock_status("NFO", "NORMAL_CLOSE")
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.source == "upstox"


@respx.mock
async def test_upstox_unrecognized_status_is_never_open():
    _mock_status("NFO", "HALT")
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.source == "upstox"
    assert st.session_state == "UNKNOWN"
    assert "Unrecognized" in (st.error or "")


@respx.mock
async def test_upstox_documented_preopen_and_closing_states_are_not_open():
    values = ("PRE_OPEN_START", "PRE_OPEN_M_END", "PRE_OPEN_END", "CLOSING_START", "CLOSING_END")
    fresh = _fresh_ms(ist(2026, 8, 14, 9, 59))
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=[
            httpx.Response(200, json=_body("NFO", value, last_updated=fresh))
            for value in values
        ]
    )
    for value in values:
        st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
        assert st.status == "closed", value
        assert st.session_state == "TRANSITION", value
        assert st.open is False


@respx.mock
async def test_upstox_nonexpiring_index_open_at_1530_remains_open():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 27, 15, 29))
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 8, 27, 15, 30, 0),
        expiries=["2026-09-24"],
    )
    assert st.status == "open"
    assert st.source == "upstox"


@respx.mock
async def test_upstox_open_cannot_override_expiring_index_cutoff():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 27, 15, 29))
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 8, 27, 15, 30, 0),
        expiries=["2026-08-27"],
    )
    assert st.status == "closed"
    assert st.message.startswith("Upstox reports NFO NORMAL_OPEN")
    assert "contract eligibility blocks execution" in st.message


@respx.mock
async def test_stock_derivatives_use_nfo_and_stay_open_after_1530():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 27, 15, 44))
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 8, 27, 15, 44, 59),
        segment=market_status.STOCK_DERIVATIVES,
        expiries=["2026-08-27"],
    )
    assert st.status == "open"
    assert st.source == "upstox"
    assert st.segment == market_status.STOCK_DERIVATIVES


@respx.mock
async def test_fresh_upstream_open_is_authoritative_after_local_1545():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 15, 44))
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 15, 45, 0))
    assert st.status == "open"
    assert st.source == "upstox"
    assert st.open is True


# ---------------- Special NSE sessions ------------------------------------

# NSE circulars NSE/CMTR/76941 and NSE/FAOP/76940 (19 Oct 2026) schedule the
# Diwali Muhurat special live session on Sunday, 08 Nov 2026 (F&O normal
# session 14:20-15:40 IST). The local calendar keeps that date as a weekend
# and NSE holiday; a valid current Upstox NORMAL_OPEN must be authoritative.
MUHURAT_2026 = ist(2026, 11, 8, 14, 30, 0)
# NSE Diwali Muhurat trading for 2025 was held on Tuesday, 21 Oct 2025, which
# is also in the local NSE holiday list (Diwali Laxmi Puja).
MUHURAT_2025_HOLIDAY = ist(2025, 10, 21, 14, 0, 0)


def test_muhurat_special_session_dates_are_closed_only_in_local_fallback():
    assert MUHURAT_2026.date() in market_status.NSE_TRADING_HOLIDAYS
    assert market_status.calendar_status(MUHURAT_2026).status == "closed"
    assert MUHURAT_2025_HOLIDAY.date() in market_status.NSE_TRADING_HOLIDAYS
    holiday = market_status.calendar_status(MUHURAT_2025_HOLIDAY)
    assert holiday.status == "closed"
    assert "holiday" in holiday.message.lower()


@respx.mock
async def test_sunday_special_session_with_fresh_upstream_open_is_open():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 11, 8, 14, 29))
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2026)
    assert st.status == "open"
    assert st.source == "upstox"
    assert st.session_state == "OPEN"
    assert st.trade_date == "2026-11-08"


@respx.mock
async def test_holiday_special_session_with_fresh_upstream_open_is_open():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2025, 10, 21, 13, 59))
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2025_HOLIDAY)
    assert st.status == "open"
    assert st.source == "upstox"
    assert st.session_state == "OPEN"
    assert st.trade_date == "2025-10-21"


async def test_sunday_without_upstream_source_is_closed():
    st = await market_status.get_market_status(
        None, now=MUHURAT_2026, allow_calendar_fallback=True
    )
    assert st.status == "closed"
    assert st.source == "calendar"


async def test_holiday_without_upstream_source_is_closed():
    st = await market_status.get_market_status(
        None, now=MUHURAT_2025_HOLIDAY, allow_calendar_fallback=True
    )
    assert st.status == "closed"
    assert st.source == "calendar"
    assert "holiday" in st.message.lower()


@respx.mock
async def test_weekend_with_stale_upstream_status_is_blocked():
    # Friday status must not authorize Sunday's special session.
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 11, 6, 15, 29),
                 last_updated=_fresh_ms(ist(2026, 11, 6, 15, 29)))
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2026)
    assert st.status == "closed"
    assert st.source == "upstox"
    assert st.session_state == "UNKNOWN"
    assert "stale" in (st.error or "")


@respx.mock
async def test_special_session_wrong_exchange_is_blocked():
    # Return an NSE payload on the requested NFO path.
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(
            200,
            json=_body("NSE", "NORMAL_OPEN",
                       last_updated=_fresh_ms(ist(2026, 11, 8, 14, 29))),
        )
    )
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2026)
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert "does not match" in (st.error or "")


@respx.mock
@pytest.mark.parametrize("last_updated", [None, "bad", "", 0, -1, True])
async def test_special_session_malformed_or_missing_timestamp_is_blocked(last_updated):
    data = _body("NFO", "NORMAL_OPEN")
    if last_updated is not None:
        data["data"]["last_updated"] = last_updated
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(200, json=data)
    )
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2026)
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


@respx.mock
async def test_special_session_normal_close_is_blocked():
    _mock_status("NFO", "NORMAL_CLOSE", fresh_at=ist(2026, 11, 8, 14, 29))
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2026)
    assert st.status == "closed"
    assert st.source == "upstox"
    assert st.session_state == "CLOSED"


@respx.mock
async def test_special_session_unrecognized_status_is_blocked():
    _mock_status("NFO", "SPECIAL_OPEN", fresh_at=ist(2026, 11, 8, 14, 29))
    st = await market_status.get_market_status("tok-123", now=MUHURAT_2026)
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert "Unrecognized" in (st.error or "")


@respx.mock
async def test_special_session_expiring_index_after_cutoff_is_blocked_even_if_open():
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 11, 8, 15, 29))
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 11, 8, 15, 30, 0),
        expiries=["2026-11-08"],
    )
    assert st.status == "closed"
    assert st.source == "upstox"
    assert "contract eligibility blocks execution" in st.message


# ---------------- Fail-closed and fallback policy -------------------------

@respx.mock
async def test_upstox_failure_does_not_authorize_open():
    _mock_status("NFO", "boom", http_status=500)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "unknown"
    assert st.status != "open"
    assert st.source == "none"
    assert st.open is False


@respx.mock
async def test_upstox_failure_falls_back_to_calendar_closed_on_weekend():
    _mock_status("NFO", "boom", http_status=500)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 15, 10, 0))
    assert st.status == "closed"
    assert st.source == "calendar"


@respx.mock
async def test_upstox_network_error_does_not_authorize_open():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "unknown"
    assert st.status != "open"
    assert st.source == "none"
    assert st.open is False


@respx.mock
async def test_upstox_timeout_does_not_authorize_open():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=httpx.ReadTimeout("timed out")
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "unknown"
    assert st.status != "open"
    assert st.source == "none"
    assert st.open is False


@respx.mock
async def test_informational_display_fallback_still_uses_calendar_on_failure():
    _mock_status("NFO", "boom", http_status=500)
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 8, 14, 10, 0),
        allow_calendar_fallback=True,
    )
    assert st.status == "open"
    assert st.source == "calendar"


@respx.mock
async def test_network_failure_with_malformed_expiry_is_unknown_not_open():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), expiries=["bad-date"]
    )
    assert st.status == "unknown"
    assert st.source == "none"
    assert st.open is False


@respx.mock
async def test_invalid_exchange_400_fails_closed_and_is_not_hidden_by_calendar():
    _mock_status("NFO", "Invalid exchange", http_status=400)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.source == "none"
    assert st.session_state == "UNKNOWN"
    assert "400" in (st.error or "")
    assert "NFO" in (st.error or "")


@respx.mock
async def test_upstox_401_surface_policy_preserved():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(
            401, json={"status": "error", "errors": [{"message": "Invalid token"}]}
        )
    )
    for surface in (True, False):
        with pytest.raises(BrokerError) as exc:
            await market_status.get_market_status(
                "tok-123", now=ist(2026, 8, 14, 10, 0), surface_auth_rejection=surface
            )
        assert exc.value.status_code == 401
        assert exc.value.code == BrokerErrorCode.TOKEN_EXPIRED


@respx.mock
async def test_upstox_403_surface_policy_preserved():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(
            403, json={"status": "error", "errors": [{"message": "Forbidden"}]}
        )
    )
    for surface in (True, False):
        with pytest.raises(BrokerError):
            await market_status.get_market_status(
                "tok-123", now=ist(2026, 8, 14, 10, 0), surface_auth_rejection=surface
            )


@respx.mock
async def test_malformed_response_envelopes_fail_closed():
    fresh = _fresh_ms(ist(2026, 8, 14, 9, 59))
    variants = [
        [],
        {"status": "error", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": fresh}},
        {"status": "success"},
        {"status": "success", "data": {"status": "NORMAL_OPEN", "last_updated": fresh}},
        {"status": "success", "data": {"exchange": "NSE", "status": "NORMAL_OPEN", "last_updated": fresh}},
        {"status": "success", "data": {"exchange": "NFO", "last_updated": fresh}},
        {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN"}},
        {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": "bad"}},
        {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": None}},
        {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": True}},
    ]
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=[httpx.Response(200, json=payload) for payload in variants]
    )
    for payload in variants:
        st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
        assert st.status == "closed", payload
        assert st.source == "upstox", payload
        assert st.session_state == "UNKNOWN", payload
        assert st.open is False, payload


@respx.mock
async def test_unreadable_non_json_http_200_fails_closed_without_calendar_fallback():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(200, text="<html>not an upstream JSON payload</html>")
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.source == "upstox"
    assert st.session_state == "UNKNOWN"
    assert st.open is False
    assert "parsed" in st.message
    assert "malformed" in (st.error or "").lower()


@respx.mock
async def test_documented_contract_does_not_require_trade_date():
    fresh = _fresh_ms(ist(2026, 8, 14, 9, 59))
    payload = _body("NFO", "NORMAL_OPEN", last_updated=fresh)
    assert "trade_date" not in payload["data"]
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(200, json=payload)
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "open"
    assert st.trade_date == "2026-08-14"


@respx.mock
async def test_stale_last_updated_fails_closed():
    stale_ms = _fresh_ms(ist(2026, 8, 13, 10, 0))
    _mock_status("NFO", "NORMAL_OPEN", last_updated=stale_ms)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert "stale" in (st.error or "")


@respx.mock
async def test_fresh_last_updated_consistent_with_local_date_is_allowed():
    fresh_ms = _fresh_ms(ist(2026, 8, 14, 9, 59))
    _mock_status("NFO", "NORMAL_OPEN", last_updated=fresh_ms)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "open"


@respx.mock
async def test_unknown_upstream_status_fails_closed():
    _mock_status("NFO", "SOME_NEW_STATUS")
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.source == "upstox"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


async def test_no_token_fails_closed_for_strict_callers():
    st = await market_status.get_market_status(None, now=ist(2026, 8, 14, 10, 0))
    assert st.status == "unknown"
    assert st.source == "none"
    assert st.open is False


async def test_no_token_uses_calendar_only_for_explicit_display_caller():
    st = await market_status.get_market_status(
        None,
        now=ist(2026, 8, 14, 10, 0),
        allow_calendar_fallback=True,
    )
    assert st.status == "open"
    assert st.source == "calendar"


# ---------------- Segment-aware sessions and CAS --------------------------

def test_session_definitions_are_explicit_and_configurable():
    d = market_status.session_definition(market_status.INDEX_DERIVATIVES)
    assert d.segment == "INDEX_DERIVATIVES"
    assert d.timezone == "Asia/Kolkata"
    assert d.continuous_open == (9, 15)
    assert d.continuous_close == (15, 45)
    assert d.expiry_day_close == (15, 30)
    assert d.trading_allowed is True
    # Market-status exchange identifiers are documented Upstox values.
    assert market_status.SEGMENT_MARKET_STATUS_EXCHANGE[market_status.INDEX_DERIVATIVES] == "NFO"
    assert market_status.SEGMENT_MARKET_STATUS_EXCHANGE[market_status.EQUITY_DERIVATIVES] == "NFO"
    assert market_status.SEGMENT_MARKET_STATUS_EXCHANGE[market_status.STOCK_DERIVATIVES] == "NFO"
    assert market_status.SEGMENT_MARKET_STATUS_EXCHANGE[market_status.EQUITY_CASH] == "NSE"
    assert market_status.SEGMENT_MARKET_STATUS_EXCHANGE[market_status.CURRENCY] == "CDS"
    assert market_status.SEGMENT_MARKET_STATUS_EXCHANGE[market_status.COMMODITY] == "MCX"
    # Instrument-key segments remain unchanged and separate.
    assert market_status.SEGMENT_INSTRUMENT_SEGMENT[market_status.INDEX_DERIVATIVES] == "NSE_FO"
    assert market_status.SEGMENT_INSTRUMENT_SEGMENT[market_status.STOCK_DERIVATIVES] == "NSE_FO"
    assert market_status.SEGMENT_INSTRUMENT_SEGMENT[market_status.EQUITY_CASH] == "NSE_EQ"
    # Unknown segments fall back to the INDEX_DERIVATIVES definition.
    assert market_status.session_definition("BOGUS").segment == market_status.INDEX_DERIVATIVES


def test_session_state_mapping_is_explicit_and_documented_only():
    assert market_status.session_state_for("NORMAL_OPEN") == "OPEN"
    assert market_status.session_state_for("NORMAL_CLOSE") == "CLOSED"
    assert market_status.session_state_for("PRE_OPEN_START") == "TRANSITION"
    assert market_status.session_state_for("PRE_OPEN_M_END") == "TRANSITION"
    assert market_status.session_state_for("PRE_OPEN_END") == "TRANSITION"
    assert market_status.session_state_for("CLOSING_START") == "TRANSITION"
    assert market_status.session_state_for("CLOSING_END") == "TRANSITION"
    assert market_status.session_state_for("CAS_LM_START", market_status.EQUITY_CASH) == "CLOSING_AUCTION"
    assert market_status.session_state_for("CAS_LM_START", market_status.INDEX_DERIVATIVES) == "TRANSITION"
    assert market_status.session_state_for("CLOSING_START", market_status.EQUITY_CASH) == "CLOSING_AUCTION"
    # Undocumented legacy values are unrecognized, never open.
    for undocumented in ("CLOSED", "CLOSE", "CLOSING", "HALT", "HALTED", "SUSPENDED", "WHATEVER"):
        assert market_status.session_state_for(undocumented) == "UNKNOWN"


def test_documented_status_sets_match_upstox_appendix():
    assert market_status.UPSTOX_OPEN_STATUSES == frozenset({"NORMAL_OPEN"})
    assert market_status.UPSTOX_CLOSED_STATUSES == frozenset({"NORMAL_CLOSE"})
    assert market_status.UPSTOX_TRANSITION_STATUSES == frozenset({
        "PRE_OPEN_START", "PRE_OPEN_M_END", "PRE_OPEN_END",
        "CLOSING_START", "CLOSING_END",
    })
    assert market_status.UPSTOX_CAS_STATUSES == frozenset({
        "CTS_CLOSE", "CAS_LM_START", "CAS_M_STOP", "CAS_STOP",
    })


def test_calendar_status_is_segment_aware():
    open_cash = market_status.calendar_status(ist(2026, 8, 14, 10, 0), segment=market_status.EQUITY_CASH)
    assert open_cash.status == "open"
    assert open_cash.session_state == "OPEN"
    assert open_cash.trading_allowed is True
    # Cash retains 15:30 close; F&O stays open until 15:45.
    assert market_status.calendar_status(
        ist(2026, 8, 14, 15, 30, 0), segment=market_status.EQUITY_CASH
    ).status == "closed"
    assert market_status.calendar_status(
        ist(2026, 8, 14, 15, 30, 0), segment=market_status.INDEX_DERIVATIVES
    ).status == "open"
    late = market_status.calendar_status(ist(2026, 8, 14, 16, 0), segment=market_status.EQUITY_CASH)
    assert late.status == "closed"
    assert late.session_state == "CLOSED"
    assert late.trading_allowed is False


@respx.mock
async def test_index_derivatives_gate_uses_nfo_not_cash_feed():
    # The cash segment is in its closing phase while NFO is open:
    # the index-derivatives gate must resolve from NFO and stay OPEN.
    _mock_status("NSE", "CLOSING_START", fresh_at=ist(2026, 8, 14, 15, 34))
    nfo_route = _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 15, 34))
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 35), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "open"
    assert st.session_state == "OPEN"
    assert st.source == "upstox"
    assert nfo_route.called


@respx.mock
async def test_cash_closing_phase_is_closed_and_not_open():
    _mock_status("NSE", "CLOSING_START", fresh_at=ist(2026, 8, 14, 15, 34))
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 35), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "CLOSING_AUCTION"
    assert st.open is False


@respx.mock
async def test_fno_closing_phase_is_transition_never_auction():
    _mock_status("NFO", "CLOSING_END", fresh_at=ist(2026, 8, 14, 15, 34))
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 35), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "closed"
    assert st.session_state == "TRANSITION"
    assert st.open is False


@respx.mock
async def test_cash_cas_auction_is_separately_blocked_for_cash():
    fresh = _fresh_ms(ist(2026, 8, 14, 15, 19))
    _mock_status(
        "NSE", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 15, 19),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": fresh},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 20), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "CLOSING_AUCTION"
    assert st.cas_status == "CAS_LM_START"
    assert st.open is False


@respx.mock
async def test_cash_cas_does_not_open_fno_or_override_nfo_open():
    fresh = _fresh_ms(ist(2026, 8, 14, 15, 19))
    # NSE cash response says NORMAL_OPEN with CAS, but NFO is resolved from
    # the NFO route and must not inherit the cash CAS state.
    _mock_status(
        "NSE", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 15, 19),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": fresh},
    )
    _mock_status("NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 15, 19), last_updated=fresh)
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 20), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "open"
    assert st.cas_status is None


@respx.mock
async def test_cas_status_never_authorizes_when_main_status_is_closed():
    fresh = _fresh_ms(ist(2026, 8, 14, 15, 19))
    _mock_status(
        "NSE", "NORMAL_CLOSE", fresh_at=ist(2026, 8, 14, 15, 19),
        last_updated=fresh,
        cas_eligible_status={"status": "NORMAL_OPEN", "last_updated": fresh},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 20), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.open is False


@respx.mock
async def test_malformed_cas_metadata_fails_closed():
    fresh = _fresh_ms(ist(2026, 8, 14, 15, 19))
    _mock_status(
        "NSE", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 15, 19),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": "bad"},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 20), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


async def test_backend_gate_remains_authoritative_for_non_open_session():
    from fastapi import HTTPException
    from unittest.mock import AsyncMock, patch

    from app.routers import paper as paper_router

    non_open = market_status.MarketStatus(
        "closed", "upstox", "2026-08-14", "2026-08-14T15:35:00+05:30",
        "orders blocked", segment=market_status.INDEX_DERIVATIVES,
        session_state="CLOSING_AUCTION",
    )
    with patch("app.routers.paper.get_market_status", new=AsyncMock(return_value=non_open)):
        with pytest.raises(HTTPException) as exc:
            await paper_router.require_market_open("tok-123")
    assert exc.value.status_code == 409


async def test_backend_gate_opens_only_for_open_session():
    from unittest.mock import AsyncMock, patch

    from app.routers import paper as paper_router

    open_status = market_status.MarketStatus(
        "open", "upstox", "2026-08-14", "2026-08-14T10:00:00+05:30",
        "NFO open", segment=market_status.INDEX_DERIVATIVES,
        session_state="OPEN", trading_allowed=True,
    )
    with patch("app.routers.paper.get_market_status", new=AsyncMock(return_value=open_status)) as m:
        await paper_router.require_market_open(
            "tok-123", symbol="NIFTY", expiries=["2026-08-27"]
        )
    assert m.await_args.kwargs["segment"] == market_status.INDEX_DERIVATIVES
    assert m.await_args.kwargs["expiries"] == ["2026-08-27"]


async def test_backend_gate_passes_contracts_and_segment_for_exit():
    from unittest.mock import AsyncMock, patch

    from app.routers import paper as paper_router

    open_status = market_status.MarketStatus(
        "open", "upstox", "2026-08-27", "2026-08-27T10:00:00+05:30",
        "NFO open", segment=market_status.STOCK_DERIVATIVES,
        session_state="OPEN", trading_allowed=True,
    )
    contracts = [{"symbol": "RELIANCE", "expiry": "2026-08-27"}]
    with patch("app.routers.paper.get_market_status", new=AsyncMock(return_value=open_status)) as m:
        await paper_router.require_market_open("tok-123", contracts=contracts)
    assert m.await_args.kwargs["segment"] == market_status.INDEX_DERIVATIVES
    assert m.await_args.kwargs["contracts"] == contracts


def test_is_index_symbol_classification_regression():
    assert market_status.is_index_symbol("NIFTY") is True
    assert market_status.is_index_symbol("BANKNIFTY") is True
    assert market_status.is_index_symbol("NIFTY26OCT24500CE") is True
    assert market_status.is_index_symbol("NIFTYBANK") is False
    assert market_status.is_index_symbol("RELIANCE") is False
    assert market_status.is_index_symbol(None) is True


@respx.mock
async def test_rollover_tolerance_accepts_previous_date_within_15_minutes():
    # now is 00:05 IST on Aug 15; upstream stamped 23:55 IST Aug 14.
    now = ist(2026, 8, 15, 0, 5, 0)
    upstream_time = ist(2026, 8, 14, 23, 55, 0)
    ms = _fresh_ms(upstream_time)
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": ms}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(return_value=httpx.Response(200, json=_body))
    st = await market_status.get_market_status("tok-123", now=now)
    # Market hours still close at midnight, but the response must not be
    # rejected as stale (source stays upstox, not an UNKNOWN parse failure).
    assert st.source == "upstox"
    assert st.session_state != "UNKNOWN"
    assert "stale" not in (st.message or "").lower()


@respx.mock
async def test_rollover_tolerance_rejects_previous_date_outside_15_minutes():
    now = ist(2026, 8, 15, 0, 5, 0)
    upstream_time = ist(2026, 8, 14, 23, 30, 0)  # 35 min before
    ms = _fresh_ms(upstream_time)
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": ms}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(return_value=httpx.Response(200, json=_body))
    st = await market_status.get_market_status("tok-123", now=now)
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"


# ---------------- CAS regression coverage (acceptance-audit gap) -------------

@respx.mock
async def test_cas_stale_fails_closed_for_cash_segment():
    fresh = _fresh_ms(ist(2026, 8, 14, 10, 0))
    stale_cas = _fresh_ms(ist(2026, 8, 13, 10, 0))
    _mock_status(
        "NSE", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": stale_cas},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


@respx.mock
async def test_cas_stale_ignored_for_noncash_segment():
    fresh = _fresh_ms(ist(2026, 8, 14, 10, 0))
    stale_cas = _fresh_ms(ist(2026, 8, 13, 10, 0))
    _mock_status(
        "NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": stale_cas},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "open"
    assert st.open is True
    assert st.cas_status is None


@respx.mock
async def test_cas_malformed_fails_closed_for_cash_segment():
    fresh = _fresh_ms(ist(2026, 8, 14, 10, 0))
    _mock_status(
        "NSE", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": "bad"},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


@respx.mock
async def test_cas_malformed_accepted_for_noncash_segment():
    fresh = _fresh_ms(ist(2026, 8, 14, 10, 0))
    _mock_status(
        "NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=fresh,
        cas_eligible_status={"status": "CAS_LM_START", "last_updated": "bad"},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "open"
    assert st.open is True
    assert st.cas_status is None


@respx.mock
async def test_cas_unrecognized_status_accepted_for_noncash_segment():
    fresh = _fresh_ms(ist(2026, 8, 14, 10, 0))
    _mock_status(
        "NFO", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=fresh,
        cas_eligible_status={"status": "BAD_CAS", "last_updated": fresh},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "open"
    assert st.open is True
    assert st.cas_status is None


@respx.mock
async def test_missing_main_last_updated_fails_closed():
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN"}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(200, json=_body)
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"


@respx.mock
async def test_invalid_upstream_status_fails_closed():
    _mock_status("NFO", "TOTALLY_UNKNOWN_STATUS")
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.open is False


@respx.mock
async def test_main_timestamp_authoritative_over_cas_segment():
    stale_main = _fresh_ms(ist(2026, 8, 13, 10, 0))
    fresh_cas = _fresh_ms(ist(2026, 8, 14, 10, 0))
    _mock_status(
        "NSE", "NORMAL_OPEN", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=stale_main,
        cas_eligible_status={"status": "NORMAL_OPEN", "last_updated": fresh_cas},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"
    assert st.open is False


@respx.mock
async def test_cas_cannot_open_when_main_status_closed():
    fresh = _fresh_ms(ist(2026, 8, 14, 10, 0))
    _mock_status(
        "NFO", "NORMAL_CLOSE", fresh_at=ist(2026, 8, 14, 10, 0),
        last_updated=fresh,
        cas_eligible_status={"status": "NORMAL_OPEN", "last_updated": fresh},
    )
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "closed"
    assert st.open is False


# ---------------- Timestamp tolerance boundary (acceptance-audit gap) --------

def test_exchange_date_is_current_exact_899_seconds_accepted():
    now_ist = ist(2026, 8, 15, 0, 0, 0)
    updated_ist = ist(2026, 8, 14, 23, 45, 1)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is True


def test_exchange_date_is_current_exact_900_seconds_accepted():
    now_ist = ist(2026, 8, 15, 0, 0, 0)
    updated_ist = ist(2026, 8, 14, 23, 45, 0)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is True


def test_exchange_date_is_current_exact_901_seconds_rejected():
    now_ist = ist(2026, 8, 15, 0, 0, 0)
    updated_ist = ist(2026, 8, 14, 23, 44, 59)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is False


def test_exchange_date_is_current_00_14_59_prev_23_59_59_accepted():
    # 900 seconds (inclusive) at the boundary.
    now_ist = ist(2026, 8, 15, 0, 14, 59)
    updated_ist = ist(2026, 8, 14, 23, 59, 59)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is True


def test_exchange_date_is_current_00_15_00_prev_23_59_59_rejected():
    # 901 seconds old.
    now_ist = ist(2026, 8, 15, 0, 15, 0)
    updated_ist = ist(2026, 8, 14, 23, 59, 59)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is False


def test_exchange_date_is_current_00_15_00_prev_23_45_00_rejected():
    # 1,800 seconds old.
    now_ist = ist(2026, 8, 15, 0, 15, 0)
    updated_ist = ist(2026, 8, 14, 23, 45, 0)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is False


def test_exchange_date_is_current_future_timestamp_rejected():
    now_ist = ist(2026, 8, 15, 0, 5, 0)
    updated_ist = ist(2026, 8, 15, 0, 10, 0)
    assert market_status._exchange_date_is_current(updated_ist, now_ist) is False


@respx.mock
async def test_rollover_within_tolerance_integration():
    now = ist(2026, 8, 15, 0, 10, 0)
    upstream_time = ist(2026, 8, 14, 23, 55, 0)
    ms = _fresh_ms(upstream_time)
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": ms}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(return_value=httpx.Response(200, json=_body))
    st = await market_status.get_market_status("tok-123", now=now)
    assert st.source == "upstox"
    assert "stale" not in (st.message or "").lower()


@respx.mock
async def test_rollover_beyond_tolerance_rejected_integration():
    now = ist(2026, 8, 15, 0, 10, 0)
    upstream_time = ist(2026, 8, 14, 23, 40, 0)
    ms = _fresh_ms(upstream_time)
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": ms}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(return_value=httpx.Response(200, json=_body))
    st = await market_status.get_market_status("tok-123", now=now)
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"


@respx.mock
async def test_earlier_date_rejected():
    now = ist(2026, 8, 15, 0, 5, 0)
    upstream_time = ist(2026, 8, 13, 23, 55, 0)
    ms = _fresh_ms(upstream_time)
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": ms}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(return_value=httpx.Response(200, json=_body))
    st = await market_status.get_market_status("tok-123", now=now)
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"


@respx.mock
async def test_missing_timestamp_fails_closed():
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN"}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(200, json=_body)
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"


@respx.mock
async def test_malformed_timestamp_fails_closed():
    _body = {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": "not-a-number"}}
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(200, json=_body)
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"


def test_ist_timezone_handling():
    now_ist = ist(2026, 8, 15, 0, 0, 0)
    ms = _fresh_ms(now_ist)
    parsed = market_status._parse_epoch_ms(ms)
    assert parsed is not None
    assert parsed.astimezone(market_status.IST).replace(tzinfo=None) == now_ist.replace(tzinfo=None)
