"""Round-9 PostgreSQL 16 concurrency proof (disposable service only).

Proves the round-9 revocation design against a REAL disposable
PostgreSQL 16.16 with independent SQLAlchemy sessions and
transactions: the stable transaction-scoped advisory lock taken
FIRST by callback persistence and every clear-all phase, OAuth
consent bound to the durable epoch at initiation, immediate
cross-worker cache refusal (no TTL), fail-closed gate reads, and
the two-phase durable intent/completion protocol.

Ordering is enforced with ``threading.Event`` barriers and
database-observed lock waits (``pg_locks`` / ``pg_stat_activity``
on a separate monitoring connection) — never arbitrary sleeps.

Provisioning reuses ``issue145_pg_support.provision_schema_ready``
(the guarded ``app.migrate upgrade head`` path), same as the
round-8 suite. Skips ONLY when no admin URL is configured; the CI
gate (``round8pg`` floor) fails closed on any skip.
"""

from __future__ import annotations

import os
import threading
import time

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
    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", "round9-pg-test-key")
    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", "")
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None
    yield factory
    engine.dispose()


def _seed(factory, access="r9pg-old-access"):
    return pg_support.seed_broker_world(
        factory, access=access, session_prefix="r9pg-"
    )


def _warm_cache(token_store, factory, ids, token):
    """Publish a broker cache entry the production way: prepare ticket,
    callback-shaped durable persistence (UserSession + BrokerToken +
    connection authorization under the stable lock), commit, THEN
    post-commit cache_broker_session. Returns the session id to use.

    The cache entry must be backed by real durable rows: the round-9
    gate refuses any broker entry whose session cannot be resolved
    durably, so publishing for an unpersisted id would (correctly)
    never serve."""
    sid = token_store.prepare_broker_session(token)
    db = _callback_writes(factory, ids, sid, token)
    try:
        db.commit()
    finally:
        db.close()
    assert token_store.cache_broker_session(sid, token) is True
    return sid


def _active_ids(factory):
    return pg_support.active_authorization_ids(factory)


_UNSET = object()


def _callback_writes(factory, ids, new_sid, token, *, consent_epoch_marker=_UNSET):
    """Callback-shaped persistence on a fresh session (no commit).

    Mirrors the production callback: anchor call FIRST, then the
    credential writes. The caller commits or rolls back.
    """
    import app.services.token_store as token_store
    from app.identity import create_session_record
    from app.services.broker_authorization import persist_connection_authorization

    db = factory()
    kwargs = {} if consent_epoch_marker is _UNSET else {"consent_epoch": consent_epoch_marker}
    token_store.lock_broker_authorization_anchor(db, new_sid, **kwargs)
    create_session_record(db, ids["user_id"], new_sid, broker_connection_id=ids["conn_id"])
    token_store.persist_broker_token_row(db, new_sid, token, ids["conn_id"])
    persist_connection_authorization(
        db, connection_id=ids["conn_id"], broker="UPSTOX", access_token=token
    )
    return db


def _wait_for_lock_wait(factory, lock_key, timeout=20.0):
    """Poll pg_locks on a monitoring connection until some backend is
    WAITING (ungranted) on the advisory lock with ``lock_key``.

    Returns True when database-observed lock-wait evidence was seen.
    This is observation of the database state, not sleep-based
    ordering: the caller only proceeds once PostgreSQL itself
    reports the waiter.
    """
    from sqlalchemy import text

    deadline = time.monotonic() + timeout
    db = factory()
    try:
        while time.monotonic() < deadline:
            row = db.execute(
                text(
                    "SELECT count(*) FROM pg_locks "
                    "WHERE locktype = 'advisory' AND granted = false "
                    "AND classid = :hi AND objid = :lo"
                ),
                {"hi": (lock_key >> 32) & 0xFFFFFFFF, "lo": lock_key & 0xFFFFFFFF},
            ).scalar()
            if row:
                return True
            time.sleep(0.02)
        return False
    finally:
        db.rollback()
        db.close()


def test_pg9_first_clear_serializes_before_any_completion_row(pg_factory):
    """PG9-A: on a database with NO completed clear event, the first
    callback and the first clear-all contend on the SAME stable
    advisory lock. Proved by database-observed lock waiting
    (pg_locks), not timing.
    """
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    # No clear-all has ever run: no completion row exists (round-8
    # defect: an empty FOR UPDATE query locks nothing).
    assert token_store._latest_clear_event(
        pg_factory(), token_store._CLEAR_COMPLETED_EVENT
    ) is None

    new_sid = token_store.prepare_broker_session("r9pg-first-token")
    cb_db = _callback_writes(pg_factory, ids, new_sid, "r9pg-first-token")

    clear_done = threading.Event()
    outcome: dict[str, object] = {}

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
    try:
        # Database-observed evidence: the clear-all transaction is
        # waiting on the advisory lock held by the callback tx.
        waited = _wait_for_lock_wait(pg_factory, token_store._REVOCATION_LOCK_KEY)
        assert waited, "clear-all never waited on the stable advisory lock"
        # Callback commits first; clear-all then revokes it.
        cb_db.commit()
        outcome["cb"] = True
    except token_store.StaleBrokerAuthorization:
        cb_db.rollback()
        outcome["cb"] = "refused"
    finally:
        cb_db.close()
    assert clear_done.wait(timeout=30)
    t.join(timeout=30)
    assert not t.is_alive()
    assert outcome.get("clear_ok") is True
    assert _active_ids(pg_factory) == []
    assert token_store.get_token(new_sid) is None


def test_pg9_successive_clears_same_lock_identity(pg_factory):
    """PG9-B: a second clear-all serializes on the identical lock
    while a callback waits behind it; no authorization survives."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    token_store.clear_token(None)  # first clear completes (epoch E1)
    assert token_store._read_current_durable_epoch() != ""

    # Callback A writes under the lock and holds it uncommitted.
    sid_a = token_store.prepare_broker_session("r9pg-a-token")
    cb_a = _callback_writes(pg_factory, ids, sid_a, "r9pg-a-token")

    done = threading.Event()
    outcome: dict[str, object] = {}

    def run_clear_b():
        try:
            token_store.clear_token(None)
            outcome["clear_b_ok"] = True
        except Exception as exc:  # pragma: no cover
            outcome["clear_b_ok"] = repr(exc)
        finally:
            done.set()

    t = threading.Thread(target=run_clear_b, daemon=True)
    t.start()
    try:
        waited = _wait_for_lock_wait(pg_factory, token_store._REVOCATION_LOCK_KEY)
        assert waited, "second clear-all did not wait on the same lock"
        try:
            cb_a.commit()
            outcome["cb_a"] = "committed"
        except token_store.StaleBrokerAuthorization:
            cb_a.rollback()
            outcome["cb_a"] = "refused"
    finally:
        cb_a.close()
    assert done.wait(timeout=30)
    t.join(timeout=30)
    assert not t.is_alive()
    assert outcome.get("clear_b_ok") is True
    # Both legal linearizations end with nothing active: either
    # callback A committed before clear B linearized and was revoked
    # by it, or A was refused at commit while B's intent was pending.
    assert outcome.get("cb_a") in ("committed", "refused")
    assert _active_ids(pg_factory) == []
    assert token_store.get_token(sid_a) is None


def test_pg9_oauth_initiation_epoch_binding(pg_factory):
    """PG9-C/D: state created at epoch E1 is refused after a clear
    completes to E2; a state created at E2 commits successfully."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    token_store.clear_token(None)  # epoch E1
    epoch_e1 = token_store._read_current_durable_epoch()
    assert epoch_e1 != ""

    # OAuth initiated at E1 (state binds E1 durably, server-side).
    state_e1 = token_store.create_oauth_state(session_id="ignored", broker="UPSTOX")
    data_e1 = token_store.consume_oauth_state(state_e1)
    assert data_e1 is not None and data_e1["epoch"] == epoch_e1

    # Clear-all advances the durable epoch to E2.
    sid_stale = token_store.prepare_broker_session("r9pg-stale-token")
    token_store.clear_token(None)
    epoch_e2 = token_store._read_current_durable_epoch()
    assert epoch_e2 != epoch_e1

    # The E1-consent callback is refused at commit by the guard.
    cb = _callback_writes(
        pg_factory, ids, sid_stale, "r9pg-stale-token", consent_epoch_marker=epoch_e1
    )
    with pytest.raises(token_store.StaleBrokerAuthorization):
        cb.commit()
    cb.rollback()
    cb.close()
    assert _active_ids(pg_factory) == []

    # Genuinely new consent at E2 succeeds.
    state_e2 = token_store.create_oauth_state(session_id="ignored", broker="UPSTOX")
    data_e2 = token_store.consume_oauth_state(state_e2)
    assert data_e2 is not None and data_e2["epoch"] == epoch_e2
    sid_new = token_store.prepare_broker_session("r9pg-e2-token")
    cb2 = _callback_writes(
        pg_factory, ids, sid_new, "r9pg-e2-token", consent_epoch_marker=epoch_e2
    )
    cb2.commit()
    cb2.close()
    assert len(_active_ids(pg_factory)) == 1


def test_pg9_warm_worker_cache_revoked_immediately(pg_factory):
    """PG9-E: worker B's warm broker cache is refused on the very
    next lookup after worker A's clear-all commits — no TTL."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    # Worker B caches the broker session (prepare ticket + publish).
    sid_b = _warm_cache(token_store, pg_factory, ids, "r9pg-old-access")
    assert token_store.get_token(sid_b) == "r9pg-old-access"

    # Worker A clear-all commits.
    token_store.clear_token(None)
    assert _active_ids(pg_factory) == []

    # Immediate next lookup in worker B: refused without any delay.
    assert token_store.get_token(sid_b) is None


def test_pg9_database_error_refuses_warm_cache(pg_factory, monkeypatch):
    """PG9-F: a durable-read failure refuses a warm broker cache."""
    import app.db as db_mod
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    sid_b = _warm_cache(token_store, pg_factory, ids, "r9pg-old-access")
    assert token_store.get_token(sid_b) == "r9pg-old-access"

    class _BoomBind:
        @staticmethod
        def connect(*a, **k):
            raise RuntimeError("boom-bind: connection refused")

    real_factory = db_mod.SessionLocal
    monkeypatch.setattr(db_mod, "SessionLocal", real_factory)
    _orig_kw = getattr(db_mod.SessionLocal, "kw", None)
    boom = type(real_factory)()
    boom.kw = {"bind": _BoomBind()}
    monkeypatch.setattr(db_mod, "SessionLocal", boom)
    try:
        assert token_store.get_token(sid_b) is None
    finally:
        monkeypatch.setattr(db_mod, "SessionLocal", real_factory)
        if _orig_kw is not None:
            db_mod.SessionLocal.kw = _orig_kw


def test_pg9_pending_intent_blocks_until_completed(pg_factory, monkeypatch):
    """PG9-G: a committed phase-1 intent blocks serving in a fresh
    process-state view until a confirmed retry completes it."""
    import importlib

    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    sid_b = _warm_cache(token_store, pg_factory, ids, "r9pg-old-access")

    # Phase 1 commits the durable intent; phase 2 is forced to fail.
    real_phase2 = token_store._clear_all_phase2

    def _failing_phase2():
        raise RuntimeError("phase2 boom (simulated)")

    monkeypatch.setattr(token_store, "_clear_all_phase2", _failing_phase2)
    token_store.clear_token(None)  # reports failure locally, intent durable

    # Fresh process state: reload the module and re-seed an unmarked
    # cache entry (unknown credentials default broker-protected).
    importlib.reload(token_store)
    with token_store._sessions_lock:
        token_store._sessions[sid_b] = {
            "access_token": "r9pg-old-access",
            "created_at": token_store.time.time(),
        }
    assert token_store.get_token(sid_b) is None
    assert token_store._has_durable_unconfirmed_clear(pg_factory()) is True

    # Confirmed retry completes every outstanding intent epoch.
    monkeypatch.setattr(token_store, "_clear_all_phase2", real_phase2)
    token_store.clear_token(None)
    assert _active_ids(pg_factory) == []
    db = pg_factory()
    try:
        assert token_store._pending_clear_epochs(db) == []
        assert token_store._has_durable_unconfirmed_clear(db) is False
    finally:
        db.close()


def test_pg9_lock_failure_fails_closed(pg_factory, monkeypatch):
    """PG9-I: if the advisory lock cannot be acquired, the callback
    transaction raises before any credential write and clear-all
    does not report success — no unlocked fallback."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)

    def _boom_lock(db):
        raise RuntimeError("advisory lock unavailable")

    monkeypatch.setattr(token_store, "_acquire_revocation_lock", _boom_lock)

    db = pg_factory()
    with pytest.raises(RuntimeError):
        token_store.lock_broker_authorization_anchor(db, "r9pg-x")
    db.rollback()
    db.close()

    # Clear-all phase 1 cannot commit its intent under a failed lock,
    # so the clear reports failure (no false success).
    token_store.clear_token(None)
    counts = token_store._lifecycle_counts()
    assert counts["clear_all_failed"] == 1
    # The seeded authorization is untouched (nothing claimed revoked).
    assert ids["authz_id"] in _active_ids(pg_factory)


def test_pg9_callback_clear_and_authz_update_no_deadlock(pg_factory):
    """PG9-J: callback persistence, clear-all, and a connection
    authorization update contend concurrently with a consistent
    lock order (stable lock FIRST) and complete without deadlock."""
    import app.services.token_store as token_store
    from app.services.broker_authorization import persist_connection_authorization

    ids = _seed(pg_factory)
    sid = token_store.prepare_broker_session("r9pg-j-token")
    cb_db = _callback_writes(pg_factory, ids, sid, "r9pg-j-token")

    outcome: dict[str, object] = {}
    both_done = threading.Event()
    finished = {"n": 0}
    finish_lock = threading.Lock()

    def _note(key, value):
        outcome[key] = value
        with finish_lock:
            finished["n"] += 1
            if finished["n"] == 2:
                both_done.set()

    def run_clear():
        try:
            token_store.clear_token(None)
            _note("clear", "ok")
        except Exception as exc:  # pragma: no cover
            _note("clear", repr(exc))

    def run_authz_update():
        db = pg_factory()
        try:
            token_store.lock_broker_authorization_anchor(db)
            persist_connection_authorization(
                db, connection_id=ids["conn_id"], broker="UPSTOX", access_token="r9pg-j2"
            )
            try:
                db.commit()
                _note("authz", "committed")
            except token_store.StaleBrokerAuthorization:
                db.rollback()
                _note("authz", "refused")
        except Exception as exc:  # pragma: no cover
            _note("authz", repr(exc))
        finally:
            db.close()

    t_clear = threading.Thread(target=run_clear, daemon=True)
    t_authz = threading.Thread(target=run_authz_update, daemon=True)
    t_clear.start()
    t_authz.start()
    try:
        # The callback tx holds the stable lock: both contenders wait
        # behind it (database-observed), in the documented order.
        waited = _wait_for_lock_wait(pg_factory, token_store._REVOCATION_LOCK_KEY)
        assert waited
        try:
            cb_db.commit()
            outcome["cb"] = "committed"
        except token_store.StaleBrokerAuthorization:
            cb_db.rollback()
            outcome["cb"] = "refused"
    finally:
        cb_db.close()
    assert both_done.wait(timeout=60), "deadlock: contenders never finished"
    t_clear.join(timeout=30)
    t_authz.join(timeout=30)
    assert not t_clear.is_alive() and not t_authz.is_alive()
    # The confirmed clear-all linearized last among the committing
    # transactions: whatever committed before it was revoked by it,
    # and whatever ran after it saw the new epoch and refused.
    assert outcome.get("clear") == "ok"
    assert _active_ids(pg_factory) == []
    assert token_store.get_token(sid) is None


# ---------------------------------------------------------------------------
# Round 9.1 — atomic snapshot (Finding A), strict evidence (Finding B),
# intent accounting (Finding C) on real PostgreSQL 16 transactions.
# ---------------------------------------------------------------------------


def _warm_manual(token_store, sid, value, kind=None):
    with token_store._sessions_lock:
        entry = {"access_token": value, "created_at": token_store.time.time()}
        if kind is not None:
            entry["kind"] = kind
        token_store._sessions[sid] = entry
        state = token_store._state_locked(sid)
        state.revoked = False


def _gate_engine(factory):
    db = factory()
    try:
        return db.get_bind()
    finally:
        db.close()


def _delete_broker_rows(factory):
    from app.identity import BrokerAuthorization, BrokerToken

    db = factory()
    try:
        db.query(BrokerAuthorization).delete(synchronize_session=False)
        db.query(BrokerToken).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_pg91_gate_is_one_snapshot_statement(pg_factory):
    """One statement decides; a revocation committed before that
    statement executes is seen whole (refuse).

    Old head: FAIL — multiple statements (count > 1).
    """
    import app.services.token_store as token_store
    from sqlalchemy import event

    ids = _seed(pg_factory)
    sid = ids["session_id"]
    _warm_manual(token_store, sid, "r9pg-old-access")

    engine = _gate_engine(pg_factory)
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

    event.listen(engine, "before_cursor_execute", _count)
    try:
        assert token_store.get_token(sid) == "r9pg-old-access"
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(statements) == 1, statements

    # Revocation commits from inside the gate statement's own
    # before-cursor hook: the snapshot must be entirely post-revocation.
    _warm_manual(token_store, sid, "r9pg-old-access")
    fired = {"done": False}

    def _revoke_first(conn, cursor, statement, parameters, context, executemany):
        if fired["done"] or "user_sessions" not in statement.lower():
            return
        fired["done"] = True
        token_store._clear_intent_phase1()
        assert token_store._clear_all_phase2() is True

    event.listen(engine, "before_cursor_execute", _revoke_first)
    try:
        result = token_store.get_token(sid)
    finally:
        event.remove(engine, "before_cursor_execute", _revoke_first)
    assert fired["done"] is True
    assert result is None
    assert _active_ids(pg_factory) == []


def test_pg91_snapshot_before_intent_commit_linearizes_before_clear(pg_factory):
    """Boundary: snapshot taken before the intent commit may serve.

    The intent commits from the after-cursor hook (server-side
    execution already snapshotted). Old head: FAIL — it combined the
    pre-clear legacy row with the post-intent pending state and
    refused inconsistently (and used many statements).
    """
    import app.services.token_store as token_store
    from sqlalchemy import event

    ids = _seed(pg_factory)
    sid = ids["session_id"]
    _warm_manual(token_store, sid, "r9pg-old-access")

    engine = _gate_engine(pg_factory)
    fired = {"done": False}

    def _intent_after(conn, cursor, statement, parameters, context, executemany):
        if fired["done"] or "user_sessions" not in statement.lower():
            return
        fired["done"] = True
        token_store._clear_intent_phase1()

    event.listen(engine, "after_cursor_execute", _intent_after)
    try:
        result = token_store.get_token(sid)
    finally:
        event.remove(engine, "after_cursor_execute", _intent_after)
    assert fired["done"] is True
    assert result == "r9pg-old-access"  # linearized before the intent

    # A lookup beginning now (after the intent commit) must refuse.
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) is None


def test_pg91_session_without_broker_evidence_refused_platform_ok(pg_factory):
    """Broker/unknown without positive durable evidence: refuse."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    _delete_broker_rows(pg_factory)
    sid = ids["session_id"]
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) is None

    _warm_manual(token_store, sid, "r9pg-platform", kind="platform")
    assert token_store.get_token(sid) == "r9pg-platform"


def test_pg91_phase2_false_leaves_exactly_one_pending_intent(
    pg_factory, monkeypatch
):
    """Phase-1 committed, phase-2 False: one pending intent, no
    duplicate, no completion; retry completes the exact epoch."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    db = pg_factory()
    try:
        baseline_pending = set(token_store._pending_clear_epochs(db))
    finally:
        db.close()
    real_phase2 = token_store._clear_all_phase2
    monkeypatch.setattr(token_store, "_clear_all_phase2", lambda *a, **k: False)
    token_store.clear_token(None)

    db = pg_factory()
    try:
        pending = set(token_store._pending_clear_epochs(db)) - baseline_pending
    finally:
        db.close()
    assert len(pending) == 1, pending
    epoch = next(iter(pending))

    _warm_manual(token_store, ids["session_id"], "r9pg-old-access")
    assert token_store.get_token(ids["session_id"]) is None

    monkeypatch.setattr(token_store, "_clear_all_phase2", real_phase2)
    token_store.clear_token(None)
    db = pg_factory()
    try:
        assert epoch not in token_store._pending_clear_epochs(db)
    finally:
        db.close()
    assert _active_ids(pg_factory) == []


def test_pg91_single_session_clear_preserves_authorization(pg_factory):
    """Single-session logout nulls only the legacy row; the
    connection authorization stays active (round-7 contract)."""
    import app.services.token_store as token_store
    from app.identity import BrokerAuthorization

    ids = _seed(pg_factory)
    token_store.clear_token(ids["session_id"])
    db = pg_factory()
    try:
        row = (
            db.query(BrokerAuthorization)
            .filter(BrokerAuthorization.id == ids["authz_id"])
            .one()
        )
        assert row.status == "active"
        assert row.access_token_encrypted
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Round 9.2 — legacy expiry and malformed intent epochs on PostgreSQL 16
# ---------------------------------------------------------------------------


def _pg_set_legacy_expiry(factory, session_id, expiry):
    from app.identity import BrokerToken, hash_session_id

    db = factory()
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


def _pg_delete_authz(factory):
    from app.identity import BrokerAuthorization

    db = factory()
    try:
        db.query(BrokerAuthorization).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _pg_insert_event_raw(factory, event_type, raw_metadata):
    from datetime import datetime, timezone
    from uuid import uuid4

    from sqlalchemy import text

    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO security_events "
                "(id, user_id, event_type, occurred_at, metadata_json) "
                "VALUES (:id, :uid, :etype, :occ, :meta)"
            ),
            {
                "id": str(uuid4()),
                "uid": "r92pg-user",
                "etype": event_type,
                "occ": datetime.now(timezone.utc).replace(tzinfo=None),
                "meta": raw_metadata,
            },
        )
        db.commit()
    finally:
        db.close()


def _pg_clear_events(factory):
    from app.identity import SecurityEvent

    db = factory()
    try:
        db.query(SecurityEvent).filter(
            SecurityEvent.event_type.in_(
                ("broker_clear_all_intent", "broker_clear_all_completed")
            )
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()



def _pg92_reset_global_flags(token_store):
    token_store._clear_all_failed = False
    token_store._clear_all_active = 0


def test_pg92_legacy_expiry_enforced_on_postgres(pg_factory):
    """PG16: valid legacy expiry serves; expired/boundary refusal;
    NULL keeps established semantics; warm cache re-checked."""
    import app.services.token_store as token_store
    from datetime import datetime, timedelta, timezone

    ids = _seed(pg_factory)
    _pg_delete_authz(pg_factory)
    sid = ids["session_id"]
    now = datetime.now(timezone.utc)

    _pg_set_legacy_expiry(pg_factory, sid, now + timedelta(hours=1))
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) == "r9pg-old-access"

    _pg_set_legacy_expiry(pg_factory, sid, now - timedelta(hours=1))
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) is None

    _pg_set_legacy_expiry(pg_factory, sid, now - timedelta(seconds=1))
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) is None

    _pg_set_legacy_expiry(pg_factory, sid, None)
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) == "r9pg-old-access"


def test_pg92_expired_legacy_with_valid_authorization_serves(pg_factory):
    """PG16: expired legacy row falls through to a valid authorization."""
    import app.services.token_store as token_store
    from datetime import datetime, timedelta, timezone

    ids = _seed(pg_factory)
    sid = ids["session_id"]
    _pg_set_legacy_expiry(
        pg_factory, sid, datetime.now(timezone.utc) - timedelta(hours=1)
    )
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) == "r9pg-old-access"


def test_pg92_malformed_intent_epochs_stay_pending_on_postgres(pg_factory):
    """PG16: malformed/missing intent epochs refuse; no SQL error."""
    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    sid = ids["session_id"]
    cases = [
        "{}",
        '{"epoch": ""}',
        '{"epoch": "   "}',
        '{"epoch": 123}',
        '{"epoch": true}',
        '{"epoch": ["e1"]}',
        "{not valid json",
        "[1, 2, 3]",
        '"hello"',
        "",
    ]
    for raw in cases:
        _pg_clear_events(pg_factory)
        _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", raw)
        _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": ""}')
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) is None, repr(raw)
        db = pg_factory()
        try:
            assert token_store._has_durable_unconfirmed_clear(db) is True, repr(raw)
        finally:
            db.close()


def test_pg92_invalid_and_mismatched_completion_never_resolves(pg_factory):
    """PG16: only an exact valid completion resolves its intent."""
    import app.services.token_store as token_store

    _pg_clear_events(pg_factory)
    ids = _seed(pg_factory)
    sid = ids["session_id"]
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "r92pg-valid"}')
    for raw in ("", "{}", '{"epoch": ""}', '{"epoch": 42}', "{bad json", '{"epoch": "other"}'):
        db = pg_factory()
        try:
            from app.identity import SecurityEvent

            db.query(SecurityEvent).filter(
                SecurityEvent.event_type == "broker_clear_all_completed"
            ).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", raw)
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) is None, repr(raw)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": "r92pg-valid"}')
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) == "r9pg-old-access"


def test_pg92_mixed_multiple_intents_and_one_statement(pg_factory):
    """PG16: resolved + malformed together refuse; gate stays 1 statement."""
    import app.services.token_store as token_store
    from sqlalchemy import event

    _pg_clear_events(pg_factory)
    ids = _seed(pg_factory)
    sid = ids["session_id"]
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "r92pg-ok"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": "r92pg-ok"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", "{malformed")
    engine = _gate_engine(pg_factory)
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

    event.listen(engine, "before_cursor_execute", _count)
    try:
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) is None
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(statements) == 1, statements


# ---------------------------------------------------------------------------
# Round 9.3 — malformed-intent callback guard, exact expiry boundary (PG16)
# ---------------------------------------------------------------------------


def _pg93_reset(token_store):
    token_store._clear_all_failed = False
    token_store._clear_all_active = 0


R93_PG_MALFORMED_INTENTS = [
    "{}",
    '{"epoch": ""}',
    '{"epoch": "   "}',
    '{"epoch": 123}',
    '{"epoch": true}',
    '{"epoch": ["e1"]}',
    '{"epoch": {"k": 1}}',
    "{not valid json",
    "[1, 2, 3]",
    '"hello"',
    "",
    "null",
]


def test_pg93_malformed_intent_blocks_callback_commit_on_postgres(pg_factory):
    """PG16 R93 (Finding A): every malformed/unresolvable intent form
    blocks the callback commit guard in an INDEPENDENT session, exactly
    as it blocks warm-cache serving. A valid intent with only a
    mismatched (or invalid) completion and a resolved pair mixed with
    one malformed intent both block. An exact valid pair allows."""
    import app.services.token_store as token_store
    _pg93_reset(token_store)
    _pg_clear_events(pg_factory)
    ids = _seed(pg_factory)

    def attempt():
        new_sid = token_store.prepare_broker_session("r93pg-new-token")
        db = _callback_writes(pg_factory, ids, new_sid, "r93pg-new-token")
        try:
            db.commit()
        except token_store.StaleBrokerAuthorization:
            db.rollback()
            return False
        finally:
            db.close()
        return True

    # Each malformed intent independently blocks.
    for raw in R93_PG_MALFORMED_INTENTS:
        _pg_clear_events(pg_factory)
        _pg93_reset(token_store)
        _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", raw)
        assert attempt() is False, repr(raw)

    # Invalid==invalid must never resolve: empty completion stays blocked.
    _pg_clear_events(pg_factory)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": ""}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": ""}')
    assert attempt() is False

    # Valid intent + mismatched completion stays blocked.
    _pg_clear_events(pg_factory)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "r93pg-e1"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": "r93pg-other"}')
    assert attempt() is False

    # Resolved pair + one malformed intent still blocks.
    _pg_clear_events(pg_factory)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "r93pg-ok"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": "r93pg-ok"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": 42}')
    assert attempt() is False

    # Exact valid pair alone allows the commit.
    _pg_clear_events(pg_factory)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "r93pg-ok2"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_completed", '{"epoch": "r93pg-ok2"}')
    assert attempt() is True

    _pg_clear_events(pg_factory)


def test_pg93_malformed_callback_waits_on_stable_lock_then_refused(pg_factory):
    """PG16 R93: with a malformed intent pending, a callback on an
    independent session takes the stable advisory lock (database-
    observed via pg_locks on a monitor connection) and its commit is
    then refused fail-closed -- the guard fires under the lock, not
    before it, so the lock protocol is preserved."""
    import app.services.token_store as token_store

    _pg93_reset(token_store)
    _pg_clear_events(pg_factory)
    ids = _seed(pg_factory)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "   "}')

    # Park the stable advisory lock in a second transaction; the
    # callback must be observed waiting in pg_locks, then, once the
    # lock frees, its commit must be refused by the guard.
    lock_db = pg_factory()
    from sqlalchemy import text as _text

    lock_db.execute(
        _text("SELECT pg_advisory_xact_lock(:k)"),
        {"k": token_store._REVOCATION_LOCK_KEY},
    )
    done = threading.Event()
    outcome: dict[str, object] = {}

    def run_callback():
        try:
            new_sid = token_store.prepare_broker_session("r93pg-locked-token")
            db = _callback_writes(pg_factory, ids, new_sid, "r93pg-locked-token")
            try:
                db.commit()
                outcome["cb"] = "committed"
            except token_store.StaleBrokerAuthorization:
                db.rollback()
                outcome["cb"] = "refused"
            finally:
                db.close()
        except Exception as exc:  # pragma: no cover
            outcome["cb"] = repr(exc)
        finally:
            done.set()

    t = threading.Thread(target=run_callback, daemon=True)
    t.start()
    try:
        waited = _wait_for_lock_wait(pg_factory, token_store._REVOCATION_LOCK_KEY)
        assert waited, "callback never waited on the stable advisory lock"
        lock_db.rollback()
    finally:
        lock_db.close()
    assert done.wait(timeout=30)
    t.join(timeout=30)
    assert not t.is_alive()
    assert outcome.get("cb") == "refused", outcome
    _pg_clear_events(pg_factory)


def test_pg93_exact_expiry_boundary_on_postgres(pg_factory, monkeypatch):
    """PG16 R93 (Finding B): deterministic fixed validation instant.
    Strictly future usable; exactly equal expired; past expired; NULL
    usable (established loader semantics); expired legacy still
    authorizes via a separate valid BrokerAuthorization; every warm
    lookup rechecks."""
    import app.services.token_store as token_store
    from datetime import datetime, timedelta, timezone

    import datetime as _dtmod

    _pg93_reset(token_store)
    _pg_clear_events(pg_factory)
    ids = _seed(pg_factory)
    sid = ids["session_id"]
    fixed = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    _real = _dtmod.datetime

    class _FixedDatetime(_real):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    # UserSession seeded with 24h TTL would be expired under the 2030
    # clock; extend it so only the BrokerToken expiry decides.
    from app.identity import UserSession, hash_session_id

    db = pg_factory()
    try:
        row = (
            db.query(UserSession)
            .filter(UserSession.session_hash == hash_session_id(sid))
            .one()
        )
        row.expires_at = fixed + timedelta(days=30)
        db.commit()
    finally:
        db.close()

    _pg_delete_authz(pg_factory)
    monkeypatch.setattr(_dtmod, "datetime", _FixedDatetime, raising=False)
    try:
        _pg_set_legacy_expiry(pg_factory, sid, fixed + timedelta(seconds=1))
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) == "r9pg-old-access"

        _pg_set_legacy_expiry(pg_factory, sid, fixed)
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) is None

        _pg_set_legacy_expiry(pg_factory, sid, fixed - timedelta(seconds=1))
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) is None

        _pg_set_legacy_expiry(pg_factory, sid, None)
        _warm_manual(token_store, sid, "r9pg-old-access")
        assert token_store.get_token(sid) == "r9pg-old-access"

        # Aware IST equal instant: the ORM stores it on the naive PG
        # timestamp column. PG keeps the wall text 17:30, so a raw
        # 17:30 > 12:00 comparison would PERMIT an expired token --
        # exactly the permissive timezone mismatch Finding B forbids.
        #(_pg_set_legacy_expiry binds the aware value via SQLAlchemy,
        #  which renders it for the naive column.)
        _pg_set_legacy_expiry(
            pg_factory, sid, fixed.astimezone(timezone(timedelta(hours=5, minutes=30)))
        )
        _warm_manual(token_store, sid, "r9pg-old-access")
        if token_store.get_token(sid) is not None:
            # Inspect what PG actually stored before asserting.
            from sqlalchemy import text as _text

            db = pg_factory()
            try:
                stored = db.execute(
                    _text(
                        "SELECT broker_token_expires_at::text, "
                        "broker_token_expires_at > TIMESTAMP '2030-01-01 12:00:00' "
                        "FROM broker_tokens WHERE session_hash = :h"
                    ),
                    {"h": hash_session_id(sid)},
                ).one()
            finally:
                db.close()
            raise AssertionError(f"IST-equal instant served; stored={stored!r}")
    finally:
        pass

    # Expired legacy row + separate valid authorization still serves
    # (authoritative authorization independently authorizes).
    monkeypatch.setattr(_dtmod, "datetime", _real, raising=False)
    _pg_set_legacy_expiry(pg_factory, sid, _real.now(timezone.utc) - timedelta(hours=1))
    from app.services.broker_authorization import persist_connection_authorization

    db = pg_factory()
    try:
        persist_connection_authorization(
            db, connection_id=ids["conn_id"], broker="UPSTOX", access_token="r9pg-old-access"
        )
        db.commit()
    finally:
        db.close()
    _warm_manual(token_store, sid, "r9pg-old-access")
    assert token_store.get_token(sid) == "r9pg-old-access"
    _pg_clear_events(pg_factory)

# ---------------------------------------------------------------------------
# Round 9.4 — safe diagnostics on PostgreSQL 16
# ---------------------------------------------------------------------------

_R94_PG_SECRET = "r94pg-must-never-appear-in-logs"


def test_pg94_malformed_intent_safe_diag_and_guard_chains(pg_factory, monkeypatch, caplog):
    """PG16: malformed intent logs one safe record and blocks; a real
    DB-layer read failure logs error_type only and chains the cause.

    Old head: no diagnostic records and no __cause__.
    """
    import logging
    from sqlalchemy import event as sa_event

    import app.services.token_store as token_store

    ids = _seed(pg_factory)
    # Malformed intent blocks the callback commit and logs safely.
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", "{malformed")
    token_store._malformed_intent_last_logged_at = None
    token_store._malformed_intent_diag_count = 0
    new_sid = token_store.prepare_broker_session("r94pg-token")
    db = _callback_writes(pg_factory, ids, new_sid, "r94pg-token")
    with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
        with pytest.raises(token_store.StaleBrokerAuthorization):
            db.commit()
    db.rollback()
    db.close()
    records = [r for r in caplog.records if r.getMessage().startswith("broker clear intent malformed")]
    assert len(records) == 1
    assert token_store._malformed_intent_diag_count == 1
    blob = records[0].getMessage() + str(records[0].__dict__)
    assert _R94_PG_SECRET not in blob and "{malformed" not in blob

    # Clear the malformed row (test-only cleanup helper deletes events
    # for THIS disposable database; production is append-only).
    _pg_clear_events(pg_factory)

    # Real DB-layer failure inside the guard: refuse, log class name
    # only, chain the cause, leak nothing.
    caplog.clear()
    new_sid2 = token_store.prepare_broker_session("r94pg-token-2")
    db2 = _callback_writes(pg_factory, ids, new_sid2, "r94pg-token-2")
    engine = pg_factory().get_bind()

    def _fail(conn, cursor, statement, parameters, context, executemany):
        if "security_events" in statement:
            raise RuntimeError(_R94_PG_SECRET)

    sa_event.listen(engine, "before_cursor_execute", _fail)
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            with pytest.raises(token_store.StaleBrokerAuthorization) as ei:
                db2.commit()
    finally:
        sa_event.remove(engine, "before_cursor_execute", _fail)
    assert ei.value.__cause__ is not None
    assert type(ei.value.__cause__).__name__ == "RuntimeError"
    grecs = [r for r in caplog.records if r.getMessage().startswith("broker authorization guard read failed")]
    assert len(grecs) >= 1
    gblob = " ".join(r.getMessage() + str(r.__dict__) for r in grecs)
    assert "guard_read_failed" in gblob and "RuntimeError" in gblob
    assert _R94_PG_SECRET not in gblob
    db2.rollback()
    db2.close()


def test_pg945_mixed_valid_pending_and_malformed_emits_diag(pg_factory, caplog):
    """PG16: valid pending intent + malformed intent -> diagnostic emitted.

    The database may return either row first (no ORDER BY in the raw
    query); the diagnostic must appear regardless of physical order.
    Old head: FAIL when the valid pending row came first (early return).
    Callback stays refused (fail closed); no secret/raw epoch in the log.
    """
    import logging

    import app.services.token_store as token_store

    _seed(pg_factory)
    _pg_clear_events(pg_factory)
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", '{"epoch": "r945pg-pending"}')
    _pg_insert_event_raw(pg_factory, "broker_clear_all_intent", "{malformed-r945pg")
    token_store._malformed_intent_last_logged_at = None
    token_store._malformed_intent_diag_count = 0
    db = pg_factory()
    try:
        with caplog.at_level(logging.WARNING, logger="app.services.token_store"):
            assert token_store._has_any_unresolved_intent(db) is True
    finally:
        db.close()
    assert token_store._malformed_intent_diag_count == 1
    records = [r for r in caplog.records if r.getMessage().startswith("broker clear intent malformed")]
    assert len(records) == 1
    assert "malformed_invalid_epoch" in records[0].getMessage()
    blob = records[0].getMessage() + str(records[0].__dict__)
    assert "r945pg-pending" not in blob and "{malformed-r945pg" not in blob
    _pg_clear_events(pg_factory)
