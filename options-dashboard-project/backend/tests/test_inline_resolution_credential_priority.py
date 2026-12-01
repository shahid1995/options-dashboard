"""Inline resolution (``POST /paper/resolve``) must use the canonical credential.

Regression coverage for a credential-selection defect in the inline resolve
route: when a non-platform *legacy* session token existed, the route bypassed
the canonical resolver and handed that token straight to Upstox. A user with a
saved Analytics Token therefore resolved prebuilt legs with the wrong
credential, and a rejected Analytics Token surfaced as a generic "no prices"
result instead of an actionable authorization failure.

Priority under test (delegated to ``require_market_data_credential``, never
reimplemented in the route):

  1. saved, authorized Analytics Token,
  2. default active OAuth ``BrokerAuthorization``,
  3. supported legacy session-scoped broker token.

All Upstox traffic is mocked — no live broker credentials, no real orders.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.db import Base, get_db
from app.identity import store_analytics_token
from app.main import app
from app.models import (
    BulkExitRecord,
    Leg,
    PaperOrder,
    PaperTransaction,
    Position,
    StrategyExecution,
    Trade,
)
from app.services import token_store
from app.services.market_data_authorization import (
    ANALYTICS_SOURCE,
    LEGACY_SESSION_SOURCE,
    OAUTH_SOURCE,
)
from tests.test_helpers import create_test_identity
from tests.test_paper_analytics_token_market_data import (  # noqa: F401
    ANALYTICS_TOKEN,
    EXPIRY,
    LOT,
    OAUTH_BROKER_TOKEN,
    QUOTES,
    SESSION_TOKEN,
    chain_payload,
    make_connection,
    seed_user,
)

OTHER_SESSION_TOKEN = "session-token-secret-FFFF"


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = factory()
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
    calls = {"chain_token": [], "contracts_token": [], "reject_auth": False}

    def _maybe_reject():
        if calls["reject_auth"]:
            raise BrokerError(
                BrokerErrorCode.TOKEN_EXPIRED, "Upstox session expired or unauthorized."
            )

    async def fake_chain(token, instrument_key, expiry):
        calls["chain_token"].append(token)
        _maybe_reject()
        return chain_payload(expiry, QUOTES.get(expiry, {}))

    async def fake_contracts(token, instrument_key, *args, **kwargs):
        calls["contracts_token"].append(token)
        _maybe_reject()
        return {"data": [{"expiry": EXPIRY}]}

    with patch(
        "app.services.upstox.get_option_chain", new=AsyncMock(side_effect=fake_chain)
    ), patch(
        "app.services.upstox.get_option_contracts",
        new=AsyncMock(side_effect=fake_contracts),
    ):
        yield calls


def headers(session_id: str) -> dict:
    return {"X-Session-Id": session_id}


def resolve_payload(expiry: str = EXPIRY) -> dict:
    return {
        "symbol": "NIFTY",
        "legs": [
            {
                "action": "buy",
                "option_type": "call",
                "strike": 24350.0,
                "expiry": expiry,
                "quantity": 1,
                "lot_size": LOT,
            }
        ],
    }


def post_resolve(client, session_id):
    return client.post(
        "/paper/resolve", headers=headers(session_id), json=resolve_payload()
    )


def _record_counts(db) -> dict:
    """Every execution/ledger surface inline resolution must never touch."""
    return {
        "executions": db.query(StrategyExecution).count(),
        "orders": db.query(PaperOrder).count(),
        "positions": db.query(Position).count(),
        "trades": db.query(Trade).count(),
        "legs": db.query(Leg).count(),
        "transactions": db.query(PaperTransaction).count(),
        "bulk_exits": db.query(BulkExitRecord).count(),
    }


@pytest.fixture()
def capture_credential():
    """Record the exact credential the route forwards to ``resolve_legs``."""
    captured: dict = {}
    from app.services import template_resolution

    real_resolve_legs = template_resolution.resolve_legs

    async def recording_resolve_legs(*args, **kwargs):
        captured["access_token"] = kwargs.get("access_token")
        captured["credential_source"] = kwargs.get("credential_source")
        return await real_resolve_legs(*args, **kwargs)

    with patch.object(template_resolution, "resolve_legs", recording_resolve_legs):
        yield captured


# ---- A. saved Analytics Token beats the legacy session token ----------------


def test_analytics_token_wins_over_legacy_session_token(
    client, db_session, upstox_calls, capture_credential
):
    """A saved Analytics Token is used even when a legacy session token exists.

    This is the regression: the legacy value must not short-circuit the
    canonical resolver, and it is never sent to Upstox.
    """
    # One default connection carrying BOTH the saved Analytics Token and an
    # active OAuth authorization, so the fixture can distinguish all three.
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    store_analytics_token(db_session, user_id, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()

    resp = post_resolve(client, session_id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "RESOLVED", body
    assert body["legs"][0]["current_price"] == 125.25
    assert capture_credential["access_token"] == ANALYTICS_TOKEN
    assert capture_credential["credential_source"] == ANALYTICS_SOURCE
    # Expiry discovery and the option chain both used the Analytics Token.
    assert set(upstox_calls["contracts_token"]) == {ANALYTICS_TOKEN}
    assert set(upstox_calls["chain_token"]) == {ANALYTICS_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["contracts_token"]
    assert SESSION_TOKEN not in upstox_calls["chain_token"]
    assert OAUTH_BROKER_TOKEN not in upstox_calls["chain_token"]


# ---- B. OAuth fallback ------------------------------------------------------


def test_oauth_authorization_is_selected_without_analytics_token(
    client, db_session, upstox_calls, capture_credential
):
    """No Analytics Token → the default active OAuth credential is used."""
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    db_session.commit()

    resp = post_resolve(client, session_id)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "RESOLVED"
    assert capture_credential["access_token"] == OAUTH_BROKER_TOKEN
    assert capture_credential["credential_source"] == OAUTH_SOURCE
    assert set(upstox_calls["contracts_token"]) == {OAUTH_BROKER_TOKEN}
    assert set(upstox_calls["chain_token"]) == {OAUTH_BROKER_TOKEN}
    assert SESSION_TOKEN not in upstox_calls["chain_token"]


# ---- C. supported legacy session -------------------------------------------


def test_legacy_session_token_still_works(client, db_session, upstox_calls, capture_credential):
    """Pre-architecture sessions with no connection rows keep working."""
    session_id, _uid = create_test_identity(db_session, SESSION_TOKEN)
    db_session.commit()

    resp = post_resolve(client, session_id)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "RESOLVED"
    assert capture_credential["access_token"] == SESSION_TOKEN
    assert capture_credential["credential_source"] == LEGACY_SESSION_SOURCE
    assert set(upstox_calls["contracts_token"]) == {SESSION_TOKEN}
    assert set(upstox_calls["chain_token"]) == {SESSION_TOKEN}


# ---- D. rejected Analytics Token -------------------------------------------


def test_rejected_analytics_token_is_actionable_and_not_swapped(
    client, db_session, upstox_calls
):
    """A rejected Analytics Token fails the resolution safely, with no fallback."""
    session_id, user_id = create_test_identity(db_session, SESSION_TOKEN)
    make_connection(db_session, user_id, oauth_token=OAUTH_BROKER_TOKEN)
    store_analytics_token(db_session, user_id, "UPSTOX", ANALYTICS_TOKEN)
    db_session.commit()
    before = _record_counts(db_session)
    upstox_calls["reject_auth"] = True

    resp = post_resolve(client, session_id)

    # The ResolutionOut contract is preserved: 200 with a FAILED result.
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "FAILED"
    assert body["legs"] == []
    assert len(body["errors"]) == 1
    error = body["errors"][0]
    assert error.startswith("MARKET_DATA_UNAUTHORIZED:"), error
    assert "Analytics Token" in error
    assert "NIFTY" in error
    # No credential material in the response, and OAuth was never substituted.
    assert ANALYTICS_TOKEN not in resp.text
    assert OAUTH_BROKER_TOKEN not in resp.text
    assert SESSION_TOKEN not in resp.text
    assert set(upstox_calls["contracts_token"]) == {ANALYTICS_TOKEN}
    assert not upstox_calls["chain_token"] or set(upstox_calls["chain_token"]) == {
        ANALYTICS_TOKEN
    }
    assert _record_counts(db_session) == before


# ---- E. platform-only session fails closed ---------------------------------


def test_platform_only_session_fails_closed(client, db_session, upstox_calls):
    """A platform session without a usable credential gets the established 403."""
    platform_token = f"email:{uuid4()}:platformonly"
    session_id, _uid = seed_user(db_session, session_token=platform_token)

    resp = post_resolve(client, session_id)

    assert resp.status_code == 403, resp.text
    assert "Analytics Token" in resp.json()["detail"]
    # The platform identifier is never sent to the broker, and no call is made.
    assert platform_token not in resp.text
    assert upstox_calls["contracts_token"] == []
    assert upstox_calls["chain_token"] == []


# ---- F. read-only ----------------------------------------------------------


def test_inline_resolution_creates_no_execution_or_ledger_records(
    client, db_session, upstox_calls
):
    """Inline resolution is strictly read-only."""
    session_id, _uid = seed_user(db_session, analytics_token=ANALYTICS_TOKEN)
    before = _record_counts(db_session)
    assert before == {
        "executions": 0,
        "orders": 0,
        "positions": 0,
        "trades": 0,
        "legs": 0,
        "transactions": 0,
        "bulk_exits": 0,
    }

    resp = post_resolve(client, session_id)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "RESOLVED"
    assert upstox_calls["chain_token"], "option chain was never requested"
    assert _record_counts(db_session) == before
