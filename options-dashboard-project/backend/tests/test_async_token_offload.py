"""Finding E regression: cold token decryption off the asyncio event loop.

Drives the REAL async token lookup path:

  * warm in-memory cache hit -> inline, no worker thread;
  * expired in-memory cache entry -> inline eviction, no DB fallback;
  * cold cache miss -> COMPLETE durable-session + decrypt + cache-populate
    slow path offloaded via asyncio.to_thread (worker thread owns and closes
    its own SessionLocal; the event loop keeps ticking while the worker is
    gated);
  * fail-closed on decrypt/config/revoked/expired/platform-only/unknown;
  * per-session ownership isolation on cold lookups;
  * async route helpers (chains.require_token_async,
    live_gex._require_token_async) and the GEX capture credential resolver
    use the offloaded path.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.identity import (
    BrokerToken,
    UserSession,
    create_session_record,
    hash_session_id,
    revoke_session,
)
from app.services import token_store

from tests._auth_callback_harness import (  # noqa: F401  (fixtures)
    USER_A_KEY,
    USER_A_SECRET,
    TestSession,
    auth_db,
    db,
    engine,
    make_user,
    no_cli_token_cache,
    store_user_credentials,
    tmp_db_path,
)


BROKER_TOKEN = "broker-access-token-OFFLOAD-SECRET"


def _make_bound_session(db, suffix, token=BROKER_TOKEN):
    """Create a durable broker session (encrypted BrokerToken + UserSession)."""
    user = make_user(db, f"offload-{suffix}")
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    sid = token_store.set_token(token, persist_to_db=True)
    create_session_record(db, user.id, sid)
    db.commit()
    return user, sid, token


def _go_cold(sid):
    """Simulate a server restart / eviction: durable DB row only."""
    token_store._sessions.pop(sid, None)  # pylint: disable=protected-access
    assert sid not in token_store._sessions


def _events(caplog, logger_name="app.services.token_store"):
    return [
        getattr(r, "event", None)
        for r in caplog.records
        if r.name == logger_name and getattr(r, "event", None) is not None
    ]


def _record_for_event(caplog, event):
    matches = [
        r
        for r in caplog.records
        if r.name == "app.services.token_store" and getattr(r, "event", None) == event
    ]
    assert len(matches) == 1, f"expected exactly one {event} record, got {matches!r}"
    return matches[0]


# ---------------------------------------------------------------------------
# Inline fast paths (no worker thread)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_warm_cache_hit_runs_inline_without_worker_thread(monkeypatch):
    sid = token_store.set_token("warm-token", persist_to_db=False)

    def _no_worker(*_args, **_kwargs):
        raise AssertionError("warm cache hit must not spawn a worker thread")

    monkeypatch.setattr(asyncio, "to_thread", _no_worker)
    assert await token_store.get_token_async(sid) == "warm-token"


@pytest.mark.asyncio
async def test_expired_cache_entry_is_evicted_inline_without_db_fallback(
    monkeypatch, caplog
):
    sid = token_store.set_token("stale-token", persist_to_db=False)
    token_store._sessions[sid]["created_at"] -= (  # pylint: disable=protected-access
        token_store._SESSION_TTL_SECONDS + 60
    )

    def _no_worker(*_args, **_kwargs):
        raise AssertionError("expired cache entry must not touch DB/worker")

    monkeypatch.setattr(asyncio, "to_thread", _no_worker)
    with caplog.at_level(logging.INFO, logger="app.services.token_store"):
        assert await token_store.get_token_async(sid) is None
    assert sid not in token_store._sessions
    assert "auth.session.expired" in _events(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("sid", [None, ""])
async def test_empty_session_id_returns_none_inline_without_worker(sid, monkeypatch):
    def _no_worker(*_args, **_kwargs):
        raise AssertionError("empty session id must not spawn a worker thread")

    monkeypatch.setattr(asyncio, "to_thread", _no_worker)
    assert await token_store.get_token_async(sid) is None


# ---------------------------------------------------------------------------
# Cold cache miss: offloaded, worker-owned DB session, decrypt in worker
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_miss_offloads_real_db_lookup_and_decryption_to_worker(
    db, auth_db, monkeypatch
):
    _user, sid, token = _make_bound_session(db, "cold-real")
    _go_cold(sid)

    loop_thread = threading.get_ident()
    seen = {}
    real_load = token_store._load_token_from_db

    def _spy_load(session_id):
        seen["ident"] = threading.get_ident()
        seen["session_id"] = session_id
        return real_load(session_id)

    monkeypatch.setattr(token_store, "_load_token_from_db", _spy_load)

    assert await token_store.get_token_async(sid) == token
    assert seen["session_id"] == sid
    # Durable-session check + DB read + Fernet/PBKDF2 decryption all ran in
    # the worker thread, never on the event-loop thread.
    assert seen["ident"] != loop_thread
    # Cache is populated by the worker; the next lookup is a pure inline hit.
    assert token_store._sessions[sid]["access_token"] == token

    calls = {"load": 0}

    def _counting_load(session_id):
        calls["load"] += 1
        return real_load(session_id)

    def _no_worker(*_args, **_kwargs):
        raise AssertionError("warm cache hit must not spawn a worker thread")

    monkeypatch.setattr(token_store, "_load_token_from_db", _counting_load)
    monkeypatch.setattr(asyncio, "to_thread", _no_worker)
    assert await token_store.get_token_async(sid) == token
    assert calls["load"] == 0


@pytest.mark.asyncio
async def test_worker_thread_owns_and_closes_its_own_db_session(
    db, auth_db, engine, monkeypatch
):
    _user, sid, token = _make_bound_session(db, "session-owner")
    _go_cold(sid)
    loop_thread = threading.get_ident()

    db_module = sys.modules["app.db"]
    real_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sessions = []

    def _recording_factory():
        created_on = threading.get_ident()
        sess = real_factory()
        record = {"created": created_on, "closed": None}
        sessions.append(record)
        original_close = sess.close

        def _close():
            record["closed"] = threading.get_ident()
            return original_close()

        sess.close = _close
        return sess

    monkeypatch.setattr(db_module, "SessionLocal", _recording_factory)

    assert await token_store.get_token_async(sid) == token
    assert len(sessions) == 1
    record = sessions[0]
    assert record["created"] != loop_thread, "DB session opened on the event loop"
    assert record["closed"] == record["created"], (
        "DB session must be closed on the same worker thread that opened it"
    )


@pytest.mark.asyncio
async def test_event_loop_stays_responsive_while_cold_lookup_is_gated(monkeypatch):
    sid = "gated-" + uuid4().hex
    loop_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    worker = {}

    def _gated_load(session_id):
        worker["ident"] = threading.get_ident()
        worker["sid"] = session_id
        entered.set()
        assert release.wait(10), "gate was never released"
        return "decrypted-in-worker"

    monkeypatch.setattr(token_store, "_load_token_from_db", _gated_load)

    task = asyncio.create_task(token_store.get_token_async(sid))
    # Wait until the worker thread is inside the (blocked) cold lookup.
    assert await asyncio.to_thread(entered.wait, 5)

    # The event loop must keep running callbacks while the worker is gated.
    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0)
        ticks += 1
    assert ticks == 5
    assert not task.done(), "lookup should still be blocked in the worker"
    assert worker["ident"] != loop_thread
    assert worker["sid"] == sid

    release.set()
    assert await asyncio.wait_for(task, 5) == "decrypted-in-worker"
    assert token_store._sessions[sid]["access_token"] == "decrypted-in-worker"


@pytest.mark.asyncio
async def test_concurrent_cold_lookups_for_same_session_both_succeed(
    db, auth_db, monkeypatch
):
    _user, sid, token = _make_bound_session(db, "concurrent")
    _go_cold(sid)

    real_load = token_store._load_token_from_db
    worker_threads = []

    def _spy_load(session_id):
        worker_threads.append(threading.get_ident())
        return real_load(session_id)

    monkeypatch.setattr(token_store, "_load_token_from_db", _spy_load)
    first, second = await asyncio.gather(
        token_store.get_token_async(sid),
        token_store.get_token_async(sid),
    )
    assert first == second == token
    assert worker_threads and all(t != threading.get_ident() for t in worker_threads)
    assert token_store._sessions[sid]["access_token"] == token


# ---------------------------------------------------------------------------
# Fail closed: corrupt ciphertext, misconfiguration, revoked, expired, platform
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_stored_ciphertext_fails_closed_without_caching(
    db, auth_db, caplog
):
    _user, sid, _token = _make_bound_session(db, "corrupt")
    db.query(BrokerToken).filter(
        BrokerToken.session_hash == hash_session_id(sid)
    ).update({"broker_token_encrypted": "not-a-valid-ciphertext"})
    db.commit()
    _go_cold(sid)

    with caplog.at_level(logging.DEBUG):
        assert await token_store.get_token_async(sid) is None
    assert sid not in token_store._sessions
    record = _record_for_event(caplog, "auth.token.decrypt_invalid")
    # Only the safe session prefix is logged; full sid / ciphertext are not.
    assert record.session_prefix == sid[:8]
    assert sid not in caplog.text
    assert "not-a-valid-ciphertext" not in caplog.text


@pytest.mark.asyncio
async def test_missing_encryption_key_fails_closed_without_caching(
    db, auth_db, monkeypatch, caplog
):
    _user, sid, _token = _make_bound_session(db, "config-error")
    _go_cold(sid)

    crypto_module = sys.modules["app.crypto"]

    def _broken_get_fernet():
        raise ValueError("TOKEN_ENCRYPTION_KEY is missing or invalid")

    monkeypatch.setattr(crypto_module, "get_fernet", _broken_get_fernet)
    with caplog.at_level(logging.DEBUG):
        assert await token_store.get_token_async(sid) is None
    assert sid not in token_store._sessions
    record = _record_for_event(caplog, "auth.token.decrypt_config_error")
    assert record.session_prefix == sid[:8]
    assert sid not in caplog.text


@pytest.mark.asyncio
async def test_revoked_session_fails_closed_on_cold_lookup(db, auth_db):
    _user, sid, _token = _make_bound_session(db, "revoked")
    revoke_session(db, sid)
    db.commit()
    _go_cold(sid)
    assert await token_store.get_token_async(sid) is None
    assert sid not in token_store._sessions


@pytest.mark.asyncio
async def test_expired_durable_session_fails_closed_on_cold_lookup(db, auth_db):
    _user, sid, _token = _make_bound_session(db, "expired")
    record = (
        db.query(UserSession)
        .filter(UserSession.session_hash == hash_session_id(sid))
        .one()
    )
    record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()
    _go_cold(sid)
    assert await token_store.get_token_async(sid) is None
    assert sid not in token_store._sessions


@pytest.mark.asyncio
async def test_platform_only_session_returns_none_and_is_not_cached(db, auth_db):
    user = make_user(db, "platform-only")
    sid = token_store.set_token("google:identity-marker", persist_to_db=False)
    create_session_record(db, user.id, sid)
    db.commit()
    _go_cold(sid)

    assert await token_store.get_token_async(sid) is None
    assert sid not in token_store._sessions


@pytest.mark.asyncio
async def test_unknown_session_returns_none(db, auth_db):
    assert await token_store.get_token_async("never-issued-" + uuid4().hex) is None


# ---------------------------------------------------------------------------
# Ownership isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cold_lookups_preserve_per_session_ownership(db, auth_db):
    _user_a, sid_a, token_a = _make_bound_session(db, "owner-a", token="token-A-SECRET")
    _user_b, sid_b, token_b = _make_bound_session(db, "owner-b", token="token-B-SECRET")
    _go_cold(sid_a)
    _go_cold(sid_b)

    got_a, got_b = await asyncio.gather(
        token_store.get_token_async(sid_a),
        token_store.get_token_async(sid_b),
    )
    assert got_a == token_a
    assert got_b == token_b
    assert got_a != got_b
    assert token_store._sessions[sid_a]["access_token"] == token_a
    assert token_store._sessions[sid_b]["access_token"] == token_b


# ---------------------------------------------------------------------------
# Async route helpers use the offloaded lookup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chains_require_token_async_offloads_cold_decryption(
    db, auth_db, monkeypatch
):
    from app.routers import chains

    _user, sid, token = _make_bound_session(db, "chains-helper")
    _go_cold(sid)
    loop_thread = threading.get_ident()
    seen = {}
    real_load = token_store._load_token_from_db

    def _spy_load(session_id):
        seen["ident"] = threading.get_ident()
        return real_load(session_id)

    monkeypatch.setattr(token_store, "_load_token_from_db", _spy_load)
    assert await chains.require_token_async(sid) == token
    assert seen["ident"] != loop_thread


@pytest.mark.asyncio
async def test_chains_require_token_async_rejects_invalid_and_platform_sessions(
    db, auth_db, monkeypatch
):
    from app.routers import chains

    # Invalid/unknown session -> 401
    with pytest.raises(HTTPException) as exc_401:
        await chains.require_token_async("unknown-" + uuid4().hex)
    assert exc_401.value.status_code == 401

    # Platform-only session (durable session, no broker token) -> 403
    user = make_user(db, "chains-platform")
    sid = token_store.set_token("email:marker", persist_to_db=False)
    create_session_record(db, user.id, sid)
    db.commit()
    _go_cold(sid)

    loop_thread = threading.get_ident()
    seen = {}
    real_has = token_store.has_platform_session

    def _spy_has(session_id):
        seen["ident"] = threading.get_ident()
        return real_has(session_id)

    monkeypatch.setattr(token_store, "has_platform_session", _spy_has)
    with pytest.raises(HTTPException) as exc_403:
        await chains.require_token_async(sid)
    assert exc_403.value.status_code == 403
    assert seen["ident"] != loop_thread

    # Legacy sync helper keeps the same policy for sync callers/tests.
    with pytest.raises(HTTPException) as sync_403:
        chains.require_token(sid)
    assert sync_403.value.status_code == 403


@pytest.mark.asyncio
async def test_live_gex_require_token_async_offloads_and_matches_policy(
    db, auth_db, monkeypatch
):
    from app.routers import live_gex

    _user, sid, token = _make_bound_session(db, "live-gex-helper")
    _go_cold(sid)
    loop_thread = threading.get_ident()
    seen = {}
    real_load = token_store._load_token_from_db

    def _spy_load(session_id):
        seen["ident"] = threading.get_ident()
        return real_load(session_id)

    monkeypatch.setattr(token_store, "_load_token_from_db", _spy_load)
    assert await live_gex._require_token_async(sid) == token
    assert seen["ident"] != loop_thread

    with pytest.raises(HTTPException) as exc_401:
        await live_gex._require_token_async("unknown-" + uuid4().hex)
    assert exc_401.value.status_code == 401

    user = make_user(db, "live-gex-platform")
    psid = token_store.set_token("google:marker", persist_to_db=False)
    create_session_record(db, user.id, psid)
    db.commit()
    _go_cold(psid)
    with pytest.raises(HTTPException) as exc_403:
        await live_gex._require_token_async(psid)
    assert exc_403.value.status_code == 403


# ---------------------------------------------------------------------------
# GEX capture loop credential resolution (main.py) is offloaded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gex_credentials_async_prefers_analytics_token_in_worker_thread(
    monkeypatch,
):
    import app.main as main_mod

    loop_thread = threading.get_ident()
    calls = []

    def _find_conn(user_id):
        calls.append(("find_conn", threading.get_ident(), user_id))
        return "conn-analytics"

    def _analytics(user_id, *, connection_id):
        calls.append(("analytics", threading.get_ident(), connection_id))
        return "analytics-token"

    def _oauth(user_id):  # pragma: no cover - must not be called
        calls.append(("oauth", threading.get_ident(), user_id))
        return ("oauth-token", "conn-oauth")

    monkeypatch.setattr(main_mod, "_find_default_connection_id", _find_conn)
    monkeypatch.setattr(main_mod, "_get_analytics_token_for_gex", _analytics)
    monkeypatch.setattr(main_mod, "_get_oauth_token_for_gex", _oauth)

    result = await main_mod._resolve_gex_credentials_async("user-1")
    assert result == ("conn-analytics", "analytics-token", "analytics_token")
    assert [c[0] for c in calls] == ["find_conn", "analytics"]
    assert all(c[1] != loop_thread for c in calls)


@pytest.mark.asyncio
async def test_gex_credentials_async_falls_back_to_oauth_in_worker_thread(
    monkeypatch,
):
    import app.main as main_mod

    loop_thread = threading.get_ident()
    calls = []

    def _find_conn(user_id):
        calls.append(("find_conn", threading.get_ident()))
        return None

    def _analytics(user_id, *, connection_id):  # pragma: no cover - not called
        calls.append(("analytics", threading.get_ident()))
        return "must-not-be-used"

    def _oauth(user_id):
        calls.append(("oauth", threading.get_ident(), user_id))
        return ("oauth-token", "conn-oauth")

    monkeypatch.setattr(main_mod, "_find_default_connection_id", _find_conn)
    monkeypatch.setattr(main_mod, "_get_analytics_token_for_gex", _analytics)
    monkeypatch.setattr(main_mod, "_get_oauth_token_for_gex", _oauth)

    result = await main_mod._resolve_gex_credentials_async("user-1")
    assert result == ("conn-oauth", "oauth-token", "broker_oauth")
    assert [c[0] for c in calls] == ["find_conn", "oauth"]
    assert calls[1][2] == "user-1"
    assert all(c[1] != loop_thread for c in calls)


@pytest.mark.asyncio
async def test_gex_credentials_async_without_user_skips_all_lookups(monkeypatch):
    import app.main as main_mod

    def _forbidden(*_args, **_kwargs):  # pragma: no cover - must not be called
        raise AssertionError("no lookup may run without a GEX user id")

    monkeypatch.setattr(main_mod, "_find_default_connection_id", _forbidden)
    monkeypatch.setattr(main_mod, "_get_analytics_token_for_gex", _forbidden)
    monkeypatch.setattr(main_mod, "_get_oauth_token_for_gex", _forbidden)

    result = await main_mod._resolve_gex_credentials_async(None)
    assert result == (None, None, "broker_oauth")
