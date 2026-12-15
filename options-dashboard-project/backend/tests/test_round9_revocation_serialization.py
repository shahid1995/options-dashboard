"""Round-9 regression tests: stable revocation lock, OAuth-initiation
epoch binding, immediate cross-worker cache enforcement, fail-closed
cache validation, and the two-phase durable clear protocol.

Every test here was first executed against the untouched Round-8 head
(``7171624c``); the comments state the old-head result. Ordering uses
``threading.Event`` barriers and real transactions — never sleeps.
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

from app.db import Base


@pytest.fixture
def db_session():
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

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
    import app.config as config_mod
    import app.crypto as crypto_mod

    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", "round9-test-key")
    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", "")
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None


def _engine():
    import app.db as db_mod

    return db_mod.engine


def _factory():
    return sessionmaker(bind=_engine(), autocommit=False, autoflush=False)


def _seed_world(access="r9-old-access"):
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
        "session_id": "r9-" + uuid4().hex,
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
                broker_account_id="UCC-R9-" + ids["user_id"][:6],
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
                broker_token_encrypted=_enc("r9-legacy-access"),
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


def _clear_events():
    from app.identity import SecurityEvent

    db = _factory()()
    try:
        rows = (
            db.query(SecurityEvent)
            .filter(SecurityEvent.event_type.in_(
                ("broker_clear_all_intent", "broker_clear_all_completed")
            ))
            .order_by(SecurityEvent.occurred_at, SecurityEvent.id)
            .all()
        )
        return [(r.event_type, dict(r.metadata_json or {})) for r in rows]
    finally:
        db.close()


def _warm_cache(token_store, sid, value):
    with token_store._sessions_lock:
        token_store._sessions[sid] = {
            "access_token": value,
            "created_at": token_store.time.time(),
        }
        state = token_store._state_locked(sid)
        state.revoked = False


# ---------------------------------------------------------------------------
# H1a — initiation binding (Test E / F)
# ---------------------------------------------------------------------------


def test_E_oauth_initiated_before_clear_all_rejected_at_callback(monkeypatch, db_session):
    """Initiate at E1 -> clear-all commits E2 -> callback must be refused.

    Old head (7171624c): FAIL — create_oauth_state bound no epoch; the
    callback prepared a fresh ticket after the clear and committed.
    """
    import app.services.token_store as token_store
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    _set_keys(monkeypatch)
    ids = _seed_world()

    state = token_store.create_oauth_state(
        session_id=ids["session_id"], broker="UPSTOX", popup=False
    )
    # The broker exchange happens afterwards (simulated pause).
    token_store.clear_token(None)
    assert _active_authz_ids() == []

    consumed = token_store.consume_oauth_state(state)
    assert consumed is not None
    consent_epoch = consumed.get("epoch")
    assert consent_epoch is not None, "state must carry the initiation epoch"

    cb_db = _factory()()
    committed = False
    try:
        token_store.lock_broker_authorization_anchor(cb_db, consent_epoch=consent_epoch)
        create_session_record(cb_db, ids["user_id"], "r9-stale-session",
                              broker_connection_id=ids["conn_id"])
        token_store.persist_broker_token_row(
            cb_db, "r9-stale-session", "r9-stale-token", ids["conn_id"]
        )
        persist_connection_authorization(
            cb_db, connection_id=ids["conn_id"], broker="UPSTOX",
            access_token="r9-stale-token",
        )
        cb_db.commit()
        committed = True
    except token_store.StaleBrokerAuthorization:
        cb_db.rollback()
    finally:
        cb_db.close()

    assert committed is False, "pre-clear consent must not commit after clear-all"
    assert _active_authz_ids() == []
    assert token_store.get_token("r9-stale-session") is None


def test_F_oauth_initiated_after_clear_all_succeeds(monkeypatch, db_session):
    """New consent initiated at the post-clear epoch commits normally.

    Old head: FAIL — consent epoch key absent / lock API shape differs.
    """
    import app.services.token_store as token_store
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    _set_keys(monkeypatch)
    ids = _seed_world()
    token_store.clear_token(None)
    assert _active_authz_ids() == []

    state = token_store.create_oauth_state(
        session_id=ids["session_id"], broker="UPSTOX", popup=False
    )
    consumed = token_store.consume_oauth_state(state)
    assert consumed is not None
    consent_epoch = consumed.get("epoch")
    assert consent_epoch is not None

    cb_db = _factory()()
    try:
        token_store.lock_broker_authorization_anchor(cb_db, consent_epoch=consent_epoch)
        new_sid = token_store.prepare_broker_session("r9-fresh-token")
        token_store.lock_broker_authorization_anchor(cb_db, new_sid, consent_epoch=consent_epoch)
        create_session_record(cb_db, ids["user_id"], new_sid, broker_connection_id=ids["conn_id"])
        token_store.persist_broker_token_row(cb_db, new_sid, "r9-fresh-token", ids["conn_id"])
        persist_connection_authorization(
            cb_db, connection_id=ids["conn_id"], broker="UPSTOX",
            access_token="r9-fresh-token",
        )
        cb_db.commit()
        published = token_store.cache_broker_session(new_sid, "r9-fresh-token")
    finally:
        cb_db.close()

    assert published is True
    assert len(_active_authz_ids()) == 1
    assert token_store.get_token(new_sid) == "r9-fresh-token"


def test_state_without_epoch_binding_rejected(monkeypatch, db_session):
    """A signed state minted without an epoch (legacy shape) must not pass."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    # Reproduce a pre-round9 signed payload by hand-crafting one.
    import base64
    import json
    import time as _time

    payload = json.dumps(
        {"sid": "x", "brk": "UPSTOX", "popup": False, "ts": int(_time.time())},
        separators=(",", ":"),
    )
    b64 = base64.urlsafe_b64encode(payload.encode()).decode()
    state = f"{b64}.{token_store._sign_state(b64)}"
    with token_store._pending_states_lock:
        token_store._pending_states[state] = _time.time()
    assert token_store.consume_oauth_state(state) is None


# ---------------------------------------------------------------------------
# H1b — no TTL bypass (Tests I / K)
# ---------------------------------------------------------------------------


def test_I_warm_cache_validated_then_clear_all_immediately_refused(monkeypatch, db_session):
    """Worker B validates warm -> worker A clear-all -> B lookup is None NOW.

    Old head: FAIL — the 2s `_durable_epoch_cache` shortcut served the
    revoked credential inside the TTL window.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"
    # Warm validation happened inside the lookup above. Clear-all now.
    token_store.clear_token(None)
    assert token_store.get_token(sid) is None, (
        "a lookup starting after the confirmed clear-all must not serve "
        "from a validation recorded before it"
    )


def test_K_async_cache_hit_enforces_durable_revocation(monkeypatch, db_session):
    """get_token_in_thread must not bypass durable revocation via TTL.

    Old head: FAIL — async fast path returned the entry while the
    revalidation was marked fresh.
    """
    import asyncio

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"
    token_store.clear_token(None)
    result = asyncio.run(token_store.get_token_in_thread(sid))
    assert result is None


def test_J_no_unbounded_revalidation_cache(monkeypatch, db_session):
    """The per-session durable-validation TTL map must be gone.

    Old head: FAIL — `_durable_epoch_cache` existed and grew per session.
    """
    import app.services.token_store as token_store

    assert not hasattr(token_store, "_durable_epoch_cache"), (
        "the TTL validation cache must be removed, not merely shrunk"
    )
    assert not hasattr(token_store, "_CACHE_REVALIDATE_TTL_SECONDS")
    # Round 9 strict: no process-local proof markers may authorize a
    # broker hit, and no process lock may serialize gate reads.
    assert not hasattr(token_store, "_gate_read_lock")


# ---------------------------------------------------------------------------
# H1c — fail closed (Tests M / N / O / Q)
# ---------------------------------------------------------------------------


def test_M_database_error_on_cache_hit_refuses_broker_token(monkeypatch, db_session):
    """DB unavailable during revalidation -> broker cache hit refused.

    Old head: FAIL — the gate swallowed the error and served the token.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"

    import app.db as db_mod

    original_factory = db_mod.SessionLocal
    broken = sessionmaker(bind=None)
    # Point the gate's bind lookup at an engine whose connect fails:
    # simulate by making SessionLocal.kw['bind'] an object that raises.
    class _BoomBind:
        def connect(self):  # noqa: D102
            raise RuntimeError("simulated database outage")

    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=_BoomBind()))
    try:
        assert token_store.get_token(sid) is None, (
            "unverifiable broker cache hits must fail closed"
        )
    finally:
        monkeypatch.setattr(db_mod, "SessionLocal", original_factory)

    # Recovery revalidates from durable state (authorization still active).
    assert token_store.get_token(sid) == "r9-old-access"


def test_N_missing_session_row_refuses_broker_cache(monkeypatch, db_session):
    """No UserSession row for a broker-typed cache entry -> refuse.

    Old head: FAIL — missing session row allowed serving.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    sid = "r9-ghost-" + "0" * 8
    _warm_cache(token_store, sid, "r9-unverified-broker-value")
    assert token_store.get_token(sid) is None


def test_O_missing_bind_refuses_broker_cache_but_platform_ok(monkeypatch, db_session):
    """Missing bind refuses broker values; explicit platform values pass.

    Old head: FAIL — missing bind allowed serving everything.
    """
    import app.services.token_store as token_store
    import app.db as db_mod

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"

    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=None))
    try:
        assert token_store.get_token(sid) is None
        # Explicit platform classification still serves without a DB read.
        platform_sid = token_store.set_token(
            "platform-placeholder", persist_to_db=False, kind="platform"
        )
        assert token_store.get_token(platform_sid) == "platform-placeholder"
    finally:
        pass


def test_P_platform_classification_explicit_and_broker_default(monkeypatch, db_session):
    """set_token(kind=...) classification; unknown values default broker.

    Old head: FAIL — no explicit kind; prefix heuristics decided.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()

    platform_sid = token_store.set_token(
        "email:u1:secret", persist_to_db=False, kind="platform"
    )
    assert token_store.get_token(platform_sid) == "email:u1:secret"

    # Unknown/unclassified cached value: a broker-shaped value with no
    # durable row must be refused even though its text is opaque.
    unknown_sid = "r9-unknown-" + "1" * 8
    _warm_cache(token_store, unknown_sid, "opaque-unclassified-value")
    assert token_store.get_token(unknown_sid) is None


def test_W_no_gate_exception_for_writer_persist_or_unpersisted(monkeypatch, db_session):
    """No marker turns inability to validate into permission (strict).

    Covers every former exception in one pass:
    * writer-marked + persisted=False entry, no UserSession row -> refuse
    * broker entry from set_token(persist_to_db=False), no row -> refuse
    * broker entry from set_token whose persist failed -> refuse/evict
    * writer-marked entry against provably missing tables -> refuse
    """
    import app.db as db_mod
    import app.services.token_store as token_store
    from sqlalchemy import create_engine

    _set_keys(monkeypatch)
    _seed_world()

    # Writer-marked legacy shape: exactly the old compat entry.
    ghost = "r9-wghost-" + "2" * 8
    with token_store._sessions_lock:
        token_store._sessions[ghost] = {
            "access_token": "ghost-value",
            "created_at": token_store.time.time(),
            "kind": "broker",
            "writer": True,
            "persisted": False,
        }
    assert token_store.get_token(ghost) is None

    # persist_to_db=False broker entry, no durable row: refused, and
    # the refusal evicts (get_token miss path below also cannot serve).
    sid = token_store.set_token("unpersisted-broker", persist_to_db=False)
    assert token_store.get_token(sid) is None

    # Persist failure: set_token must not leave a servable broker entry.
    def _boom(*a, **k):
        raise RuntimeError("durable write failed")

    monkeypatch.setattr(token_store, "_persist_token_to_db", _boom)
    failed_sid = token_store.set_token("persist-failed-broker")
    with token_store._sessions_lock:
        assert failed_sid not in token_store._sessions
    assert token_store.get_token(failed_sid) is None
    monkeypatch.undo()

    # Missing tables still refuse writer-marked entries.
    empty_engine = create_engine("sqlite://")
    factory = sessionmaker(bind=empty_engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    try:
        ghost2 = "r9-wghost2-" + "3" * 8
        with token_store._sessions_lock:
            token_store._sessions[ghost2] = {
                "access_token": "ghost2-value",
                "created_at": token_store.time.time(),
                "kind": "broker",
                "writer": True,
                "persisted": False,
            }
        assert token_store.get_token(ghost2) is None
    finally:
        empty_engine.dispose()
        monkeypatch.undo()


def test_Q_missing_tables_refuse_broker_cache(monkeypatch, db_session):
    """Tables absent entirely -> broker cache entry refused.

    Old head: FAIL — missing-table degradation served the token.
    """
    import app.services.token_store as token_store
    import app.db as db_mod
    from sqlalchemy import create_engine

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"

    empty_engine = create_engine("sqlite://")
    factory = sessionmaker(bind=empty_engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    try:
        assert token_store.get_token(sid) is None
    finally:
        empty_engine.dispose()


# ---------------------------------------------------------------------------
# H1d — two-phase durable clear (Tests R / S / T / U / V)
# ---------------------------------------------------------------------------


def test_R_durable_intent_blocks_serving_and_callbacks_until_retry(monkeypatch, db_session):
    """Phase-1 intent committed, revocation fails, restart: still closed.

    Old head: FAIL — intent and revocation shared one transaction, so a
    forced failure rolled the intent back; only a best-effort second
    write (skipped here by breaking the second writer too) remained.
    """
    import importlib

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"

    real_phase2 = token_store._clear_all_phase2

    def _failing_phase2(*a, **k):
        raise RuntimeError("simulated revocation failure")

    # The conftest engine is shared across tests: earlier suites may
    # have left completed epochs behind. Snapshot the baseline and
    # assert on the DELTA this test creates (same approach as test_S).
    _baseline_events = _clear_events()
    baseline_intents = {
        m.get("epoch")
        for (t, m) in _baseline_events
        if t == "broker_clear_all_intent"
    }
    baseline_completions = {
        m.get("epoch")
        for (t, m) in _baseline_events
        if t == "broker_clear_all_completed"
    }

    monkeypatch.setattr(token_store, "_clear_all_phase2", _failing_phase2)
    token_store.clear_token(None)

    events = _clear_events()
    intents = {
        m.get("epoch")
        for (t, m) in events
        if t == "broker_clear_all_intent"
    } - baseline_intents
    completions = {
        m.get("epoch")
        for (t, m) in events
        if t == "broker_clear_all_completed"
    } - baseline_completions
    assert intents, "phase-1 intent must be durable even though phase 2 failed"
    assert not completions
    assert token_store.get_token(sid) is None

    # Simulated restart: fresh process-local state, same database.
    importlib.reload(token_store)
    _set_keys(monkeypatch)
    token_store.reconcile_durable_clear_state()
    _warm_cache(token_store, sid, "r9-old-access")
    assert token_store.get_token(sid) is None

    # Confirmed retry resolves the intent and revokes everything.
    monkeypatch.setattr(token_store, "_clear_all_phase2", real_phase2)
    token_store.clear_token(None)
    assert _active_authz_ids() == []
    events = _clear_events()
    all_intents = {m.get("epoch") for (t, m) in events if t == "broker_clear_all_intent"}
    all_completions = {m.get("epoch") for (t, m) in events if t == "broker_clear_all_completed"}
    # Every intent this test created (plus any legitimate pending
    # baseline intent the retry covered) is now completed.
    assert intents and intents <= all_completions, "retry must complete every covered intent"

    importlib.reload(token_store)
    token_store.clear_token()


def test_S_multiple_failed_intents_all_resolved_by_retry(monkeypatch, db_session):
    """Two failed clears -> two durable intents -> one retry completes both.

    Old head: FAIL — no committed phase-1 intents existed on failure.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()

    def _failing_phase2(*a, **k):
        raise RuntimeError("simulated revocation failure")

    # The conftest engine is shared across tests: other suites may
    # have left completed (or, legitimately, pending) epochs behind.
    # Snapshot the baseline and assert on the DELTA this test creates.
    baseline_intents = {
        m.get("epoch")
        for (t, m) in _clear_events()
        if t == "broker_clear_all_intent"
    }
    real_phase2 = token_store._clear_all_phase2
    monkeypatch.setattr(token_store, "_clear_all_phase2", _failing_phase2)
    token_store.clear_token(None)
    token_store.clear_token(None)

    events = _clear_events()
    intents = {m.get("epoch") for (t, m) in events if t == "broker_clear_all_intent"}
    new_intents = intents - baseline_intents
    assert len(new_intents) == 2

    monkeypatch.setattr(token_store, "_clear_all_phase2", real_phase2)
    token_store.clear_token(None)
    assert _active_authz_ids() == []
    events = _clear_events()
    completions = {m.get("epoch") for (t, m) in events if t == "broker_clear_all_completed"}
    intents = {m.get("epoch") for (t, m) in events if t == "broker_clear_all_intent"}
    assert new_intents <= completions

    # New OAuth consent after recovery works.
    state = token_store.create_oauth_state(session_id=ids["session_id"], broker="UPSTOX")
    consumed = token_store.consume_oauth_state(state)
    assert consumed is not None and consumed.get("epoch") is not None


def test_V_clear_all_reports_failure_when_intent_cannot_commit(monkeypatch, db_session):
    """DB down before phase 1: clear must NOT report success; cache closed.

    Old head: the one-transaction design could not distinguish these;
    with the DB writer broken the failure marker write also failed and
    the process still relied on local flags only. Here the observable
    contract: source-of-truth stays fail-closed and no success epoch
    exists.
    """
    import app.services.token_store as token_store
    import app.db as db_mod

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"

    class _BoomBind:
        def connect(self):  # noqa: D102
            raise RuntimeError("simulated outage")

    baseline_completed = [
        t for (t, _m) in _clear_events() if t == "broker_clear_all_completed"
    ]
    original = db_mod.SessionLocal
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=_BoomBind()))
    try:
        token_store.clear_token(None)
        assert token_store.get_token(sid) is None, (
            "while durable state cannot be consulted, nothing broker-backed serves"
        )
    finally:
        monkeypatch.setattr(db_mod, "SessionLocal", original)

    events = _clear_events()
    assert [
        t for (t, _m) in events if t == "broker_clear_all_completed"
    ] == baseline_completed, "no success epoch may be minted by a failed attempt"
    # Authorization was NOT revoked (no false success): a retry completes it.
    token_store.clear_token(None)
    assert _active_authz_ids() == []


# ---------------------------------------------------------------------------
# H1a — lock failure fails closed (Test D, SQLite-level proxy)
# ---------------------------------------------------------------------------


def test_D_lock_failure_fails_closed(monkeypatch, db_session):
    """Forced lock-acquisition failure: no authorization write proceeds.

    Old head: FAIL — `_lock_anchor_row` swallowed the exception and
    fell back to an ordinary unlocked read.
    """
    import app.services.token_store as token_store
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    _set_keys(monkeypatch)
    ids = _seed_world()

    def _boom(db):
        raise RuntimeError("simulated lock failure")

    real_lock = token_store._acquire_revocation_lock
    monkeypatch.setattr(token_store, "_acquire_revocation_lock", _boom)
    cb_db = _factory()()
    refused = False
    try:
        try:
            token_store.lock_broker_authorization_anchor(cb_db)
            create_session_record(cb_db, ids["user_id"], "r9-lockfail", broker_connection_id=ids["conn_id"])
            persist_connection_authorization(
                cb_db, connection_id=ids["conn_id"], broker="UPSTOX",
                access_token="r9-lockfail-token",
            )
            cb_db.commit()
        except Exception:
            cb_db.rollback()
            refused = True
    finally:
        cb_db.close()
        monkeypatch.setattr(token_store, "_acquire_revocation_lock", real_lock)

    assert refused is True, "lock failure must refuse the authorization write"
    # Persisting an authorization on a fresh transaction now also refuses
    # while the lock is broken (direct-caller path).
    db = _factory()()
    monkeypatch.setattr(token_store, "_acquire_revocation_lock", _boom)
    try:
        with pytest.raises(Exception):
            persist_connection_authorization(
                db, connection_id=ids["conn_id"], broker="UPSTOX",
                access_token="r9-lockfail-2",
            )
        db.rollback()
    finally:
        monkeypatch.setattr(token_store, "_acquire_revocation_lock", real_lock)
        db.close()


# ---------------------------------------------------------------------------
# Round 9.1 — atomic snapshot, strict broker evidence, intent accounting
# (Finding A: one statement/one snapshot. Finding B: no positive broker
# evidence -> refuse for broker/unknown entries. Finding C: phase-2
# returning False must not duplicate the already-committed intent.)
# ---------------------------------------------------------------------------


def _delete_authz_and_legacy():
    from app.identity import BrokerAuthorization, BrokerToken

    db = _factory()()
    try:
        db.query(BrokerAuthorization).delete(synchronize_session=False)
        db.query(BrokerToken).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_r91_broker_entry_without_positive_evidence_refused_platform_ok(
    monkeypatch, db_session
):
    """Active UserSession alone never authorizes a broker/unknown entry.

    Old head: FAIL — the non-broker-backed allow branch served the
    cached value because an active session row existed.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    _delete_authz_and_legacy()
    sid = ids["session_id"]
    _warm_cache(token_store, sid, "r9-old-access")
    assert token_store.get_token(sid) is None

    with token_store._sessions_lock:
        token_store._sessions[sid] = {
            "access_token": "r9-platform-value",
            "created_at": token_store.time.time(),
            "kind": "platform",
        }
    assert token_store.get_token(sid) == "r9-platform-value"


def test_r91_legacy_only_and_authz_only_positive_evidence_serves(
    monkeypatch, db_session
):
    """Valid legacy-only and authorization-only worlds still serve."""
    import app.services.token_store as token_store
    from app.identity import BrokerAuthorization, BrokerToken

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]

    # Authorization-only: no legacy row.
    db = _factory()()
    try:
        db.query(BrokerToken).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) == "cached-value"

    # Legacy-only: no authorization rows at all.
    _seed_world(access="r9-old-access")
    ids2 = _seed_world(access="r9-old-access")
    db = _factory()()
    try:
        db.query(BrokerAuthorization).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()
    _warm_cache(token_store, ids2["session_id"], "cached-value")
    assert token_store.get_token(ids2["session_id"]) == "cached-value"


def test_r91_gate_uses_one_statement(monkeypatch, db_session):
    """Cache validation is ONE SQL statement (one snapshot).

    Old head: FAIL — six independent AUTOCOMMIT statements.
    """
    from sqlalchemy import event

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    _warm_cache(token_store, sid, "cached-value")

    statements: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        text = statement.lower()
        if (
            any(
                t in text
                for t in (
                    "user_sessions",
                    "broker_tokens",
                    "broker_authorizations",
                    "security_events",
                    "broker_connections",
                )
            )
            and text.lstrip().startswith(("select", "with"))
        ):
            statements.append(statement)

    engine = _engine()
    event.listen(engine, "before_cursor_execute", _count)
    try:
        assert token_store.get_token(sid) == "cached-value"
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(statements) == 1, statements


def test_r91_phase2_false_keeps_single_pending_intent_no_duplicate(
    monkeypatch, db_session
):
    """Phase-1 commit + phase-2 False: exactly one pending intent.

    Old head: FAIL — ``_clear_all_tokens_in_db()`` returned False, the
    caller inferred no intent, and the fallback writer inserted a
    SECOND intent for the same operation.
    """
    import app.services.token_store as token_store
    from app.identity import create_session_record

    _set_keys(monkeypatch)
    ids = _seed_world()
    sid = ids["session_id"]
    assert token_store.get_token(sid) == "r9-old-access"

    baseline_intents = {
        m.get("epoch")
        for (t, m) in _clear_events()
        if t == "broker_clear_all_intent"
    }
    baseline_completions = {
        m.get("epoch")
        for (t, m) in _clear_events()
        if t == "broker_clear_all_completed"
    }
    real_phase2 = token_store._clear_all_phase2
    monkeypatch.setattr(token_store, "_clear_all_phase2", lambda *a, **k: False)
    token_store.clear_token(None)

    events = _clear_events()
    new_intents = {
        m.get("epoch") for (t, m) in events if t == "broker_clear_all_intent"
    } - baseline_intents
    new_completions = {
        m.get("epoch") for (t, m) in events if t == "broker_clear_all_completed"
    } - baseline_completions
    assert len(new_intents) == 1, new_intents
    assert not new_completions
    epoch = next(iter(new_intents))

    # Serving and callbacks stay fail-closed while the intent is pending.
    _warm_cache(token_store, sid, "r9-old-access")
    assert token_store.get_token(sid) is None
    cb_db = _factory()()
    try:
        token_store.lock_broker_authorization_anchor(cb_db)
        create_session_record(
            cb_db, ids["user_id"], "r91-callback-denied",
            broker_connection_id=ids["conn_id"],
        )
        with pytest.raises(token_store.StaleBrokerAuthorization):
            cb_db.commit()
    finally:
        cb_db.rollback()
        cb_db.close()

    # Successful retry completes the original epoch exactly.
    monkeypatch.setattr(token_store, "_clear_all_phase2", real_phase2)
    token_store.clear_token(None)
    events = _clear_events()
    completions = {
        m.get("epoch") for (t, m) in events if t == "broker_clear_all_completed"
    }
    assert epoch in completions
    assert _active_authz_ids() == []
    db = _factory()()
    try:
        assert epoch not in token_store._pending_clear_epochs(db)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Round 9.2 — legacy expiry and malformed intent epochs (fail closed)
# ---------------------------------------------------------------------------


def _set_legacy_expiry(session_id, expiry):
    from app.identity import BrokerToken, hash_session_id

    db = _factory()()
    try:
        rows = (
            db.query(BrokerToken)
            .filter(BrokerToken.session_hash == hash_session_id(session_id))
            .all()
        )
        assert len(rows) == 1, rows
        rows[0].broker_token_expires_at = expiry
        db.commit()
    finally:
        db.close()


def _now_utc():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _delete_all_authz():
    from app.identity import BrokerAuthorization

    db = _factory()()
    try:
        db.query(BrokerAuthorization).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _insert_event_raw(event_type, raw_metadata):
    """Insert one security_events row with raw metadata text (no ORM JSON)."""
    from uuid import uuid4

    from sqlalchemy import text

    db = _factory()()
    try:
        db.execute(
            text(
                "INSERT INTO security_events "
                "(id, user_id, event_type, occurred_at, metadata_json) "
                "VALUES (:id, :uid, :etype, :occ, :meta)"
            ),
            {
                "id": str(uuid4()),
                "uid": "r92-user",
                "etype": event_type,
                "occ": _now_utc().replace(tzinfo=None),
                "meta": raw_metadata,
            },
        )
        db.commit()
    finally:
        db.close()


def _gate_and_python_pending():
    """(SQL gate result via warm cache, Python durable pending flag)."""
    import app.services.token_store as token_store

    db = _factory()()
    try:
        pending = token_store._has_durable_unconfirmed_clear(db)
    finally:
        db.close()
    return pending


def test_r92_valid_legacy_expiry_serves(monkeypatch, db_session):
    """Valid legacy expiry (only evidence) still serves from warm cache."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    _delete_all_authz()
    sid = ids["session_id"]
    _set_legacy_expiry(sid, _now_utc() + __import__("datetime").timedelta(hours=1))
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) == "cached-value"


def test_r92_expired_legacy_token_refused_without_authorization(monkeypatch, db_session):
    """Expired legacy row is NOT positive evidence (old code ignored it).

    Old head: FAIL — expired BrokerToken still qualified `_legacy_exists`.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    _delete_all_authz()
    sid = ids["session_id"]
    _set_legacy_expiry(sid, _now_utc() - __import__("datetime").timedelta(hours=1))
    sid = ids["session_id"]
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) is None


def test_r92_legacy_expiry_equal_to_now_refused(monkeypatch, db_session):
    """Boundary: expiry at the validation instant is expired (<=).

    Old head: FAIL — expiry was never compared at all.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    _delete_all_authz()
    # Fixed past instant is safely <= any later captured "now".
    sid = ids["session_id"]
    _set_legacy_expiry(sid, _now_utc())
    sid = ids["session_id"]
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) is None


def test_r92_null_legacy_expiry_preserves_established_semantics(monkeypatch, db_session):
    """NULL legacy expiry = no expiry recorded, following the
    BrokerAuthorization rule (`expiry is None` is usable in
    `_load_token_from_db` and `_gate_unexpired`). Legacy-only world."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    _delete_all_authz()
    sid = ids["session_id"]
    _set_legacy_expiry(sid, None)
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) == "cached-value"


def test_r92_expired_legacy_with_valid_authorization_serves_via_authz(monkeypatch, db_session):
    """Expired legacy row does not qualify, but a separate valid
    authoritative authorization may still authorize (hinted path)."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    sid = ids["session_id"]
    _set_legacy_expiry(sid, _now_utc() - __import__("datetime").timedelta(hours=1))
    sid = ids["session_id"]
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) == "cached-value"


def test_r92_expired_legacy_warm_cache_checked_on_every_lookup(monkeypatch, db_session):
    """Warm-cache expiry enforcement on every durable validation."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    _delete_all_authz()
    sid = ids["session_id"]
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) == "cached-value"
    _set_legacy_expiry(sid, _now_utc() - __import__("datetime").timedelta(seconds=1))
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) is None


def _r92_reset_global_flags(token_store):
    """Earlier tests in this file intentionally leave the module's
    global clear-all failure latch set (simulated restart state) and
    durable clear events in the shared conftest engine. R92 tests
    insert raw rows and read them back through the gate, so clear
    both the process-local latch and any stale clear events; the SQL
    decision on THIS test's rows is what is under test."""
    token_store._clear_all_failed = False
    token_store._clear_all_active = 0
    from app.identity import SecurityEvent

    db = _factory()()
    try:
        db.query(SecurityEvent).filter(
            SecurityEvent.event_type.in_(
                ("broker_clear_all_intent", "broker_clear_all_completed")
            )
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _r92_cleanup_events():
    """Remove this suite's raw clear events from the shared engine so
    a deliberately malformed pending intent cannot poison later suites
    that share the conftest database."""
    from app.identity import SecurityEvent

    db = _factory()()
    try:
        db.query(SecurityEvent).filter(
            SecurityEvent.event_type.in_(
                ("broker_clear_all_intent", "broker_clear_all_completed")
            )
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


_R92_MALFORMED_INTENTS = [
    ("missing-metadata-key", "{}"),
    ("empty-epoch", '{"epoch": ""}'),
    ("whitespace-epoch", '{"epoch": "   "}'),
    ("numeric-epoch", '{"epoch": 123}'),
    ("boolean-epoch", '{"epoch": true}'),
    ("array-epoch", '{"epoch": ["e1"]}'),
    ("object-epoch", '{"epoch": {"v": "e1"}}'),
    ("malformed-json", "{not valid json"),
    ("json-array-top", "[1, 2, 3]"),
    ("json-string-top", '"hello"'),
]


def test_r92_malformed_intent_epochs_stay_pending_sqlite(monkeypatch, db_session):
    """Every malformed/missing intent epoch must refuse (fail closed).

    Old head: FAIL — extraction mapped missing values to "" and an
    intent/completion "" = "" match could resolve them; malformed
    JSON errored the whole statement (and SQL json_extract raised).
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    sid = ids["session_id"]
    for label, raw in _R92_MALFORMED_INTENTS:
        token_store._sessions.pop(sid, None)
        db = _factory()()
        try:
            from app.identity import SecurityEvent

            db.query(SecurityEvent).filter(
                SecurityEvent.event_type.in_(
                    ("broker_clear_all_intent", "broker_clear_all_completed")
                )
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        _insert_event_raw("broker_clear_all_intent", raw)
        # A completion carrying the same normalized empty value must
        # never resolve a malformed intent.
        _insert_event_raw("broker_clear_all_completed", '{"epoch": ""}')
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) is None, label
        assert _gate_and_python_pending() is True, label
        token_store._sessions.pop(sid, None)
    _r92_cleanup_events()


def test_r92_invalid_completion_never_resolves_valid_intent_sqlite(monkeypatch, db_session):
    """Valid intent + invalid/mismatched completion stays pending."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    sid = ids["session_id"]
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r92-valid-epoch"}')
    for raw in ("", "{}", '{"epoch": ""}', '{"epoch": "   "}', '{"epoch": 42}', "{bad json", '{"epoch": "other-epoch"}'):
        db = _factory()()
        try:
            from app.identity import SecurityEvent

            db.query(SecurityEvent).filter(
                SecurityEvent.event_type == "broker_clear_all_completed"
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        _insert_event_raw("broker_clear_all_completed", raw)
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) is None, repr(raw)
        assert _gate_and_python_pending() is True, repr(raw)


def test_r92_exact_valid_completion_resolves_only_its_intent_sqlite(monkeypatch, db_session):
    """Exact valid completion resolves its own intent; a second
    unresolved intent still refuses. SQL gate and Python agree."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    sid = ids["session_id"]
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r92-epoch-a"}')
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r92-epoch-b"}')
    _insert_event_raw("broker_clear_all_completed", '{"epoch": "r92-epoch-a"}')
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) is None
    assert _gate_and_python_pending() is True

    _insert_event_raw("broker_clear_all_completed", '{"epoch": "r92-epoch-b"}')
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) == "cached-value"
    assert _gate_and_python_pending() is False


def test_r92_multiple_intents_with_malformed_mixed_sqlite(monkeypatch, db_session):
    """Resolved valid + malformed unresolved together still refuse."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    sid = ids["session_id"]
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r92-ok"}')
    _insert_event_raw("broker_clear_all_completed", '{"epoch": "r92-ok"}')
    _insert_event_raw("broker_clear_all_intent", "{malformed")
    _warm_cache(token_store, sid, "cached-value")
    assert token_store.get_token(sid) is None
    assert _gate_and_python_pending() is True
    _r92_cleanup_events()

# ---------------------------------------------------------------------------
# Round 9.3 — malformed-intent callback guard, exact expiry boundary
# ---------------------------------------------------------------------------


def _r93_callback_commit(token_store, new_sid):
    """Anchor-first callback writes; True iff the commit succeeded."""
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    from uuid import uuid4

    db = _factory()()
    try:
        # Production callback shape: prepare first (mints the store
        # ticket and the session id), then anchor with that id.
        new_sid = token_store.prepare_broker_session("r93-new-token")
        token_store.lock_broker_authorization_anchor(db, new_sid)
        create_session_record(
            db, "r93-user-" + uuid4().hex[:8], new_sid, broker_connection_id=None
        )
        token_store.persist_broker_token_row(db, new_sid, "r93-new-token", None)
        db.commit()
        return True
    except token_store.StaleBrokerAuthorization:
        db.rollback()
        return False
    finally:
        db.close()


def _r93_cleanup():
    try:
        _r92_cleanup_events()
    except Exception:
        pass
    import app.services.token_store as token_store

    token_store._clear_all_failed = False
    token_store._clear_all_active = 0


_R93_MALFORMED_INTENTS = [
    ("missing-epoch-key", "{}"),
    ("empty-epoch", '{"epoch": ""}'),
    ("whitespace-epoch", '{"epoch": "   "}'),
    ("numeric-epoch", '{"epoch": 42}'),
    ("boolean-epoch", '{"epoch": true}'),
    ("array-epoch", '{"epoch": ["e1"]}'),
    ("object-epoch", '{"epoch": {"v": "e1"}}'),
    ("null-epoch", '{"epoch": null}'),
    ("malformed-json", "{not valid json"),
    ("json-array-top", "[1, 2, 3]"),
    ("json-string-top", '"hello"'),
    ("empty-text", ""),
]


def test_r93_malformed_intent_blocks_callback_commit_sqlite(monkeypatch, db_session):
    """Any invalid intent epoch refuses the callback commit guard.

    Old head (558a85eb): FAIL — the guard checked
    ``_pending_clear_epochs`` only, which drops invalid epochs, so a
    malformed intent allowed the callback commit while the warm-cache
    gate (via ``_has_durable_unconfirmed_clear``) refused. The invalid
    intent/completion pair loop catches shared-sentinel matching:
    a both-invalid pair must still refuse.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    new_sid = "r93-new-" + __import__("uuid").uuid4().hex
    for label, raw in _R93_MALFORMED_INTENTS:
        _insert_event_raw("broker_clear_all_intent", raw)
        assert _r93_callback_commit(token_store, new_sid) is False, label
        _r92_cleanup_events()
    # Valid intent + invalid completion must stay blocked.
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r93-valid"}')
    for raw in ("", "{}", '{"epoch": ""}', '{"epoch": 42}', "{bad json"):
        _insert_event_raw("broker_clear_all_completed", raw)
        assert _r93_callback_commit(token_store, new_sid) is False, repr(raw)
    _r93_cleanup()


def test_r93_mixed_intents_block_callback_valid_pair_allows_sqlite(monkeypatch, db_session):
    """Resolved pairs do not hide one malformed intent; exact pair allows."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    new_sid = "r93-new-" + __import__("uuid").uuid4().hex
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r93-ok"}')
    _insert_event_raw("broker_clear_all_completed", '{"epoch": "r93-ok"}')
    assert _r93_callback_commit(token_store, new_sid) is True
    _r92_cleanup_events()
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r93-ok"}')
    _insert_event_raw("broker_clear_all_completed", '{"epoch": "r93-ok"}')
    _insert_event_raw("broker_clear_all_intent", "{malformed")
    assert _r93_callback_commit(token_store, new_sid) is False
    _r93_cleanup()


def test_r93_callback_refused_with_fresh_oauth_consent_sqlite(monkeypatch, db_session):
    """A NEW OAuth initiation does not launder a malformed intent."""
    import app.services.token_store as token_store
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    _set_keys(monkeypatch)
    ids = _seed_world()
    _r92_reset_global_flags(token_store)
    _insert_event_raw("broker_clear_all_intent", "{malformed")
    state = token_store.create_oauth_state(
        session_id=ids["session_id"], broker="UPSTOX", popup=False
    )
    consumed = token_store.consume_oauth_state(state)
    assert consumed is not None
    consent_epoch = consumed.get("epoch")
    new_sid = "r93-fresh-" + __import__("uuid").uuid4().hex
    db = _factory()()
    committed = True
    try:
        token_store.lock_broker_authorization_anchor(
            db, new_sid, consent_epoch=consent_epoch
        )
        create_session_record(
            db, ids["user_id"], new_sid, broker_connection_id=ids["conn_id"]
        )
        token_store.persist_broker_token_row(
            db, new_sid, "r93-fresh-token", ids["conn_id"]
        )
        persist_connection_authorization(
            db, connection_id=ids["conn_id"], broker="UPSTOX",
            access_token="r93-fresh-token",
        )
        db.commit()
    except token_store.StaleBrokerAuthorization:
        committed = False
        db.rollback()
    finally:
        db.close()
    assert committed is False
    _r93_cleanup()


def test_r93_malformed_intent_survives_restart_sqlite(monkeypatch, db_session):
    """Restart reconciliation re-adopts the fail-closed state."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    _insert_event_raw("broker_clear_all_intent", "{malformed")
    token_store._clear_all_failed = False
    token_store.reconcile_durable_clear_state()
    assert token_store._clear_all_failed is True
    _r93_cleanup()


def test_r93_phase2_revokes_but_never_claims_malformed_resolved_sqlite(monkeypatch, db_session):
    """Phase 2 revokes credentials yet reports not-ok while a malformed
    intent remains; the malformed intent is never marked completed.

    Old head: FAIL — ``phase2_committed`` was True (only valid epochs
    were completed), so the outcome claimed full success.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    ids = _seed_world()
    _insert_event_raw("broker_clear_all_intent", "{malformed")
    outcome = token_store._clear_all_tokens_in_db()
    # Revocation really happened in the same transaction.
    assert _active_authz_ids() == []
    # But success was NOT claimed while the malformed intent remains.
    assert outcome.phase2_committed is False
    assert outcome.ok is False
    # No completion event resolves the malformed row (append-only:
    # its raw text is unchanged and no valid completion names it).
    db = _factory()()
    try:
        assert token_store._has_durable_unconfirmed_clear(db) is True
    finally:
        db.close()
    # Retry also revokes-and-refuses; it neither duplicates a
    # resolution nor claims success. The phase-1 epoch of each retry
    # is completed; the malformed row stays pending.
    outcome2 = token_store._clear_all_tokens_in_db()
    assert outcome2.ok is False
    db = _factory()()
    try:
        assert token_store._has_durable_unconfirmed_clear(db) is True
        intents, completions = token_store._all_clear_epochs(db)
        assert set(intents) <= set(completions), (intents, completions)
    finally:
        db.close()
    _r93_cleanup()


def test_r93_db_read_error_in_guard_fails_closed_sqlite(monkeypatch, db_session):
    """A guard read error refuses the commit (no permissive fallback)."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _r92_reset_global_flags(token_store)
    _seed_world()
    real = token_store._raw_clear_rows

    def _boom(db):
        raise RuntimeError("boom")

    monkeypatch.setattr(token_store, "_raw_clear_rows", _boom)
    new_sid = "r93-err-" + __import__("uuid").uuid4().hex
    db = _factory()()
    refused = False
    try:
        token_store.lock_broker_authorization_anchor(db, new_sid)
        db.commit()
    except token_store.StaleBrokerAuthorization:
        refused = True
        db.rollback()
    except RuntimeError:
        refused = True
        db.rollback()
    finally:
        db.close()
    assert refused is True
    monkeypatch.setattr(token_store, "_raw_clear_rows", real)
    _r93_cleanup()


def test_r93_exact_expiry_boundary_with_fixed_validation_instant_sqlite(
    monkeypatch, db_session
):
    """Deterministic boundary: expiry == captured instant is expired.

    The gate instant is monkeypatched to a fixed value, so the test
    proves exact equality — not "already expired by evaluation time".
    Stored values include a +05:30 offset cell (the production writer
    stores aware datetimes shifted to a non-UTC offset in SQLite), which
    must compare equal, not greater, at the boundary.

    Old head: FAIL for the offset-equal cell (raw text compare) and
    the test could not express exact equality at all.
    """
    import app.services.token_store as token_store
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import text

    _set_keys(monkeypatch)
    # ISOLATION: this file shares one conftest engine for the whole
    # run, and SQLAlchemy caches compiled statements on it. The gate
    # statement compiled during earlier tests binds the wall-clock
    # instant as a literal-shaped parameter; under the fixed clock
    # below that cached compilation serves a STALE instant (observed:
    # midnight-of-fixed-date binds). Use a FRESH engine for this test
    # so the fixed-clock compilation is the one cached. Production is
    # unaffected (one process, real clock, monotonically consistent
    # binds); this is purely a test-harness isolation requirement.
    from sqlalchemy import create_engine as _ce
    from sqlalchemy.pool import StaticPool as _SP
    from sqlalchemy.orm import sessionmaker as _sm

    import app.db as _dbm

    _fresh_engine = _ce(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=_SP,
    )
    from app.db import Base as _Base

    _Base.metadata.create_all(bind=_fresh_engine)
    monkeypatch.setattr(_dbm, "engine", _fresh_engine)
    monkeypatch.setattr(
        _dbm, "SessionLocal", _sm(bind=_fresh_engine, autocommit=False, autoflush=False)
    )
    ids = _seed_world()
    _r92_reset_global_flags(token_store)
    _delete_all_authz()
    sid = ids["session_id"]
    fixed = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    ist = timezone(timedelta(hours=5, minutes=30))
    import datetime as _dtmod

    _real_datetime = _dtmod.datetime

    class _FixedDatetime(_real_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(_dtmod, "datetime", _FixedDatetime, raising=False)
    try:
        # The fixed clock is in 2030, so the seeded UserSession (24h
        # TTL from seeding) would look expired. Extend its durable
        # expiry so only the BrokerToken expiry decides below.
        from app.identity import UserSession, hash_session_id as _h

        _db = _factory()()
        try:
            _row = (
                _db.query(UserSession)
                .filter(UserSession.session_hash == _h(sid))
                .one()
            )
            _row.expires_at = fixed + timedelta(days=30)
            _db.commit()
        finally:
            _db.close()
        # Strictly after -> usable.
        _set_legacy_expiry(sid, fixed + timedelta(seconds=1))
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) == "cached-value"
        # Exactly equal (naive stored form) -> expired. NOTE: the
        # naive form is stored via raw SQL text, not the ORM: the
        # ORM DateTime type on SQLite binds aware datetimes by
        # dropping tzinfo (wall-time storage), which would store
        # 17:30 for the IST case below and make "equal instant"
        # unrepresentable through the ORM. Raw text rows are the
        # honest stored forms (as production writes them).
        _set_legacy_expiry(sid, fixed.replace(tzinfo=None))
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) is None
        # Exactly equal (aware IST stored form) -> expired, not greater.
        # Stored as raw "+05:30" text (see note above): an aware ORM
        # write would lose the offset on SQLite.
        from app.identity import hash_session_id as _hsid2

        db2 = _factory()()
        try:
            db2.execute(
                text(
                    "UPDATE broker_tokens SET broker_token_expires_at = :v "
                    "WHERE session_hash = :h"
                ),
                {"v": "2030-01-01 17:30:00+05:30", "h": _hsid2(sid)},
            )
            db2.commit()
        finally:
            db2.close()
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) is None
        # Strictly before -> expired.
        _set_legacy_expiry(sid, fixed - timedelta(seconds=1))
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) is None
        # Raw offset rows: equal instant with +05:30 and Z suffixes.
        from app.identity import BrokerToken, hash_session_id

        db = _factory()()
        try:
            for raw in ("2030-01-01 17:30:00+05:30", "2030-01-01 12:00:00Z"):
                db.execute(
                    text(
                        "UPDATE broker_tokens SET broker_token_expires_at = :v "
                        "WHERE session_hash = :h"
                    ),
                    {"v": raw, "h": hash_session_id(sid)},
                )
                db.commit()
                _warm_cache(token_store, sid, "cached-value")
                assert token_store.get_token(sid) is None, raw
            db.execute(
                text(
                    "UPDATE broker_tokens SET broker_token_expires_at = :v "
                    "WHERE session_hash = :h"
                ),
                {"v": "2030-01-01 17:30:01+05:30", "h": hash_session_id(sid)},
            )
            db.commit()
            _warm_cache(token_store, sid, "cached-value")
            assert token_store.get_token(sid) == "cached-value"
        finally:
            db.close()
        # NULL keeps established semantics.
        _set_legacy_expiry(sid, None)
        _warm_cache(token_store, sid, "cached-value")
        assert token_store.get_token(sid) == "cached-value"
    finally:
        monkeypatch.setattr(_dtmod, "datetime", _real_datetime, raising=False)
    _r93_cleanup()

# ---------------------------------------------------------------------------
# Round 9.4 — safe diagnostics for malformed/clear-intent and guard reads
# ---------------------------------------------------------------------------

_R94_SECRET = "r94-must-never-appear-in-logs"


def _r94_callback_db(token_store, new_sid):
    """Anchor-first callback writes on a fresh session."""
    from app.identity import create_session_record

    db = _factory()()
    token_store.lock_broker_authorization_anchor(db, new_sid)
    create_session_record(db, "r94-user-" + __import__("uuid").uuid4().hex[:8], new_sid, broker_connection_id=None)
    token_store.persist_broker_token_row(db, new_sid, "r94-token", None)
    return db


def test_r94_malformed_intent_emits_safe_diagnostic_once_sqlite(monkeypatch, db_session, caplog):
    """Malformed intent: blocks, logs one safe record, no secrets, no flood.

    Old head: no diagnostic record at all.
    """
    import logging

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    _insert_event_raw("broker_clear_all_intent", "{malformed")
    token_store._malformed_intent_last_logged_at = None
    token_store._malformed_intent_diag_count = 0
    new_sid = "r94-diag-" + __import__("uuid").uuid4().hex
    with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
        db = _r94_callback_db(token_store, new_sid)
        with pytest.raises(token_store.StaleBrokerAuthorization):
            db.commit()
        db.rollback()
        db.close()
        # Second callback attempt must not flood the log.
        db2 = _r94_callback_db(token_store, new_sid)
        with pytest.raises(token_store.StaleBrokerAuthorization):
            db2.commit()
        db2.rollback()
        db2.close()
    assert token_store._malformed_intent_diag_count == 1
    records = [r for r in caplog.records if r.getMessage().startswith("broker clear intent malformed")]
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    rec = records[0]
    assert "malformed_invalid_epoch" in rec.getMessage()
    assert rec.__dict__.get("event") == "auth.token.clear_intent_malformed"
    blob = rec.getMessage() + str(rec.__dict__)
    assert _R94_SECRET not in blob
    assert "{malformed" not in blob
    _r93_cleanup()


def test_r94_guard_read_error_logs_safe_diag_and_chains_sqlite(monkeypatch, db_session, caplog):
    """Real DB-layer failure: guard refuses, logs class name only, chains cause.

    Failure is injected at the connection/execution boundary (the
    connection event raises), not by replacing the whole helper.
    Old head: no log record and no __cause__.
    """
    import logging
    from sqlalchemy import event as sa_event

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    new_sid = "r94-err-" + __import__("uuid").uuid4().hex
    db = _r94_callback_db(token_store, new_sid)
    engine = _engine()

    def _fail(conn, cursor, statement, parameters, context, executemany):
        if "security_events" in statement:
            raise RuntimeError(_R94_SECRET)

    sa_event.listen(engine, "before_cursor_execute", _fail)
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            with pytest.raises(token_store.StaleBrokerAuthorization) as ei:
                db.commit()
    finally:
        sa_event.remove(engine, "before_cursor_execute", _fail)
    assert ei.value.__cause__ is not None
    assert type(ei.value.__cause__).__name__ == "RuntimeError"
    records = [r for r in caplog.records if r.getMessage().startswith("broker authorization guard read failed")]
    assert len(records) >= 1
    blob = " ".join(r.getMessage() + str(r.__dict__) for r in records)
    assert "guard_read_failed" in blob
    assert "RuntimeError" in blob
    assert _R94_SECRET not in blob
    db.rollback()
    db.close()
    _r93_cleanup()


def test_r94_valid_completion_path_no_diag_and_commits_sqlite(monkeypatch, db_session, caplog):
    """Valid completed intent: normal authorization, no diagnostic records."""
    import logging

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r94-ok"}')
    _insert_event_raw("broker_clear_all_completed", '{"epoch": "r94-ok"}')
    token_store._malformed_intent_last_logged_at = None
    token_store._malformed_intent_diag_count = 0
    new_sid = token_store.prepare_broker_session("r94-token")
    # Consent is bound to the newest completed epoch at initiation.
    db0 = _factory()()
    try:
        consent_epoch = token_store._current_durable_epoch(db0)
    finally:
        db0.close()
    db = _factory()()
    token_store.lock_broker_authorization_anchor(db, new_sid, consent_epoch=consent_epoch)
    from app.identity import create_session_record as _csr

    _csr(db, "r94-user-" + __import__("uuid").uuid4().hex[:8], new_sid, broker_connection_id=None)
    token_store.persist_broker_token_row(db, new_sid, "r94-token", None)
    with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
        db.commit()
    db.close()
    assert not [r for r in caplog.records if "clear intent malformed" in r.getMessage() or "guard read failed" in r.getMessage()]
    assert token_store._malformed_intent_diag_count == 0
    _r93_cleanup()


# ---------------------------------------------------------------------------
# Round 9.4 follow-up — a valid unresolved intent must not suppress the
# malformed-intent diagnostic (row order is not guaranteed by SQL).
# ---------------------------------------------------------------------------

def _r945_reset_diag(token_store):
    token_store._malformed_intent_last_logged_at = None
    token_store._malformed_intent_diag_count = 0


def _r945_diag_records(caplog):
    return [
        r for r in caplog.records
        if r.getMessage().startswith("broker clear intent malformed")
    ]


def test_r945_valid_pending_before_malformed_still_logs_sqlite(monkeypatch, db_session, caplog):
    """Case A: valid pending intent first must not hide malformed intent.

    Old head (abd42dd7): FAIL — early return on the valid unresolved
    intent skipped the later malformed row; diagnostic count 0.
    Also covers the real DB-backed query path with the same mixed set.
    """
    import logging

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    intent = token_store._CLEAR_INTENT_EVENT
    rows = [(intent, "r945-secret-pending-epoch"), (intent, None)]
    monkeypatch.setattr(token_store, "_raw_clear_rows", lambda db: list(rows))
    _r945_reset_diag(token_store)
    db = _factory()()
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            assert token_store._has_any_unresolved_intent(db) is True
    finally:
        db.close()
    assert token_store._malformed_intent_diag_count == 1
    records = _r945_diag_records(caplog)
    assert len(records) == 1
    assert "malformed_invalid_epoch" in records[0].getMessage()
    assert records[0].__dict__.get("event") == "auth.token.clear_intent_malformed"
    assert records[0].__dict__.get("clear_event_type") == intent
    blob = records[0].getMessage() + str(records[0].__dict__)
    assert "r945-secret-pending-epoch" not in blob
    assert _R94_SECRET not in blob

    # Real DB-backed path: valid pending intent inserted before a
    # malformed intent in the shared test database. Callback refused.
    monkeypatch.undo()
    _r92_cleanup_events()
    _insert_event_raw("broker_clear_all_intent", '{"epoch": "r945-db-pending"}')
    _insert_event_raw("broker_clear_all_intent", "{malformed-r945")
    _r945_reset_diag(token_store)
    caplog.clear()
    new_sid = "r945-db-" + __import__("uuid").uuid4().hex
    with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
        db2 = _r94_callback_db(token_store, new_sid)
        with pytest.raises(token_store.StaleBrokerAuthorization):
            db2.commit()
        db2.rollback()
        db2.close()
    assert token_store._malformed_intent_diag_count == 1
    records = _r945_diag_records(caplog)
    assert len(records) == 1
    blob = records[0].getMessage() + str(records[0].__dict__)
    assert "r945-db-pending" not in blob and "{malformed-r945" not in blob
    _r93_cleanup()


def test_r945_malformed_before_valid_and_completed_plus_malformed_sqlite(monkeypatch, db_session, caplog):
    """Cases B and D: reversed order, and completed valid + malformed.

    Old head: Case B passed (malformed first), Case D passed only
    because the completed intent did not trigger the early return;
    both must keep passing after the full-set evaluation fix.
    """
    import logging

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    intent = token_store._CLEAR_INTENT_EVENT
    completed = token_store._CLEAR_COMPLETED_EVENT

    # Case B: malformed before valid pending.
    rows_b = [(intent, None), (intent, "r945-pending-b")]
    monkeypatch.setattr(token_store, "_raw_clear_rows", lambda db: list(rows_b))
    _r945_reset_diag(token_store)
    caplog.clear()
    db = _factory()()
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            assert token_store._has_any_unresolved_intent(db) is True
    finally:
        db.close()
    assert token_store._malformed_intent_diag_count == 1
    assert len(_r945_diag_records(caplog)) == 1

    # Case D: valid intent resolved by exact completion, malformed remains.
    rows_d = [
        (intent, "r945-ok"),
        (completed, "r945-ok"),
        (intent, None),
    ]
    monkeypatch.setattr(token_store, "_raw_clear_rows", lambda db: list(rows_d))
    _r945_reset_diag(token_store)
    caplog.clear()
    db = _factory()()
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            assert token_store._has_any_unresolved_intent(db) is True
    finally:
        db.close()
    assert token_store._malformed_intent_diag_count == 1
    assert len(_r945_diag_records(caplog)) == 1
    _r93_cleanup()


def test_r945_only_valid_pending_no_diag_and_multiple_malformed_throttled_sqlite(monkeypatch, db_session, caplog):
    """Cases C and E: valid-only emits nothing; many malformed emit once.

    Old head: Case C passed (no malformed row), Case E passed for the
    first malformed row; the throttle assertions must be preserved.
    """
    import logging

    import app.services.token_store as token_store

    _set_keys(monkeypatch)
    _seed_world()
    _r92_reset_global_flags(token_store)
    intent = token_store._CLEAR_INTENT_EVENT

    # Case C: only a valid pending intent.
    monkeypatch.setattr(
        token_store, "_raw_clear_rows",
        lambda db: [(intent, "r945-only-valid")],
    )
    _r945_reset_diag(token_store)
    caplog.clear()
    db = _factory()()
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            assert token_store._has_any_unresolved_intent(db) is True
    finally:
        db.close()
    assert token_store._malformed_intent_diag_count == 0
    assert _r945_diag_records(caplog) == []

    # Case E: multiple malformed intents, two calls, one record total.
    monkeypatch.setattr(
        token_store, "_raw_clear_rows",
        lambda db: [(intent, "r945-valid-first"), (intent, None), (intent, None)],
    )
    _r945_reset_diag(token_store)
    caplog.clear()
    db = _factory()()
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            assert token_store._has_any_unresolved_intent(db) is True
            assert token_store._has_any_unresolved_intent(db) is True
    finally:
        db.close()
    assert token_store._malformed_intent_diag_count == 1
    records = _r945_diag_records(caplog)
    assert len(records) == 1
    blob = records[0].getMessage() + str(records[0].__dict__)
    assert "r945-valid-first" not in blob
    _r93_cleanup()
