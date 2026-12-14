"""Round-8 regression tests: OAuth callback vs clear-all serialization.

These tests use independent SQLAlchemy sessions and REAL transactions on
the conftest-swapped SQLite engine (the PostgreSQL 16 counterparts live in
``test_round8_pg_concurrency.py`` and run the identical orderings against a
disposable PostgreSQL service).

Ordering contract under test (documented in token_store.py):

* A confirmed clear-all linearizes by inserting a durable clear intent and
  committing its revocations. A callback that snapshotted the durable epoch
  BEFORE that clear-all point, and overlaps it, must not commit an active
  BrokerAuthorization: its transaction refuses the stale epoch and rolls
  back (``StaleBrokerAuthorization``), and the callback sends no success
  cookie / popup success.
* A callback that fully commits before a clear-all is revoked by it.
* A genuinely new consent (prepare after the clear confirmed) succeeds.
* A cache hit in ANY process state revalidates durable authorization, so a
  second worker / restarted process cannot serve a revoked credential.
* A failed/uncertain clear-all is fail-closed DURABLY (clear_intent without
  a later confirmed completion), across simulated process recreation,
  until a confirmed retry.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autocommit=False, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _set_keys(monkeypatch):
    from app.services import token_store as _ts  # noqa: F401  (import order)

    import app.config as config_mod
    import app.crypto as crypto_mod

    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", "round8-test-key")
    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", "")
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None


def _engine():
    import app.db as db_mod

    return db_mod.engine


def _factory():
    return sessionmaker(bind=_engine(), autocommit=False, autoflush=False)


def _seed_world(access="r8-old-access", refresh="r8-old-refresh"):
    """Real user + connection + ACTIVE authorization + legacy token.

    Mirrors ``_seed_authoritative_world`` in test_token_key_rotation.py but
    on the conftest engine with a factory for independent sessions.
    """
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.db import Base as _Base
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        User,
        create_session_record,
        hash_session_id,
    )

    _Base.metadata.create_all(bind=_engine())
    ids = {
        "user_id": str(uuid4()),
        "conn_id": str(uuid4()),
        "authz_id": str(uuid4()),
        "session_id": "r8-" + uuid4().hex,
    }
    now = datetime.now(timezone.utc)
    db = _factory()()
    try:
        db.add(User(id=ids["user_id"], status="active", identity_source="email", broker_provider=None))
        db.add(
            BrokerConnection(
                id=ids["conn_id"],
                user_id=ids["user_id"],
                broker="UPSTOX",
                broker_account_id="UCC-R8-" + ids["user_id"][:6],
                status="connected",
                data_status="active",
                data_source="oauth",
                is_default=True,
                connected_at=now,
            )
        )
        db.add(
            BrokerAuthorization(
                id=ids["authz_id"],
                connection_id=ids["conn_id"],
                access_token_encrypted=_enc(access),
                access_token_expires_at=now + timedelta(hours=24),
                refresh_token_encrypted=_enc(refresh),
                refresh_token_expires_at=now + timedelta(days=15),
                status="active",
                method="oauth_callback",
                issued_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            BrokerToken(
                connection_id=ids["conn_id"],
                session_hash=hash_session_id(ids["session_id"]),
                broker_token_encrypted=_enc("r8-legacy-access"),
                broker_token_expires_at=now + timedelta(hours=24),
                created_at=now,
            )
        )
        create_session_record(db, ids["user_id"], ids["session_id"], broker_connection_id=ids["conn_id"])
        db.commit()
    finally:
        db.close()
    return ids


def _active_authz_ids():
    from app.identity import BrokerAuthorization

    db = _factory()()
    try:
        return [
            row[0]
            for row in db.query(BrokerAuthorization.id)
            .filter(BrokerAuthorization.status == "active")
            .all()
        ]
    finally:
        db.close()


def _authz_by_id(authz_id):
    from app.identity import BrokerAuthorization

    db = _factory()()
    try:
        return db.query(BrokerAuthorization).filter(BrokerAuthorization.id == authz_id).first()
    finally:
        db.close()


def _broker_link_tx(db, *, user_id, conn_id, new_session_id, token):
    """Write session + legacy row + authoritative authorization on ``db``.

    Pre-round-8 this reproduced the callback exactly. Post-fix the callback
    path must call ``lock_broker_authorization_anchor`` FIRST (before any
    other write on this transaction); the helper here is only used through
    ``_callback_tx`` below, which performs the full post-fix sequence when
    the API exists and the old sequence when it does not.
    """
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization
    from app.services.token_store import persist_broker_token_row

    create_session_record(db, user_id, new_session_id, broker_connection_id=conn_id)
    persist_broker_token_row(db, new_session_id, token, conn_id)
    return persist_connection_authorization(
        db,
        connection_id=conn_id,
        broker="UPSTOX",
        access_token=token,
    )


def _callback_tx(db, *, user_id, conn_id, new_session_id, token):
    """Run the callback persistence sequence on ``db`` (no commit).

    Uses the round-8 durable anchor helper when available so the SAME test
    body runs against the old head (where the helper does not exist and the
    old, racy sequence executes) and the fixed head.
    """
    import app.services.token_store as token_store

    anchor = getattr(token_store, "lock_broker_authorization_anchor", None)
    if anchor is not None:
        try:
            anchor(db, new_session_id)
        except TypeError:
            anchor(db)
    return _broker_link_tx(
        db, user_id=user_id, conn_id=conn_id, new_session_id=new_session_id, token=token
    )


def _attempt_commit(db, new_session_id, token="r8-callback-token"):
    """Commit the callback tx; report (committed, cache_published).

    On the fixed head a stale epoch raises inside commit (from the
    BEFORE_COMMIT guard / explicit pre-commit check) and the caller must
    roll back — mirror the real callback handler.
    """
    import app.services.token_store as token_store

    try:
        db.commit()
        committed = True
    except Exception:
        db.rollback()
        committed = False
    published = False
    if committed:
        published = token_store.cache_broker_session(new_session_id, token)
    return committed, published


def test_A_callback_prepared_before_clear_all_cannot_commit_after(monkeypatch, db_session):
    """Test A: prepare -> write -> clear-all commits -> callback commit refused.

    Fails on round-7 head (the callback commits a fresh ACTIVE authorization
    after the confirmed clear-all).
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()

    new_sid = token_store.prepare_broker_session("r8-callback-token")
    cb_db = _factory()()
    try:
        _callback_tx(
            cb_db,
            user_id=ids["user_id"],
            conn_id=ids["conn_id"],
            new_session_id=new_sid,
            token="r8-callback-token",
        )
        # Pause BEFORE commit. Clear-all runs and commits on its own tx.
        token_store.clear_token(None)
        committed, published = _attempt_commit(cb_db, new_sid)
    finally:
        cb_db.close()

    assert committed is False, "stale callback must not commit after clear-all"
    assert published is False
    assert _active_authz_ids() == [], "no ACTIVE authorization may survive the clear-all"
    assert token_store._load_token_from_db(ids["session_id"]) is None
    assert token_store.get_token(new_sid) is None


def test_B_callback_committing_before_clear_all_is_revoked(monkeypatch, db_session):
    """Test B: callback fully commits first; clear-all then revokes it."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()

    new_sid = token_store.prepare_broker_session("r8-callback-token")
    cb_db = _factory()()
    try:
        _callback_tx(
            cb_db,
            user_id=ids["user_id"],
            conn_id=ids["conn_id"],
            new_session_id=new_sid,
            token="r8-callback-token",
        )
        committed, published = _attempt_commit(cb_db, new_sid)
    finally:
        cb_db.close()

    assert committed is True
    assert published is True
    assert len(_active_authz_ids()) == 1

    token_store.clear_token(None)
    assert _active_authz_ids() == []
    assert token_store.get_token(new_sid) is None


def test_C_clear_all_intent_before_callback_persistence_refuses_stale(monkeypatch, db_session):
    """Test C: clear-all intent lands first; a stale-prepared callback is refused.

    The callback was prepared BEFORE the clear-all started (stale ticket).
    Its persistence transaction begins after the clear intent is durable;
    the anchor check must refuse it rather than commit a usable credential.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()

    new_sid = token_store.prepare_broker_session("r8-callback-token")
    token_store.clear_token(None)  # confirmed clear-all BEFORE callback writes

    cb_db = _factory()()
    try:
        try:
            _callback_tx(
                cb_db,
                user_id=ids["user_id"],
                conn_id=ids["conn_id"],
                new_session_id=new_sid,
                token="r8-callback-token",
            )
        except Exception:
            cb_db.rollback()
            committed, published = False, False
        else:
            committed, published = _attempt_commit(cb_db, new_sid)
        assert committed is False, (
            "a callback prepared before the clear-all must be refused "
            "even when its writes begin after the clear confirmed"
        )
        assert published is False
    finally:
        cb_db.close()

    assert _active_authz_ids() == []
    assert token_store.get_token(new_sid) is None


def test_new_consent_after_confirmed_clear_all_succeeds(monkeypatch, db_session):
    """A genuinely new OAuth consent after a confirmed clear-all works."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    token_store.clear_token(None)
    assert _active_authz_ids() == []

    new_sid = token_store.prepare_broker_session("r8-fresh-token")
    cb_db = _factory()()
    try:
        _callback_tx(
            cb_db,
            user_id=ids["user_id"],
            conn_id=ids["conn_id"],
            new_session_id=new_sid,
            token="r8-fresh-token",
        )
        committed, published = _attempt_commit(cb_db, new_sid, "r8-fresh-token")
    finally:
        cb_db.close()

    assert committed is True
    assert published is True
    assert len(_active_authz_ids()) == 1
    assert token_store.get_token(new_sid) == "r8-fresh-token"


def test_second_process_state_cannot_serve_revoked_cache_hit(monkeypatch, db_session):
    """Multi-worker: process B cache hit after process A clear-all -> None.

    Simulates process B by wiping process-local token-store state while
    keeping the SAME database rows: B's cache is repopulated directly, its
    local generations are reset, then A (the real code path) clears all.
    B must not serve the revoked value on the next lookup.
    """
    import importlib

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()

    # Process B: fresh module state, cache populated from a DB load.
    with token_store._sessions_lock:
        token_store._sessions.clear()
        token_store._session_states.clear()
        token_store._global_generation = 0
        token_store._clear_all_failed = False
    assert token_store.get_token(ids["session_id"]) == "r8-old-access"

    # Process A clear-all (real transaction).
    token_store.clear_token(None)

    # Process B state recreated (restart): local counters zero, cache
    # repopulated with the stale plaintext as a hostile/warm cache would.
    importlib.reload(token_store)
    _set_keys(monkeypatch)
    with token_store._sessions_lock:
        token_store._sessions[ids["session_id"]] = {
            "access_token": "r8-old-access",
            "created_at": token_store.time.time(),
        }
    assert token_store.get_token(ids["session_id"]) is None, (
        "a restarted/second worker must revalidate durable authorization"
    )
    importlib.reload(token_store)
    token_store.clear_token()


def test_failed_clear_all_stays_fail_closed_after_process_recreation(monkeypatch, db_session):
    """Failed clear-all: durable intent survives restart until a confirmed retry."""
    import importlib

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()

    real_clear_all = token_store._clear_all_tokens_in_db
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)
    token_store.clear_token(None)
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is True

    # Simulate process restart: fresh module state, same database.
    importlib.reload(token_store)
    _set_keys(monkeypatch)
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)
    with token_store._sessions_lock:
        token_store._sessions[ids["session_id"]] = {
            "access_token": "r8-old-access",
            "created_at": token_store.time.time(),
        }
    # Durable failure intent must still block serving.
    assert token_store.get_token(ids["session_id"]) is None

    # Confirmed retry (real path) clears the durable intent and revokes.
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", real_clear_all)
    token_store.clear_token(None)
    assert _active_authz_ids() == []
    assert token_store.get_token(ids["session_id"]) is None

    # The reload above orphans conftest's module reference; restore the
    # canonical module object so later tests' fixtures see real state.
    import app.services.token_store as _canonical

    token_store.clear_token()
    importlib.reload(token_store)
    _canonical.clear_token()


def test_single_session_clear_still_preserves_authorization(monkeypatch, db_session):
    """Single-session logout must not revoke the connection authorization."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    token_store.clear_token(ids["session_id"])

    authz = _authz_by_id(ids["authz_id"])
    assert authz.status == "active"
    assert authz.access_token_encrypted is not None
    # A new browser session for the same user still resolves the token.
    fresh = _new_session(ids["user_id"])
    assert token_store._load_token_from_db(fresh) == "r8-old-access"


def _new_session(user_id):
    from uuid import uuid4

    from app.identity import create_session_record

    raw = "r8-new-" + uuid4().hex
    db = _factory()()
    try:
        create_session_record(db, user_id, raw, broker_connection_id=None)
        db.commit()
    finally:
        db.close()
    return raw


@pytest.fixture()
def client(db_session):
    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.main import app

    def override_get_db():
        yield db_session

    import app.routers.auth as auth_mod

    _orig = auth_mod.SessionLocal
    auth_mod.SessionLocal = lambda: db_session
    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app, raise_server_exceptions=True)
    finally:
        app.dependency_overrides.pop(get_db, None)
        auth_mod.SessionLocal = _orig


def test_D_stale_callback_sends_no_success_cookie(client, db_session, monkeypatch):
    """Test D (HTTP): a callback refused as stale sends no success cookie.

    A durable clear-all intent is injected during the callback
    transaction (via the epoch probe the anchor guard calls), so the
    callback's commit is refused as stale. The HTTP response must be a
    login_error redirect WITHOUT the session cookie.
    """
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4 as _uuid4

    from app.identity import SecurityEvent, User, store_credentials
    from app.routers.deps import SESSION_COOKIE_NAME

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    # Round 9: OAuth state creation now reads the durable epoch, so
    # the security_events table must exist on the conftest engine.
    from app.db import Base as _Base

    _Base.metadata.create_all(bind=_engine())
    user_id = str(_uuid4())
    session_id = token_store.set_token("tok-r8d-old")
    user = User(
        id=user_id, status="active", identity_source="upstox",
        broker_provider="UPSTOX", broker_user_id="r8d-broker-user",
    )
    db_session.add(user)
    db_session.flush()
    from app.identity import create_session_record

    create_session_record(db_session, user_id, session_id)
    store_credentials(db_session, user_id, "UPSTOX", "r8d-key", "r8d-secret")
    db_session.commit()

    mock_adapter = AsyncMock()
    mock_adapter.exchange_authorization_code = AsyncMock(return_value="tok-r8d-new")
    mock_adapter.get_profile = AsyncMock(
        return_value={
            "data": {
                "user_id": "r8d-broker-user",
                "email": "r8d@example.com",
                "user_name": "R8D User",
                "broker": "UPSTOX",
                "is_active": True,
            }
        }
    )
    mock_adapter.extract_account_id = MagicMock(return_value="r8d-broker-user")
    mock_gw = MagicMock()
    mock_gw.create.return_value = mock_adapter
    monkeypatch.setattr("app.routers.auth.gateway", mock_gw)

    # Poison after the anchor snapshot but BEFORE the callback commits:
    # the guard closure calls the module-level _current_durable_epoch,
    # so wrapping the anchor entry point and inserting the intent right
    # after the snapshot lands it inside the guarded window. The intent
    # is flushed into the callback transaction itself, which is exactly
    # the interleaving the guard must refuse (a clear-all intent that
    # became durable-visible before commit).
    real_anchor = token_store.lock_broker_authorization_anchor
    injected = {"done": False}

    def anchoring(db, session_id=None, **kwargs):
        result = real_anchor(db, session_id, **kwargs)
        if not injected["done"] and "broker_epoch_snapshot" in db.info:
            injected["done"] = True
            db.add(
                SecurityEvent(
                    id=str(_uuid4()),
                    user_id=None,
                    event_type=token_store._CLEAR_INTENT_EVENT,
                    metadata_json={token_store._EPOCH_METADATA_KEY: "r8d-poison-epoch"},
                )
            )
            db.flush()
        return result

    monkeypatch.setattr(token_store, "lock_broker_authorization_anchor", anchoring)

    state = token_store.create_oauth_state(session_id=session_id, broker="UPSTOX")
    resp = client.get(
        "/auth/callback", params={"code": "auth-code", "state": state}, follow_redirects=False
    )
    assert injected["done"] is True
    assert resp.status_code == 307
    assert "login_error=" in resp.headers["location"]
    assert resp.cookies.get(SESSION_COOKIE_NAME) is None
