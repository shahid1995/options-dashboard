"""PostgreSQL-backed verification concurrency regressions (PR #203 follow-up).

These tests need a real PostgreSQL server: ``SELECT ... FOR UPDATE``, row
locks, and deadlock detection cannot be exercised on SQLite, so the module
skips when no PostgreSQL target is configured.

Two disposable-target modes are supported (never a shared, staging, or
production database):

* ``TEST_DATABASE_URL`` — a local disposable PostgreSQL database (any
  supported server version). The module creates any missing tables itself.
* ``ISSUE145_PG_ADMIN_URL`` — the CI PostgreSQL compatibility workflow's
  disposable PostgreSQL 16.16 service. The module provisions and drops its
  own uniquely named database through ``tests.issue145_pg_support``, the same
  way the other compatibility suites do. When both variables are set,
  ``TEST_DATABASE_URL`` wins.

The tests drive the real route functions (``account_verify_email`` and
``account_resend_verification``) through separate SQLAlchemy sessions on
separate connections, and use a third "blocker" transaction holding the user
row lock plus ``pg_stat_activity`` to coordinate overlapping requests. The
same interleaving is therefore deterministic rather than relying on sleeps.
"""

from __future__ import annotations

import os
import threading
import time
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "").strip()
ADMIN_URL = os.getenv("ISSUE145_PG_ADMIN_URL", "").strip()
if not TEST_DB_URL and not ADMIN_URL:
    pytest.skip(
        "set TEST_DATABASE_URL or ISSUE145_PG_ADMIN_URL to a disposable PostgreSQL target",
        allow_module_level=True,
    )
if TEST_DB_URL and not TEST_DB_URL.startswith(
    ("postgresql+psycopg://", "postgresql://")
):
    pytest.skip(
        "TEST_DATABASE_URL must point to PostgreSQL for verification concurrency tests",
        allow_module_level=True,
    )

from app.db import Base  # noqa: E402
from app.identity import (  # noqa: E402
    EmailVerificationToken,
    SecurityEvent,
    User,
    UserSession,
)
from app.routers import auth as auth_router  # noqa: E402
from app.services import account_security  # noqa: E402

_PREFIX = "pr203-conc"


@pytest.fixture(scope="module")
def pg_engine():
    """Return a disposable PostgreSQL engine (local URL or CI-provisioned)."""
    if TEST_DB_URL:
        url = TEST_DB_URL
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+psycopg://", 1)
        engine = create_engine(
            url, pool_pre_ping=True, pool_size=10, max_overflow=10
        )
        try:
            Base.metadata.create_all(bind=engine)
            yield engine
        finally:
            engine.dispose()
        return

    from tests import issue145_pg_support as support

    if support.admin_url() is None:
        pytest.skip("ISSUE145_PG_ADMIN_URL is not configured")
    prov = support.provision_schema_ready()
    engine = support.migrator_engine(prov)
    try:
        yield engine
    finally:
        engine.dispose()
        support.drop(prov)


@pytest.fixture()
def factory(pg_engine):
    return sessionmaker(bind=pg_engine, autocommit=False, autoflush=False)


def _make_pending_user(factory, *, raw_tokens: int = 1) -> tuple[str, list[str]]:
    """Create a pending_verification local user with usable verification links."""
    session = factory()
    try:
        suffix = uuid.uuid4().hex
        user = User(
            id=str(uuid.uuid4()),
            email=f"{_PREFIX}-{suffix}@example.com",
            password_hash="not-a-real-hash",
            display_name="Concurrency Test",
            status="pending_verification",
            identity_source="email",
        )
        session.add(user)
        session.flush()
        tokens = [
            account_security.create_verification_token(
                session, user.id, invalidate_prior=False
            )[0]
            for _ in range(raw_tokens)
        ]
        session.commit()
        return user.id, tokens
    finally:
        session.close()


def _cleanup_user(factory, user_id: str) -> None:
    session = factory()
    try:
        session.execute(
            text("DELETE FROM email_verification_tokens WHERE user_id = :uid"),
            {"uid": user_id},
        )
        session.execute(
            text("DELETE FROM security_events WHERE user_id = :uid"),
            {"uid": user_id},
        )
        session.execute(
            text("DELETE FROM user_sessions WHERE user_id = :uid"),
            {"uid": user_id},
        )
        session.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": user_id})
        session.commit()
    finally:
        session.close()


def _route_outcome(session, fn, **kwargs):
    """Run a sync route call and normalize its observable outcome."""
    try:
        result = fn(db=session, **kwargs)
        session.commit()
        return ("ok", result)
    except HTTPException as exc:
        session.rollback()
        return ("http", exc.status_code)
    except OperationalError as exc:
        session.rollback()
        return ("db_error", type(exc.orig).__name__)
    except Exception as exc:  # noqa: BLE001 - outcome classification
        session.rollback()
        return ("error", type(exc).__name__)
    finally:
        session.close()


def _wait_for_lock_waiters(factory, expected: int, timeout: float = 10.0) -> int:
    """Wait until *expected* other sessions in this database wait on a lock."""
    deadline = time.monotonic() + timeout
    observed = 0
    while time.monotonic() < deadline:
        session = factory()
        try:
            observed = session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' "
                    "AND pid <> pg_backend_pid()"
                )
            ).scalar_one()
        finally:
            session.close()
        if observed >= expected:
            return observed
        time.sleep(0.05)
    return observed


def _db_user_state(factory, user_id: str):
    session = factory()
    try:
        user = session.get(User, user_id)
        tokens = (
            session.query(EmailVerificationToken)
            .filter(EmailVerificationToken.user_id == user_id)
            .all()
        )
        completed = (
            session.query(SecurityEvent)
            .filter(
                SecurityEvent.user_id == user_id,
                SecurityEvent.event_type == "email_verification_completed",
            )
            .count()
        )
        sessions = (
            session.query(UserSession)
            .filter(UserSession.user_id == user_id)
            .count()
        )
        return {
            "status": user.status,
            "token_used": [t.used_at is not None for t in tokens],
            "completed_events": completed,
            "sessions": sessions,
        }
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Different-token concurrent verification (lock-order deadlock regression)
# ---------------------------------------------------------------------------


def test_concurrent_different_tokens_do_not_deadlock_and_activate_once(factory):
    """Two valid links for one account: one clean success, one clean 400.

    Before the fix, the two transactions acquire the token row lock first and
    the user row lock second, then each needs the other's token row to retire
    it, producing a PostgreSQL deadlock (unhandled 500) for one caller.
    """
    user_id, [tok_a, tok_b] = _make_pending_user(factory, raw_tokens=2)
    blocker = factory()
    try:
        blocker.execute(
            select(User).where(User.id == user_id).with_for_update()
        ).one()

        def verify_a(session):
            return _route_outcome(
                session,
                auth_router.account_verify_email,
                token=tok_a,
            )

        def verify_b(session):
            return _route_outcome(
                session,
                auth_router.account_verify_email,
                token=tok_b,
            )

        results: list[tuple | None] = [None, None]

        def worker(idx, fn):
            results[idx] = fn(factory())

        t1 = threading.Thread(target=worker, args=(0, verify_a), daemon=True)
        t2 = threading.Thread(target=worker, args=(1, verify_b), daemon=True)
        t1.start()
        t2.start()

        waiters = _wait_for_lock_waiters(factory, 2)
        try:
            assert waiters >= 2, (
                f"expected both verifications to be waiting on the user row lock, "
                f"saw {waiters}"
            )
            blocker.rollback()
            t1.join(20)
            t2.join(20)
        finally:
            blocker.rollback()
            t1.join(5)
            t2.join(5)

        assert not t1.is_alive() and not t2.is_alive()
        assert all(r is not None for r in results)
        kinds = sorted(r[0] for r in results)
        assert kinds == ["http", "ok"], (
            f"expected one success and one clean HTTP rejection, got {results!r}"
        )
        http_outcome = next(r for r in results if r[0] == "http")
        assert http_outcome[1] == 400

        state = _db_user_state(factory, user_id)
        assert state["status"] == "active"
        assert all(state["token_used"]), "every remaining hash must be retired"
        assert state["completed_events"] == 1
        assert state["sessions"] == 0
    finally:
        blocker.close()
        _cleanup_user(factory, user_id)


# ---------------------------------------------------------------------------
# Same-token concurrent verification
# ---------------------------------------------------------------------------


def test_concurrent_same_token_yields_exactly_one_verification(factory):
    user_id, [tok] = _make_pending_user(factory, raw_tokens=1)
    barrier = threading.Barrier(2)
    results: list[tuple | None] = [None, None]
    failures: list[BaseException] = []

    def worker(idx):
        try:
            session = factory()
            try:
                barrier.wait(timeout=10)
                results[idx] = _route_outcome(
                    session,
                    auth_router.account_verify_email,
                    token=tok,
                )
            finally:
                session.close()
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        assert not failures, f"unexpected worker failure: {failures!r}"
        assert all(r is not None for r in results)
        kinds = sorted(r[0] for r in results)
        assert kinds == ["http", "ok"], f"expected one winner, got {results!r}"
        assert next(r for r in results if r[0] == "http")[1] == 400

        state = _db_user_state(factory, user_id)
        assert state["status"] == "active"
        assert all(state["token_used"])
        assert state["completed_events"] == 1
        assert state["sessions"] == 0
    finally:
        _cleanup_user(factory, user_id)


# ---------------------------------------------------------------------------
# Verification racing with resend
# ---------------------------------------------------------------------------


def test_verification_racing_with_resend_has_no_deadlock(factory, monkeypatch):
    user_id, [tok_old] = _make_pending_user(factory, raw_tokens=1)
    session = factory()
    try:
        email = session.get(User, user_id).email
    finally:
        session.close()

    delivered: list[str] = []
    monkeypatch.setattr(
        account_security,
        "send_verification_email",
        lambda to_email, raw_token: delivered.append(raw_token),
    )

    blocker = factory()
    try:
        blocker.execute(
            select(User).where(User.id == user_id).with_for_update()
        ).one()

        results: list[tuple | None] = [None, None]

        def verify(session):
            return _route_outcome(
                session,
                auth_router.account_verify_email,
                token=tok_old,
            )

        def resend(session):
            return _route_outcome(
                session,
                auth_router.account_resend_verification,
                email=email,
            )

        def worker(idx, fn):
            results[idx] = fn(factory())

        t1 = threading.Thread(target=worker, args=(0, verify), daemon=True)
        t2 = threading.Thread(target=worker, args=(1, resend), daemon=True)
        t1.start()
        t2.start()
        waiters = _wait_for_lock_waiters(factory, 2)
        try:
            assert waiters >= 2, (
                f"expected verification and resend to wait on the user row lock, "
                f"saw {waiters}"
            )
            blocker.rollback()
            t1.join(20)
            t2.join(20)
        finally:
            blocker.rollback()
            t1.join(5)
            t2.join(5)

        assert not t1.is_alive() and not t2.is_alive()
        verify_outcome, resend_outcome = results
        assert verify_outcome is not None and resend_outcome is not None
        assert verify_outcome[0] == "ok", f"verification failed: {verify_outcome!r}"
        assert resend_outcome[0] == "ok", f"resend failed: {resend_outcome!r}"
        assert resend_outcome[1]["ok"] is True

        state = _db_user_state(factory, user_id)
        assert state["status"] == "active"
        assert all(state["token_used"]), "all verification hashes must be retired"
        assert state["completed_events"] == 1
        assert state["sessions"] == 0
        for raw in delivered:
            other = factory()
            try:
                outcome = _route_outcome(
                    other,
                    auth_router.account_verify_email,
                    token=raw,
                )
                assert outcome == ("http", 400)
            finally:
                other.close()
    finally:
        blocker.close()
        _cleanup_user(factory, user_id)


# ---------------------------------------------------------------------------
# Rollback and retry
# ---------------------------------------------------------------------------


def test_rollback_then_retry_keeps_valid_verification_path(factory, monkeypatch):
    user_id, [tok] = _make_pending_user(factory, raw_tokens=1)
    real_record_event = account_security.record_security_event
    calls = {"n": 0}

    def failing_record_event(db, **kwargs):
        if kwargs.get("event_type") == "email_verification_completed" and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("simulated failure before commit")
        return real_record_event(db, **kwargs)

    monkeypatch.setattr(account_security, "record_security_event", failing_record_event)

    session = factory()
    try:
        outcome = _route_outcome(
            session,
            auth_router.account_verify_email,
            token=tok,
        )
    finally:
        session.close()

    # The attempt failed after consuming/retiring in memory, then rolled back.
    assert outcome == ("error", "RuntimeError")
    state = _db_user_state(factory, user_id)
    assert state["status"] == "pending_verification"
    assert state["token_used"] == [False], "rollback must restore the usable token"
    assert state["completed_events"] == 0

    # Retrying the same link after rollback succeeds.
    retry = factory()
    try:
        retry_outcome = _route_outcome(
            retry,
            auth_router.account_verify_email,
            token=tok,
        )
    finally:
        retry.close()
    assert retry_outcome[0] == "ok", f"retry failed: {retry_outcome!r}"
    state = _db_user_state(factory, user_id)
    assert state["status"] == "active"
    assert all(state["token_used"])
    assert state["completed_events"] == 1
    assert state["sessions"] == 0

    _cleanup_user(factory, user_id)
