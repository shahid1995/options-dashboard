"""Paper trading must use the saved Upstox Analytics Token for market data.

Regression coverage for the credential-selection defect where paper trading
handed the daily OAuth session token to the Upstox adapter, so a user with a
valid saved Analytics Token still got
``Could not load market data for NIFTY: Upstox session expired or unauthorized.``

All Upstox traffic is mocked — no live broker credentials, no real orders.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.crypto import decrypt, encrypt
from app.db import Base, get_db
from app.identity import BrokerAuthorization, BrokerConnection, store_analytics_token
from app.main import app
from app.routers import paper as paper_router
from app.routers.deps import AuthenticatedUser
from app.services import market_status as market_status_service
from app.services import token_store
from app.services.upstox import UpstoxError
from app.services.market_data_authorization import (
    ANALYTICS_SOURCE,
    LEGACY_SESSION_SOURCE,
    OAUTH_SOURCE,
    MarketDataCredential,
)
from tests.test_helpers import create_test_identity

# Day 34: paper entries go through the genuine Day-28→Day-33 chain so no
# candidate is fabricated here (same sanctioned seeding as test_paper_execution).
from tests.day34_seeding import day34_gated_seeding  # noqa: F401  (autouse fixture)

EXPIRY = "2026-08-27"
LOT = 65
ANALYTICS_TOKEN = "analytics-token-secret-AAAA"
OAUTH_BROKER_TOKEN = "oauth-broker-token-secret-BBBB"
SESSION_TOKEN = "session-token-secret-CCCC"

QUOTES = {EXPIRY: {24350: {"call": 125.25, "put": 90.0}}}


def chain_payload(expiry: str, quotes: dict) -> dict:
    data = []
    for strike, sides in quotes.items():
        item = {"strike_price": strike, "underlying_spot_price": 24000.0}
        item["call_options"] = {"market_data": {"ltp": sides["call"]}, "option_greeks": {}}
        item["put_options"] = {"market_data": {"ltp": sides["put"]}, "option_greeks": {}}
        data.append(item)
    return {"data": data}


def market_status_obj(status_value: str = "open") -> SimpleNamespace:
    return SimpleNamespace(
        status=status_value,
        source="test",
        trade_date="2026-08-14",
        checked_at="2026-08-14T10:00:00+05:30",
        message=f"test market status: {status_value}",
        error=None,
        segment="INDEX_DERIVATIVES",
        session_state="OPEN",
        timezone="Asia/Kolkata",
        trading_allowed=status_value == "open",
    )


def sqlite_session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


@pytest.fixture()
def db_session():
    engine, session_factory = sqlite_session_factory()
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture()
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        token_store.clear_token()


@pytest.fixture()
def upstox_calls():
    """Capture the credential Upstox actually received, per endpoint."""
    calls = {"chain_token": [], "status_token": [], "quote_token": []}

    async def fake_chain(token, instrument_key, expiry):
        calls["chain_token"].append(token)
        return chain_payload(expiry, QUOTES.get(expiry, {}))

    async def fake_status(token, *args, **kwargs):
        calls["status_token"].append(token)
        return market_status_obj("open")

    async def fake_quotes(token, instrument_keys, *args, **kwargs):
        calls["quote_token"].append(token)
        return {"data": {}}

    with patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=fake_chain)
    ), patch(
        "app.routers.paper.get_market_status", new=AsyncMock(side_effect=fake_status)
    ), patch(
        "app.services.upstox.get_market_quotes", new=AsyncMock(side_effect=fake_quotes)
    ):
        yield calls


# ---- seeding helpers --------------------------------------------------------


def make_connection(
    db,
    user_id: str,
    *,
    analytics_token: str | None = None,
    oauth_token: str | None = None,
    status: str = "connected",
    data_status: str | None = None,
    is_default: bool = True,
) -> BrokerConnection:
    now = datetime.now(timezone.utc)
    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user_id,
        broker="UPSTOX",
        broker_account_id=f"acct-{uuid4().hex[:8]}",
        status=status,
        is_default=is_default,
        connected_at=now,
        data_status=data_status or ("active" if analytics_token else "inactive"),
        data_source="analytics_token" if analytics_token else None,
        broker_analytics_token_encrypted=(
            encrypt(analytics_token) if analytics_token else None
        ),
    )
    db.add(conn)
    db.flush()
    if oauth_token:
        db.add(
            BrokerAuthorization(
                id=str(uuid4()),
                connection_id=conn.id,
                access_token_encrypted=encrypt(oauth_token),
                access_token_expires_at=now + timedelta(days=1),
                status="active",
                method="oauth_callback",
                issued_at=now,
            )
        )
        db.flush()
    return conn


def seed_user(db, *, session_token: str = SESSION_TOKEN, analytics_token: str | None = None):
    """Create a user+session; optionally attach a saved Analytics Token."""
    session_id, user_id = create_test_identity(db, session_token)
    if analytics_token is not None:
        make_connection(db, user_id)
        store_analytics_token(db, user_id, "UPSTOX", analytics_token)
        db.flush()
    db.commit()
    return session_id, user_id


def headers(session_id: str) -> dict:
    return {"X-Session-Id": session_id}


def exec_payload(client_order_id: str = "exec-at-1", **overrides) -> dict:
    payload = {
        "client_order_id": client_order_id,
        "symbol": "NIFTY",
        "strategy_tag": "Long Call",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": 24350,
                "option_type": "call",
                "action": "buy",
                "quantity": 1,
                "lot_size": LOT,
            }
        ],
    }
    payload.update(overrides)
    return payload


def execute(client, session_id, payload=None):
    return client.post(
        "/paper/executions", headers=headers(session_id), json=payload or exec_payload()
    )


# ---- credential resolution --------------------------------------------------


def test_analytics_token_is_used_for_paper_market_data(client, db_session, upstox_calls):
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    resp = execute(client, session_id)

    assert resp.status_code == 200, resp.text
    assert upstox_calls["chain_token"], "option chain was never requested"
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]
    assert SESSION_TOKEN not in upstox_calls["status_token"]


def test_analytics_token_takes_priority_over_oauth(client, db_session, upstox_calls):
    """Both credentials exist on ONE default connection: the Analytics Token wins.

    The OAuth fallback resolver only looks at the user's default connected
    connection, so the competing OAuth authorization MUST live on that same
    row. With both credentials valid and resolvable on the default
    connection, reversing the credential-selection order would make
    ``require_market_data_credential`` return the OAuth source/token and this
    test would fail.
    """
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    # One connection carrying BOTH credentials — the saved Analytics Token
    # (written through the real save path) and an active OAuth authorization.
    conn = make_connection(
        db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN, is_default=True
    )
    store_analytics_token(db_session, user_id, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()

    # Both credentials are present, valid and on the same default connection:
    # the fixture is what makes the priority assertion meaningful.
    connections = db_session.query(BrokerConnection).all()
    assert len(connections) == 1
    assert connections[0].id == conn.id
    assert connections[0].is_default is True
    assert connections[0].status == "connected"
    assert connections[0].data_status == "active"
    assert connections[0].broker_analytics_token_encrypted
    oauth_auth = (
        db_session.query(BrokerAuthorization)
        .filter(BrokerAuthorization.connection_id == conn.id)
        .one()
    )
    assert oauth_auth.status == "active"
    assert decrypt(oauth_auth.access_token_encrypted) == OAUTH_BROKER_TOKEN
    assert decrypt(connections[0].broker_analytics_token_encrypted) == ANALYTICS_TOKEN

    credential = paper_router.require_market_data_credential(
        db_session, AuthenticatedUser(user_id=user_id, access_token=SESSION_TOKEN)
    )
    assert credential.source == ANALYTICS_SOURCE
    assert credential.token == ANALYTICS_TOKEN
    assert credential.connection_id == conn.id
    assert credential.token != OAUTH_BROKER_TOKEN

    resp = execute(client, session_id)
    assert resp.status_code == 200, resp.text
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert OAUTH_BROKER_TOKEN not in upstox_calls["chain_token"]


def test_oauth_broker_authorization_is_the_fallback(db_session):
    """No Analytics Token → canonical OAuth broker authorization is used."""
    _session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    db_session.commit()

    credential = paper_router.require_market_data_credential(
        db_session, AuthenticatedUser(user_id=user_id, access_token=SESSION_TOKEN)
    )
    assert credential.source == OAUTH_SOURCE
    assert credential.token == OAUTH_BROKER_TOKEN


def test_legacy_session_token_is_the_last_resort(db_session):
    """Pre-architecture sessions with no connection rows keep working."""
    _session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    db_session.commit()

    credential = paper_router.require_market_data_credential(
        db_session, AuthenticatedUser(user_id=user_id, access_token=SESSION_TOKEN)
    )
    assert credential.source == LEGACY_SESSION_SOURCE
    assert credential.token == SESSION_TOKEN


def test_expired_data_authorization_is_not_used(db_session):
    """A non-authorized Analytics Token is not a usable credential."""
    _session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(
        db_session,
        user_id,
        analytics_token=ANALYTICS_TOKEN,
        status="disconnected",
        data_status="expired",
    )
    db_session.commit()

    credential = paper_router.require_market_data_credential(
        db_session, AuthenticatedUser(user_id=user_id, access_token=SESSION_TOKEN)
    )
    assert credential.source == LEGACY_SESSION_SOURCE
    assert credential.token == SESSION_TOKEN


def test_missing_credential_fails_closed(client, db_session, upstox_calls):
    """A platform-only session has no broker credential: fail closed, no call."""
    session_id, _uid = seed_user(
        db_session, session_token=f"email:{uuid4()}:platformonly"
    )

    resp = execute(client, session_id)

    assert resp.status_code == 403
    assert "Analytics Token" in resp.json()["detail"]
    assert upstox_calls["chain_token"] == []
    assert upstox_calls["status_token"] == []


@pytest.mark.parametrize(
    "session_token",
    [
        f"account:{uuid4()}:issued-account-session",
        f"email:{uuid4()}:issued-email-session",
        f"google:{uuid4()}:issued-google-session",
    ],
)
def test_platform_session_identifiers_are_never_sent_to_upstox(
    client, db_session, upstox_calls, session_token
):
    """A session identifier minted by this platform is not a broker credential.

    The legacy fallback is a negative check ("does not look like a platform
    session"), so every format ``account_security``/SSO actually mint must be
    recognised — including the ``account:`` form — or it would be handed to
    Upstox as if it were a legacy broker token.
    """
    session_id, _uid = seed_user(db_session, session_token=session_token)

    resp = execute(client, session_id)

    assert resp.status_code == 403, resp.text
    assert "Analytics Token" in resp.json()["detail"]
    assert upstox_calls["chain_token"] == []
    assert upstox_calls["status_token"] == []
    assert session_token not in resp.text


def test_unknown_opaque_token_still_keeps_legacy_compatibility(db_session):
    """Documented limitation: an unrecognised opaque value is trusted as legacy.

    No positive broker-token discriminator exists in the data model (Upstox
    tokens are opaque and no BrokerToken row is matchable from the value), so
    the negative check is retained to avoid breaking pre-architecture users.
    """
    _session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    db_session.commit()

    credential = paper_router.require_market_data_credential(
        db_session, AuthenticatedUser(user_id=user_id, access_token=SESSION_TOKEN)
    )
    assert credential.source == LEGACY_SESSION_SOURCE
    assert credential.token == SESSION_TOKEN


def test_market_status_badge_works_without_a_broker_credential(
    client, db_session, upstox_calls
):
    """The informational badge must not 403 a platform-only session.

    Regression guard: the badge used to resolve through the session token and
    ``get_market_status`` fell back to the local calendar. It needs no broker
    credential — only paper EXECUTION fails closed (see
    ``test_missing_credential_fails_closed``).
    """
    session_id, _uid = seed_user(
        db_session, session_token=f"email:{uuid4()}:platformonly"
    )

    resp = client.get("/paper/market-status", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["open"] is True
    # No credential was invented for the badge; the calendar fallback applies.
    assert upstox_calls["status_token"] == [None]


def test_other_users_analytics_token_is_never_used(client, db_session, upstox_calls):
    """Tenant isolation: user A's request never resolves user B's token."""
    session_a, user_a = create_test_identity(db_session, SESSION_TOKEN)
    _session_b, user_b = create_test_identity(db_session, "session-token-secret-DDDD")
    make_connection(db_session, user_b)
    store_analytics_token(db_session, user_b, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()

    credential_a = paper_router.require_market_data_credential(
        db_session, AuthenticatedUser(user_id=user_a, access_token=SESSION_TOKEN)
    )
    assert credential_a.source == LEGACY_SESSION_SOURCE
    assert credential_a.token == SESSION_TOKEN

    credential_b = paper_router.require_market_data_credential(
        db_session,
        AuthenticatedUser(user_id=user_b, access_token="session-token-secret-DDDD"),
    )
    assert credential_b.source == ANALYTICS_SOURCE
    assert credential_b.token == ANALYTICS_TOKEN

    resp = execute(client, session_a)
    assert resp.status_code == 200, resp.text
    assert ANALYTICS_TOKEN not in upstox_calls["chain_token"]
    assert set(upstox_calls["chain_token"]) == {SESSION_TOKEN}


# ---- failure diagnostics and secret hygiene ---------------------------------


def test_rejected_analytics_token_returns_actionable_diagnostic(client, db_session):
    """A rejected Analytics Token is reported, not silently swapped out."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    attempted: list[str] = []

    async def reject(token, instrument_key, expiry):
        attempted.append(token)
        raise BrokerError(
            BrokerErrorCode.TOKEN_EXPIRED,
            "Upstox session expired or unauthorized.",
            status_code=401,
        )

    with patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=reject)
    ), patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("open")),
    ):
        resp = execute(client, session_id)

    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail.startswith("MARKET_DATA_UNAUTHORIZED:")
    assert "Analytics Token" in detail
    # No silent credential switch: one attempt, with the saved token only.
    assert attempted == [ANALYTICS_TOKEN]
    assert ANALYTICS_TOKEN not in resp.text
    assert SESSION_TOKEN not in resp.text


@pytest.mark.parametrize("operation", ["chain", "contracts"])
def test_auth_required_analytics_rejection_preserves_error_classification(operation):
    """Both template fetch paths preserve AUTH_REQUIRED and safe metadata."""
    from app.services.template_resolution import (
        MarketDataUnauthorizedError,
        fetch_available_expiries,
        fetch_chain_for_expiry,
    )

    broker_error = BrokerError(
        BrokerErrorCode.AUTH_REQUIRED,
        "Broker authorization is required.",
        status_code=403,
        metadata={"provider": "upstox", "request_id": "req-safe-123"},
    )
    adapter = MagicMock()
    adapter.get_option_chain = AsyncMock(side_effect=broker_error)
    adapter.get_option_contracts = AsyncMock(side_effect=broker_error)

    async def fetch():
        if operation == "chain":
            return await fetch_chain_for_expiry(
                ANALYTICS_TOKEN,
                "NIFTY",
                EXPIRY,
                credential_source=ANALYTICS_SOURCE,
            )
        return await fetch_available_expiries(
            ANALYTICS_TOKEN,
            "NIFTY",
            credential_source=ANALYTICS_SOURCE,
        )

    with patch(
        "app.services.template_resolution.gateway.create", return_value=adapter
    ):
        with pytest.raises(MarketDataUnauthorizedError) as raised:
            asyncio.run(fetch())

    wrapped = raised.value
    assert wrapped.code is BrokerErrorCode.AUTH_REQUIRED
    assert wrapped.status_code == 403
    assert wrapped.metadata == {"provider": "upstox", "request_id": "req-safe-123"}

    paper_error = paper_router._market_data_error(
        wrapped, "Could not load market data", ANALYTICS_SOURCE
    )
    assert paper_error.code == "MARKET_DATA_UNAUTHORIZED"
    assert "Analytics Token" in paper_error.message
    assert "req-safe-123" not in paper_error.message


def test_no_token_material_in_http_error(client, db_session, caplog):
    """Responses and logs never carry credential material."""
    import logging

    caplog.set_level(logging.DEBUG)
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    async def reject(token, instrument_key, expiry):
        raise BrokerError(BrokerErrorCode.TOKEN_EXPIRED, "upstream rejected token")

    with patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=reject)
    ), patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("open")),
    ):
        resp = execute(client, session_id)

    text = f"{resp.text}\n{caplog.text}"
    assert ANALYTICS_TOKEN not in text
    assert SESSION_TOKEN not in text


def test_broker_error_text_does_not_embed_credentials(db_session):
    err = paper_router._market_data_error(
        BrokerError(
            BrokerErrorCode.TOKEN_EXPIRED, "Upstox session expired or unauthorized."
        ),
        "Could not load market data for NIFTY",
        ANALYTICS_SOURCE,
    )
    assert err.code == "MARKET_DATA_UNAUTHORIZED"
    assert ANALYTICS_TOKEN not in err.message
    assert SESSION_TOKEN not in err.message


# ---- market gate and credential use per workflow ----------------------------


def test_market_status_endpoint_uses_analytics_token(
    client, db_session, upstox_calls
):
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    resp = client.get("/paper/market-status", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    assert upstox_calls["status_token"] == [ANALYTICS_TOKEN]


def test_market_open_gate_still_blocks_execution(client, db_session):
    """The market-hours gate is unchanged by the credential fix."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    chain = AsyncMock()

    with patch("app.services.upstox.get_option_chain", new=chain), patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("closed")),
    ):
        resp = execute(client, session_id)

    assert resp.status_code == 409
    assert "Market is closed" in resp.json()["detail"]
    assert chain.await_count == 0


def test_new_paper_execution_succeeds_with_analytics_token(
    client, db_session, upstox_calls
):
    from app.models import PaperOrder, Position

    session_id, user_id = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    resp = execute(client, session_id)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "FILLED"
    positions = db_session.query(Position).filter(Position.user_id == user_id).all()
    assert len(positions) == 1
    assert positions[0].net_quantity == 1  # lots
    assert positions[0].lot_size == LOT
    assert positions[0].average_entry_price == 125.25
    assert db_session.query(PaperOrder).count() == 1
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}


def test_single_position_exit_uses_analytics_token(client, db_session, upstox_calls):
    from app.models import Position

    session_id, user_id = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    assert execute(client, session_id).status_code == 200
    position = (
        db_session.query(Position).filter(Position.user_id == user_id).one()
    )
    upstox_calls["chain_token"].clear()

    resp = client.post(
        f"/paper/positions/{position.id}/exit",
        headers=headers(session_id),
        json={"client_order_id": "exit-at-1", "quantity": 1},
    )

    assert resp.status_code == 200, resp.text
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]


def test_bulk_exit_uses_analytics_token(client, db_session, upstox_calls):
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    assert execute(client, session_id).status_code == 200
    assert execute(client, session_id, exec_payload("exec-at-2")).status_code == 200
    upstox_calls["chain_token"].clear()

    resp = client.post(
        "/paper/positions/exit-all",
        headers=headers(session_id),
        json={"client_order_id": "bulk-at-1"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["failed_count"] == 0
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}


def test_positions_valuation_uses_analytics_token(client, db_session, upstox_calls):
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    assert execute(client, session_id).status_code == 200

    # Capture ONLY the option-chain traffic caused by the valuation request.
    upstox_calls["chain_token"].clear()
    upstox_calls["quote_token"].clear()
    resp = client.get("/paper/positions/valuation", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    assert upstox_calls["chain_token"], "valuation never requested the option chain"
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]
    assert SESSION_TOKEN not in upstox_calls["quote_token"]


def test_valuation_without_market_data_credential_is_graceful(
    client, db_session, upstox_calls
):
    """A platform-only session keeps positions + realized P&L, prices unavailable.

    Read-only valuation must not require a broker credential: no 403, no
    authenticated broker request, and the platform session id is never sent
    to Upstox.
    """
    from app.models import Position

    session_id, user_id = seed_user(
        db_session,
        session_token="email:valuation-graceful@example.com",
        analytics_token=ANALYTICS_TOKEN,
    )
    assert execute(client, session_id).status_code == 200
    position = db_session.query(Position).filter(Position.user_id == user_id).one()

    # Drop the market-data credential: the caller is now platform-only.
    db_session.query(BrokerConnection).filter(
        BrokerConnection.user_id == user_id
    ).delete()
    db_session.commit()
    upstox_calls["chain_token"].clear()
    upstox_calls["status_token"].clear()
    upstox_calls["quote_token"].clear()

    resp = client.get("/paper/positions/valuation", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["positions"]) == 1
    valued = body["positions"][0]
    assert valued["position_id"] == position.id
    assert valued["net_quantity"] == position.net_quantity
    assert valued["realized_pnl"] == pytest.approx(position.realized_pnl)
    assert valued["current_price"] is None
    assert valued["market_value"] is None
    assert valued["live_pnl"] is None
    assert valued["live_pnl_pct"] is None
    assert valued["price_status"] == "unavailable"
    summary = body["summary"]
    assert summary["open_position_count"] == 1
    assert summary["positions_unavailable"] == 1
    assert summary["total_realized_pnl"] == pytest.approx(position.realized_pnl)
    assert summary["total_live_pnl"] is None
    assert summary["total_market_value"] is None
    assert summary["status"] == "unavailable"
    assert upstox_calls["chain_token"] == []
    assert upstox_calls["status_token"] == []
    assert upstox_calls["quote_token"] == []


def test_valuation_never_returns_or_logs_raw_exception_token(
    client, db_session, upstox_calls, caplog
):
    """A broker exception carrying the credential must not escape or be logged."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    assert execute(client, session_id).status_code == 200
    upstox_calls["chain_token"].clear()

    leaking = RuntimeError(
        f"upstream said 401 for Authorization: Bearer {ANALYTICS_TOKEN} on /chain"
    )
    caplog.set_level("DEBUG", logger="app.services.valuation")
    with patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=leaking)
    ):
        resp = client.get("/paper/positions/valuation", headers=headers(session_id))

    assert resp.status_code == 200, resp.text
    assert ANALYTICS_TOKEN not in resp.text
    assert ANALYTICS_TOKEN not in caplog.text
    # The failure is still diagnosed — safely, by exception class only.
    records = [r.getMessage() for r in caplog.records]
    assert any(
        "paper_valuation_chain_fetch_failed" in message for message in records
    ), records
    body = resp.json()
    assert body["positions"][0]["current_price"] is None
    assert body["positions"][0]["price_status"] == "unavailable"
    assert body["summary"]["status"] == "unavailable"


def test_paper_flow_never_calls_broker_order_placement(
    client, db_session, upstox_calls
):
    """Paper execution is simulated: no real order endpoint may be reached."""
    from app.brokers.adapters.upstox.adapter import UpstoxAdapter

    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    with patch.object(
        UpstoxAdapter, "place_order", side_effect=AssertionError("real order placed")
    ) as place_order, patch.object(
        UpstoxAdapter,
        "place_orders",
        side_effect=AssertionError("real orders placed"),
    ) as place_orders:
        exec_resp = execute(client, session_id)
        exit_resp = client.post(
            "/paper/positions/exit-all",
            headers=headers(session_id),
            json={"client_order_id": "bulk-at-2"},
        )

    assert exec_resp.status_code == 200, exec_resp.text
    assert exit_resp.status_code == 200, exit_resp.text
    assert place_order.call_count == 0
    assert place_orders.call_count == 0
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}


def test_token_store_entry_without_active_session_is_rejected(
    client, db_session, upstox_calls
):
    """A token-store entry alone never authenticates — no broker call happens.

    The legacy fallback trusts the token VALUE only after ``_resolve_user``
    proves an active durable ``UserSession``. An arbitrary client-supplied
    ``X-Session-Id`` that happens to have a token-store entry but no active
    platform session is rejected (401) before any Upstox request.
    """
    from app.identity import UserSession, hash_session_id

    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    # Keep the token-store entry, remove the durable platform session.
    db_session.query(UserSession).filter(
        UserSession.session_hash == hash_session_id(session_id)
    ).delete(synchronize_session=False)
    db_session.commit()
    # The legacy broker-token entry is still present in the token store.
    assert token_store.get_token(session_id) == SESSION_TOKEN
    upstox_calls["chain_token"].clear()
    upstox_calls["status_token"].clear()

    resp = execute(client, session_id)

    assert resp.status_code == 401, resp.text
    assert upstox_calls["chain_token"] == []
    assert upstox_calls["status_token"] == []


# ---- Authentication rejection must not be disguised as "market closed" ------
#
# Every paper execution/mutation route guards with the shared
# ``paper.require_paper_market_open(credential)`` helper. When the credential
# is the explicitly pinned read-only Analytics Token and Upstox rejects it
# (401/403 → TOKEN_EXPIRED), that rejection is surfaced as
# MARKET_DATA_UNAUTHORIZED (502) instead of the misleading
# "market is closed" (409) derived from the local calendar. Nothing may be
# written. OAuth/legacy credentials and genuine upstream failures keep the
# historical calendar fallback.

@pytest.fixture()
def closed_calendar():
    """Force the local NSE calendar fallback to report the market CLOSED."""
    closed = market_status_service.MarketStatus(
        status="closed",
        source="calendar",
        trade_date="2026-08-15",
        checked_at="2026-08-15T10:00:00+05:30",
        message="Local NSE calendar: outside the continuous session window.",
        segment="INDEX_DERIVATIVES",
        session_state="CLOSED",
    )
    with patch.object(
        market_status_service, "calendar_status", return_value=closed
    ):
        yield closed


def _paper_state_counts(db) -> dict:
    from app.models import PaperOrder, PaperTransaction, Position, StrategyExecution, Trade

    return {
        "executions": db.query(StrategyExecution).count(),
        "orders": db.query(PaperOrder).count(),
        "positions": db.query(Position).count(),
        "ledger": db.query(PaperTransaction).count(),
        "trades": db.query(Trade).count(),
    }


def _rejecting_market_status(exc: BrokerError):
    """Patch the market-status adapter so Upstox raises *exc*.

    Returns the patch, the fake adapter (to prove no chain read happened after
    the rejection) and the list of credentials actually handed to the broker
    adapter factory.
    """
    adapter = MagicMock()
    adapter.get_market_status = AsyncMock(side_effect=exc)
    sent: list[str | None] = []

    def _create(*_args, **kwargs):
        sent.append(kwargs.get("access_token"))
        return adapter

    return (
        patch.object(market_status_service.gateway, "create", side_effect=_create),
        adapter,
        sent,
    )


def _auth_rejection() -> BrokerError:
    return BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED,
        "Upstox session expired or unauthorized.",
        status_code=401,
    )


def _credential(token: str, source: str) -> MarketDataCredential:
    return MarketDataCredential(
        token=token, source=source, connection_id=None, broker="UPSTOX"
    )


def _open_position(client, session_id, client_order_id="at-gate-entry-1") -> dict:
    """Open a real paper position while the market is mocked OPEN."""
    async def fake_chain(token, instrument_key, expiry):
        return chain_payload(expiry, QUOTES.get(expiry, {}))

    with patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("open")),
    ), patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=fake_chain)
    ):
        resp = execute(client, session_id, exec_payload(client_order_id))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _assert_unauthorized(resp) -> None:
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert detail.startswith("MARKET_DATA_UNAUTHORIZED:"), detail
    assert "Analytics Token" in detail
    assert paper_router.MARKET_CLOSED_MSG not in detail
    assert ANALYTICS_TOKEN not in resp.text


def test_shared_gate_propagates_rejection_only_for_analytics_token():
    """Policy check on the helper itself: only the pinned Analytics Token opts in."""
    seen: list[bool] = []

    async def fake_status(token, **kwargs):
        seen.append(kwargs.get("surface_auth_rejection"))
        if kwargs.get("surface_auth_rejection"):
            raise _auth_rejection()
        return market_status_obj("closed")

    with patch("app.routers.paper.get_market_status", new=AsyncMock(side_effect=fake_status)):
        with pytest.raises(HTTPException) as analytics_error:
            asyncio.run(
                paper_router.require_paper_market_open(
                    _credential(ANALYTICS_TOKEN, ANALYTICS_SOURCE)
                )
            )
        with pytest.raises(HTTPException) as oauth_error:
            asyncio.run(
                paper_router.require_paper_market_open(
                    _credential(OAUTH_BROKER_TOKEN, OAUTH_SOURCE)
                )
            )

    assert seen == [True, False]
    assert analytics_error.value.status_code == 502
    assert str(analytics_error.value.detail).startswith("MARKET_DATA_UNAUTHORIZED:")
    assert oauth_error.value.status_code == 409
    assert oauth_error.value.detail == paper_router.MARKET_CLOSED_MSG


def test_rejected_analytics_token_blocks_execution_when_calendar_closed(
    client, db_session, closed_calendar
):
    """POST /paper/executions: 401 must win over "calendar says closed"."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    before = _paper_state_counts(db_session)
    patcher, adapter, sent = _rejecting_market_status(_auth_rejection())

    with patcher:
        resp = execute(client, session_id)

    _assert_unauthorized(resp)
    # The pinned Analytics Token was the credential probed, and the gate
    # stopped before any chain read or write.
    assert sent == [ANALYTICS_TOKEN]
    assert adapter.get_option_chain.call_count == 0
    assert _paper_state_counts(db_session) == before


def test_rejected_analytics_token_blocks_position_exit(
    client, db_session, closed_calendar
):
    """POST /paper/positions/{id}/exit shares the same gate."""
    from app.models import Position

    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    _open_position(client, session_id)
    position = db_session.query(Position).filter(Position.net_quantity > 0).one()
    before = _paper_state_counts(db_session)
    patcher, adapter, sent = _rejecting_market_status(_auth_rejection())

    with patcher:
        resp = client.post(
            f"/paper/positions/{position.id}/exit",
            headers=headers(session_id),
            json={"client_order_id": "at-gate-exit-1", "quantity": 1},
        )

    _assert_unauthorized(resp)
    assert sent == [ANALYTICS_TOKEN]
    assert adapter.get_option_chain.call_count == 0
    assert _paper_state_counts(db_session) == before
    db_session.expire_all()
    assert db_session.get(Position, position.id).status == "open"


@pytest.mark.parametrize("scope", ["STRATEGY", "ACCOUNT"])
def test_rejected_analytics_token_blocks_bulk_exits(
    client, db_session, closed_calendar, scope
):
    """Both bulk-exit routes share the same gate."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    entry = _open_position(client, session_id)
    before = _paper_state_counts(db_session)
    path = (
        f"/paper/executions/{entry['execution_id']}/exit-all"
        if scope == "STRATEGY"
        else "/paper/positions/exit-all"
    )
    patcher, adapter, sent = _rejecting_market_status(_auth_rejection())

    with patcher:
        resp = client.post(
            path,
            headers=headers(session_id),
            json={"client_order_id": f"at-gate-bulk-{scope.lower()}"},
        )

    _assert_unauthorized(resp)
    assert sent == [ANALYTICS_TOKEN]
    assert adapter.get_option_chain.call_count == 0
    assert _paper_state_counts(db_session) == before


def test_rejected_analytics_token_blocks_exit_intent(
    client, db_session, closed_calendar
):
    """POST /paper/exit-intent resolves nothing and routes nothing on rejection."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    _open_position(client, session_id, "at-gate-ei-entry")
    before = _paper_state_counts(db_session)
    patcher, adapter, sent = _rejecting_market_status(_auth_rejection())
    mock_router = MagicMock()
    mock_router.execute_intent = AsyncMock()

    with patcher, patch(
        "app.services.execution_intent.ExecutionRouter", return_value=mock_router
    ):
        resp = client.post(
            "/paper/exit-intent",
            headers=headers(session_id),
            json={
                "client_order_id": "at-gate-ei-1",
                "scope": "PORTFOLIO",
                "quantity_mode": "ALL",
            },
        )

    _assert_unauthorized(resp)
    assert sent == [ANALYTICS_TOKEN]
    assert adapter.get_option_chain.call_count == 0
    assert mock_router.execute_intent.await_count == 0
    assert _paper_state_counts(db_session) == before


@pytest.mark.parametrize(
    "path, body",
    [
        (
            "/paper/fills",
            {
                "symbol": "NIFTY",
                "strategy_tag": "Long Call",
                "starting_capital": 500000,
                "legs": [
                    {
                        "symbol": "NIFTY",
                        "action": "buy",
                        "option_type": "call",
                        "strike_price": 24350,
                        "premium": 125.25,
                        "quantity": 1,
                        "lot_size": LOT,
                        "expiration_date": EXPIRY,
                    }
                ],
            },
        ),
        ("/paper/trades/1/legs/1/close", {"exit_price": 130.0}),
    ],
)
def test_rejected_analytics_token_blocks_legacy_journal_mutations(
    client, db_session, closed_calendar, path, body
):
    """The legacy journal routes guard through the same credential-aware gate."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    before = _paper_state_counts(db_session)
    patcher, adapter, sent = _rejecting_market_status(_auth_rejection())

    with patcher:
        resp = client.post(path, headers=headers(session_id), json=body)

    _assert_unauthorized(resp)
    assert sent == [ANALYTICS_TOKEN]
    assert adapter.get_option_chain.call_count == 0
    assert _paper_state_counts(db_session) == before


# ---- Exit-intent pricing: rejection is 502, other pricing failures FAILED ---
#
# The exit-intent route resolves open positions and then prices them. A
# rejected Analytics Token during that price resolution must reach the same
# _paper_error mapping as the market-status gate (HTTP 502
# MARKET_DATA_UNAUTHORIZED). A missing quote and an unrelated upstream failure
# keep returning the documented 200 "FAILED" exit-intent result.


def _exit_intent(client, session_id, client_order_id: str):
    return client.post(
        "/paper/exit-intent",
        headers=headers(session_id),
        json={
            "client_order_id": client_order_id,
            "scope": "PORTFOLIO",
            "quantity_mode": "ALL",
        },
    )


def test_exit_intent_pricing_rejection_returns_502(client, db_session):
    """A 401 while pricing exits is 502 MARKET_DATA_UNAUTHORIZED, not FAILED."""
    from app.models import Position

    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    _open_position(client, session_id, "at-ei-price-reject-entry")
    _position = db_session.query(Position).filter(Position.net_quantity > 0).one()
    before = _paper_state_counts(db_session)
    rejected = UpstoxError(401, "Upstox returned HTTP 401 with an unreadable body")

    with patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("open")),
    ), patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=rejected)
    ):
        resp = _exit_intent(client, session_id, "at-ei-price-reject-1")

    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert detail.startswith("MARKET_DATA_UNAUTHORIZED:"), detail
    assert "Analytics Token" in detail
    assert paper_router.MARKET_CLOSED_MSG not in detail
    assert ANALYTICS_TOKEN not in resp.text
    assert _paper_state_counts(db_session) == before


async def _chain_without_quotes(token, instrument_key, expiry):
    return {"data": []}


def test_exit_intent_missing_quote_still_returns_failed(client, db_session):
    """A missing quote stays the documented 200 FAILED result."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    _open_position(client, session_id, "at-ei-price-missing-entry")
    before = _paper_state_counts(db_session)

    with patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("open")),
    ), patch(
        "app.services.upstox.get_option_chain",
        new=AsyncMock(side_effect=_chain_without_quotes),
    ):
        resp = _exit_intent(client, session_id, "at-ei-price-missing-1")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "FAILED", body
    assert body["errors"][0].startswith("BULK_EXIT_CHAIN_DATA_MISSING:"), body["errors"]
    assert _paper_state_counts(db_session) == before


def test_exit_intent_unrelated_pricing_failure_still_returns_failed(client, db_session):
    """A non-authentication pricing failure keeps the FAILED outcome (no 502)."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    _open_position(client, session_id, "at-ei-price-upstream-entry")
    before = _paper_state_counts(db_session)
    upstream = UpstoxError(500, "internal server error")

    with patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj("open")),
    ), patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=upstream)
    ):
        resp = _exit_intent(client, session_id, "at-ei-price-upstream-1")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "FAILED", body
    assert body["errors"][0].startswith("EXECUTION_FAILED:"), body["errors"]
    assert "MARKET_DATA_UNAUTHORIZED" not in resp.text
    assert _paper_state_counts(db_session) == before


def test_non_auth_market_status_failure_keeps_calendar_fallback(
    client, db_session, closed_calendar
):
    """A genuine network failure still falls back and stays fail-closed."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    before = _paper_state_counts(db_session)
    failure = BrokerError(
        BrokerErrorCode.NETWORK_ERROR,
        "Could not reach Upstox: Read timed out.",
        status_code=502,
    )
    patcher, _adapter, sent = _rejecting_market_status(failure)

    with patcher:
        resp = execute(client, session_id)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert sent == [ANALYTICS_TOKEN]
    assert _paper_state_counts(db_session) == before


@pytest.mark.parametrize("oauth_token", [OAUTH_BROKER_TOKEN, None])
def test_oauth_and_legacy_sources_keep_calendar_fallback(
    client, db_session, closed_calendar, oauth_token
):
    """Only the pinned Analytics Token opts into rejection propagation."""
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    if oauth_token:
        make_connection(db_session, user_id, oauth_token=oauth_token)
        db_session.commit()
    before = _paper_state_counts(db_session)
    patcher, _adapter, sent = _rejecting_market_status(_auth_rejection())

    with patcher:
        resp = execute(client, session_id)

    # The rejection is neither surfaced nor treated as an auth failure: the
    # local calendar (closed) decides, exactly as before this change.
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert "MARKET_DATA_UNAUTHORIZED" not in resp.text
    # The credential probed is the resolved broker credential: the OAuth
    # authorization when present, otherwise the documented pre-architecture
    # legacy session-scoped broker token. The Analytics Token is absent here.
    expected = oauth_token if oauth_token else SESSION_TOKEN
    assert sent == [expected]
    assert ANALYTICS_TOKEN not in str(sent)
    if oauth_token:
        # Never hand the StrikeNova platform session token to the broker.
        assert SESSION_TOKEN not in str(sent)
    assert _paper_state_counts(db_session) == before


# ---- Option A: legacy journal keeps platform-only calendar access ----------
#
# ``POST /paper/fills`` and ``POST /paper/trades/{id}/legs/{id}/close`` record
# user-supplied fill/exit prices, so they need no live broker quote. They are
# the ONLY routes allowed to fall back to the local exchange calendar when the
# authenticated session carries no broker market-data credential; every
# server-authoritative paper route still fails closed (403). A credential that
# IS configured keeps its previous semantics: a rejected Analytics Token stays
# 502 MARKET_DATA_UNAUTHORIZED with no calendar fallback and no state change.


def legacy_fill_payload() -> dict:
    """A journal-only fill body (client-supplied prices, single leg)."""
    return {
        "symbol": "NIFTY",
        "strategy_tag": "Long Call",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "action": "buy",
                "option_type": "call",
                "strike_price": 24350,
                "premium": 125.25,
                "quantity": 1,
                "lot_size": LOT,
                "expiration_date": EXPIRY,
            }
        ],
    }


def _calendar_market_status(status_value: str) -> market_status_service.MarketStatus:
    return market_status_service.MarketStatus(
        status=status_value,
        source="calendar",
        trade_date="2026-08-14",
        checked_at="2026-08-14T10:00:00+05:30",
        message=f"Local NSE calendar: {status_value}.",
        segment="INDEX_DERIVATIVES",
        session_state="OPEN" if status_value == "open" else "CLOSED",
    )


@pytest.fixture()
def open_calendar():
    """Deterministically report the local NSE calendar as OPEN.

    The platform-only path resolves status from the calendar with no broker
    credential, so a wall-clock dependent result would make these tests flaky.
    """
    with patch.object(
        market_status_service,
        "calendar_status",
        return_value=_calendar_market_status("open"),
    ):
        yield


def _forbid_broker_adapter():
    """Patch the broker adapter factory and record any credential handed to it.

    The platform-only legacy journal path must create NO broker adapter and
    send NO credential at all; a non-empty ``sent`` list fails the assertion.
    """
    sent: list[str | None] = []
    adapter = MagicMock()
    adapter.get_market_status = AsyncMock(
        side_effect=AssertionError("legacy journal path must not call the broker")
    )

    def _create(*_args, **kwargs):
        sent.append(kwargs.get("access_token"))
        return adapter

    return (
        patch.object(market_status_service.gateway, "create", side_effect=_create),
        adapter,
        sent,
    )


@pytest.mark.parametrize(
    "session_token",
    [
        f"email:{uuid4()}:platformonly",
        f"account:{uuid4()}:platformonly",
        f"google:{uuid4()}:platformonly",
    ],
)
def test_platform_only_fill_succeeds_when_calendar_open(
    client, db_session, open_calendar, session_token
):
    """A platform-only session journals a fill on the local calendar alone."""
    from app.models import Trade

    session_id, _uid = seed_user(db_session, session_token=session_token)
    patcher, adapter, sent = _forbid_broker_adapter()

    with patcher:
        resp = client.post(
            "/paper/fills", headers=headers(session_id), json=legacy_fill_payload()
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["status"] == "open"
    assert db_session.query(Trade).count() == 1
    # No broker credential was fabricated, probed or sent.
    assert sent == []
    assert adapter.get_market_status.await_count == 0
    assert session_token not in resp.text


def test_platform_only_leg_close_succeeds_when_calendar_open(
    client, db_session, open_calendar
):
    """A platform-only session closes a journal leg on the local calendar alone."""
    session_id, _uid = seed_user(
        db_session, session_token=f"email:{uuid4()}:platformonly"
    )
    patcher, adapter, sent = _forbid_broker_adapter()

    with patcher:
        opened = client.post(
            "/paper/fills", headers=headers(session_id), json=legacy_fill_payload()
        )
    assert opened.status_code == 201, opened.text
    trade = opened.json()
    leg_id = trade["legs"][0]["id"]

    with patcher:
        resp = client.post(
            f"/paper/trades/{trade['id']}/legs/{leg_id}/close",
            headers=headers(session_id),
            json={"exit_price": 130.0},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "closed"
    assert body["realized_pnl"] == pytest.approx(308.75)
    assert sent == []
    assert adapter.get_market_status.await_count == 0


def test_platform_only_fill_blocked_when_calendar_closed(
    client, db_session, closed_calendar
):
    """The local calendar still closes the legacy journal when it says closed."""
    session_id, _uid = seed_user(
        db_session, session_token=f"email:{uuid4()}:platformonly"
    )
    before = _paper_state_counts(db_session)
    patcher, _adapter, sent = _forbid_broker_adapter()

    with patcher:
        resp = client.post(
            "/paper/fills", headers=headers(session_id), json=legacy_fill_payload()
        )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert sent == []
    assert _paper_state_counts(db_session) == before


def test_platform_only_leg_close_blocked_when_calendar_closed(
    client, db_session, closed_calendar
):
    """A closed calendar blocks a platform-only leg close; nothing is mutated."""
    from app.models import Trade
    from app.schemas import OrderFillIn
    from app.services.journal import handlePaperOrderFill

    session_id, user_id = seed_user(
        db_session, session_token=f"email:{uuid4()}:platformonly"
    )
    # Seed the journal trade directly, so the only gate under test is the
    # closed-calendar rejection of the close request itself.
    trade = handlePaperOrderFill(user_id, OrderFillIn(**legacy_fill_payload()), db_session)
    trade_id, leg_id = trade.id, trade.legs[0].id
    before = _paper_state_counts(db_session)
    patcher, _adapter, sent = _forbid_broker_adapter()

    with patcher:
        resp = client.post(
            f"/paper/trades/{trade_id}/legs/{leg_id}/close",
            headers=headers(session_id),
            json={"exit_price": 130.0},
        )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert sent == []
    assert _paper_state_counts(db_session) == before
    assert db_session.query(Trade).one().status == "open"


@pytest.mark.parametrize("oauth_token", [OAUTH_BROKER_TOKEN, None])
def test_legacy_journal_keeps_calendar_fallback_for_non_analytics_sources(
    client, db_session, closed_calendar, oauth_token
):
    """OAuth/legacy credentials keep the historical calendar fallback here too."""
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    if oauth_token:
        make_connection(db_session, user_id, oauth_token=oauth_token)
        db_session.commit()
    before = _paper_state_counts(db_session)
    patcher, _adapter, sent = _rejecting_market_status(_auth_rejection())

    with patcher:
        resp = client.post(
            "/paper/fills", headers=headers(session_id), json=legacy_fill_payload()
        )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert "MARKET_DATA_UNAUTHORIZED" not in resp.text
    expected = oauth_token if oauth_token else SESSION_TOKEN
    assert sent == [expected]
    assert _paper_state_counts(db_session) == before


@pytest.mark.parametrize(
    "path, body",
    [
        ("/paper/executions", exec_payload("platform-only-exec")),
        ("/paper/positions/1/exit", {"client_order_id": "platform-only-exit", "quantity": 1}),
        ("/paper/positions/exit-all", {"client_order_id": "platform-only-bulk"}),
        (
            "/paper/executions/1/exit-all",
            {"client_order_id": "platform-only-strategy-bulk"},
        ),
        (
            "/paper/exit-intent",
            {
                "client_order_id": "platform-only-intent",
                "scope": "PORTFOLIO",
                "quantity_mode": "ALL",
            },
        ),
    ],
)
def test_other_paper_routes_still_require_a_market_data_credential(
    client, db_session, open_calendar, path, body
):
    """The platform-only exception is scoped to the two legacy journal routes."""
    session_id, _uid = seed_user(
        db_session, session_token=f"email:{uuid4()}:platformonly"
    )
    before = _paper_state_counts(db_session)
    patcher, adapter, sent = _forbid_broker_adapter()

    with patcher:
        resp = client.post(path, headers=headers(session_id), json=body)

    assert resp.status_code == 403, resp.text
    assert "Analytics Token" in resp.json()["detail"]
    assert "MARKET_DATA_UNAUTHORIZED" not in resp.text
    assert sent == []
    assert adapter.get_option_chain.call_count == 0
    assert _paper_state_counts(db_session) == before
