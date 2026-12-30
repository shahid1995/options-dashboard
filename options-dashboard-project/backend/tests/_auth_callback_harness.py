"""Shared fixtures/fakes for the /auth/callback behavioral tests (PR #233).

Everything here is deterministic: a real file-backed SQLite database wired
into the router's SessionLocal, a recording fake broker gateway, and thread
gates for controlling the persistence/cleanup worker threads from the event
loop. No timing-dependent sleeps are used.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.crypto import encrypt
from app.db import Base
from app.identity import (
    BrokerConnection,
    User,
    create_session_record,
    hash_session_id,
    store_credentials,
)
from app.services import token_store


ACCESS_TOKEN_NEW = "new-broker-access-token-SECRET-A"
ACCESS_TOKEN_B = "new-broker-access-token-SECRET-B"
USER_A_KEY = "user-A-api-key-SECRET"
USER_A_SECRET = "user-A-api-secret-SECRET"
USER_B_KEY = "user-B-api-key-SECRET"
USER_B_SECRET = "user-B-api-secret-SECRET"
REDIRECT_URI = "https://app.example.test/auth/callback"
OLD_SESSION_TOKEN = "pre-existing-session-token-SECRET"

# Runtime sentinels for log-sanitization regression tests. Any appearance of
# one of these strings in a log record (formatted message, args, extras or
# exception/traceback text) means credential-adjacent exception detail reached
# the logs and must fail the test.
USER_API_KEY_LOG_SENTINEL = "USER_API_KEY_LOG_SENTINEL"
USER_API_SECRET_LOG_SENTINEL = "USER_API_SECRET_LOG_SENTINEL"
ACCESS_TOKEN_LOG_SENTINEL = "ACCESS_TOKEN_LOG_SENTINEL"
CIPHERTEXT_LOG_SENTINEL = "CIPHERTEXT_LOG_SENTINEL"


class FakeAdapter:
    """Broker adapter double: records exchange/profile and returns canned data."""

    def __init__(self, *, exchange_token=ACCESS_TOKEN_NEW, profile=None,
                 account_id="broker-account-1"):
        self.exchange_token = exchange_token
        self.profile = profile or {
            "data": {
                "user_id": account_id,
                "email": "user@example.test",
                "user_name": "Test User",
                "broker": "UPSTOX",
                "is_active": True,
            }
        }
        self.account_id = account_id
        self.exchange_codes: list[str] = []
        self.profile_calls = 0

    async def exchange_authorization_code(self, code):
        self.exchange_codes.append(code)
        return self.exchange_token

    async def get_profile(self):
        self.profile_calls += 1
        return self.profile

    def extract_account_id(self, _profile):
        return self.account_id


class FakeGateway:
    """Records every gateway.create(...) call (broker id + credential kwargs)."""

    def __init__(self, adapter: FakeAdapter):
        self.adapter = adapter
        self.calls: list[tuple[str, dict]] = []

    def create(self, broker_id, **kwargs):
        self.calls.append((broker_id, dict(kwargs)))
        return self.adapter


@pytest.fixture
def tmp_db_path(tmp_path):
    return tmp_path / "callback_test.db"


@pytest.fixture
def engine(tmp_db_path):
    eng = create_engine(
        f"sqlite:///{tmp_db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(eng, "connect")
    def _sqlite_pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    Base.metadata.create_all(eng)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def TestSession(engine):
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)


@pytest.fixture
def db(TestSession):
    session = TestSession()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def auth_db(TestSession, monkeypatch):
    """Point the router (and token_store DB helpers) at the test database."""
    import app.db as db_module
    import app.routers.auth as auth_mod

    monkeypatch.setattr(auth_mod, "SessionLocal", TestSession)
    monkeypatch.setattr(db_module, "SessionLocal", TestSession)
    return TestSession


@pytest.fixture(autouse=True)
def no_cli_token_cache(monkeypatch):
    """The CLI token cache is optional; keep it away from the filesystem."""
    monkeypatch.setattr(
        "app.services.upstox_token_manager.UpstoxTokenManager", MagicMock()
    )


def make_user(db, broker_user_id, email=None):
    user = User(
        id=str(uuid4()),
        status="active",
        identity_source="upstox",
        broker_provider="UPSTOX",
        broker_user_id=broker_user_id,
        email=email,
    )
    db.add(user)
    db.flush()
    db.commit()
    return user


def store_user_credentials(db, user, api_key, api_secret, redirect_uri=REDIRECT_URI):
    conn = store_credentials(
        db,
        user_id=user.id,
        broker="UPSTOX",
        api_key=api_key,
        api_secret=api_secret,
        redirect_uri=redirect_uri,
    )
    db.commit()
    return conn


def make_bound_session(db, user, *, token=OLD_SESSION_TOKEN, revoked=False,
                       expired=False, create_record=True):
    """Create a token (+ optional UserSession row) and return the session id."""
    sid = token_store.set_token(token, persist_to_db=False)
    if create_record:
        create_session_record(db, user.id, sid)
        from app.identity import UserSession

        record = (
            db.query(UserSession)
            .filter(UserSession.session_hash == hash_session_id(sid))
            .one()
        )
        if revoked:
            record.revoked_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        if expired:
            record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        db.commit()
    return sid


def bound_state(session_id: str, broker: str = "UPSTOX") -> str:
    return token_store.create_oauth_state(session_id=session_id, broker=broker)


def create_connection_with_ciphertext(db, user, *, api_key_ciphertext,
                                      api_secret_ciphertext=None):
    conn = BrokerConnection(
        id=str(uuid4()),
        user_id=user.id,
        broker="UPSTOX",
        broker_account_id="pending",
        status="pending",
        broker_api_key_encrypted=api_key_ciphertext,
        broker_api_secret_encrypted=api_secret_ciphertext,
        broker_redirect_uri=REDIRECT_URI,
    )
    db.add(conn)
    db.commit()
    return conn


class ThreadGate:
    """Deterministic handshake between a worker thread and the event loop."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def wait_entered(self, timeout=15):
        assert self.entered.wait(timeout), "worker never entered the gated section"

    def wait_release(self, timeout=15):
        assert self.release.wait(timeout), "worker was never released"

    def open(self):
        self.release.set()


async def wait_for_thread_event(evt: threading.Event, timeout=15):
    """Wait (without blocking the loop) until a threading.Event is set."""
    ok = await asyncio.to_thread(evt.wait, timeout)
    assert ok, "timed out waiting for worker thread event"