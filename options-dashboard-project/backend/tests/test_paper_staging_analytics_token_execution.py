"""Paper execution must use the saved Upstox Analytics Token for market data.

Staging regression for the reported journey: the saved Upstox Analytics Token
shows CONNECTED and Option Chain works, the OAuth broker connection is NOT
CONNECTED, but placing a paper order fails with

    Could not load market data for NIFTY: Upstox session expired or unauthorized.

Root cause: the paper mutation routes took ``user.access_token`` from
``require_session`` -- the PLATFORM session value -- and handed it to the Upstox
adapter for both the market-hours gate and the option-chain price lookup. The
read-only path never consulted the saved Analytics Token, so every market-data
call authenticated with a credential Upstox does not accept. ``/chains`` already
resolved through ``resolve_market_data_token``; :mod:`app.routers.paper` did not.

These tests exercise real route/service integration: the credential Upstox
actually receives is captured at the adapter boundary, and the resulting
persisted records are asserted in the database. All broker traffic is mocked;
no live credential is used and no real order is ever placed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.crypto import decrypt, encrypt
from app.db import Base, get_db
from app.identity import (
    BrokerAuthorization,
    BrokerConnection,
    User,
    create_session_record,
    store_analytics_token,
)
from app.main import app
from app.models import (
    Leg,
    PaperAccount,
    PaperOrder,
    PaperTransaction,
    Position,
    StrategyExecution,
    Trade,
)
from app.routers import paper as paper_router
from app.routers.deps import AuthenticatedUser
from app.services import token_store
from app.services import upstox as upstox_service
from app.services.market_data_authorization import (
    ANALYTICS_SOURCE,
    LEGACY_SESSION_SOURCE,
    OAUTH_SOURCE,
    resolve_market_data_token,
)
from tests.test_helpers import create_test_identity

# Paper entries run through the genuine Day-28 -> Day-33 chain, so no strategy
# candidate or risk decision is fabricated here (same sanctioned seeding the
# existing test_paper_execution module uses).
from tests.day34_seeding import day34_gated_seeding  # noqa: F401  (autouse)

EXPIRY = "2026-08-27"
OTHER_EXPIRY = "2026-09-24"
LOT = 65
STRIKE = 24350
OTHER_STRIKE = 24500
LTP = 125.25

# Distinct, obviously-fake markers so a leaked credential is unmistakable in an
# assertion failure message.
ANALYTICS_TOKEN = "analytics-token-marker-AAAA"
OAUTH_BROKER_TOKEN = "oauth-broker-token-marker-BBBB"
SESSION_TOKEN = "legacy-session-token-marker-CCCC"
PLATFORM_TOKEN = "email:platform-user:00000000"


def chain_payload(expiry: str, strikes: dict[float, dict] | None = None) -> dict:
    """One option chain in Upstox response shape."""
    quotes = strikes or {STRIKE: {"call": LTP, "put": 90.0}}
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
        session_state="OPEN" if status_value == "open" else "CLOSED",
        timezone="Asia/Kolkata",
        trading_allowed=status_value == "open",
    )


class UpstoxProbe:
    """Capture the credential Upstox actually received, per endpoint."""

    def __init__(self) -> None:
        self.chain_token: list[str] = []
        self.status_token: list[str | None] = []
        self.quote_token: list[str] = []
        self.status_error: BrokerError | None = None
        self.status_response: dict | None = None
        self.chain_error: BrokerError | None = None
        self.chain_override: dict | None = None
        self.chain_calls: list[tuple[str, str]] = []
        self.chain_overrides: dict[tuple[str, str], dict] = {}


@pytest.fixture()
def upstox(monkeypatch):
    """Deterministic Upstox adapter double.

    Both the market-hours gate and the price resolver build their adapter via
    ``gateway.create(...)``, so patching the adapter CLASS intercepts exactly
    the calls the paper routes make, while the real gateway/wiring stays in
    place. Each double records the credential it was handed: a leak is then
    observable as a value, not as a mocked assertion.
    """
    probe = UpstoxProbe()

    # Deterministic wall clock: these integration tests use fixed 2026-08-14
    # trade dates and 2026-08-27 expiries. The real clock would make them
    # historical/stale once the calendar advances.
    from app.services import market_status as _market_status_service

    frozen_now = datetime(2026, 8, 14, 10, 0, tzinfo=_market_status_service.IST)
    monkeypatch.setattr(_market_status_service, "ist_now", lambda: frozen_now)

    class RecordingAdapter:
        def __init__(self, access_token=None, **kwargs):
            self._access_token = access_token

        async def get_market_status(self, exchange="NFO"):
            probe.status_token.append(self._access_token)
            if probe.status_error is not None:
                raise probe.status_error
            if probe.status_response is not None:
                return probe.status_response
            return {
                "status": "success",
                "data": {
                    "exchange": exchange,
                    "status": "NORMAL_OPEN",
                    # Documented millisecond timestamp, current for the frozen
                    # exchange clock used by this test module.
                    "last_updated": int(
                        _market_status_service.ist_now().timestamp() * 1000
                    ),
                },
            }

        async def get_option_chain(self, symbol, expiry_date):
            probe.chain_token.append(self._access_token)
            probe.chain_calls.append((symbol, expiry_date))
            if probe.chain_error is not None:
                raise probe.chain_error
            override = probe.chain_overrides.get((symbol, expiry_date))
            return {"chain": self._to_chain(override or probe.chain_override or chain_payload(expiry_date))}

        @staticmethod
        def _to_chain(payload):
            """Upstox raw payload -> normalised chain rows the resolver reads."""
            rows = []
            for item in payload.get("data", []):
                row = {"strike": item["strike_price"]}
                for side in ("call", "put"):
                    md = item.get(f"{side}_options", {}).get("market_data") or {}
                    row[side] = {"ltp": md.get("ltp")}
                rows.append(row)
            return rows

    from app.brokers.registry import BROKER_REGISTRY

    # Every market-data call in scope goes through gateway.create() ->
    # BROKER_REGISTRY.create(), which resolves the factory at call time.
    monkeypatch.setitem(BROKER_REGISTRY._factories, "UPSTOX", RecordingAdapter)
    yield probe


@pytest.fixture()
def db_session(monkeypatch):
    """Isolated in-memory SQLite database (project convention)."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    import app.db as _db_mod

    monkeypatch.setattr(_db_mod, "SessionLocal", TestSession)
    session = TestSession()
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


def make_connection(
    db,
    user_id: str,
    *,
    analytics_token: str | None = None,
    oauth_token: str | None = None,
    status: str = "connected",
    data_status: str | None = None,
    broker: str = "UPSTOX",
    is_default: bool = True,
) -> BrokerConnection:
    now = datetime.now(timezone.utc)
    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user_id,
        broker=broker,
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


def _seed_user_session_only(db, token):
    """User + durable session + warm cache entry, NO broker connection.

    The analytics connection is created by ``make_connection`` right
    after; a helper-created default OAuth connection here would
    shadow it (``store_analytics_token`` reuses the default)."""
    user_id = str(uuid4())
    db.add(User(id=user_id, status="active", identity_source="email", broker_provider=None))
    db.flush()
    session_id = token_store.set_token(token, persist_to_db=False)
    create_session_record(db, user_id, session_id)
    return session_id, user_id


def seed_user(
    db, *, platform_session: bool = False, analytics_token: str | None = ANALYTICS_TOKEN
) -> tuple[str, str]:
    """Return ``(session_id, user_id)`` for a user with a saved Analytics Token.

    ``platform_session=True`` mirrors the founder: an email login whose session
    carries NO broker credential at all (so ``user.access_token`` is the
    platform identifier, exactly the value that used to reach Upstox).
    """
    if platform_session:
        user_id = str(uuid4())
        db.add(
            User(
                id=user_id,
                status="active",
                identity_source="email",
                broker_provider=None,
            )
        )
        db.flush()
        session_id = token_store.set_token(PLATFORM_TOKEN, persist_to_db=False, kind="platform")
        create_session_record(db, user_id, session_id)
    else:
        # Broker-token session WITHOUT a default connection: the
        # round-9 helper's oauth connection would shadow the
        # analytics connection this helper is about to create.
        # Seed user + session only; make_connection below creates
        # the (single) analytics connection.
        if analytics_token is not None:
            session_id, user_id = _seed_user_session_only(db, SESSION_TOKEN)
        else:
            session_id, user_id = create_test_identity(db, SESSION_TOKEN)

    if analytics_token is not None:
        make_connection(db, user_id, analytics_token=analytics_token)
        store_analytics_token(db, user_id, "UPSTOX", analytics_token)
        db.flush()
    db.commit()
    return session_id, user_id


def exec_payload(client_order_id: str = "exec-staging-at-1", **overrides) -> dict:
    payload = {
        "client_order_id": client_order_id,
        "symbol": "NIFTY",
        "strategy_tag": "Long Call",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": STRIKE,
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
        "/paper/executions",
        headers={"X-Session-Id": session_id},
        json=payload or exec_payload(),
    )


def financial_records(db) -> dict[str, int]:
    """Count every record a paper fill may write (side-effect detector)."""
    return {
        name: len(db.scalars(select(model)).all())
        for name, model in (
            ("executions", StrategyExecution),
            ("orders", PaperOrder),
            ("positions", Position),
            ("transactions", PaperTransaction),
            ("journal_trades", Trade),
            ("journal_legs", Leg),
            ("accounts", PaperAccount),
        )
    }


def authenticate(db, user_id: str) -> AuthenticatedUser:
    return AuthenticatedUser(user_id=user_id, access_token=PLATFORM_TOKEN)


# ---- 1-4: credential resolution --------------------------------------------


def test_saved_analytics_token_resolves_without_any_oauth_connection(db_session):
    """Valid saved Analytics Token + OAuth NOT CONNECTED (the reported state)."""
    _sid, user_id = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)

    # No OAuth authorization exists anywhere for this user.
    assert db_session.scalars(select(BrokerAuthorization)).all() == []
    connection = db_session.scalars(select(BrokerConnection)).one()
    assert connection.status == "connected"
    assert connection.data_status == "active"

    credential = paper_router.require_market_data_credential(
        db_session, authenticate(db_session, user_id)
    )
    assert credential.source == ANALYTICS_SOURCE
    assert credential.token == ANALYTICS_TOKEN
    assert credential.broker == "UPSTOX"
    assert credential.connection_id == connection.id


def test_analytics_token_is_preferred_when_oauth_also_exists(db_session):
    """Both credentials on ONE default connection: Analytics Token wins."""
    _sid, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    store_analytics_token(db_session, user_id, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()

    credential = paper_router.require_market_data_credential(
        db_session, authenticate(db_session, user_id)
    )
    assert credential.source == ANALYTICS_SOURCE
    assert credential.token == ANALYTICS_TOKEN
    assert credential.token != OAUTH_BROKER_TOKEN


def test_oauth_is_the_fallback_only_without_an_analytics_token(db_session):
    _sid, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    db_session.commit()

    credential = paper_router.require_market_data_credential(
        db_session, authenticate(db_session, user_id)
    )
    assert credential.source == OAUTH_SOURCE
    assert credential.token == OAUTH_BROKER_TOKEN


def test_another_users_analytics_token_is_never_resolved(db_session):
    """Ownership: a second user can never borrow the first user's token."""
    owner_session, owner_id = create_test_identity(db_session, "token-owner")
    _other_session, other_id = create_test_identity(db_session, "token-other")
    assert owner_session != _other_session
    make_connection(db_session, owner_id, analytics_token=ANALYTICS_TOKEN)
    store_analytics_token(db_session, owner_id, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()

    # The owner does resolve their own token.
    owned = paper_router.require_market_data_credential(
        db_session, authenticate(db_session, owner_id)
    )
    assert owned.token == ANALYTICS_TOKEN
    assert owned.source == ANALYTICS_SOURCE

    # A different user never sees it: their opaque session value is the only
    # remaining legacy candidate, and the stored token is not among them.
    # The resolver returns None; the legacy session fallback is a separate
    # endpoint-level step. Either way the owner's token is never surfaced.
    other = paper_router.optional_market_data_credential(
        db_session, authenticate(db_session, other_id)
    )
    assert other is None


def test_non_upstox_authorization_is_never_resolved(db_session):
    """A non-Upstox connection must never be handed to the Upstox adapter."""
    _sid, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(
        db_session,
        user_id,
        oauth_token=OAUTH_BROKER_TOKEN,
        broker="ZERODHA",
    )
    db_session.commit()

    credential = paper_router.optional_market_data_credential(
        db_session, authenticate(db_session, user_id)
    )
    assert credential is None, "a non-Upstox authorization must never reach Upstox"


def test_unauthorized_analytics_connection_is_not_used(db_session):
    """Only connected + active data status authorizes the token."""
    _sid, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(
        db_session,
        user_id,
        analytics_token=ANALYTICS_TOKEN,
        status="disconnected",
        data_status="expired",
    )
    db_session.commit()

    credential = paper_router.optional_market_data_credential(
        db_session, authenticate(db_session, user_id)
    )
    assert credential is None, "an unauthorized Analytics Token must not resolve"


def test_platform_session_without_market_data_fails_closed(
    client, db_session, upstox
):
    """Platform-only session with no credential must not reach the broker."""
    session_id, _uid = seed_user(db_session, platform_session=True, analytics_token=None)

    resp = execute(client, session_id)

    assert resp.status_code == 403, resp.text
    assert "Market data is not connected" in resp.text
    assert upstox.status_token == []
    assert upstox.chain_token == []


# ---- 9-11: market-status and price resolution share the credential ---------


def test_market_status_and_price_resolution_use_the_same_analytics_token(
    client, db_session, upstox
):
    """Both stages receive the resolved Analytics Token; never the session id."""
    session_id, _uid = seed_user(db_session, platform_session=True)

    resp = execute(client, session_id)

    assert resp.status_code == 200, resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert upstox.chain_token, "option chain was never requested"
    assert set(upstox.chain_token) == {ANALYTICS_TOKEN}
    # The platform session identifier is never presented as a broker credential.
    assert PLATFORM_TOKEN not in upstox.status_token
    assert PLATFORM_TOKEN not in upstox.chain_token


def test_market_status_badge_uses_the_resolved_credential(client, db_session, upstox):
    session_id, _uid = seed_user(db_session, platform_session=True)

    resp = client.get("/paper/market-status", headers={"X-Session-Id": session_id})

    assert resp.status_code == 200, resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]


# ---- 5-8: rejection handling, no fallback, no leakage ---------------------


def test_rejected_analytics_token_surfaces_market_data_unauthorized(
    client, db_session, upstox
):
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.chain_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED,
        "Upstox session expired or unauthorized.",
        status_code=401,
    )
    before = financial_records(db_session)

    resp = execute(client, session_id)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert "rejected your saved Analytics Token" in resp.text
    # No silent credential substitution after an explicit rejection.
    assert set(upstox.chain_token) == {ANALYTICS_TOKEN}
    assert financial_records(db_session) == before


def test_rejected_analytics_token_on_the_status_gate_is_not_market_closed(
    client, db_session, upstox
):
    """A rejected token must not be disguised as a calendar "market closed"."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.status_error = BrokerError(
        BrokerErrorCode.AUTH_REQUIRED, "unauthorized", status_code=401
    )
    before = financial_records(db_session)

    resp = execute(client, session_id)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_token_material_never_appears_in_an_error_response(
    client, db_session, upstox
):
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.chain_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED, "expired", status_code=401
    )

    resp = execute(client, session_id)

    assert ANALYTICS_TOKEN not in resp.text
    assert PLATFORM_TOKEN not in resp.text


def test_no_token_material_in_logs(client, db_session, upstox, caplog):
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.status_error = BrokerError(
        BrokerErrorCode.NETWORK_ERROR, "boom", status_code=503
    )

    with caplog.at_level("DEBUG"):
        client.get("/paper/positions/valuation", headers={"X-Session-Id": session_id})
        execute(client, session_id)

    for record in caplog.records:
        assert ANALYTICS_TOKEN not in record.getMessage()
        assert PLATFORM_TOKEN not in record.getMessage()


# ---- 12-14: fail-closed gates and missing market data ----------------------


@pytest.mark.parametrize("status_value", ["closed", "unknown"])
def test_closed_or_unknown_market_blocks_execution(
    client, db_session, upstox, status_value
):
    session_id, _uid = seed_user(db_session, platform_session=True)
    before = financial_records(db_session)

    with patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj(status_value)),
    ):
        resp = execute(client, session_id)

    assert resp.status_code == 409, resp.text
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


@pytest.mark.parametrize("status_value", ["closed", "unknown"])
def test_acknowledgement_token_cannot_bypass_market_hours(
    client, db_session, upstox, status_value
):
    """PR #195 consent authorizes advisory risk warnings, not closed trading."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    payload = exec_payload(f"exec-ack-market-{status_value}-1")
    headers = {"X-Session-Id": session_id}
    assessed = client.post("/paper/executions/assess", headers=headers, json=payload)
    assert assessed.status_code == 200, assessed.text
    acknowledged = client.post(
        "/paper/executions/acknowledge",
        headers=headers,
        json={
            **payload,
            "assessment_token": assessed.json()["assessment_token"],
            "acknowledged": True,
        },
    )
    assert acknowledged.status_code == 200, acknowledged.text
    token = acknowledged.json()["acknowledgement_token"]

    before = financial_records(db_session)
    with patch(
        "app.routers.paper.get_market_status",
        new=AsyncMock(return_value=market_status_obj(status_value)),
    ):
        resp = execute(
            client, session_id, {**payload, "acknowledgement_token": token}
        )

    assert resp.status_code == 409, resp.text
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_expiring_index_contract_after_1530_is_blocked_without_mutation(
    client, db_session, upstox, monkeypatch
):
    """The execution route passes the leg expiry to the contract-aware gate."""
    from app.services import market_status as market_status_service

    late = datetime(2026, 8, 27, 15, 30, 0, tzinfo=market_status_service.IST)
    monkeypatch.setattr(market_status_service, "ist_now", lambda: late)
    session_id, _uid = seed_user(db_session, platform_session=True)
    before = financial_records(db_session)

    # EXPIRY == 2026-08-27 == trade date; index contract at its 15:30 cutoff.
    resp = execute(client, session_id, exec_payload("exec-expiry-cutoff-1"))

    assert resp.status_code == 409, resp.text
    assert upstox.status_token, "the market-hours gate must have run"
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


@pytest.mark.parametrize(
    "probe_state",
    ["missing_timestamp", "wrong_exchange", "stale", "invalid_exchange_400", "normal_close"],
)
def test_unverifiable_or_invalid_market_status_blocks_without_mutation(
    client, db_session, upstox, probe_state
):
    """Malformed, stale, wrong-exchange, HTTP 400 and closed statuses never write."""
    from app.services import market_status as market_status_service

    session_id, _uid = seed_user(db_session, platform_session=True)
    now = market_status_service.ist_now()
    if probe_state == "missing_timestamp":
        upstox.status_response = {
            "status": "success",
            "data": {"exchange": "NFO", "status": "NORMAL_OPEN"},
        }
    elif probe_state == "wrong_exchange":
        upstox.status_response = {
            "status": "success",
            "data": {
                "exchange": "NSE",
                "status": "NORMAL_OPEN",
                "last_updated": int(now.timestamp() * 1000),
            },
        }
    elif probe_state == "stale":
        upstox.status_response = {
            "status": "success",
            "data": {
                "exchange": "NFO",
                "status": "NORMAL_OPEN",
                "last_updated": int((now - timedelta(days=1)).timestamp() * 1000),
            },
        }
    elif probe_state == "invalid_exchange_400":
        upstox.status_error = BrokerError(
            BrokerErrorCode.UPSTREAM_ERROR, "Invalid exchange", status_code=400
        )
    else:
        upstox.status_response = {
            "status": "success",
            "data": {
                "exchange": "NFO",
                "status": "NORMAL_CLOSE",
                "last_updated": int(now.timestamp() * 1000),
            },
        }
    before = financial_records(db_session)

    resp = execute(client, session_id, exec_payload(f"exec-bad-status-{probe_state}-1"))

    assert resp.status_code == 409, resp.text
    assert upstox.status_token, "the market-hours gate must have run"
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_acknowledgement_token_cannot_bypass_invalid_exchange_gate(
    client, db_session, upstox
):
    """An acknowledgement token never bypasses an invalid-exchange fail-closed gate."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    payload = exec_payload("exec-ack-invalid-exchange-1")
    headers = {"X-Session-Id": session_id}
    assessed = client.post("/paper/executions/assess", headers=headers, json=payload)
    assert assessed.status_code == 200, assessed.text
    acknowledged = client.post(
        "/paper/executions/acknowledge",
        headers=headers,
        json={
            **payload,
            "assessment_token": assessed.json()["assessment_token"],
            "acknowledged": True,
        },
    )
    assert acknowledged.status_code == 200, acknowledged.text
    token = acknowledged.json()["acknowledgement_token"]
    upstox.status_error = BrokerError(
        BrokerErrorCode.UPSTREAM_ERROR, "Invalid exchange", status_code=400
    )
    before = financial_records(db_session)

    resp = execute(
        client, session_id, {**payload, "acknowledgement_token": token}
    )

    assert resp.status_code == 409, resp.text
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_nonexpiring_index_contract_after_1530_can_execute(
    client, db_session, upstox, monkeypatch
):
    """A later-expiry index contract stays eligible at 15:30 on another expiry day."""
    from app.services import market_status as market_status_service

    late = datetime(2026, 8, 27, 15, 30, 0, tzinfo=market_status_service.IST)
    monkeypatch.setattr(market_status_service, "ist_now", lambda: late)
    session_id, _uid = seed_user(db_session, platform_session=True)
    payload = exec_payload("exec-nonexpiring-1530-1")
    payload["legs"][0]["expiration_date"] = OTHER_EXPIRY
    before = financial_records(db_session)

    resp = execute(client, session_id, payload)

    assert resp.status_code == 200, resp.text
    assert financial_records(db_session)["executions"] == before["executions"] + 1


def test_non_auth_market_status_failure_does_not_authorize_execution(
    client, db_session, upstox
):
    """Network/timeout failures no longer authorize calendar-open execution."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.status_error = BrokerError(
        BrokerErrorCode.NETWORK_ERROR, "timeout", status_code=503
    )
    before = financial_records(db_session)

    resp = execute(client, session_id)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_UNKNOWN_MSG
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_missing_strike_blocks_execution(client, db_session, upstox):
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.chain_override = chain_payload(EXPIRY, {OTHER_STRIKE: {"call": LTP, "put": 90.0}})
    before = financial_records(db_session)

    resp = execute(client, session_id)

    # Fail closed: no price for this strike means no execution.
    assert resp.status_code == 409, resp.text
    assert "CHAIN_DATA_MISSING" in resp.text
    assert financial_records(db_session) == before


def test_invalid_ltp_blocks_execution(client, db_session, upstox):
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.chain_override = chain_payload(EXPIRY, {STRIKE: {"call": 0.0, "put": 90.0}})
    before = financial_records(db_session)

    resp = execute(client, session_id)

    # A non-positive LTP is "no price", never a free fill.
    assert resp.status_code == 409, resp.text
    assert "CHAIN_DATA_MISSING" in resp.text
    assert financial_records(db_session) == before


def test_missing_option_chain_blocks_execution(client, db_session, upstox):
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.chain_error = BrokerError(
        BrokerErrorCode.UPSTREAM_ERROR, "no chain", status_code=500
    )
    before = financial_records(db_session)

    resp = execute(client, session_id)

    assert resp.status_code == 502, resp.text
    assert financial_records(db_session) == before


# ---- 15-17: the simulated execution really happens and persists -----------


def test_paper_order_executes_through_the_simulation_engine(
    client, db_session, upstox
):
    """End to end: status gate -> price resolution -> execute_strategy -> DB."""
    session_id, user_id = seed_user(db_session, platform_session=True)

    with patch("app.routers.paper.execute_strategy", wraps=paper_router.execute_strategy) as spy:
        resp = execute(client, session_id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["execution_id"]
    assert body["status"] == "FILLED"
    assert spy.called, "the simulation engine was never reached"

    execution = db_session.scalar(
        select(StrategyExecution).where(
            StrategyExecution.user_id == user_id,
            StrategyExecution.client_order_id == "exec-staging-at-1",
        )
    )
    assert execution is not None
    assert execution.status == "FILLED"
    assert execution.symbol == "NIFTY"


def test_option_identity_and_price_mapping_are_correct(client, db_session, upstox):
    session_id, _uid = seed_user(db_session, platform_session=True)

    resp = execute(client, session_id)
    assert resp.status_code == 200, resp.text
    execution_id = resp.json()["execution_id"]

    orders = db_session.scalars(
        select(PaperOrder).where(PaperOrder.execution_id == execution_id)
    ).all()
    assert len(orders) == 1
    order = orders[0]
    assert order.symbol == "NIFTY"
    assert order.strike == STRIKE, "wrong strike mapped"
    assert order.option_type == "call", "wrong side mapped"
    assert order.expiry == EXPIRY, "wrong expiry mapped"
    assert order.status == "FILLED"
    # The fill price is the quoted NIFTY call LTP, not a default or stale value.
    assert order.fill_price == pytest.approx(LTP)


def test_persisted_records_are_consistent(client, db_session, upstox):
    session_id, user_id = seed_user(db_session, platform_session=True)

    resp = execute(client, session_id)
    assert resp.status_code == 200, resp.text
    execution_id = resp.json()["execution_id"]

    position = db_session.scalar(
        select(Position).where(
            Position.user_id == user_id, Position.strategy_execution_id == execution_id
        )
    )
    assert position is not None
    assert position.strike == STRIKE
    assert position.expiry == EXPIRY
    assert position.option_type == "call"
    # net_quantity is signed LOTS, not contracts: 1 lot of 65.
    assert position.net_quantity == 1
    assert position.lot_size == LOT
    assert position.average_entry_price == pytest.approx(LTP)

    transactions = db_session.scalars(
        select(PaperTransaction).where(PaperTransaction.execution_id == execution_id)
    ).all()
    assert transactions, "no ledger record was written"

    # The journal is the trades/legs log written by handlePaperOrderFill.
    trade = db_session.scalar(
        select(Trade).where(Trade.user_id == position.user_id, Trade.status == "open")
    )
    assert trade is not None, "no journal trade was written"
    legs = db_session.scalars(
        select(Leg).where(Leg.trade_id == trade.id)
    ).all()
    assert legs, "no journal leg was written"
    assert legs[0].strike_price == STRIKE


# ---- 19: idempotency -----------------------------------------------------


def test_idempotent_replay_returns_the_original_execution(client, db_session, upstox):
    session_id, _uid = seed_user(db_session, platform_session=True)

    first = execute(client, session_id)
    assert first.status_code == 200, first.text
    counts = financial_records(db_session)

    replay = execute(client, session_id)

    assert replay.status_code == 200, replay.text
    assert replay.json()["execution_id"] == first.json()["execution_id"]
    assert financial_records(db_session) == counts


# ---- 21: no real broker order --------------------------------------------


def test_real_broker_order_placement_is_never_invoked(client, db_session, upstox):
    """The Analytics Token is a read-only market-data credential."""
    from app.brokers.adapters.upstox.adapter import UpstoxAdapter
    from app.routers import paper as paper_module

    # The paper router must never touch an order-placement entry point: the
    # adapter does expose them (live trading), so this is the boundary that
    # actually keeps the Analytics Token read-only during paper execution.
    source = open(paper_module.__file__, encoding="utf-8").read()
    for name in ("place_order", "place_orders", "modify_order", "cancel_order"):
        assert name not in source, f"paper.py must not reference {name}"

    session_id, _uid = seed_user(db_session, platform_session=True)
    with patch(
        "app.services.upstox._request", new=AsyncMock(side_effect=AssertionError("no HTTP"))
    ):
        resp = execute(client, session_id)
    assert resp.status_code == 200, resp.text


# ---- market_status.surface_auth_rejection --------------------------------


def test_auth_rejection_classification_is_credential_agnostic():
    from app.services.market_status import _is_auth_rejection

    assert _is_auth_rejection(
        BrokerError(BrokerErrorCode.TOKEN_EXPIRED, "x", status_code=401)
    )
    assert _is_auth_rejection(
        BrokerError(BrokerErrorCode.AUTH_REQUIRED, "x", status_code=403)
    )
    # Non-authentication failures keep the fallback policy.
    assert not _is_auth_rejection(
        BrokerError(BrokerErrorCode.NETWORK_ERROR, "x", status_code=503)
    )
    assert not _is_auth_rejection(
        BrokerError(BrokerErrorCode.MAINTENANCE, "x", status_code=500)
    )
    assert not _is_auth_rejection(RuntimeError("boom"))


async def test_market_status_default_call_surfaces_auth_rejection():
    """Auth rejections are surfaced regardless of the legacy opt-in flag."""
    from app.services.market_status import get_market_status

    async def rejected(self, exchange="NFO"):
        raise BrokerError(BrokerErrorCode.TOKEN_EXPIRED, "expired", status_code=401)

    from app.brokers.adapters.upstox.adapter import UpstoxAdapter

    with patch.object(UpstoxAdapter, "get_market_status", new=rejected):
        for surface in (False, True):
            with pytest.raises(BrokerError):
                await get_market_status(
                    ANALYTICS_TOKEN, surface_auth_rejection=surface
                )


# ---- valuation with and without a credential -----------------------------


def test_valuation_renders_with_a_valid_credential(client, db_session, upstox):
    """Valuation prices a REAL open position through the saved Analytics Token.

    The probe is cleared after the entry execution so the assertions below can
    only be satisfied by the VALUATION request itself - previously an earlier
    execution call could leave the tokens in place and satisfy them.
    """
    session_id, _uid = seed_user(db_session, platform_session=True)
    assert execute(client, session_id).status_code == 200
    assert db_session.scalars(select(Position)).one().status == "open"

    upstox.chain_token.clear()
    upstox.quote_token.clear()
    upstox.status_token.clear()

    resp = client.get("/paper/positions/valuation", headers={"X-Session-Id": session_id})

    assert resp.status_code == 200, resp.text
    # The valuation request itself used the Analytics Token - nothing else.
    assert upstox.chain_token, "valuation must fetch the chain for the open position"
    assert set(upstox.chain_token) == {ANALYTICS_TOKEN}

    body = resp.json()
    positions = body["positions"]
    assert len(positions) == 1
    pos = positions[0]
    assert pos["price_status"] == "available"
    assert pos["current_price"] == LTP
    assert pos["market_value"] is not None
    assert body["summary"]["positions_with_price"] == 1
    assert body["summary"]["positions_unavailable"] == 0


def test_valuation_does_not_call_the_broker_without_a_credential(
    client, db_session, upstox
):
    """A REAL open position with NO credential stays explicit-unavailable.

    The previous version created no position, so it returned before reaching
    the optional-credential path at all and proved nothing.
    """
    session_id, user_id = seed_user(db_session, platform_session=True)
    assert execute(client, session_id).status_code == 200

    # Remove every market-data credential, keeping the platform session.
    revoke_all_credentials(db_session, user_id)
    assert resolve_market_data_token(db_session, user_id) is None

    upstox.chain_token.clear()
    upstox.quote_token.clear()
    upstox.status_token.clear()

    resp = client.get("/paper/positions/valuation", headers={"X-Session-Id": session_id})

    assert resp.status_code == 200, resp.text
    # The open position is still returned - no credential is not an error.
    body = resp.json()
    positions = body["positions"]
    assert len(positions) == 1
    pos = positions[0]
    # Missing prices are explicit: None, never 0 or a fabricated number.
    assert pos["price_status"] == "unavailable"
    assert pos["current_price"] is None
    assert pos["market_value"] is None
    assert pos["live_pnl"] is None
    assert pos["live_pnl_pct"] is None
    assert body["summary"]["positions_unavailable"] == 1
    assert body["summary"]["positions_with_price"] == 0
    # Realized P&L is still served from the journal, untouched by the missing
    # live mark.
    assert isinstance(pos["realized_pnl"], (int, float))
    # NO Upstox adapter and NO market-data request.
    assert upstox.chain_token == []
    assert upstox.quote_token == []
    assert upstox.status_token == []


# ---- platform_session classification (account: prefix) -------------------


@pytest.mark.parametrize(
    "token",
    [
        "email:user-id:abc",
        "google:user-id:abc",
        "account:user-id:abc",
    ],
)
def test_platform_session_prefixes_are_recognised(token):
    from app.services.platform_session import is_platform_session_token

    assert is_platform_session_token(token) is True


@pytest.mark.parametrize(
    "token",
    [
        "eyJhbGciOiJIUzI1NiJ9.opaque-broker-token",
        "analytics-token-marker-AAAA",
        "accounting:user-id:abc",
        "account",
        "",
        None,
    ],
)
def test_non_platform_tokens_are_not_platform_sessions(token):
    from app.services.platform_session import is_platform_session_token

    assert is_platform_session_token(token) is False


def test_account_login_issues_a_recognised_platform_session(client, db_session):
    """The account-login session id is classified as a platform session."""
    from app.services.platform_session import is_platform_session_token

    user_id = str(uuid4())
    db_session.add(
        User(id=user_id, status="active", identity_source="email", broker_provider=None)
    )
    db_session.flush()

    from app.services.account_security import issue_account_session

    session_id, _record = issue_account_session(db_session, db_session.get(User, user_id))
    db_session.commit()

    token = token_store.get_token(session_id)
    assert token.startswith("account:")
    assert is_platform_session_token(token) is True


# ---- legacy journal routes: /fills and leg close ---------------------------
#
# These endpoints predate the server-authoritative execution flow. They must
# share exactly ONE rule with it: a platform session identifier is never
# presented to Upstox as a broker credential. Everything else about them
# (client-supplied fill/exit prices, journal-only writes) is preserved.


def fill_payload(premium: float = 100.0, **overrides) -> dict:
    payload = {
        "symbol": "NIFTY",
        "strategy_tag": "Long Call",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": STRIKE,
                "option_type": "call",
                "action": "buy",
                "premium": premium,
                "quantity": 1,
                "lot_size": LOT,
            }
        ],
    }
    payload.update(overrides)
    return payload


def post_fill(client, session_id, payload=None):
    return client.post(
        "/paper/fills",
        headers={"X-Session-Id": session_id},
        json=payload or fill_payload(),
    )


def post_leg_close(client, session_id, trade_id, leg_id, exit_price):
    return client.post(
        f"/paper/trades/{trade_id}/legs/{leg_id}/close",
        headers={"X-Session-Id": session_id},
        json={"exit_price": exit_price},
    )


def journal_records(db) -> dict[str, int]:
    """Journal-only write detector for the legacy routes."""
    return {
        name: len(db.scalars(select(model)).all())
        for name, model in (
            ("trades", Trade),
            ("legs", Leg),
            ("accounts", PaperAccount),
            # The legacy routes must never write the authoritative tables.
            ("orders", PaperOrder),
            ("positions", Position),
            ("transactions", PaperTransaction),
        )
    }


def open_calendar():
    """An OPEN session reported by the LOCAL calendar (source="calendar")."""
    return market_status_obj("open")


def test_legacy_fill_without_any_credential_fails_closed(
    client, db_session, upstox
):
    """Platform session, no Analytics Token, no OAuth: reject before writes.

    The adapter must never be constructed, so no platform session identifier
    can reach Upstox, and no calendar result authorizes the fill.
    """
    session_id, _uid = seed_user(
        db_session, platform_session=True, analytics_token=None
    )
    before = journal_records(db_session)

    resp = post_fill(client, session_id)

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"].startswith("MARKET_DATA_NOT_CONNECTED: ")
    assert upstox.status_token == [], "no credential must mean no adapter call"
    assert upstox.chain_token == []
    assert journal_records(db_session) == before
    assert upstox.chain_token == []


def test_legacy_fill_uses_the_resolved_analytics_token(client, db_session, upstox):
    """A saved Analytics Token verifies market status upstream."""
    session_id, _uid = seed_user(db_session, platform_session=True)

    resp = post_fill(client, session_id)

    assert resp.status_code == 201, resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert PLATFORM_TOKEN not in upstox.status_token


def test_legacy_fill_preserves_client_supplied_premium(client, db_session, upstox):
    """Journal semantics: the client premium is recorded, not re-priced."""
    session_id, _uid = seed_user(db_session, platform_session=True)

    resp = post_fill(client, session_id, fill_payload(premium=42.75))

    assert resp.status_code == 201, resp.text
    leg = db_session.scalars(select(Leg)).one()
    assert leg.premium == pytest.approx(42.75)
    assert leg.strike_price == STRIKE
    # No chain fetch: the legacy route is not the authoritative fill path.
    assert upstox.chain_token == []


def test_legacy_fill_rejected_analytics_token_is_not_disguised_as_closed(
    client, db_session, upstox
):
    """An explicitly saved token that Upstox rejects is reported as such."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.status_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED, "expired", status_code=401
    )
    before = journal_records(db_session)

    resp = post_fill(client, session_id)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    # No credential substitution and no journal write.
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert journal_records(db_session) == before


def test_legacy_fill_missing_credential_does_not_consult_calendar(
    client, db_session, upstox
):
    session_id, _uid = seed_user(
        db_session, platform_session=True, analytics_token=None
    )
    before = journal_records(db_session)

    with patch("app.services.market_status.calendar_status") as calendar:
        resp = post_fill(client, session_id)

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"].startswith("MARKET_DATA_NOT_CONNECTED: ")
    assert journal_records(db_session) == before
    assert upstox.status_token == []
    calendar.assert_not_called()


def test_legacy_fill_upstream_unavailable_does_not_authorize_execution(
    client, db_session, upstox
):
    """A network failure no longer authorizes a calendar-open journal fill."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.status_error = BrokerError(
        BrokerErrorCode.NETWORK_ERROR, "timeout", status_code=503
    )
    before = journal_records(db_session)

    resp = post_fill(client, session_id)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_UNKNOWN_MSG
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert journal_records(db_session) == before


def test_legacy_leg_close_without_credential_fails_closed(
    client, db_session, upstox
):
    session_id, _uid = seed_user(db_session, platform_session=True)
    created = post_fill(client, session_id)
    assert created.status_code == 201, created.text
    trade_id = created.json()["id"]
    leg_id = created.json()["legs"][0]["id"]

    # Drop the market-data credential so only the platform session remains.
    for conn in db_session.scalars(select(BrokerConnection)).all():
        conn.status = "disconnected"
        conn.data_status = "inactive"
    db_session.commit()
    upstox.status_token.clear()
    before = financial_records(db_session)

    resp = post_leg_close(client, session_id, trade_id, leg_id, exit_price=150.0)

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"].startswith("MARKET_DATA_NOT_CONNECTED: ")
    assert upstox.status_token == [], "platform session must not reach Upstox"
    assert financial_records(db_session) == before
    db_session.expire_all()
    leg = db_session.get(Leg, leg_id)
    assert leg.exit_price is None
    assert leg.exit_at is None
    assert leg.realized_pnl is None


def test_legacy_leg_close_uses_the_resolved_analytics_token(
    client, db_session, upstox
):
    session_id, _uid = seed_user(db_session, platform_session=True)
    created = post_fill(client, session_id)
    assert created.status_code == 201, created.text
    trade_id = created.json()["id"]
    leg_id = created.json()["legs"][0]["id"]
    upstox.status_token.clear()

    resp = post_leg_close(client, session_id, trade_id, leg_id, exit_price=150.0)

    assert resp.status_code == 200, resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]


def test_legacy_journal_ownership_is_enforced(client, db_session, upstox):
    """A second user cannot close another user's journal leg."""
    owner_session, _owner = seed_user(db_session, platform_session=True)
    created = post_fill(client, owner_session)
    assert created.status_code == 201, created.text
    trade_id = created.json()["id"]
    leg_id = created.json()["legs"][0]["id"]

    other_session, other_id = create_test_identity(db_session, "other-session-token")
    make_connection(db_session, other_id, analytics_token="other-analytics-token")
    store_analytics_token(db_session, other_id, "UPSTOX", "other-analytics-token")
    db_session.commit()

    resp = post_leg_close(client, other_session, trade_id, leg_id, exit_price=150.0)

    assert resp.status_code == 404, resp.text
    leg = db_session.get(Leg, leg_id)
    assert leg.exit_price is None


EXPIRED_EXPIRY = "2026-08-13"


def seed_historical_journal_trade(db, user_id: str, legs: list[dict]):
    """Seed an existing journal trade directly (legs may already be expired)."""
    now = datetime(2026, 8, 14, 4, 30, tzinfo=timezone.utc)
    trade = Trade(
        user_id=user_id,
        symbol=legs[0]["symbol"],
        strategy_tag="Historical",
        status="open",
        entry_net=0.0,
        entry_at=now,
    )
    db.add(trade)
    db.flush()
    for spec in legs:
        action = spec.get("action", "buy")
        db.add(
            Leg(
                trade_id=trade.id,
                symbol=spec["symbol"],
                expiration_date=spec["expiration_date"],
                strike_price=spec.get("strike_price", STRIKE),
                option_type=spec.get("option_type", "call"),
                action=action,
                premium=spec["premium"],
                quantity=1,
                lot_size=LOT,
                entry_at=now,
            )
        )
    db.flush()
    trade.entry_net = round(
        sum(((-1 if spec.get("action", "buy") == "sell" else 1) * spec["premium"] * LOT) for spec in legs),
        2,
    )
    db.commit()
    return trade


def test_expired_journal_leg_can_be_finalized_during_open_session(
    client, db_session, upstox
):
    """An expired historical journal leg can close; no execution side effects."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 100.0,
            }
        ],
    )
    leg_id = trade.legs[0].id
    # An unrelated journal trade must remain untouched by this close.
    other_trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 80.0,
            }
        ],
    )
    other_leg_id = other_trade.legs[0].id
    before = financial_records(db_session)

    resp = post_leg_close(client, session_id, trade.id, leg_id, exit_price=150.0)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "closed"
    assert body["realized_pnl"] == pytest.approx(3250.0)  # (150 - 100) * 65
    assert body["exit_at"] is not None

    db_session.expire_all()
    leg = db_session.get(Leg, leg_id)
    assert leg.exit_price == pytest.approx(150.0)
    assert leg.exit_at is not None
    assert leg.realized_pnl == pytest.approx(3250.0)  # (150 - 100) * 65
    closed = db_session.get(Trade, trade.id)
    assert closed.status == "closed"
    assert closed.realized_pnl == pytest.approx(3250.0)
    assert closed.exit_at is not None

    untouched_trade = db_session.get(Trade, other_trade.id)
    untouched_leg = db_session.get(Leg, other_leg_id)
    assert untouched_trade.status == "open"
    assert untouched_trade.realized_pnl is None
    assert untouched_trade.exit_at is None
    assert untouched_leg.exit_price is None
    assert untouched_leg.exit_at is None
    assert untouched_leg.realized_pnl is None

    after = financial_records(db_session)
    assert after["journal_trades"] == before["journal_trades"]
    assert after["journal_legs"] == before["journal_legs"]
    assert after["accounts"] == before["accounts"]
    # No authoritative execution, order, position or ledger side effect.
    assert after["executions"] == before["executions"]
    assert after["orders"] == before["orders"]
    assert after["positions"] == before["positions"]
    assert after["transactions"] == before["transactions"]
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert upstox.chain_token == []


@pytest.mark.parametrize("status_value", ["closed", "unknown"])
def test_expired_journal_leg_close_fails_closed_when_market_not_open(
    client, db_session, upstox, status_value
):
    from app.services import market_status as market_status_service

    session_id, user_id = seed_user(db_session, platform_session=True)
    trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 100.0,
            }
        ],
    )
    leg_id = trade.legs[0].id
    before = financial_records(db_session)

    from contextlib import nullcontext

    if status_value == "closed":
        now = market_status_service.ist_now()
        upstox.status_response = {
            "status": "success",
            "data": {
                "exchange": "NFO",
                "status": "NORMAL_CLOSE",
                "last_updated": int(now.timestamp() * 1000),
            },
        }
        expected_msg = paper_router.MARKET_CLOSED_MSG
        gate = nullcontext()
    else:
        expected_msg = paper_router.MARKET_UNKNOWN_MSG
        gate = patch(
            "app.routers.paper.get_market_status",
            new=AsyncMock(return_value=market_status_obj("unknown")),
        )
    with gate:
        resp = post_leg_close(client, session_id, trade.id, leg_id, exit_price=150.0)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == expected_msg
    assert financial_records(db_session) == before
    db_session.expire_all()
    leg = db_session.get(Leg, leg_id)
    assert leg.exit_price is None
    assert leg.exit_at is None
    assert leg.realized_pnl is None
    assert db_session.get(Trade, trade.id).status == "open"


def test_expired_journal_leg_close_surfaces_rejected_analytics_token(
    client, db_session, upstox
):
    session_id, user_id = seed_user(db_session, platform_session=True)
    trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 100.0,
            }
        ],
    )
    leg_id = trade.legs[0].id
    upstox.status_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED, "expired", status_code=401
    )
    before = financial_records(db_session)

    resp = post_leg_close(client, session_id, trade.id, leg_id, exit_price=150.0)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert financial_records(db_session) == before
    db_session.expire_all()
    assert db_session.get(Leg, leg_id).exit_price is None


def test_journal_close_missing_or_foreign_resources_are_not_found_without_writes(
    client, db_session, upstox
):
    owner_session, owner_id = seed_user(db_session, platform_session=True)
    other_session, other_id = seed_user(db_session, platform_session=True)
    spec = [
        {
            "symbol": "NIFTY",
            "expiration_date": EXPIRED_EXPIRY,
            "action": "buy",
            "premium": 100.0,
        }
    ]
    trade_a = seed_historical_journal_trade(db_session, owner_id, spec)
    trade_b = seed_historical_journal_trade(db_session, owner_id, spec)
    foreign_trade = seed_historical_journal_trade(db_session, other_id, spec)
    before = financial_records(db_session)

    cases = [
        (owner_session, 999999, trade_a.legs[0].id),  # missing trade
        (owner_session, trade_a.id, 999999),  # missing leg
        (owner_session, trade_a.id, trade_b.legs[0].id),  # leg of another trade
        (other_session, foreign_trade.id, trade_a.legs[0].id),  # mixed ownership
        (other_session, trade_a.id, trade_a.legs[0].id),  # another user's trade
    ]
    for session_id, trade_id, leg_id in cases:
        resp = post_leg_close(client, session_id, trade_id, leg_id, exit_price=150.0)
        assert resp.status_code == 404, (trade_id, leg_id, resp.text)
        assert financial_records(db_session) == before

    db_session.expire_all()
    for leg_id in (trade_a.legs[0].id, trade_b.legs[0].id, foreign_trade.legs[0].id):
        leg = db_session.get(Leg, leg_id)
        assert leg.exit_price is None
        assert leg.exit_at is None
        assert leg.realized_pnl is None


def test_closing_expired_multi_leg_trade_finalizes_only_on_last_leg(
    client, db_session, upstox
):
    session_id, user_id = seed_user(db_session, platform_session=True)
    trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "sell",
                "premium": 200.0,
            },
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 80.0,
            },
        ],
    )
    sell_leg_id, buy_leg_id = (leg.id for leg in trade.legs)
    before = financial_records(db_session)

    first = post_leg_close(client, session_id, trade.id, sell_leg_id, exit_price=50.0)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "open"
    assert first.json()["realized_pnl"] is None
    assert first.json()["exit_at"] is None
    assert first.json()["legs"][0]["realized_pnl"] == pytest.approx(9750.0)  # (200-50)*65
    assert first.json()["legs"][1]["exit_price"] is None

    db_session.expire_all()
    still_open = db_session.get(Trade, trade.id)
    assert still_open.status == "open"
    assert still_open.realized_pnl is None
    assert still_open.exit_at is None
    closed_leg = db_session.get(Leg, sell_leg_id)
    open_leg = db_session.get(Leg, buy_leg_id)
    assert closed_leg.exit_price == pytest.approx(50.0)
    assert closed_leg.exit_at is not None
    assert closed_leg.realized_pnl == pytest.approx(9750.0)
    assert open_leg.exit_price is None
    assert open_leg.exit_at is None
    assert open_leg.realized_pnl is None
    assert financial_records(db_session) == before

    second = post_leg_close(client, session_id, trade.id, buy_leg_id, exit_price=30.0)
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "closed"
    assert second.json()["realized_pnl"] == pytest.approx(6500.0)  # 9750 - 3250
    assert second.json()["exit_at"] is not None

    db_session.expire_all()
    closed = db_session.get(Trade, trade.id)
    assert closed.status == "closed"
    assert closed.realized_pnl == pytest.approx(6500.0)
    assert closed.exit_at is not None
    final_leg = db_session.get(Leg, buy_leg_id)
    assert final_leg.exit_price == pytest.approx(30.0)
    assert final_leg.realized_pnl == pytest.approx(-3250.0)  # (30-80)*65
    assert financial_records(db_session) == before


def test_legacy_fill_expiring_index_leg_is_blocked_at_cutoff(
    client, db_session, upstox, monkeypatch
):
    from app.services import market_status as market_status_service

    late = datetime(2026, 8, 27, 15, 30, 0, tzinfo=market_status_service.IST)
    monkeypatch.setattr(market_status_service, "ist_now", lambda: late)
    session_id, _uid = seed_user(db_session, platform_session=True)
    payload = fill_payload()
    payload["legs"][0]["expiration_date"] = EXPIRY  # index expiry == trade date
    before = financial_records(db_session)

    resp = post_fill(client, session_id, payload)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert financial_records(db_session) == before


def test_legacy_fill_mixed_symbols_use_each_legs_own_symbol_and_expiry(
    client, db_session, upstox, monkeypatch
):
    from app.services import market_status as market_status_service

    late = datetime(2026, 8, 27, 15, 30, 0, tzinfo=market_status_service.IST)
    monkeypatch.setattr(market_status_service, "ist_now", lambda: late)
    session_id, _uid = seed_user(db_session, platform_session=True)
    base_leg = fill_payload()["legs"][0]
    payload = {
        "symbol": "RELIANCE",
        "strategy_tag": "Mixed roots",
        "starting_capital": 500000,
        "legs": [
            {**base_leg, "symbol": "RELIANCE", "expiration_date": EXPIRY},
            {**base_leg, "symbol": "NIFTY", "expiration_date": EXPIRY},
        ],
    }
    before = financial_records(db_session)

    resp = post_fill(client, session_id, payload)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert financial_records(db_session) == before


def test_legacy_fill_stock_derivative_stays_eligible_after_index_cutoff(
    client, db_session, upstox, monkeypatch
):
    from app.services import market_status as market_status_service

    late = datetime(2026, 8, 27, 15, 30, 0, tzinfo=market_status_service.IST)
    monkeypatch.setattr(market_status_service, "ist_now", lambda: late)
    session_id, _uid = seed_user(db_session, platform_session=True)
    payload = fill_payload()
    payload["symbol"] = "RELIANCE"
    payload["legs"][0]["symbol"] = "RELIANCE"
    payload["legs"][0]["expiration_date"] = EXPIRY

    resp = post_fill(client, session_id, payload)

    assert resp.status_code == 201, resp.text
    assert financial_records(db_session)["journal_trades"] == 1


def test_expired_contract_cannot_be_newly_executed_even_with_acknowledgement(
    client, db_session, upstox
):
    session_id, _uid = seed_user(db_session, platform_session=True)
    payload = exec_payload("exec-expired-ack-1")
    payload["legs"][0]["expiration_date"] = EXPIRED_EXPIRY
    headers = {"X-Session-Id": session_id}
    assessed = client.post("/paper/executions/assess", headers=headers, json=payload)
    assert assessed.status_code == 200, assessed.text
    acknowledged = client.post(
        "/paper/executions/acknowledge",
        headers=headers,
        json={
            **payload,
            "assessment_token": assessed.json()["assessment_token"],
            "acknowledged": True,
        },
    )
    assert acknowledged.status_code == 200, acknowledged.text
    token = acknowledged.json()["acknowledgement_token"]
    before = financial_records(db_session)

    resp = execute(
        client, session_id, {**payload, "acknowledgement_token": token}
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_rejected_analytics_token_is_not_replaced_by_an_active_oauth_authorization(
    client, db_session, upstox
):
    """BOTH credentials present, Analytics Token rejected: no OAuth fallback.

    Strengthens the single-credential case above. The user has a valid,
    connected, active saved Analytics Token AND a valid active OAuth
    authorization on the same Upstox connection. The Analytics Token is
    chosen (documented priority) and Upstox rejects it as unauthenticated.

    The rejection must be reported as MARKET_DATA_UNAUTHORIZED -- it must NOT
    be silently retried with the OAuth token, which the user did not intend as
    the market-data credential for this request. The OAuth value must never
    reach the adapter, and nothing may be persisted.
    """
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    connection = make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    store_analytics_token(db_session, user_id, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()

    # store_analytics_token reuses the DEFAULT connection (the one
    # create_test_identity seeded); the oauth authorization sits on
    # the second connection make_connection created. Production
    # shape for "both on one connection" is: analytics token on the
    # SAME connection as the authorization. Point the authorization
    # at the default connection and drop the duplicate.
    default_conn = db_session.scalars(
        select(BrokerConnection).where(
            BrokerConnection.broker_analytics_token_encrypted.isnot(None)
        )
    ).one()
    for authz in db_session.scalars(select(BrokerAuthorization)).all():
        authz.connection_id = default_conn.id
    db_session.delete(connection)
    db_session.commit()
    connection = default_conn

    # Both credentials are genuinely available and valid at the DB level.
    connection = db_session.get(BrokerConnection, connection.id)
    assert connection.status == "connected"
    assert connection.data_status == "active"
    assert connection.broker_analytics_token_encrypted is not None
    assert connection.is_default is True
    authorization = db_session.scalars(select(BrokerAuthorization)).one()
    assert authorization.connection_id == connection.id
    assert authorization.status == "active"
    assert authorization.access_token_encrypted is not None
    # Both are still decryptable: a real fallback WOULD have succeeded.
    assert decrypt(connection.broker_analytics_token_encrypted) == ANALYTICS_TOKEN
    assert decrypt(authorization.access_token_encrypted) == OAUTH_BROKER_TOKEN

    upstox.chain_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED,
        "Upstox session expired or unauthorized.",
        status_code=401,
    )
    before = financial_records(db_session)

    resp = execute(client, session_id)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert "rejected your saved Analytics Token" in resp.text

    # Exactly one credential was presented, and it was the Analytics Token.
    assert upstox.chain_token == [ANALYTICS_TOKEN]
    assert ANALYTICS_TOKEN in upstox.chain_token
    # The OAuth token was NEVER presented -- no silent substitution.
    assert OAUTH_BROKER_TOKEN not in upstox.chain_token
    assert OAUTH_BROKER_TOKEN not in upstox.status_token
    assert SESSION_TOKEN not in upstox.chain_token
    assert SESSION_TOKEN not in upstox.status_token
    # The rejected token never leaks into any response body.
    assert ANALYTICS_TOKEN not in resp.text
    assert OAUTH_BROKER_TOKEN not in resp.text

    # No execution, order, position, transaction, journal or account effects.
    assert financial_records(db_session) == before


# ---- review findings: replay ordering and exit-intent error status --------


def exit_payload(client_order_id: str = "exit-staging-at-1") -> dict:
    return {"client_order_id": client_order_id}


def test_exit_replay_still_returns_the_result_after_the_token_is_revoked(
    client, db_session, upstox
):
    """An exit that already committed stays replayable without credentials.

    Review finding: the market-data credential was resolved BEFORE the
    idempotent replay lookup, so revoking the Analytics Token between the
    original exit and a retried request turned a committed exit into a 502 and
    made the stored result unreachable.
    """
    session_id, user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-exit-replay-1"))
    assert buy.status_code == 200, buy.text
    position_id = buy.json()["position_id"] if "position_id" in buy.json() else None
    if position_id is None:
        position = db_session.scalars(
            select(Position).where(Position.user_id == user_id)
        ).one()
        position_id = position.id

    first = client.post(
        f"/paper/positions/{position_id}/exit",
        headers={"X-Session-Id": session_id},
        json=exit_payload("exit-replay-key-1"),
    )
    assert first.status_code == 200, first.text

    # The user now revokes the saved Analytics Token and no OAuth exists.
    for conn in db_session.scalars(select(BrokerConnection)).all():
        conn.status = "disconnected"
        conn.data_status = "inactive"
        conn.broker_analytics_token_encrypted = None
    db_session.commit()

    replay = client.post(
        f"/paper/positions/{position_id}/exit",
        headers={"X-Session-Id": session_id},
        json=exit_payload("exit-replay-key-1"),
    )

    assert replay.status_code == 200, replay.text
    assert replay.json()["duplicated"] is True
    assert replay.json()["order"]["client_order_id"] == "exit-replay-key-1"


def test_exit_replay_does_not_leak_another_users_result(client, db_session, upstox):
    """Ownership is still checked BEFORE the replay lookup."""
    owner_session, _owner = seed_user(db_session, platform_session=True)
    buy = execute(client, owner_session, exec_payload("exec-exit-replay-2"))
    assert buy.status_code == 200, buy.text
    position = db_session.scalars(
        select(Position).where(Position.user_id == _owner)
    ).one()
    first = client.post(
        f"/paper/positions/{position.id}/exit",
        headers={"X-Session-Id": owner_session},
        json=exit_payload("exit-replay-key-2"),
    )
    assert first.status_code == 200, first.text

    other_session, _other = create_test_identity(db_session, "intruder-token")
    make_connection(db_session, _other, analytics_token="intruder-analytics")
    store_analytics_token(db_session, _other, "UPSTOX", "intruder-analytics")
    db_session.commit()

    resp = client.post(
        f"/paper/positions/{position.id}/exit",
        headers={"X-Session-Id": other_session},
        json=exit_payload("exit-replay-key-2"),
    )

    assert resp.status_code == 404, resp.text


def test_exit_intent_rejected_analytics_token_returns_http_502(
    client, db_session, upstox
):
    """A rejected Analytics Token is an HTTP error, not a 200 FAILED payload.

    Review finding: the exit-intent handler converted every
    ``PaperExecutionError`` into a structured 200 response, so an upstream
    credential rejection was indistinguishable from an ordinary selector
    outcome.
    """
    session_id, user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-exit-intent-1"))
    assert buy.status_code == 200, buy.text
    position = db_session.scalars(
        select(Position).where(Position.user_id == user_id)
    ).one()

    upstox.chain_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED, "expired", status_code=401
    )
    before = financial_records(db_session)

    resp = client.post(
        "/paper/exit-intent",
        headers={"X-Session-Id": session_id},
        json={
            "client_order_id": "exit-intent-key-1",
            "scope": "POSITION",
            "position_id": position.id,
        },
    )

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert financial_records(db_session) == before


# ---- bulk-exit replay must precede credentials ---------------------------


def revoke_all_credentials(db, user_id: str) -> None:
    """Deactivate every market-data credential the resolver could return."""
    conns = db.scalars(select(BrokerConnection).where(BrokerConnection.user_id == user_id)).all()
    for conn in conns:
        conn.status = "disconnected"
        conn.data_status = "inactive"
        conn.broker_analytics_token_encrypted = None
    for auth in db.scalars(select(BrokerAuthorization)).all():
        if auth.connection_id in {c.id for c in conns}:
            auth.status = "revoked"
    db.commit()


def exit_all(client, session_id, client_order_id: str):
    return client.post(
        "/paper/positions/exit-all",
        headers={"X-Session-Id": session_id},
        json={"client_order_id": client_order_id},
    )


def exit_strategy(client, session_id, execution_id: str, client_order_id: str):
    return client.post(
        f"/paper/executions/{execution_id}/exit-all",
        headers={"X-Session-Id": session_id},
        json={"client_order_id": client_order_id},
    )


def test_exit_all_replay_survives_token_revocation(client, db_session, upstox):
    """A committed EXIT ALL replays without any market-data access.

    The bulk routes resolved the credential and fetched prices BEFORE
    ``bulk_exit`` reached its replay lookup, so a committed exit whose response
    was lost became unreachable once the Analytics Token was revoked.
    """
    session_id, user_id = seed_user(db_session, platform_session=True)
    assert execute(client, session_id, exec_payload("exec-bulk-all-1")).status_code == 200

    first = exit_all(client, session_id, "bulk-replay-all-1")
    assert first.status_code == 200, first.text
    assert first.json()["duplicated"] is False
    assert first.json()["exited_count"] == 1

    revoke_all_credentials(db_session, user_id)
    upstox.chain_token.clear()
    upstox.status_token.clear()
    upstox.quote_token.clear()
    before = financial_records(db_session)

    replay = exit_all(client, session_id, "bulk-replay-all-1")

    assert replay.status_code == 200, replay.text
    assert replay.json()["duplicated"] is True
    assert replay.json()["execution_id"] == "bulk-replay-all-1"
    assert replay.json()["exited_count"] == 1
    # No market-data request and no second financial mutation.
    assert upstox.chain_token == []
    assert upstox.status_token == []
    assert upstox.quote_token == []
    assert financial_records(db_session) == before


def test_exit_strategy_replay_survives_token_revocation(client, db_session, upstox):
    """A committed EXIT STRATEGY replays without any market-data access."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-bulk-strat-1"))
    assert buy.status_code == 200, buy.text
    execution_id = buy.json()["execution_id"]

    first = exit_strategy(client, session_id, execution_id, "bulk-replay-strat-1")
    assert first.status_code == 200, first.text
    assert first.json()["duplicated"] is False

    revoke_all_credentials(db_session, user_id)
    upstox.chain_token.clear()
    upstox.status_token.clear()
    upstox.quote_token.clear()
    before = financial_records(db_session)

    replay = exit_strategy(client, session_id, execution_id, "bulk-replay-strat-1")

    assert replay.status_code == 200, replay.text
    assert replay.json()["duplicated"] is True
    assert replay.json()["exited_count"] == 1
    assert upstox.chain_token == []
    assert upstox.status_token == []
    assert upstox.quote_token == []
    assert financial_records(db_session) == before


def test_bulk_replay_is_not_visible_to_another_user(client, db_session, upstox):
    """Replay lookup is scoped to the authenticated user."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    assert execute(client, session_id, exec_payload("exec-bulk-owner-1")).status_code == 200
    assert exit_all(client, session_id, "bulk-replay-owner-1").status_code == 200

    other_session, other_user = seed_user(db_session, platform_session=True)
    before = financial_records(db_session)

    resp = exit_all(client, other_session, "bulk-replay-owner-1")

    # The other user has no positions, so this is their own NO_POSITIONS run -
    # never the first user's stored SUCCESS result.
    assert resp.status_code == 200, resp.text
    assert resp.json()["duplicated"] is False
    assert resp.json()["status"] == "NO_POSITIONS"
    assert resp.json()["exited_count"] == 0
    assert financial_records(db_session)["transactions"] == before["transactions"]


def test_bulk_replay_is_not_returned_for_an_incompatible_scope(client, db_session, upstox):
    """A reused id for a different scope never returns a foreign result."""
    session_id, _user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-bulk-scope-1"))
    assert buy.status_code == 200, buy.text
    execution_id = buy.json()["execution_id"]

    assert exit_strategy(client, session_id, execution_id, "bulk-scope-key-1").status_code == 200

    resp = exit_all(client, session_id, "bulk-scope-key-1")

    # The id is already bound to a STRATEGY operation for this user. Returning
    # that record would hand back another operation's outcome; the request is
    # rejected as an idempotency conflict instead.
    assert resp.status_code == 409, resp.text
    assert "already used for a different bulk-exit scope" in resp.json()["detail"]
    assert "duplicated" not in resp.text


def test_exit_strategy_replay_is_not_returned_for_a_different_execution(
    client, db_session, upstox
):
    """The stored strategy identity must match the requested execution."""
    session_id, _user_id = seed_user(db_session, platform_session=True)
    first_buy = execute(client, session_id, exec_payload("exec-bulk-diff-1"))
    assert first_buy.status_code == 200, first_buy.text
    first_exec = first_buy.json()["execution_id"]

    other_strike = 24400.0
    upstox.chain_override = chain_payload(
        EXPIRY, {STRIKE: {"call": LTP, "put": 90.0}, other_strike: {"call": 80.0, "put": 70.0}}
    )
    second_buy = execute(
        client,
        session_id,
        exec_payload(
            "exec-bulk-diff-2",
            legs=[{**exec_payload()["legs"][0], "strike_price": other_strike}],
        ),
    )
    assert second_buy.status_code == 200, second_buy.text
    second_exec = second_buy.json()["execution_id"]

    assert exit_strategy(client, session_id, first_exec, "bulk-diff-key-1").status_code == 200

    resp = exit_strategy(client, session_id, second_exec, "bulk-diff-key-1")

    # The id belongs to the FIRST execution's record. Replaying it would return
    # the wrong strategy's outcome, so it is a reuse conflict - and the second
    # execution's positions stay open.
    assert resp.status_code == 409, resp.text
    assert "already used for a different bulk-exit scope" in resp.json()["detail"]
    # The first execution's position is closed; the second stays OPEN because
    # the conflicting request mutated nothing.
    rows = [(p.strategy_execution_id, p.status) for p in db_session.scalars(select(Position)).all()]
    assert len(rows) >= 1
    # Only the SECOND execution's position is still open â€” the conflicted
    # request did not replay the first execution's result and did not close
    # the second execution's positions.
    open_for_second = [
        p for p in db_session.scalars(select(Position)).all()
        if p.strategy_execution_id == second_exec and p.status == "open"
    ]
    assert open_for_second, rows


def test_new_bulk_exit_still_requires_market_data(client, db_session, upstox):
    """A NEW bulk exit is still gated on credentials and market hours."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    assert execute(client, session_id, exec_payload("exec-bulk-gate-1")).status_code == 200
    revoke_all_credentials(db_session, user_id)

    resp = exit_all(client, session_id, "bulk-gate-new-1")

    # Nothing was replayed: the credential gate still rejects the NEW request
    # with MARKET_DATA_NOT_CONNECTED before any price resolution or mutation.
    assert resp.status_code == 403, resp.text
    assert "not connected" in resp.json()["detail"].lower()
    assert "duplicated" not in resp.text


def test_new_bulk_exit_is_refused_when_the_market_is_shut(client, db_session, upstox):
    """A NEW bulk exit is still refused while the market is closed."""
    from app.services import market_status as market_status_service

    session_id, _user_id = seed_user(db_session, platform_session=True)
    assert execute(client, session_id, exec_payload("exec-bulk-shut-1")).status_code == 200

    # The saved Analytics Token IS accepted; Upstox simply reports the market
    # as shut, so the fail-closed gate must refuse the new bulk exit.  Supply a
    # valid last_updated from the frozen exchange clock so the parser verifies
    # the closed status instead of rejecting a malformed response.
    now = market_status_service.ist_now()
    upstox.status_response = {
        "status": "success",
        "data": {
            "exchange": "NFO",
            "status": "NORMAL_CLOSE",
            "last_updated": int(now.timestamp() * 1000),
        },
    }

    resp = exit_all(client, session_id, "bulk-shut-new-1")

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert "duplicated" not in resp.text
    # The position is untouched by the refused request.
    assert financial_records(db_session)["positions"] == 1
    assert db_session.scalars(select(Position)).one().status == "open"


def test_exit_strategy_unknown_execution_is_404_even_with_a_record(
    client, db_session, upstox
):
    """Ownership/existence is still checked before replay."""
    session_id, _user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-bulk-404-1"))
    assert buy.status_code == 200, buy.text
    execution_id = buy.json()["execution_id"]
    assert exit_strategy(client, session_id, execution_id, "bulk-404-key-1").status_code == 200

    resp = exit_strategy(client, session_id, "no-such-execution", "bulk-404-key-1")

    assert resp.status_code == 404, resp.text


# ---- Replay/conflict ordering across the paper execution surface ----------
#
# paper.py:604 - the EXIT surfaces resolved the idempotent replay BEFORE the
# credential/market-hours gate, but submit_execution ran the gate first, so a
# retried POST /paper/executions with the same client_order_id failed at the
# gate instead of returning its committed execution.
#
# paper_execution.py:881 and paper.py:1158 - a bulk client_order_id reused for
# a different scope identity was only detected inside bulk_exit, i.e. AFTER the
# credential gate and price resolution, so the specified 409 was masked by an
# unrelated 403/409.
#
# These tests pin the corrected ordering for every surface.


def test_execution_replay_survives_token_revocation(client, db_session, upstox):
    """A committed execution replays after the Analytics Token is revoked."""
    session_id, user_id = seed_user(db_session, platform_session=True)

    first = execute(client, session_id, exec_payload("exec-replay-revoked-1"))
    assert first.status_code == 200, first.text
    assert first.json()["duplicated"] is False

    revoke_all_credentials(db_session, user_id)
    upstox.chain_token.clear()
    upstox.status_token.clear()
    upstox.quote_token.clear()
    before = financial_records(db_session)

    replay = execute(client, session_id, exec_payload("exec-replay-revoked-1"))

    assert replay.status_code == 200, replay.text
    assert replay.json()["duplicated"] is True
    assert replay.json()["execution_id"] == first.json()["execution_id"]
    # No market-data request at all: neither the status gate nor the chain.
    assert upstox.status_token == []
    assert upstox.chain_token == []
    assert upstox.quote_token == []
    assert financial_records(db_session) == before


@pytest.mark.parametrize("status_value", ["closed", "unknown"])
def test_execution_replay_survives_a_closed_market(
    client, db_session, upstox, status_value
):
    """A committed execution replays after the market closes."""
    session_id, _user_id = seed_user(db_session, platform_session=True)
    first = execute(client, session_id, exec_payload("exec-replay-closed-1"))
    assert first.status_code == 200, first.text

    upstox.status_response = {
        "status": "success",
        "data": {
            "exchange": "NFO",
            "status": "NORMAL_CLOSE" if status_value == "closed" else "SOME_NEW_STATUS",
            "trade_date": "2026-08-14",
        },
    }
    before = financial_records(db_session)

    replay = execute(client, session_id, exec_payload("exec-replay-closed-1"))

    assert replay.status_code == 200, replay.text
    assert replay.json()["duplicated"] is True
    assert financial_records(db_session) == before


def test_new_execution_still_fails_closed_without_a_credential(
    client, db_session, upstox
):
    """The replay shortcut never weakens the gate for a NEW client_order_id."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    revoke_all_credentials(db_session, user_id)
    before = financial_records(db_session)

    resp = execute(client, session_id, exec_payload("exec-new-no-cred-1"))

    assert resp.status_code == 403, resp.text
    # /paper is mounted UNVERSIONED, so the /api/v1 envelope -- the only
    # reader of exc.error_code -- does not apply. The code must therefore
    # ride the detail string, exactly like every other paper error.
    detail = resp.json()["detail"]
    assert detail.startswith("MARKET_DATA_NOT_CONNECTED: ")
    assert "Analytics Token" in detail  # guidance is retained
    assert financial_records(db_session) == before


def test_execution_replay_is_not_visible_to_another_user(client, db_session, upstox):
    """Replay lookup is scoped to the authenticated user."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    first = execute(client, session_id, exec_payload("exec-replay-owner-1"))
    assert first.status_code == 200, first.text

    other_session, _other = seed_user(db_session, platform_session=True)
    resp = execute(client, other_session, exec_payload("exec-replay-owner-1"))

    # Two different users may legitimately reuse an id: this is an independent
    # execution, never a replay of the first user's result.
    assert resp.status_code == 200, resp.text
    assert resp.json()["duplicated"] is False
    assert resp.json()["execution_id"] != first.json()["execution_id"]


def test_bulk_scope_conflict_is_reported_before_the_credential_gate(
    client, db_session, upstox
):
    """Incompatible scope reuse is a 409, not a masked 403."""
    session_id, _user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-conflict-cred-1"))
    assert buy.status_code == 200, buy.text
    execution_id = buy.json()["execution_id"]
    first = exit_strategy(client, session_id, execution_id, "bulk-conflict-cred-1")
    assert first.status_code == 200, first.text

    revoke_all_credentials(db_session, _user_id)
    upstox.chain_token.clear()
    upstox.status_token.clear()
    before = financial_records(db_session)

    resp = exit_all(client, session_id, "bulk-conflict-cred-1")

    assert resp.status_code == 409, resp.text
    assert "BULK_EXIT_IDEMPOTENCY_CONFLICT" in resp.json()["detail"]
    assert financial_records(db_session) == before
    assert upstox.status_token == []
    assert upstox.chain_token == []


def test_bulk_scope_conflict_is_reported_while_the_market_is_closed(
    client, db_session, upstox
):
    """Incompatible scope reuse is a 409, not a masked market-closed error."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-conflict-mkt-1"))
    assert buy.status_code == 200, buy.text
    execution_id = buy.json()["execution_id"]
    first = exit_strategy(client, session_id, execution_id, "bulk-conflict-mkt-1")
    assert first.status_code == 200, first.text

    upstox.status_response = {
        "status": "success",
        "data": {"exchange": "NFO", "status": "NORMAL_CLOSE", "trade_date": "2026-08-14"},
    }

    resp = exit_all(client, session_id, "bulk-conflict-mkt-1")

    assert resp.status_code == 409, resp.text
    assert "BULK_EXIT_IDEMPOTENCY_CONFLICT" in resp.json()["detail"]
    assert "market" not in resp.json()["detail"].lower()


def test_bulk_strategy_scope_conflict_precedes_price_resolution(
    client, db_session, upstox
):
    """A different strategy_execution_id for a bound id is a 409 before pricing."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    first_buy = execute(client, session_id, exec_payload("exec-conflict-strat-1"))
    assert first_buy.status_code == 200, first_buy.text
    first_exec = first_buy.json()["execution_id"]

    other_strike = 24500.0
    upstox.chain_override = chain_payload(
        EXPIRY,
        {STRIKE: {"call": LTP, "put": 90.0}, other_strike: {"call": 85.0, "put": 75.0}},
    )
    second_buy = execute(
        client,
        session_id,
        exec_payload(
            "exec-conflict-strat-2",
            legs=[{**exec_payload()["legs"][0], "strike_price": other_strike}],
        ),
    )
    assert second_buy.status_code == 200, second_buy.text
    second_exec = second_buy.json()["execution_id"]

    first = exit_strategy(
        client, session_id, first_exec, "bulk-conflict-strat-key"
    )
    assert first.status_code == 200, first.text
    upstox.chain_token.clear()

    resp = exit_strategy(client, session_id, second_exec, "bulk-conflict-strat-key")

    assert resp.status_code == 409, resp.text
    assert "BULK_EXIT_IDEMPOTENCY_CONFLICT" in resp.json()["detail"]
    # No option-chain fetch was issued for the rejected request.
    assert upstox.chain_token == []


def test_compatible_bulk_replay_needs_no_fresh_credential(client, db_session, upstox):
    """A compatible replay is credential-free while a new key still gates."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-compat-1"))
    assert buy.status_code == 200, buy.text
    first = exit_all(client, session_id, "bulk-compat-key-1")
    assert first.status_code == 200, first.text
    assert first.json()["duplicated"] is False

    revoke_all_credentials(db_session, user_id)
    upstox.status_token.clear()
    upstox.chain_token.clear()

    replay = exit_all(client, session_id, "bulk-compat-key-1")
    assert replay.status_code == 200, replay.text
    assert replay.json()["duplicated"] is True
    assert upstox.status_token == []
    assert upstox.chain_token == []

    # Same route, same (now credential-less) user, but a NEW key: gated.
    fresh = exit_all(client, session_id, "bulk-compat-key-2")
    assert fresh.status_code == 403, fresh.text


def test_bulk_scope_conflict_is_never_visible_to_another_user(
    client, db_session, upstox
):
    """Another user's bound id is not a conflict for this user."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    buy = execute(client, session_id, exec_payload("exec-conflict-xuser-1"))
    assert buy.status_code == 200, buy.text
    execution_id = buy.json()["execution_id"]
    first = exit_strategy(
        client, session_id, execution_id, "bulk-conflict-xuser-key"
    )
    assert first.status_code == 200, first.text

    other_session, _other = seed_user(db_session, platform_session=True)
    resp = exit_all(client, other_session, "bulk-conflict-xuser-key")

    assert resp.status_code == 200, resp.text
    assert resp.json()["duplicated"] is False
    assert resp.json()["status"] == "NO_POSITIONS"


# ---- valuation: degraded chains are reported, not silently collected -----


def test_valuation_reports_chain_errors_for_a_failed_chain(client, db_session, upstox):
    """A chain that cannot be fetched is reported in summary.chain_errors.

    Review finding (valuation.py:282): ``chain_errors`` was populated and then
    never read, so a degraded valuation was indistinguishable from a
    legitimately unpriced one. The diagnostics are credential-free: the
    exception CLASS name only, never broker text (which can quote the token).
    """
    session_id, _uid = seed_user(db_session, platform_session=True)
    assert execute(client, session_id).status_code == 200

    upstox.chain_error = BrokerError(
        BrokerErrorCode.NETWORK_ERROR, "boom https://api.upstox.com?token=SECRET123"
    )

    resp = client.get("/paper/positions/valuation", headers={"X-Session-Id": session_id})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"]["chain_errors"] == [f"NIFTY {EXPIRY} chain unavailable (BrokerError)"]
    assert len(body["summary"]["chain_errors"]) == 1  # recorded once, not per leg
    assert "SECRET123" not in resp.text
    assert body["positions"][0]["price_status"] == "unavailable"


def test_valuation_chain_errors_are_empty_when_every_chain_prices(
    client, db_session, upstox
):
    """A healthy valuation reports no chain errors."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    assert execute(client, session_id).status_code == 200

    resp = client.get("/paper/positions/valuation", headers={"X-Session-Id": session_id})

    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"]["chain_errors"] == []


# ---- F1 regression: symbol-aware pricing for mixed-symbol executions ------


def _manual_ack_token(client, session_id, payload):
    """Obtain a real acknowledged token for a manual execution payload."""
    assessed = client.post(
        "/paper/executions/assess",
        headers={"X-Session-Id": session_id},
        json=payload,
    )
    assert assessed.status_code == 200, assessed.text
    acked = client.post(
        "/paper/executions/acknowledge",
        headers={"X-Session-Id": session_id},
        json={
            **payload,
            "assessment_token": assessed.json()["assessment_token"],
            "acknowledged": True,
        },
    )
    assert acked.status_code == 200, acked.text
    return acked.json()["acknowledgement_token"]


def _mixed_symbol_payload(client_order_id: str) -> dict:
    return {
        "client_order_id": client_order_id,
        "symbol": "NIFTY",
        "strategy_tag": "Mixed Symbol",
        "starting_capital": 500000,
        "legs": [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRY,
                "strike_price": STRIKE,
                "option_type": "call",
                "action": "buy",
                "quantity": 1,
                "lot_size": LOT,
            },
            {
                "symbol": "FINNIFTY",
                "expiration_date": EXPIRY,
                "strike_price": STRIKE,
                "option_type": "call",
                "action": "sell",
                "quantity": 1,
                "lot_size": 40,
            },
        ],
    }


def test_mixed_symbol_execution_prices_each_leg_from_its_own_chain(
    client, db_session, upstox
):
    """A parent NIFTY request cannot price its FINNIFTY leg from NIFTY data."""
    session_id, user_id = seed_user(db_session, platform_session=True)
    upstox.chain_overrides = {
        ("NIFTY", EXPIRY): chain_payload(
            EXPIRY, {STRIKE: {"call": 125.25, "put": 90.0}}
        ),
        ("FINNIFTY", EXPIRY): chain_payload(
            EXPIRY, {STRIKE: {"call": 210.50, "put": 180.0}}
        ),
    }
    payload = _mixed_symbol_payload("exec-mixed-symbol-1")
    payload["acknowledgement_token"] = _manual_ack_token(client, session_id, payload)

    resp = execute(client, session_id, payload)

    assert resp.status_code == 200, resp.text
    execution_id = resp.json()["execution_id"]

    # The chain for EACH leg symbol was fetched (both share expiry and strike).
    assert ("NIFTY", EXPIRY) in upstox.chain_calls
    assert ("FINNIFTY", EXPIRY) in upstox.chain_calls

    orders = db_session.scalars(
        select(PaperOrder).where(PaperOrder.execution_id == execution_id)
    ).all()
    by_symbol = {order.symbol: order for order in orders}
    assert set(by_symbol) == {"NIFTY", "FINNIFTY"}
    assert by_symbol["NIFTY"].fill_price == pytest.approx(125.25)
    assert by_symbol["FINNIFTY"].fill_price == pytest.approx(210.50)

    positions = db_session.scalars(
        select(Position).where(Position.strategy_execution_id == execution_id)
    ).all()
    by_position_symbol = {p.symbol: p for p in positions}
    assert by_position_symbol["NIFTY"].average_entry_price == pytest.approx(125.25)
    assert by_position_symbol["FINNIFTY"].average_entry_price == pytest.approx(210.50)

    trade = db_session.scalar(
        select(Trade).where(
            Trade.user_id == user_id, Trade.strategy_execution_id == execution_id
        )
    )
    assert trade is not None
    trade_legs = {leg.symbol: leg for leg in trade.legs}
    assert set(trade_legs) == {"NIFTY", "FINNIFTY"}
    assert trade_legs["NIFTY"].premium == pytest.approx(125.25)
    assert trade_legs["FINNIFTY"].premium == pytest.approx(210.50)


def test_mixed_symbol_missing_quote_fails_closed_without_cross_symbol_fill(
    client, db_session, upstox
):
    """A NIFTY quote cannot satisfy a FINNIFTY leg missing its own strike."""
    session_id, _uid = seed_user(db_session, platform_session=True)
    upstox.chain_overrides = {
        ("NIFTY", EXPIRY): chain_payload(
            EXPIRY, {STRIKE: {"call": 125.25, "put": 90.0}}
        ),
        # FINNIFTY chain lacks the requested strike entirely.
        ("FINNIFTY", EXPIRY): chain_payload(
            EXPIRY, {OTHER_STRIKE: {"call": 210.50, "put": 180.0}}
        ),
    }
    payload = _mixed_symbol_payload("exec-mixed-missing-1")
    payload["acknowledgement_token"] = _manual_ack_token(client, session_id, payload)
    before = financial_records(db_session)

    resp = execute(client, session_id, payload)

    assert resp.status_code == 409, resp.text
    assert "CHAIN_DATA_MISSING" in resp.text
    assert "FINNIFTY" in resp.text
    assert ("NIFTY", EXPIRY) in upstox.chain_calls
    assert ("FINNIFTY", EXPIRY) in upstox.chain_calls
    # Fail closed: zero partial execution/order/position/journal writes.
    assert financial_records(db_session) == before


# ---- fail-closed market status across every credential and route ----------


def seed_credential_user(db, kind: str):
    """Seed one user for a specific market-data credential source.

    Returns ``(session_id, user_id, expected_token)``. ``missing`` creates a
    platform-only user with no market-data credential.
    """
    if kind == "analytics":
        session_id, user_id = seed_user(db, platform_session=True)
        return session_id, user_id, ANALYTICS_TOKEN
    if kind == "oauth":
        session_id, user_id = create_test_identity(db, SESSION_TOKEN)
        make_connection(db, user_id, oauth_token=OAUTH_BROKER_TOKEN)
        db.commit()
        return session_id, user_id, OAUTH_BROKER_TOKEN
    if kind == "legacy":
        session_id, user_id = create_test_identity(db, SESSION_TOKEN)
        return session_id, user_id, SESSION_TOKEN
    if kind == "missing":
        session_id, user_id = seed_user(
            db, platform_session=True, analytics_token=None
        )
        return session_id, user_id, None
    raise AssertionError(f"unknown credential kind: {kind}")


@pytest.mark.parametrize("credential_kind", ["analytics", "oauth", "legacy"])
@pytest.mark.parametrize(
    "http_status,error_code",
    [(401, BrokerErrorCode.TOKEN_EXPIRED), (403, BrokerErrorCode.AUTH_REQUIRED)],
)
def test_execution_auth_rejection_fails_closed_for_every_credential(
    client, db_session, upstox, credential_kind, http_status, error_code
):
    """401/403 never falls back to calendar-open for any credential source."""
    session_id, _uid, expected_token = seed_credential_user(
        db_session, credential_kind
    )
    upstox.status_error = BrokerError(
        error_code, "credential rejected", status_code=http_status
    )
    before = financial_records(db_session)

    resp = execute(
        client,
        session_id,
        exec_payload(f"exec-auth-{credential_kind}-{http_status}-1"),
    )

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert expected_token not in resp.text
    assert upstox.status_token == [expected_token]
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


@pytest.mark.parametrize("failure_kind", ["http_500", "network", "timeout"])
def test_execution_upstream_unavailability_does_not_authorize_calendar_open(
    client, db_session, upstox, failure_kind
):
    """HTTP 500, connection failure, and timeout block before writes.

    The frozen test clock is Friday 10:00 IST, so the local calendar would be
    open. Reaching 409 here proves the calendar cannot authorize execution.
    """
    session_id, _uid, _expected = seed_credential_user(db_session, "analytics")
    if failure_kind == "http_500":
        upstox.status_error = BrokerError(
            BrokerErrorCode.UPSTREAM_ERROR, "upstream failure", status_code=500
        )
    elif failure_kind == "network":
        upstox.status_error = BrokerError(
            BrokerErrorCode.NETWORK_ERROR, "connection refused"
        )
    else:
        upstox.status_error = BrokerError(
            BrokerErrorCode.NETWORK_ERROR, "request timed out"
        )
    before = financial_records(db_session)

    resp = execute(
        client, session_id, exec_payload(f"exec-unavailable-{failure_kind}-1")
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_UNKNOWN_MSG
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_execution_without_market_data_credential_fails_closed(
    client, db_session, upstox
):
    session_id, _uid, _expected = seed_credential_user(db_session, "missing")
    before = financial_records(db_session)

    resp = execute(client, session_id, exec_payload("exec-missing-cred-1"))

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"].startswith("MARKET_DATA_NOT_CONNECTED: ")
    assert upstox.status_token == []
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


def test_valid_normal_open_authorizes_eligible_paper_execution(
    client, db_session, upstox
):
    session_id, _uid, _expected = seed_credential_user(db_session, "analytics")
    before = financial_records(db_session)

    resp = execute(client, session_id, exec_payload("exec-valid-normal-open-1"))

    assert resp.status_code == 200, resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]
    after = financial_records(db_session)
    assert after["executions"] == before["executions"] + 1
    assert after["orders"] == before["orders"] + 1
    assert after["positions"] == before["positions"] + 1


def test_special_session_normal_open_authorizes_execution_on_weekend(
    client, db_session, upstox, monkeypatch
):
    """Validated Upstox NORMAL_OPEN stays authoritative on a weekend."""
    from app.services import market_status as market_status_service

    weekend = datetime(2026, 8, 15, 10, 0, tzinfo=market_status_service.IST)
    monkeypatch.setattr(market_status_service, "ist_now", lambda: weekend)
    session_id, _uid, _expected = seed_credential_user(db_session, "analytics")
    before = financial_records(db_session)

    resp = execute(client, session_id, exec_payload("exec-special-session-1"))

    assert resp.status_code == 200, resp.text
    assert upstox.status_token == [ANALYTICS_TOKEN]
    after = financial_records(db_session)
    assert after["executions"] == before["executions"] + 1
    assert after["positions"] == before["positions"] + 1


def test_valid_credentials_closed_market_is_rejected(
    client, db_session, upstox
):
    from app.services import market_status as market_status_service

    session_id, _uid, _expected = seed_credential_user(db_session, "analytics")
    now = market_status_service.ist_now()
    upstox.status_response = {
        "status": "success",
        "data": {
            "exchange": "NFO",
            "status": "NORMAL_CLOSE",
            "last_updated": int(now.timestamp() * 1000),
        },
    }
    before = financial_records(db_session)

    resp = execute(client, session_id, exec_payload("exec-valid-closed-1"))

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
    assert upstox.status_token == [ANALYTICS_TOKEN]
    assert upstox.chain_token == []
    assert financial_records(db_session) == before


@pytest.mark.parametrize("credential_kind", ["analytics", "oauth", "legacy"])
def test_legacy_fill_rejects_auth_failure_for_every_credential(
    client, db_session, upstox, credential_kind
):
    session_id, _uid, expected_token = seed_credential_user(
        db_session, credential_kind
    )
    upstox.status_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED, "credential rejected", status_code=401
    )
    before = journal_records(db_session)

    resp = post_fill(client, session_id)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert expected_token not in resp.text
    assert upstox.status_token == [expected_token]
    assert journal_records(db_session) == before


@pytest.mark.parametrize("credential_kind", ["oauth", "legacy"])
def test_journal_leg_close_rejects_auth_failure_for_every_credential(
    client, db_session, upstox, credential_kind
):
    session_id, user_id, expected_token = seed_credential_user(
        db_session, credential_kind
    )
    trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 100.0,
            }
        ],
    )
    leg_id = trade.legs[0].id
    upstox.status_error = BrokerError(
        BrokerErrorCode.TOKEN_EXPIRED, "credential rejected", status_code=401
    )
    before = financial_records(db_session)

    resp = post_leg_close(client, session_id, trade.id, leg_id, exit_price=150.0)

    assert resp.status_code == 502, resp.text
    assert "MARKET_DATA_UNAUTHORIZED" in resp.text
    assert expected_token not in resp.text
    assert upstox.status_token == [expected_token]
    assert financial_records(db_session) == before
    db_session.expire_all()
    leg = db_session.get(Leg, leg_id)
    assert leg.exit_price is None
    assert leg.exit_at is None
    assert leg.realized_pnl is None
    assert db_session.get(Trade, trade.id).status == "open"


def test_journal_leg_close_missing_credential_fails_before_write(
    client, db_session, upstox
):
    session_id, user_id, _expected = seed_credential_user(db_session, "missing")
    trade = seed_historical_journal_trade(
        db_session,
        user_id,
        [
            {
                "symbol": "NIFTY",
                "expiration_date": EXPIRED_EXPIRY,
                "action": "buy",
                "premium": 100.0,
            }
        ],
    )
    leg_id = trade.legs[0].id
    before = financial_records(db_session)

    resp = post_leg_close(client, session_id, trade.id, leg_id, exit_price=150.0)

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"].startswith("MARKET_DATA_NOT_CONNECTED: ")
    assert upstox.status_token == []
    assert financial_records(db_session) == before
    db_session.expire_all()
    leg = db_session.get(Leg, leg_id)
    assert leg.exit_price is None
    assert leg.exit_at is None
    assert leg.realized_pnl is None


@pytest.mark.parametrize(
    "rejection_kind",
    ["closed", "unknown", "auth", "unavailable", "missing"],
)
def test_legacy_fill_market_rejection_does_not_write_journal(
    client, db_session, upstox, rejection_kind, monkeypatch
):
    """POST /paper/fills rejects before any journal write on market rejection.

    This is endpoint-level coverage: the real /paper/fills route runs its
    strict market-status guard and only then handlePaperOrderFill. Every
    rejection case below must leave trades, legs, accounts, orders,
    positions, transactions and executions unchanged.
    """
    from app.services import market_status as market_status_service
    from unittest.mock import AsyncMock, patch

    if rejection_kind == "missing":
        session_id, _uid, _expected = seed_credential_user(db_session, "missing")
    else:
        session_id, _uid, expected_token = seed_credential_user(db_session, "analytics")

    before_journal = journal_records(db_session)
    before_financial = financial_records(db_session)

    if rejection_kind == "closed":
        now = market_status_service.ist_now()
        upstox.status_response = {
            "status": "success",
            "data": {
                "exchange": "NFO",
                "status": "NORMAL_CLOSE",
                "last_updated": int(now.timestamp() * 1000),
            },
        }
    elif rejection_kind == "unknown":
        guard = AsyncMock(return_value=market_status_obj("unknown"))
        monkeypatch.setattr("app.routers.paper.get_market_status", guard)
    elif rejection_kind == "auth":
        upstox.status_error = BrokerError(
            BrokerErrorCode.TOKEN_EXPIRED, "credential rejected", status_code=401
        )
    elif rejection_kind == "unavailable":
        upstox.status_error = BrokerError(
            BrokerErrorCode.NETWORK_ERROR, "timeout", status_code=503
        )

    if rejection_kind == "unknown":
        with patch("app.routers.paper.get_market_status", new=guard):
            resp = post_fill(client, session_id)
        assert guard.await_count == 1
    else:
        resp = post_fill(client, session_id)

    if rejection_kind == "missing":
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"].startswith("MARKET_DATA_NOT_CONNECTED: ")
        assert upstox.status_token == []
    elif rejection_kind == "auth":
        assert resp.status_code == 502, resp.text
        assert "MARKET_DATA_UNAUTHORIZED" in resp.text
        assert upstox.status_token == [ANALYTICS_TOKEN]
    else:
        assert resp.status_code == 409, resp.text
        if rejection_kind == "unknown":
            assert resp.json()["detail"] == paper_router.MARKET_UNKNOWN_MSG
        elif rejection_kind == "closed":
            assert resp.json()["detail"] == paper_router.MARKET_CLOSED_MSG
        elif rejection_kind == "unavailable":
            assert resp.json()["detail"] == paper_router.MARKET_UNKNOWN_MSG
        if rejection_kind in {"closed", "unavailable"}:
            assert upstox.status_token == [ANALYTICS_TOKEN]

    assert upstox.chain_token == []
    assert journal_records(db_session) == before_journal
    assert financial_records(db_session) == before_financial
    assert db_session.scalars(select(Trade)).all() == []
    assert db_session.scalars(select(Leg)).all() == []
