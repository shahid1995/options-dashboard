from datetime import datetime

import httpx
import pytest
import respx

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.services import market_status, upstox

IST = market_status.IST


def ist(year, month, day, hour, minute, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=IST)


def _body(exchange, status_value, **extra_data):
    return {
        "status": "success",
        "data": {"exchange": exchange, "status": status_value, **extra_data},
    }


def _mock_status(exchange: str, status_value: str, *, http_status: int = 200, **extra_data):
    return respx.get(f"{upstox.BASE_URL}/market/status/{exchange}").mock(
        return_value=httpx.Response(
            http_status,
            json=_body(exchange, status_value, **extra_data)
            if http_status == 200
            else {"status": "error", "errors": [{"message": status_value}]},
        )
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


# ---------------- Upstox is authoritative; mapping uses NFO ----------------


@respx.mock
async def test_upstox_open_is_authoritative_and_uses_documented_nfo_path():
    route = _mock_status("NFO", "NORMAL_OPEN")
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "open"
    assert st.source == "upstox"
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
    assert st.session_state == "TRANSITION"


@respx.mock
async def test_upstox_documented_preopen_and_closing_states_are_not_open():
    values = ("PRE_OPEN_START", "PRE_OPEN_END", "CLOSING_START", "CLOSING_END")
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=[httpx.Response(200, json=_body("NFO", value)) for value in values]
    )
    for value in values:
        st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
        assert st.status == "closed", value
        assert st.session_state == "TRANSITION", value
        assert st.open is False


@respx.mock
async def test_upstox_nonexpiring_index_open_at_1530_remains_open():
    _mock_status("NFO", "NORMAL_OPEN")
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 8, 27, 15, 30, 0),
        expiries=["2026-09-24"],
    )
    assert st.status == "open"
    assert st.source == "upstox"


@respx.mock
async def test_upstox_open_cannot_override_expiring_index_cutoff():
    _mock_status("NFO", "NORMAL_OPEN")
    st = await market_status.get_market_status(
        "tok-123",
        now=ist(2026, 8, 27, 15, 30, 0),
        expiries=["2026-08-27"],
    )
    assert st.status == "closed"
    assert st.message.startswith("Upstox reports NFO NORMAL_OPEN")
    assert "local schedule blocks execution" in st.message


@respx.mock
async def test_upstox_open_cannot_override_after_1545_or_weekend_or_holiday():
    _mock_status("NFO", "NORMAL_OPEN")
    for when in (
        ist(2026, 8, 14, 15, 45, 0),
        ist(2026, 8, 15, 10, 0),  # Saturday
        ist(2026, 12, 25, 10, 0),  # NSE holiday
    ):
        st = await market_status.get_market_status("tok-123", now=when)
        assert st.status == "closed", when
        assert st.open is False


@respx.mock
async def test_stock_derivatives_use_nfo_and_stay_open_after_1530():
    _mock_status("NFO", "NORMAL_OPEN")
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
async def test_upstox_failure_falls_back_to_calendar_open():
    _mock_status("NFO", "boom", http_status=500)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "open"
    assert st.source == "calendar"


@respx.mock
async def test_upstox_failure_falls_back_to_calendar_closed_on_weekend():
    _mock_status("NFO", "boom", http_status=500)
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 15, 10, 0))
    assert st.status == "closed"
    assert st.source == "calendar"


@respx.mock
async def test_upstox_network_error_falls_back_to_calendar():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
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


async def test_invalid_exchange_path_is_never_emitted_by_raw_client():
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{upstox.BASE_URL}/market/status/NSE_FO").mock(
            return_value=httpx.Response(200, json=_body("NSE_FO", "NORMAL_OPEN"))
        )
        with pytest.raises(upstox.UpstoxError) as exc:
            await upstox.get_market_status("tok-123", exchange="NSE_FO")
        assert exc.value.status_code == 400
        assert route.call_count == 0


@respx.mock
async def test_upstox_401_surface_policy_preserved():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(
            401, json={"status": "error", "errors": [{"message": "Invalid token"}]}
        )
    )
    with pytest.raises(BrokerError) as exc:
        await market_status.get_market_status(
            "tok-123", now=ist(2026, 8, 14, 10, 0), surface_auth_rejection=True
        )
    assert exc.value.status_code == 401
    assert exc.value.code == BrokerErrorCode.TOKEN_EXPIRED
    # Default (non-pinned) behavior keeps the calendar fallback.
    fallback = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 10, 0), surface_auth_rejection=False
    )
    assert fallback.source == "calendar"


@respx.mock
async def test_upstox_403_surface_policy_preserved():
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        return_value=httpx.Response(
            403, json={"status": "error", "errors": [{"message": "Forbidden"}]}
        )
    )
    with pytest.raises(BrokerError):
        await market_status.get_market_status(
            "tok-123", now=ist(2026, 8, 14, 10, 0), surface_auth_rejection=True
        )


@respx.mock
async def test_malformed_response_envelopes_fail_closed():
    variants = [
        [],
        {"status": "error", "data": {"exchange": "NFO", "status": "NORMAL_OPEN"}},
        {"status": "success"},
        {"status": "success", "data": {"status": "NORMAL_OPEN"}},
        {"status": "success", "data": {"exchange": "NSE", "status": "NORMAL_OPEN"}},
        {"status": "success", "data": {"exchange": "NFO"}},
        {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "trade_date": "bad"}},
        {"status": "success", "data": {"exchange": "NFO", "status": "NORMAL_OPEN", "last_updated": "bad"}},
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
async def test_stale_trade_date_or_last_updated_fails_closed():
    stale_ms = int(ist(2026, 8, 13, 10, 0).timestamp() * 1000)
    respx.get(f"{upstox.BASE_URL}/market/status/NFO").mock(
        side_effect=[
            httpx.Response(200, json=_body("NFO", "NORMAL_OPEN", trade_date="2026-08-13")),
            httpx.Response(200, json=_body("NFO", "NORMAL_OPEN", last_updated=stale_ms)),
        ]
    )
    st = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st.status == "closed"
    assert st.session_state == "UNKNOWN"

    st2 = await market_status.get_market_status("tok-123", now=ist(2026, 8, 14, 10, 0))
    assert st2.status == "closed"
    assert st2.session_state == "UNKNOWN"


@respx.mock
async def test_fresh_last_updated_consistent_with_local_date_is_allowed():
    fresh_ms = int(ist(2026, 8, 14, 9, 59).timestamp() * 1000)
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


async def test_no_token_uses_calendar():
    st = await market_status.get_market_status(None, now=ist(2026, 8, 14, 10, 0))
    assert st.status == "open"
    assert st.source == "calendar"


# ---------------- Segment-aware sessions ----------------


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


def test_session_state_mapping_is_explicit():
    assert market_status.session_state_for("NORMAL_OPEN") == "OPEN"
    assert market_status.session_state_for("NORMAL_CLOSE") == "CLOSED"
    assert market_status.session_state_for("PRE_OPEN_START") == "TRANSITION"
    assert market_status.session_state_for("PRE_OPEN_END") == "TRANSITION"
    assert market_status.session_state_for("CLOSING_START") == "TRANSITION"
    assert market_status.session_state_for("CLOSING_END") == "TRANSITION"
    assert market_status.session_state_for("WHATEVER") == "UNKNOWN"
    assert market_status.session_state_for("CLOSING", market_status.EQUITY_CASH) == "CLOSING_AUCTION"
    assert market_status.session_state_for("CLOSING_START", market_status.EQUITY_CASH) == "CLOSING_AUCTION"
    assert market_status.session_state_for("CLOSING", market_status.INDEX_DERIVATIVES) == "TRANSITION"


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
    _mock_status("NSE", "CLOSING_START")
    nfo_route = _mock_status("NFO", "NORMAL_OPEN")
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 35), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "open"
    assert st.session_state == "OPEN"
    assert st.source == "upstox"
    assert nfo_route.called


@respx.mock
async def test_cash_closing_auction_is_closed_and_not_open():
    _mock_status("NSE", "CLOSING_START")
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 35), segment=market_status.EQUITY_CASH
    )
    assert st.status == "closed"
    assert st.session_state == "CLOSING_AUCTION"
    assert st.open is False


@respx.mock
async def test_fno_closing_phase_is_transition_never_auction():
    _mock_status("NFO", "CLOSING_END")
    st = await market_status.get_market_status(
        "tok-123", now=ist(2026, 8, 14, 15, 35), segment=market_status.INDEX_DERIVATIVES
    )
    assert st.status == "closed"
    assert st.session_state == "TRANSITION"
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
