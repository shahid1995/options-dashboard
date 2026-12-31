"""Cancellation & worker-settlement tests for GET /auth/callback (PR #233).

The real ``app.routers.auth.callback`` coroutine is awaited directly so that
asyncio task cancellation can be injected deterministically. Persistence and
cleanup run on real worker threads against a real file-backed SQLite
database; thread gates (threading.Event) provide deterministic handshakes
with the event loop instead of sleeps. Persisted state is asserted through a
new database session after each scenario.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from sqlalchemy.exc import SQLAlchemyError

import app.routers.auth as auth_mod
from app.identity import BrokerConnection, BrokerToken, User, UserSession, hash_session_id
from app.services import token_store

from tests._auth_callback_harness import (  # noqa: F401  (fixtures)
    ACCESS_TOKEN_LOG_SENTINEL,
    ACCESS_TOKEN_NEW,
    CIPHERTEXT_LOG_SENTINEL,
    OLD_SESSION_TOKEN,
    USER_API_KEY_LOG_SENTINEL,
    USER_API_SECRET_LOG_SENTINEL,
    USER_A_KEY,
    USER_A_SECRET,
    FakeAdapter,
    FakeGateway,
    ThreadGate,
    TestSession,
    auth_db,
    bound_state,
    db,
    engine,
    make_bound_session,
    make_user,
    no_cli_token_cache,
    store_user_credentials,
    tmp_db_path,
    wait_for_thread_event,
)


async def _let_loop_settle():
    """Deterministically yield to the event loop a few times (not a timer)."""
    for _ in range(5):
        await asyncio.sleep(0)


def _new_sessions(verify, bound_sid):
    """Rows for sessions created by the callback under test (not the bound login)."""
    return (
        verify.query(UserSession)
        .filter(UserSession.session_hash != hash_session_id(bound_sid))
        .all()
    )


def _assert_only_bound_login_remains_in_memory(bound_sid):
    # Cleanup cleared the callback's session; the pre-existing bound login
    # session in the in-memory store is untouched.
    assert token_store.get_session_count() == 1
    assert token_store.get_token(bound_sid) == OLD_SESSION_TOKEN


def _setup_bound_login(db, monkeypatch, account_id="broker-cancel"):
    user = make_user(db, account_id)
    store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
    # The bound session must be an active session record: credential
    # resolution for the bound session validates it against UserSession.
    sid = make_bound_session(db, user, create_record=True)
    state = bound_state(sid)
    adapter = FakeAdapter(exchange_token=ACCESS_TOKEN_NEW, account_id=account_id)
    gw = FakeGateway(adapter)
    monkeypatch.setattr("app.routers.auth.gateway", gw)
    return user, sid, state, gw


class TestCallbackCancellation:
    @pytest.mark.asyncio
    async def test_cancel_while_persistence_running_then_commit_revokes_and_clears(
        self, db, TestSession, auth_db, monkeypatch
    ):
        _user, bound_sid, state, _gw = _setup_bound_login(db, monkeypatch, "broker-cancel-1")

        gate = ThreadGate()
        real_persist = auth_mod._persist_oauth_identity_sync

        def gated_persist(*args, **kwargs):
            gate.entered.set()
            gate.wait_release()
            return real_persist(*args, **kwargs)

        monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", gated_persist)

        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(gate.entered)  # worker is mid-persistence
        task.cancel()
        gate.open()

        with pytest.raises(asyncio.CancelledError):
            await task

        # Cleanup ran to completion before the cancellation was re-raised:
        # the worker-committed session is revoked and its token is cleared.
        _assert_only_bound_login_remains_in_memory(bound_sid)
        with TestSession() as verify:
            session_rows = _new_sessions(verify, bound_sid)
            assert len(session_rows) == 1
            session_row = session_rows[0]
            assert session_row.revoked_at is not None
            token_row = verify.query(BrokerToken).one()
            assert token_row.session_hash == session_row.session_hash
            assert token_row.broker_token_encrypted is None
            assert verify.query(User).filter(User.broker_user_id == "broker-cancel-1").one()
            assert verify.query(BrokerConnection).count() == 1

    @pytest.mark.asyncio
    async def test_cancel_after_worker_committed_before_callback_resumes_revokes_and_clears(
        self, db, TestSession, auth_db, monkeypatch
    ):
        _user, bound_sid, state, _gw = _setup_bound_login(db, monkeypatch, "broker-cancel-2")

        gate = ThreadGate()
        real_persist = auth_mod._persist_oauth_identity_sync

        def commit_then_block(*args, **kwargs):
            result = real_persist(*args, **kwargs)  # commits + returns session
            gate.entered.set()
            gate.wait_release()
            return result

        monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", commit_then_block)

        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(gate.entered)

        # Persistence already committed: the DB has a live new session + token.
        with TestSession() as mid:
            new_rows = _new_sessions(mid, bound_sid)
            assert len(new_rows) == 1
            assert new_rows[0].revoked_at is None
            assert mid.query(BrokerToken).one().broker_token_encrypted is not None

        task.cancel()  # cancellation processed after the commit
        gate.open()

        with pytest.raises(asyncio.CancelledError):
            await task

        _assert_only_bound_login_remains_in_memory(bound_sid)
        with TestSession() as verify:
            new_rows = _new_sessions(verify, bound_sid)
            assert len(new_rows) == 1
            assert new_rows[0].revoked_at is not None
            assert verify.query(BrokerToken).one().broker_token_encrypted is None

    @pytest.mark.asyncio
    async def test_persistence_failure_during_cancellation_propagates_cancelled_error(
        self, db, TestSession, auth_db, monkeypatch, caplog
    ):
        _user, bound_sid, state, _gw = _setup_bound_login(db, monkeypatch, "broker-cancel-3")

        gate = ThreadGate()

        def failing_persist(*_args, **_kwargs):
            gate.entered.set()
            gate.wait_release()
            raise RuntimeError(
                "persistence worker exploded: "
                f"{ACCESS_TOKEN_LOG_SENTINEL} {USER_API_SECRET_LOG_SENTINEL} "
                f"{USER_API_KEY_LOG_SENTINEL} {CIPHERTEXT_LOG_SENTINEL}"
            )

        cleanup_spy = []
        monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", failing_persist)
        monkeypatch.setattr(
            auth_mod, "_discard_cancelled_login_sync",
            lambda sid: cleanup_spy.append(sid),
        )

        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(gate.entered)
        task.cancel()
        gate.open()

        with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
            # Original cancellation is propagated — NOT the worker's RuntimeError.
            with pytest.raises(asyncio.CancelledError):
                await task

        assert "OAuth persistence worker failed during cancellation" in caplog.text
        auth_records = [r for r in caplog.records if r.name == "app.routers.auth"]
        assert "auth.callback.persistence_worker_failed" in [
            getattr(r, "event", None) for r in auth_records
        ]
        # Failure is observable as a fixed message + event, never as exception
        # text or a traceback (which may embed credentials/tokens).
        assert "persistence worker exploded" not in caplog.text
        assert "Traceback (most recent call last)" not in caplog.text
        assert all(r.exc_info is None and r.exc_text is None for r in auth_records)
        for sentinel in (
            ACCESS_TOKEN_LOG_SENTINEL,
            USER_API_SECRET_LOG_SENTINEL,
            USER_API_KEY_LOG_SENTINEL,
            CIPHERTEXT_LOG_SENTINEL,
        ):
            assert sentinel not in caplog.text
        assert cleanup_spy == []  # nothing persisted -> no cleanup worker
        _assert_only_bound_login_remains_in_memory(bound_sid)
        with TestSession() as verify:
            assert _new_sessions(verify, bound_sid) == []
            assert verify.query(BrokerToken).count() == 0

    @pytest.mark.asyncio
    async def test_repeated_cancellation_creates_single_cleanup_worker_and_waits_for_it(
        self, db, TestSession, auth_db, monkeypatch
    ):
        _user, bound_sid, state, _gw = _setup_bound_login(db, monkeypatch, "broker-cancel-4")

        persist_gate = ThreadGate()
        cleanup_gate = ThreadGate()
        cleanup_calls = []
        real_persist = auth_mod._persist_oauth_identity_sync
        real_cleanup = auth_mod._discard_cancelled_login_sync

        def gated_persist(*args, **kwargs):
            persist_gate.entered.set()
            persist_gate.wait_release()
            return real_persist(*args, **kwargs)

        def gated_cleanup(session_id):
            cleanup_calls.append(session_id)
            cleanup_gate.entered.set()
            cleanup_gate.wait_release()
            return real_cleanup(session_id)

        settle_calls = []
        settle_started = asyncio.Event()
        real_settle = auth_mod._await_worker_settled

        async def tracking_settle(future):
            settle_calls.append(future)
            settle_started.set()
            return await real_settle(future)

        monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", gated_persist)
        monkeypatch.setattr(auth_mod, "_discard_cancelled_login_sync", gated_cleanup)
        monkeypatch.setattr(auth_mod, "_await_worker_settled", tracking_settle)

        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(persist_gate.entered)

        # 1st cancellation arrives while persistence is running; the callback
        # then waits for the worker and starts the cleanup worker.
        task.cancel()
        persist_gate.open()
        await wait_for_thread_event(cleanup_gate.entered)
        assert len(cleanup_calls) == 1  # persistence committed; cleanup started
        # Two settle waits: the persisted worker, then the single cleanup worker.
        assert len(settle_calls) == 2
        assert settle_started.is_set()
        assert not task.done()

        # Repeated cancellation while cleanup is still running.
        task.cancel()
        task.cancel()
        await _let_loop_settle()

        # Still exactly ONE cleanup worker; the callback keeps waiting on it.
        assert cleanup_calls == cleanup_calls[:1]
        assert len(cleanup_calls) == 1
        assert len(settle_calls) == 2  # repeated cancellation did not restart the wait
        assert not task.done()
        assert not cleanup_gate.release.is_set()

        cleanup_gate.open()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(cleanup_calls) == 1
        _assert_only_bound_login_remains_in_memory(bound_sid)
        with TestSession() as verify:
            new_rows = _new_sessions(verify, bound_sid)
            assert len(new_rows) == 1
            assert new_rows[0].revoked_at is not None
            assert verify.query(BrokerToken).one().broker_token_encrypted is None

    @pytest.mark.asyncio
    async def test_cleanup_failure_is_logged_and_cancellation_still_propagates(
        self, db, TestSession, auth_db, monkeypatch, caplog
    ):
        _user, bound_sid, state, _gw = _setup_bound_login(db, monkeypatch, "broker-cancel-5")

        persist_gate = ThreadGate()
        cleanup_gate = ThreadGate()
        cleanup_calls = []
        real_persist = auth_mod._persist_oauth_identity_sync

        def gated_persist(*args, **kwargs):
            persist_gate.entered.set()
            persist_gate.wait_release()
            return real_persist(*args, **kwargs)

        def failing_cleanup(session_id):
            cleanup_calls.append(session_id)
            cleanup_gate.entered.set()
            cleanup_gate.wait_release()
            raise RuntimeError(
                "cleanup worker exploded: "
                f"{ACCESS_TOKEN_LOG_SENTINEL} {USER_API_SECRET_LOG_SENTINEL}"
            )

        monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", gated_persist)
        monkeypatch.setattr(auth_mod, "_discard_cancelled_login_sync", failing_cleanup)

        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(persist_gate.entered)
        task.cancel()
        persist_gate.open()
        await wait_for_thread_event(cleanup_gate.entered)

        # Repeated cancellation while the failing cleanup is still running.
        task.cancel()
        await _let_loop_settle()
        assert len(cleanup_calls) == 1

        cleanup_gate.open()
        with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
            with pytest.raises(asyncio.CancelledError):
                await task

        assert "Cleanup after cancelled OAuth callback failed" in caplog.text
        auth_records = [r for r in caplog.records if r.name == "app.routers.auth"]
        assert "auth.callback.cleanup_worker_failed" in [
            getattr(r, "event", None) for r in auth_records
        ]
        assert "cleanup worker exploded" not in caplog.text
        assert "Traceback (most recent call last)" not in caplog.text
        assert all(r.exc_info is None and r.exc_text is None for r in auth_records)
        assert ACCESS_TOKEN_LOG_SENTINEL not in caplog.text
        assert USER_API_SECRET_LOG_SENTINEL not in caplog.text
        # Cleanup truly failed: it is NOT represented as success; the
        # worker-committed session is still live in the database.
        with TestSession() as verify:
            new_rows = _new_sessions(verify, bound_sid)
            assert len(new_rows) == 1
            assert new_rows[0].revoked_at is None
            assert verify.query(BrokerToken).one().broker_token_encrypted is not None

    @pytest.mark.asyncio
    async def test_cleanup_database_error_is_logged_and_cancellation_propagates(
        self, db, TestSession, auth_db, monkeypatch, caplog
    ):
        """A DB error inside _discard_cancelled_login_sync is logged, the
        token is still cleared, and the original cancellation propagates."""
        _user, bound_sid, state, _gw = _setup_bound_login(db, monkeypatch, "broker-cancel-6")

        gate = ThreadGate()
        real_persist = auth_mod._persist_oauth_identity_sync

        def gated_persist(*args, **kwargs):
            gate.entered.set()
            gate.wait_release()
            return real_persist(*args, **kwargs)

        def broken_revoke(_db, _sid):
            raise SQLAlchemyError("revoke failed")

        monkeypatch.setattr(auth_mod, "_persist_oauth_identity_sync", gated_persist)
        # The real _discard_cancelled_login_sync runs; only its DB revoke fails.
        monkeypatch.setattr(auth_mod, "revoke_session", broken_revoke)

        task = asyncio.create_task(
            auth_mod.callback(code="auth-code", state=state, broker="UPSTOX")
        )
        await wait_for_thread_event(gate.entered)
        task.cancel()
        gate.open()

        with caplog.at_level(logging.DEBUG, logger="app.routers.auth"):
            with pytest.raises(asyncio.CancelledError):
                await task

        assert "Could not revoke session after cancelled OAuth callback" in caplog.text
        # clear_token still ran for the new session; the bound login remains.
        _assert_only_bound_login_remains_in_memory(bound_sid)
        with TestSession() as verify:
            new_rows = _new_sessions(verify, bound_sid)
            assert len(new_rows) == 1
            # Revocation failed safely -> not revoked, but the token was cleared.
            assert new_rows[0].revoked_at is None
            assert verify.query(BrokerToken).one().broker_token_encrypted is None

    @pytest.mark.asyncio
    async def test_concurrent_callbacks_for_same_user_do_not_deadlock_or_mix_ownership(
        self, db, TestSession, auth_db, monkeypatch
    ):
        user = make_user(db, "broker-concurrent", email="c@example.test")
        store_user_credentials(db, user, USER_A_KEY, USER_A_SECRET)
        # Two active sessions for the same user (each OAuth state is uniquely
        # bound to its session id; states for one sid in the same second are
        # identical by design).
        existing_sid = make_bound_session(db, user, create_record=True)
        existing_sid_two = make_bound_session(db, user, create_record=True)
        state_one = bound_state(existing_sid)
        state_two = bound_state(existing_sid_two)

        adapter = FakeAdapter(
            exchange_token=ACCESS_TOKEN_NEW,
            account_id="broker-concurrent",
            profile={
                "data": {
                    "user_id": "broker-concurrent",
                    "email": "c@example.test",
                    "user_name": "Concurrent User",
                    "broker": "UPSTOX",
                    "is_active": True,
                }
            },
        )
        gw = FakeGateway(adapter)
        monkeypatch.setattr("app.routers.auth.gateway", gw)

        resp_one, resp_two = await asyncio.wait_for(
            asyncio.gather(
                auth_mod.callback(code="code-1", state=state_one, broker="UPSTOX"),
                auth_mod.callback(code="code-2", state=state_two, broker="UPSTOX"),
            ),
            timeout=60,
        )

        assert resp_one.status_code == 307 and resp_two.status_code == 307
        sid_one = resp_one.headers["location"].rsplit("#session_id=", 1)[1]
        sid_two = resp_two.headers["location"].rsplit("#session_id=", 1)[1]
        assert sid_one and sid_two and sid_one != sid_two
        assert sid_one in resp_one.headers.get("set-cookie", "")
        assert sid_two in resp_two.headers.get("set-cookie", "")
        assert token_store.get_token(sid_one) == ACCESS_TOKEN_NEW
        assert token_store.get_token(sid_two) == ACCESS_TOKEN_NEW

        with TestSession() as verify:
            user_row = verify.query(User).filter(User.broker_user_id == "broker-concurrent").one()
            assert user_row.id == user.id
            # One user, one broker connection (same account), two new sessions.
            connections = (
                verify.query(BrokerConnection)
                .filter(BrokerConnection.user_id == user.id, BrokerConnection.broker == "UPSTOX")
                .all()
            )
            assert len(connections) == 1
            conn_id = connections[0].id

            new_rows = (
                verify.query(UserSession)
                .filter(UserSession.session_hash.in_(
                    [hash_session_id(sid_one), hash_session_id(sid_two)]
                ))
                .all()
            )
            assert len(new_rows) == 2
            assert all(row.user_id == user.id for row in new_rows)
            assert all(row.broker_connection_id == conn_id for row in new_rows)
            assert all(row.revoked_at is None for row in new_rows)

            token_rows = (
                verify.query(BrokerToken)
                .filter(BrokerToken.session_hash.in_(
                    [hash_session_id(sid_one), hash_session_id(sid_two)]
                ))
                .all()
            )
            assert len(token_rows) == 2
            assert all(row.connection_id == conn_id for row in token_rows)
            assert all(row.broker_token_encrypted for row in token_rows)