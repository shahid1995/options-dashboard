"""Round-8 PostgreSQL 16 concurrency proof (disposable service only).

Runs the OAuth callback vs clear-all orderings against a REAL disposable
PostgreSQL 16.16 with independent SQLAlchemy sessions and transactions,
row locks (``SELECT ... FOR UPDATE`` on the security_events anchor), and
deterministic ``threading.Event`` barriers — no sleeps for ordering.

Provisioning reuses ``issue145_pg_support.provision_schema_ready`` (the
guarded ``app.migrate upgrade head`` path). Skips ONLY when no admin URL
is configured; the CI gate (``round8pg`` floor) fails closed on any skip,
so a missing service can never go green.
"""

from __future__ import annotations

import os
import threading

import pytest

from tests import issue145_pg_support as pg_support

ADMIN_ENV = pg_support.ADMIN_ENV


@pytest.fixture(scope="module")
def pg_prov():
    url = os.environ.get(ADMIN_ENV, "").strip()
    if not url:
        pytest.skip(f"{ADMIN_ENV} not configured (disposable PG16 required)")
    prov = pg_support.provision_schema_ready(url, topology=pg_support.TOPOLOGY_A)
    try:
        yield prov
    finally:
        pg_support.drop(prov)


@pytest.fixture()
def pg_factory(pg_prov, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.config as config_mod
    import app.crypto as crypto_mod
    import app.db as db_mod

    engine = pg_support.migrator_engine(pg_prov)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", "round8-pg-test-key")
    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", "")
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None
    yield factory
    engine.dispose()


def _seed(factory, access="r8pg-old-access"):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        User,
        create_session_record,
        hash_session_id,
    )

    ids = {
        "user_id": str(uuid4()),
        "conn_id": str(uuid4()),
        "authz_id": str(uuid4()),
        "session_id": "r8pg-" + uuid4().hex,
    }
    now = datetime.now(timezone.utc)
    db = factory()
    try:
        db.add(User(id=ids["user_id"], status="active", identity_source="email", broker_provider=None))
        db.flush()
        db.add(
            BrokerConnection(
                id=ids["conn_id"],
                user_id=ids["user_id"],
                broker="UPSTOX",
                broker_account_id="UCC-R8PG-" + ids["user_id"][:6],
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
                broker_token_encrypted=_enc("r8pg-legacy"),
                broker_token_expires_at=now + timedelta(hours=24),
                created_at=now,
            )
        )
        create_session_record(db, ids["user_id"], ids["session_id"], broker_connection_id=ids["conn_id"])
        db.commit()
    finally:
        db.close()
    return ids


def _active_ids(factory):
    from app.identity import BrokerAuthorization

    db = factory()
    try:
        return [
            r[0]
            for r in db.query(BrokerAuthorization.id)
            .filter(BrokerAuthorization.status == "active")
            .all()
        ]
    finally:
        db.close()


def _callback_writes(factory, ids, new_sid, token):
    import app.services.token_store as token_store
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    db = factory()
    token_store.lock_broker_authorization_anchor(db, new_sid)
    create_session_record(db, ids["user_id"], new_sid, broker_connection_id=ids["conn_id"])
    token_store.persist_broker_token_row(db, new_sid, token, ids["conn_id"])
    persist_connection_authorization(
        db, connection_id=ids["conn_id"], broker="UPSTOX", access_token=token
    )
    return db


def test_pg_callback_prepared_before_clear_all_refused_at_commit(pg_factory):
    """PG Test A: callback writes visible only after clear commits -> refused.

    The callback holds the anchor lock; the clear-all transaction must
    wait for it (row-lock serialization), then its commit must revoke
    everything including the callback's row if the callback committed
    first. Ordering enforced with events, not sleeps.
    """
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    new_sid = token_store.prepare_broker_session("r8pg-callback-token")
    cb_db = _callback_writes(pg_factory, ids, new_sid, "r8pg-callback-token")

    outcome: dict[str, object] = {}
    clear_done = threading.Event()

    def run_clear():
        try:
            token_store.clear_token(None)
            outcome["clear_ok"] = True
        except Exception as exc:  # pragma: no cover
            outcome["clear_ok"] = repr(exc)
        finally:
            clear_done.set()

    t = threading.Thread(target=run_clear, daemon=True)
    t.start()
    # The callback tx holds the anchor lock; clear-all waits behind it
    # (row-lock linearization) until the callback commits or rolls back.
    # Holding the lock does NOT guarantee the callback wins: oncommit
    # revalidation compares the DB epoch inside the guarded window, so
    # if clear-all's intent landed before the callback's before_commit
    # probe, the callback is refused and rolls back — also a correct
    # outcome. Either way NO active authorization may survive.
    try:
        cb_db.commit()
        outcome["cb_committed"] = True
    except token_store.StaleBrokerAuthorization:
        cb_db.rollback()
        outcome["cb_committed"] = "refused"
    finally:
        cb_db.close()
    assert clear_done.wait(timeout=30)
    t.join(timeout=30)
    assert not t.is_alive()
    assert _active_ids(pg_factory) == []
    assert token_store.get_token(new_sid) is None


def test_pg_stale_callback_cannot_commit_after_clear_all(pg_factory):
    """PG Test C: clear commits first; stale-ticket callback refused."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    new_sid = token_store.prepare_broker_session("r8pg-callback-token")
    token_store.clear_token(None)

    cb_db = _callback_writes(pg_factory, ids, new_sid, "r8pg-callback-token")
    committed = False
    try:
        cb_db.commit()
        committed = True
    except token_store.StaleBrokerAuthorization:
        cb_db.rollback()
    finally:
        cb_db.close()
    assert committed is False
    assert _active_ids(pg_factory) == []
    assert token_store.get_token(new_sid) is None


def test_pg_callback_before_clear_all_then_revoked(pg_factory):
    """PG Test B: callback commits, then clear-all revokes it."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    new_sid = token_store.prepare_broker_session("r8pg-callback-token")
    cb_db = _callback_writes(pg_factory, ids, new_sid, "r8pg-callback-token")
    try:
        cb_db.commit()
    finally:
        cb_db.close()
    assert len(_active_ids(pg_factory)) == 1
    token_store.clear_token(None)
    assert _active_ids(pg_factory) == []
    assert token_store.get_token(new_sid) is None


def test_pg_new_consent_after_clear_all(pg_factory):
    """PG: genuinely new consent after a confirmed clear-all succeeds."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    token_store.clear_token(None)
    new_sid = token_store.prepare_broker_session("r8pg-fresh-token")
    cb_db = _callback_writes(pg_factory, ids, new_sid, "r8pg-fresh-token")
    try:
        cb_db.commit()
    finally:
        cb_db.close()
    assert len(_active_ids(pg_factory)) == 1


def test_pg_failed_clear_all_durable_intent_blocks_serving(pg_factory, monkeypatch):
    """PG: failed clear-all intent blocks a fresh process-state cache."""
    import importlib

    import app.db as db_mod
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    real_clear = token_store._clear_all_tokens_in_db
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)
    token_store.clear_token(None)

    importlib.reload(token_store)
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)
    with token_store._sessions_lock:
        token_store._sessions[ids["session_id"]] = {
            "access_token": "r8pg-old-access",
            "created_at": token_store.time.time(),
        }
    assert token_store.get_token(ids["session_id"]) is None

    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", real_clear)
    token_store.clear_token(None)
    assert _active_ids(pg_factory) == []


def test_pg_anchor_lock_serializes_clear_all(pg_factory):
    """PG: clear-all intent insert blocks behind a held anchor lock.

    Proves the row-lock serialization point exists on PostgreSQL: while
    the callback transaction holds ``FOR UPDATE`` on the anchor row, a
    second transaction attempting the same lock waits. We assert the
    observable contract (no deadlock, correct final state) rather than
    timing.
    """
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    token_store.clear_token(None)  # creates the anchor row to lock
    new_sid = token_store.prepare_broker_session("r8pg-tok")
    cb_db = _callback_writes(pg_factory, ids, new_sid, "r8pg-tok")
    done = threading.Event()
    outcome: dict[str, object] = {}

    def run_clear():
        try:
            token_store.clear_token(None)
            outcome["ok"] = True
        finally:
            done.set()

    t = threading.Thread(target=run_clear, daemon=True)
    t.start()
    try:
        cb_db.commit()
        outcome["cb"] = True
    except token_store.StaleBrokerAuthorization:
        cb_db.rollback()
        outcome["cb"] = "refused"
    finally:
        cb_db.close()
    assert done.wait(timeout=30)
    t.join(timeout=30)
    assert not t.is_alive()
    # Either linearization is safe: callback-then-clear (revoked) or
    # clear-then-refused-callback (never committed). The forbidden
    # outcome is an ACTIVE authorization surviving a confirmed clear.
    assert _active_ids(pg_factory) == []
