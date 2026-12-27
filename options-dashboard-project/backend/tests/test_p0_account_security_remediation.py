"""Focused tests for the P0 account security remediation (Priorities A-E).

Covers:
- Priority A: dedicated platform-login and broker-connect OAuth state tables,
  hashed state/nonce, expiry, browser binding, single-use atomic consumption,
  identity-only Upstox login (no email linking, no broker records), and
  authenticated BYO broker connect ownership/fail-closed behavior.
- Priority B: TOTP time-step replay prevention, atomic counter persistence,
  failed attempts not consuming counter/recovery codes, stable account rate
  limiting keying.
- Priority C: recovery-code entropy/atomic consumption/legacy compatibility/
  regeneration invalidation, password policy minimum 15 / no composition.
- Priority D: step-up proofs bound to user/session/purpose, short expiry,
  single-use, not consumed on failed re-auth, combined confirmation for MFA
  disable, protection of sensitive routes.
- Priority E: honest email readiness (not_configured/unavailable/configured)
  and sanitized OAuth error redirects.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.db as db_module
import app.routers.auth as auth_mod
from app.config import settings
from app.crypto import encrypt
from app.db import Base, get_db
from app.identity import (
    PASSWORD_RESET_PURPOSE,
    BrokerConnection,
    BrokerConnectOAuthState,
    BrokerToken,
    PlatformLoginOAuthState,
    StepUpProof,
    User,
    UserSession,
    accept_totp_counter,
    consume_recovery_code_atomic,
    create_session_record,
    find_credential_connection,
    get_or_create_user_from_upstox,
    hash_password,
    hash_session_id,
    issue_email_token,
    load_recovery_hashes,
    persist_broker_token_for_session,
    resolve_connection_credentials,
    save_recovery_hashes,
    store_credentials,
)
from app.main import app
from app.services.account_security import (
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    match_totp_counter,
    totp_code,
    validate_password,
    verify_and_remove_recovery_code,
)
from app.services import token_store
from app.services.email_delivery import (
    EmailDeliveryResult,
    EmailDeliveryStatus,
    reset_email_sender,
    set_email_sender,
)
from app.services.oauth_state import (
    consume_broker_connect_state,
    consume_platform_login_state,
    create_broker_connect_state,
    create_platform_login_state,
    sanitize_return_path,
)
from app.services.rate_limiter import auth_rate_limiter
from app.services.step_up import (
    consume_step_up_proof,
    issue_step_up_proof,
    require_step_up,
)

PASSWORD = "CorrectHorseBatteryStaple1"


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


class _RecordingSender:
    configured = True

    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        return EmailDeliveryResult(
            accepted=True, status=EmailDeliveryStatus.ACCEPTED
        )


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.fixture
def env(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = TestSession()

    monkeypatch.setattr(db_module, "SessionLocal", TestSession)
    monkeypatch.setattr(auth_mod, "SessionLocal", TestSession)

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db

    monkeypatch.setattr(settings, "SESSION_HEADER_TRANSPORT_ENABLED", False)
    monkeypatch.setattr(settings, "REQUIRE_BROWSER_STATE_BINDING", True)
    monkeypatch.setattr(settings, "CSRF_ENFORCED", False)
    monkeypatch.setattr(settings, "SESSION_COOKIE_SECURE", True)

    sender = _RecordingSender()
    set_email_sender(sender)
    auth_rate_limiter.reset()

    def make_client():
        return TestClient(app, base_url="https://testserver")

    try:
        yield SimpleNamespace(
            client=make_client(),
            make_client=make_client,
            db=db,
            sender=sender,
            engine=engine,
            Session=TestSession,
        )
    finally:
        app.dependency_overrides.clear()
        db.close()
        reset_email_sender()
        auth_rate_limiter.reset()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _seed_user(
    db,
    *,
    email=None,
    password=PASSWORD,
    status="active",
    mfa_enabled=False,
    mfa_secret=None,
    recovery_hashes=None,
    identity_source="email",
):
    user = User(
        id=str(uuid4()),
        email=email or f"u-{uuid4().hex[:8]}@example.com",
        password_hash=hash_password(password) if password else None,
        display_name="Test User",
        status=status,
        identity_source=identity_source,
        email_verified_at=datetime.now(timezone.utc) if status == "active" else None,
        mfa_enabled=mfa_enabled,
        mfa_secret_encrypted=encrypt(mfa_secret) if mfa_secret else None,
        mfa_recovery_codes_hashed=(
            json.dumps(list(recovery_hashes)) if recovery_hashes else None
        ),
    )
    db.add(user)
    db.commit()
    return user


def _seed_session(db, user, *, connection_id=None):
    sid = f"email:{user.id}:{uuid4().hex}"
    create_session_record(db, user.id, sid, broker_connection_id=connection_id)
    db.commit()
    return sid


def _login_email(client, email, password=PASSWORD):
    resp = client.post(
        "/auth/login-email", json={"email": email, "password": password}
    )
    return resp


def _create_file_backed_test_db(tmp_path, filename):
    """Create an isolated file-backed SQLite DB for multi-connection tests."""
    db_path = tmp_path / filename
    url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    return url, engine, session_factory


def _race_state_consumption(url, table_name, consume):
    """Run two real consumers on independent SQLite connections.

    Each consumer uses its own engine/connection.  A barrier after the initial
    SELECT makes both consumers observe the unconsumed row before either
    conditional UPDATE executes, reproducing the production check-then-update
    race window.  A non-atomic implementation would allow two winners.

    This exercises SQLite behavior on an isolated local file; it does not by
    itself prove PostgreSQL row-level locking semantics.
    """
    consumer_engines = [
        create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        for _ in range(2)
    ]
    consumer_sessions = [
        sessionmaker(
            bind=engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )
        for engine in consumer_engines
    ]
    start_barrier = threading.Barrier(2)
    select_barrier = threading.Barrier(2)
    local = threading.local()
    results = [None, None]
    errors = [None, None]

    def _after_cursor_execute(
        _conn, _cursor, statement, _parameters, _context, _executemany
    ):
        if (
            table_name in statement
            and statement.lstrip().upper().startswith("SELECT")
            and not getattr(local, "waited_after_initial_select", False)
        ):
            local.waited_after_initial_select = True
            select_barrier.wait(timeout=10)

    for engine in consumer_engines:
        event.listen(engine, "after_cursor_execute", _after_cursor_execute)

    def _worker(index):
        db = consumer_sessions[index]()
        try:
            start_barrier.wait(timeout=10)
            row = consume(db)
            if row is None:
                db.rollback()
                results[index] = None
            else:
                results[index] = {
                    "id": row.id,
                    "consumed_at": row.consumed_at,
                    "broker": row.broker,
                    "user_id": getattr(row, "user_id", None),
                    "session_hash": getattr(row, "session_hash", None),
                    "connection_id": getattr(row, "connection_id", None),
                }
                db.commit()
        except Exception as exc:  # recorded and asserted by the caller
            errors[index] = f"{type(exc).__name__}: {exc}"
            try:
                db.rollback()
            except Exception:  # pragma: no cover - defensive cleanup
                pass
        finally:
            db.close()

    threads = [
        threading.Thread(target=_worker, args=(index,), daemon=True)
        for index in range(2)
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        assert not any(thread.is_alive() for thread in threads), "race worker hung"
        return results, errors
    finally:
        for engine in consumer_engines:
            engine.dispose()


# ---------------------------------------------------------------------------
# Priority A: dedicated platform-login OAuth state
# ---------------------------------------------------------------------------


class TestPlatformOAuthState:
    def _fresh_db(self):
        return None

    def test_state_stores_hash_only_and_is_single_use(self, db):
        raw, nonce = create_platform_login_state(
            db, "UPSTOX", return_path="/dashboard"
        )
        db.commit()
        row = db.query(PlatformLoginOAuthState).one()
        assert row.state_hash == hashlib.sha256(raw.encode()).hexdigest()
        assert row.state_hash != raw
        assert row.browser_nonce_hash == hashlib.sha256(nonce.encode()).hexdigest()
        assert row.browser_nonce_hash != nonce
        assert row.consumed_at is None
        assert row.return_path == "/dashboard"

        consumed = consume_platform_login_state(
            db, raw, nonce, require_browser_binding=True
        )
        assert consumed is not None
        assert consumed.consumed_at is not None
        db.commit()
        # Replay rejected.
        assert (
            consume_platform_login_state(
                db, raw, nonce, require_browser_binding=True
            )
            is None
        )

    def test_browser_nonce_mismatch_and_missing_rejected(self, db):
        raw, nonce = create_platform_login_state(db, "UPSTOX")
        db.commit()
        assert (
            consume_platform_login_state(
                db, raw, "wrong-nonce", require_browser_binding=True
            )
            is None
        )
        assert (
            consume_platform_login_state(
                db, raw, None, require_browser_binding=True
            )
            is None
        )
        # State was not consumed by invalid browser attempts.
        row = db.query(PlatformLoginOAuthState).one()
        db.refresh(row)
        assert row.consumed_at is None
        assert (
            consume_platform_login_state(
                db, raw, nonce, require_browser_binding=True
            )
            is not None
        )

    def test_expired_state_rejected(self, db):
        raw, nonce = create_platform_login_state(db, "UPSTOX")
        row = db.query(PlatformLoginOAuthState).one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        assert (
            consume_platform_login_state(
                db, raw, nonce, require_browser_binding=True
            )
            is None
        )

    def test_sequential_replay_only_one_wins(self, db):
        raw, nonce = create_platform_login_state(db, "UPSTOX")
        db.commit()
        first = consume_platform_login_state(
            db, raw, nonce, require_browser_binding=True
        )
        db.commit()
        second = consume_platform_login_state(
            db, raw, nonce, require_browser_binding=True
        )
        assert first is not None
        assert second is None

    def test_threaded_concurrent_consumption_single_winner_no_side_effects(
        self, tmp_path
    ):
        url, seed_engine, SeedSession = _create_file_backed_test_db(
            tmp_path, "platform_oauth_race.db"
        )
        try:
            seed = SeedSession()
            raw, nonce = create_platform_login_state(
                seed, "UPSTOX", return_path="/dashboard"
            )
            seed.commit()
            before_counts = {
                model.__tablename__: seed.query(model).count()
                for model in (
                    User,
                    UserSession,
                    BrokerConnection,
                    BrokerToken,
                    BrokerConnectOAuthState,
                )
            }
            seed.close()

            results, errors = _race_state_consumption(
                url,
                "platform_login_oauth_states",
                lambda db: consume_platform_login_state(
                    db, raw, nonce, require_browser_binding=True
                ),
            )

            assert errors == [None, None]
            winners = [result for result in results if result is not None]
            assert len(winners) == 1
            assert sum(result is None for result in results) == 1

            check = SeedSession()
            try:
                stored = check.query(PlatformLoginOAuthState).one()
                assert stored.consumed_at is not None
                assert stored.consumed_at == winners[0]["consumed_at"]
                assert stored.state_hash == hashlib.sha256(raw.encode()).hexdigest()
                assert stored.return_path == "/dashboard"
                after_counts = {
                    model.__tablename__: check.query(model).count()
                    for model in (
                        User,
                        UserSession,
                        BrokerConnection,
                        BrokerToken,
                        BrokerConnectOAuthState,
                    )
                }
                assert after_counts == before_counts
            finally:
                check.close()
        finally:
            Base.metadata.drop_all(seed_engine)
            seed_engine.dispose()

    def test_no_generic_oauth_state_table_used(self, env):
        # /auth/login must persist only into platform_login_oauth_states and
        # set a protected browser nonce cookie; never a broker state.
        resp = env.client.get("/auth/login", follow_redirects=False)
        assert resp.status_code == 307
        assert env.db.query(PlatformLoginOAuthState).count() == 1
        assert env.db.query(BrokerConnectOAuthState).count() == 0
        assert "oauth_state_nonce" in resp.cookies
        state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
        row = env.db.query(PlatformLoginOAuthState).one()
        assert row.state_hash == hashlib.sha256(state.encode()).hexdigest()
        assert state not in str(row.__dict__)

    def test_sanitize_return_path(self):
        assert sanitize_return_path("/settings") == "/settings"
        assert sanitize_return_path("/dashboard?tab=1#x") == "/dashboard?tab=1#x"
        for bad in [
            None,
            "",
            "https://evil.example/x",
            "//evil.example/x",
            "/\\evil.example/x",
            "/%5cevil",
            "/%2f%2fevil",
            "http://evil.example",
            "javascript:alert(1)",
            "/ok\r\nSet-Cookie: x=1",
            "/ok%0d%0aSet-Cookie:",
            "/ok\x00z",
            "relative/path",
            "/" + "a" * 600,
        ]:
            assert sanitize_return_path(bad) is None, bad


class TestUpstoxIdentityOnlyMapping:
    def test_no_silent_email_linking_and_no_broker_records(self, db):
        existing = _seed_user(db, email="shared@example.com")
        profile = {
            "data": {
                "user_id": "upstox-subject-1",
                "email": "shared@example.com",
                "user_name": "Upstox User",
                "broker": "UPSTOX",
                "is_active": True,
            }
        }
        mapped = get_or_create_user_from_upstox(db, profile)
        db.commit()
        assert mapped.id != existing.id
        # Never silently attach an email already owned by another account.
        assert mapped.email is None
        assert mapped.email_verified_at is None
        assert mapped.identity_source == "upstox"
        assert mapped.broker_provider == "UPSTOX"
        assert mapped.broker_user_id == "upstox-subject-1"
        # No broker connection/token capability created by platform login.
        assert db.query(BrokerConnection).count() == 0
        assert db.query(BrokerToken).count() == 0

        # Repeated login maps to the same subject; email changes don't relink.
        profile["data"]["email"] = "different@example.com"
        again = get_or_create_user_from_upstox(db, profile)
        assert again.id == mapped.id
        assert again.email is None

    def test_missing_subject_rejected(self, db):
        with pytest.raises(ValueError):
            get_or_create_user_from_upstox(db, {"data": {"email": "a@b.com"}})

    def test_disabled_account_not_reactivated_by_broker_login(self, db):
        user = User(
            id=str(uuid4()),
            status="disabled",
            identity_source="upstox",
            broker_provider="UPSTOX",
            broker_user_id="subj-disabled",
        )
        db.add(user)
        db.commit()
        mapped = get_or_create_user_from_upstox(
            db,
            {
                "data": {
                    "user_id": "subj-disabled",
                    "user_name": "N",
                    "is_active": True,
                }
            },
        )
        db.commit()
        assert mapped.id == user.id
        assert mapped.status == "disabled"

    def test_inactive_broker_profile_creates_non_active_account(self, db):
        mapped = get_or_create_user_from_upstox(
            db,
            {
                "data": {
                    "user_id": "subj-inactive",
                    "email": "inactive@example.com",
                    "user_name": "N",
                    "is_active": False,
                }
            },
        )
        db.commit()
        assert mapped.status == "suspended"


class TestBrokerConnectOAuthState:
    def test_bound_user_session_nonce_single_use_and_expiry(self, db):
        user_a = _seed_user(db, email="a@example.com")
        user_b = _seed_user(db, email="b@example.com")
        sid_a = _seed_session(db, user_a)
        sid_b = _seed_session(db, user_b)

        raw, nonce = create_broker_connect_state(
            db,
            user_id=user_a.id,
            session_id=sid_a,
            broker="UPSTOX",
            connection_id=None,
            return_path="/settings",
        )
        db.commit()
        row = db.query(BrokerConnectOAuthState).one()
        assert row.state_hash == hashlib.sha256(raw.encode()).hexdigest()
        assert row.session_hash == hash_session_id(sid_a)
        assert sid_a not in str(row.__dict__)

        # Wrong user / wrong session / wrong nonce all rejected, state intact.
        assert (
            consume_broker_connect_state(
                db, raw, nonce, user_id=user_b.id, session_id=sid_b,
                require_browser_binding=True,
            )
            is None
        )
        assert (
            consume_broker_connect_state(
                db, raw, nonce, user_id=user_a.id, session_id=sid_b,
                require_browser_binding=True,
            )
            is None
        )
        assert (
            consume_broker_connect_state(
                db, raw, "bad", user_id=user_a.id, session_id=sid_a,
                require_browser_binding=True,
            )
            is None
        )
        db.refresh(row)
        assert row.consumed_at is None

        first = consume_broker_connect_state(
            db, raw, nonce, user_id=user_a.id, session_id=sid_a,
            require_browser_binding=True,
        )
        assert first is not None
        db.commit()
        assert (
            consume_broker_connect_state(
                db, raw, nonce, user_id=user_a.id, session_id=sid_a,
                require_browser_binding=True,
            )
            is None
        )

    def test_expired_broker_state_rejected(self, db):
        user = _seed_user(db)
        sid = _seed_session(db, user)
        raw, nonce = create_broker_connect_state(
            db, user_id=user.id, session_id=sid, broker="UPSTOX", connection_id=None
        )
        row = db.query(BrokerConnectOAuthState).one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        db.commit()
        assert (
            consume_broker_connect_state(
                db, raw, nonce, user_id=user.id, session_id=sid,
                require_browser_binding=True,
            )
            is None
        )

    def test_threaded_concurrent_consumption_single_winner_no_side_effects(
        self, tmp_path
    ):
        url, seed_engine, SeedSession = _create_file_backed_test_db(
            tmp_path, "broker_oauth_race.db"
        )
        try:
            seed = SeedSession()
            user = _seed_user(seed, email="broker-race@example.com")
            sid = _seed_session(seed, user)
            conn = store_credentials(
                seed,
                user.id,
                "UPSTOX",
                "race-api-key",
                "race-api-secret",
            )
            seed.commit()
            raw, nonce = create_broker_connect_state(
                seed,
                user_id=user.id,
                session_id=sid,
                broker="UPSTOX",
                connection_id=conn.id,
                return_path="/settings",
            )
            seed.commit()
            user_id = user.id
            connection_id = conn.id
            expected_session_hash = hash_session_id(sid)
            before_conn = (
                conn.status,
                conn.broker_account_id,
                conn.broker_api_key_encrypted,
                conn.broker_api_secret_encrypted,
            )
            before_counts = {
                model.__tablename__: seed.query(model).count()
                for model in (
                    User,
                    UserSession,
                    BrokerConnection,
                    BrokerToken,
                    PlatformLoginOAuthState,
                )
            }
            seed.close()

            results, errors = _race_state_consumption(
                url,
                "broker_connect_oauth_states",
                lambda db: consume_broker_connect_state(
                    db,
                    raw,
                    nonce,
                    user_id=user_id,
                    session_id=sid,
                    require_browser_binding=True,
                ),
            )

            assert errors == [None, None]
            winners = [result for result in results if result is not None]
            assert len(winners) == 1
            assert sum(result is None for result in results) == 1
            assert winners[0]["user_id"] == user_id
            assert winners[0]["session_hash"] == expected_session_hash
            assert winners[0]["connection_id"] == connection_id

            check = SeedSession()
            try:
                stored = check.query(BrokerConnectOAuthState).one()
                assert stored.consumed_at is not None
                assert stored.consumed_at == winners[0]["consumed_at"]
                assert stored.user_id == user_id
                assert stored.session_hash == expected_session_hash
                assert stored.connection_id == connection_id
                assert stored.broker == "UPSTOX"
                assert stored.return_path == "/settings"
                after_counts = {
                    model.__tablename__: check.query(model).count()
                    for model in (
                        User,
                        UserSession,
                        BrokerConnection,
                        BrokerToken,
                        PlatformLoginOAuthState,
                    )
                }
                assert after_counts == before_counts
                refreshed_conn = (
                    check.query(BrokerConnection)
                    .filter(BrokerConnection.id == connection_id)
                    .one()
                )
                assert (
                    refreshed_conn.status,
                    refreshed_conn.broker_account_id,
                    refreshed_conn.broker_api_key_encrypted,
                    refreshed_conn.broker_api_secret_encrypted,
                ) == before_conn
                assert check.query(BrokerToken).count() == 0
            finally:
                check.close()
        finally:
            Base.metadata.drop_all(seed_engine)
            seed_engine.dispose()


class TestBrokerConnectRoutes:
    def _login_client(self, env, user):
        client = env.make_client()
        resp = _login_email(client, user.email, PASSWORD)
        assert resp.status_code == 200, resp.text
        return client

    def _step_up(self, env, client, user, session_id, purpose="broker_credentials"):
        raw, _ttl = issue_step_up_proof(
            env.db, user_id=user.id, session_id=session_id, purpose=purpose
        )
        env.db.commit()
        return raw

    def test_broker_connect_start_requires_owned_credentials_and_stepup(
        self, env, monkeypatch
    ):
        user = _seed_user(env.db, email="byo@example.com")
        client = self._login_client(env, user)
        sid = client.cookies.get("session_id")
        assert sid

        # No stored BYO credentials -> fail closed 409 (never platform creds).
        no_creds = client.post("/auth/broker/connect/start", json={"broker": "UPSTOX"})
        assert no_creds.status_code == 409

        conn = store_credentials(
            env.db,
            user.id,
            "UPSTOX",
            "user-api-key-xyz",
            "user-api-secret-xyz",
        )
        env.db.commit()

        # Missing proof rejected.
        missing = client.post("/auth/broker/connect/start", json={"broker": "UPSTOX"})
        assert missing.status_code == 403

        # Wrong-purpose proof rejected.
        wrong_raw = self._step_up(
            env, client, user, sid, purpose="analytics_token"
        )
        wrong = client.post(
            "/auth/broker/connect/start",
            json={"broker": "UPSTOX"},
            headers={"X-Step-Up-Token": wrong_raw},
        )
        assert wrong.status_code == 403

        mock_adapter = MagicMock()
        mock_adapter.get_authorization_url = MagicMock(
            side_effect=lambda state: f"https://upstox.test/auth?state={state}"
        )
        mock_gw = MagicMock()
        mock_gw.create.return_value = mock_adapter
        monkeypatch.setattr("app.routers.auth.gateway", mock_gw)

        raw = self._step_up(env, client, user, sid, purpose="broker_credentials")
        ok = client.post(
            "/auth/broker/connect/start",
            json={"broker": "UPSTOX", "return_path": "/settings"},
            headers={"X-Step-Up-Token": raw},
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["ok"] is True
        assert body["broker"] == "UPSTOX"
        assert body["connection_id"] == conn.id
        assert body["authorization_url"].startswith("https://upstox.test/auth?state=")
        assert "broker_connect_nonce" in ok.cookies

        # Owned BYO credentials were passed to the adapter, not platform config.
        _, kwargs = mock_gw.create.call_args
        assert kwargs.get("api_key") == "user-api-key-xyz"
        assert kwargs.get("api_secret") == "user-api-secret-xyz"

        state_row = env.db.query(BrokerConnectOAuthState).one()
        assert state_row.user_id == user.id
        assert state_row.session_hash == hash_session_id(sid)
        assert state_row.connection_id == conn.id

        # Proof is single-use: replay rejected.
        replay = client.post(
            "/auth/broker/connect/start",
            json={"broker": "UPSTOX"},
            headers={"X-Step-Up-Token": raw},
        )
        assert replay.status_code == 403

    def test_broker_callback_requires_bound_session_and_nonce(self, env):
        user_a = _seed_user(env.db, email="ca@example.com")
        user_b = _seed_user(env.db, email="cb@example.com")
        sid_a = _seed_session(env.db, user_a)
        sid_b = _seed_session(env.db, user_b)
        raw, nonce = create_broker_connect_state(
            env.db,
            user_id=user_a.id,
            session_id=sid_a,
            broker="UPSTOX",
            connection_id=None,
        )
        env.db.commit()

        # No session at all -> invalid state.
        anon = env.make_client()
        resp = anon.get(
            "/auth/callback",
            params={"code": "c", "state": raw},
            cookies={"broker_connect_nonce": nonce},
            follow_redirects=False,
        )
        assert resp.status_code == 400

        # Another user's session -> invalid state.
        other = env.make_client()
        resp = other.get(
            "/auth/callback",
            params={"code": "c", "state": raw},
            cookies={"session_id": sid_b, "broker_connect_nonce": nonce},
            follow_redirects=False,
        )
        assert resp.status_code == 400

        # Correct session but missing nonce -> invalid state (browser bound).
        own = env.make_client()
        resp = own.get(
            "/auth/callback",
            params={"code": "c", "state": raw},
            cookies={"session_id": sid_a},
            follow_redirects=False,
        )
        assert resp.status_code == 400

        # State still unconsumed after rejected attempts.
        row = env.db.query(BrokerConnectOAuthState).one()
        env.db.refresh(row)
        assert row.consumed_at is None

    def test_broker_callback_fails_closed_when_connection_lacks_credentials(
        self, env
    ):
        user = _seed_user(env.db, email="nocreds@example.com")
        sid = _seed_session(env.db, user)
        # Data-only connection (no API credentials stored).
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user.id,
            broker="UPSTOX",
            broker_account_id="data-only",
            status="connected",
        )
        env.db.add(conn)
        env.db.commit()
        raw, nonce = create_broker_connect_state(
            env.db,
            user_id=user.id,
            session_id=sid,
            broker="UPSTOX",
            connection_id=conn.id,
        )
        env.db.commit()
        client = env.make_client()
        client.cookies.set("session_id", sid)
        client.cookies.set("broker_connect_nonce", nonce)
        resp = client.get(
            "/auth/callback",
            params={"code": "auth-code", "state": raw},
            follow_redirects=False,
        )
        assert resp.status_code == 307
        assert resp.headers["location"].endswith(
            "?login_error=broker_connection_failed"
        )
        assert "auth-code" not in resp.headers["location"]
        assert env.db.query(BrokerToken).count() == 0
        env.db.refresh(conn)
        assert conn.status == "connected"
        assert conn.broker_account_id == "data-only"

    def test_broker_callback_success_attaches_only_to_owned_connection_and_session(
        self, env, monkeypatch
    ):
        user = _seed_user(env.db, email="success@example.com")
        sid = _seed_session(env.db, user)
        conn = store_credentials(
            env.db, user.id, "UPSTOX", "own-key", "own-secret"
        )
        env.db.commit()
        raw, nonce = create_broker_connect_state(
            env.db,
            user_id=user.id,
            session_id=sid,
            broker="UPSTOX",
            connection_id=conn.id,
            return_path="/settings",
        )
        env.db.commit()

        mock_adapter = MagicMock()
        mock_adapter.exchange_authorization_code = AsyncMock(
            return_value="broker-token-abc"
        )
        mock_adapter.get_profile = AsyncMock(
            return_value={"data": {"user_id": "broker-acct-1", "is_active": True}}
        )
        mock_adapter.extract_account_id = MagicMock(return_value="broker-acct-1")
        mock_gw = MagicMock()
        mock_gw.create.return_value = mock_adapter
        monkeypatch.setattr("app.routers.auth.gateway", mock_gw)

        client = env.make_client()
        client.cookies.set("session_id", sid)
        client.cookies.set("broker_connect_nonce", nonce)
        resp = client.get(
            "/auth/callback",
            params={"code": "auth-code", "state": raw},
            follow_redirects=False,
        )
        assert resp.status_code == 307, resp.text
        assert resp.headers["location"] == f"{settings.FRONTEND_ORIGIN}/settings"

        env.db.expire_all()
        updated_conn = (
            env.db.query(BrokerConnection)
            .filter(BrokerConnection.id == conn.id)
            .one()
        )
        assert updated_conn.status == "connected"
        assert updated_conn.broker_account_id == "broker-acct-1"

        tokens = env.db.query(BrokerToken).all()
        assert len(tokens) == 1
        assert tokens[0].connection_id == conn.id
        assert tokens[0].session_hash == hash_session_id(sid)
        assert tokens[0].broker_token_encrypted not in (None, "broker-token-abc")

        session_row = (
            env.db.query(UserSession)
            .filter(UserSession.session_hash == hash_session_id(sid))
            .one()
        )
        assert session_row.broker_connection_id == conn.id
        # Broker token is only retrievable by this bound broker session, never
        # by another session or a platform marker.
        assert token_store.get_token(sid) == "broker-token-abc"
        assert token_store.get_token(f"upstox:{user.id}:other") is None

        # User's own credentials were used for token exchange/profile.
        first_call_kwargs = mock_gw.create.call_args_list[0].kwargs
        assert first_call_kwargs.get("api_key") == "own-key"
        assert first_call_kwargs.get("api_secret") == "own-secret"


# ---------------------------------------------------------------------------
# Priority B: TOTP replay prevention + atomic recovery consumption
# ---------------------------------------------------------------------------


class TestTotpReplayPrevention:
    def test_counter_accepts_only_strictly_newer_steps(self, db):
        user = _seed_user(db)
        secret = generate_totp_secret()
        now = 1_800_000_000.0
        c0 = match_totp_counter(secret, totp_code(secret, timestamp=now), timestamp=now)
        assert c0 is not None
        assert accept_totp_counter(db, user.id, c0) is True
        db.commit()
        # Same step replay and older step both rejected.
        assert accept_totp_counter(db, user.id, c0) is False
        assert accept_totp_counter(db, user.id, c0 - 1) is False
        # Strictly newer step accepted.
        assert accept_totp_counter(db, user.id, c0 + 1) is True
        db.commit()
        db.refresh(user)
        assert user.last_totp_counter == c0 + 1

    def test_failed_mfa_verify_does_not_consume_counter_or_recovery(self, env):
        secret = generate_totp_secret()
        codes = generate_recovery_codes()
        hashes = [hash_recovery_code(c) for c in codes]
        user = _seed_user(
            env.db,
            email="replay@example.com",
            mfa_enabled=True,
            mfa_secret=secret,
            recovery_hashes=hashes,
        )
        client = env.make_client()

        def challenge():
            resp = _login_email(client, user.email, PASSWORD)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["mfa_required"] is True
            return body["challenge_token"]

        # Wrong TOTP: rejected, counter not advanced.
        bad = client.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge(), "code": "000000"},
        )
        assert bad.status_code == 401
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert fresh.last_totp_counter is None
        assert len(load_recovery_hashes(fresh)) == len(hashes)

        # Valid TOTP succeeds and persists its time-step counter.
        code = totp_code(secret)
        expected_counter = int(__import__("time").time() // 30)
        ok = client.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge(), "code": code},
        )
        assert ok.status_code == 200, ok.text
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert fresh.last_totp_counter in {
            expected_counter - 1,
            expected_counter,
            expected_counter + 1,
        }

        # Replaying the same code on a new challenge is rejected.
        replay = client.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge(), "code": code},
        )
        assert replay.status_code == 401

        # Wrong recovery code rejected, recovery hashes untouched.
        wrong_recovery = client.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge(), "recovery_code": codes[0] + "x"},
        )
        assert wrong_recovery.status_code == 401
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert len(load_recovery_hashes(fresh)) == len(hashes)

        # Valid recovery code works once then is rejected.
        rec = client.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge(), "recovery_code": codes[0]},
        )
        assert rec.status_code == 200, rec.text
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert len(load_recovery_hashes(fresh)) == len(hashes) - 1

    def test_atomic_recovery_consumption_only_one_winner(self, db):
        codes = generate_recovery_codes()
        hashes = [hash_recovery_code(c) for c in codes]
        user = _seed_user(db, recovery_hashes=hashes)

        def matcher(stored):
            return verify_and_remove_recovery_code(stored, codes[0])

        assert consume_recovery_code_atomic(db, user.id, matcher) is True
        db.commit()
        assert consume_recovery_code_atomic(db, user.id, matcher) is False
        db.refresh(user)
        stored = load_recovery_hashes(user)
        assert len(stored) == len(hashes) - 1
        assert hash_recovery_code(codes[0]) not in stored


# ---------------------------------------------------------------------------
# Priority C: recovery codes + password policy
# ---------------------------------------------------------------------------


class TestRecoveryCodesAndPasswordPolicy:
    def test_recovery_codes_have_128_bits_entropy_and_legacy_compat(self):
        codes = generate_recovery_codes()
        assert len(codes) == 8
        assert len(set(codes)) == 8
        for code in codes:
            norm = "".join(ch for ch in code.lower() if ch.isalnum())
            assert len(norm) == 32  # 16 bytes = 128 bits hex
            assert len(code.split("-")) == 8
            assert all(len(group) == 4 for group in code.split("-"))

        # Legacy 8-hex-char recovery code hashes remain verifiable.
        legacy = "a1b2c3d4"
        legacy_hash = hashlib.sha256(legacy.encode()).hexdigest()
        ok, remaining = verify_and_remove_recovery_code([legacy_hash], legacy)
        assert ok is True
        assert remaining == []

    def test_regenerate_invalidates_old_codes(self, env):
        secret = generate_totp_secret()
        codes = generate_recovery_codes()
        user = _seed_user(
            env.db,
            email="regen@example.com",
            mfa_enabled=True,
            mfa_secret=secret,
            recovery_hashes=[hash_recovery_code(c) for c in codes],
        )
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)

        # Missing and wrong-purpose proofs are rejected without changing codes.
        assert client.post("/auth/mfa/recovery-codes/regenerate").status_code == 403
        wrong_raw, _ttl = issue_step_up_proof(
            env.db,
            user_id=user.id,
            session_id=sid,
            purpose="mfa_enroll",
        )
        env.db.commit()
        wrong = client.post(
            "/auth/mfa/recovery-codes/regenerate",
            headers={"X-Step-Up-Token": wrong_raw},
        )
        assert wrong.status_code == 403

        raw, _ttl = issue_step_up_proof(
            env.db,
            user_id=user.id,
            session_id=sid,
            purpose="mfa_recovery_regenerate",
        )
        env.db.commit()
        resp = client.post(
            "/auth/mfa/recovery-codes/regenerate",
            headers={"X-Step-Up-Token": raw},
        )
        assert resp.status_code == 200, resp.text
        new_codes = resp.json()["recovery_codes"]
        assert len(new_codes) == 8
        assert all(c not in codes for c in new_codes)
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        old_ok, _ = verify_and_remove_recovery_code(
            load_recovery_hashes(fresh), codes[0]
        )
        assert old_ok is False
        new_ok, _ = verify_and_remove_recovery_code(
            load_recovery_hashes(fresh), new_codes[0]
        )
        assert new_ok is True

    def test_mfa_disable_invalidates_recovery_codes_and_clears_secret(self, env):
        secret = generate_totp_secret()
        codes = generate_recovery_codes()
        user = _seed_user(
            env.db,
            email="disable@example.com",
            mfa_enabled=True,
            mfa_secret=secret,
            recovery_hashes=[hash_recovery_code(c) for c in codes],
        )
        sid = _seed_session(env.db, user)
        raw, _ttl = issue_step_up_proof(
            env.db,
            user_id=user.id,
            session_id=sid,
            purpose="mfa_disable",
        )
        env.db.commit()
        client = env.make_client()
        client.cookies.set("session_id", sid)
        resp = client.post(
            "/auth/mfa/disable", headers={"X-Step-Up-Token": raw}
        )
        assert resp.status_code == 200, resp.text
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert fresh.mfa_enabled is False
        assert fresh.mfa_secret_encrypted is None
        assert fresh.last_totp_counter is None
        assert load_recovery_hashes(fresh) == []

    def test_password_policy_min_15_no_composition_no_transform(self):
        # 14 chars rejected; 15-char all-lowercase passphrase accepted.
        with pytest.raises(ValueError):
            validate_password("abcdefghijklmn")  # 14
        validate_password("abcdefghijklmno")  # 15, no composition rules
        with pytest.raises(ValueError):
            validate_password("a" * 129)
        with pytest.raises(ValueError):
            validate_password("passwordpassword")  # common 16-char
        with pytest.raises(ValueError):
            validate_password("alice has a long passphrase", email="alice@example.com")
        # Input is not trimmed or transformed.
        with pytest.raises(ValueError):
            validate_password("  short  ")
        validate_password("  spaced passphrase  ")

    def test_register_enforces_min_15_and_accepts_15_passphrase(self, env):
        too_short = env.client.post(
            "/auth/register",
            json={"email": "p14@example.com", "password": "abcdefghijklmn"},
        )
        assert too_short.status_code == 422
        ok = env.client.post(
            "/auth/register",
            json={"email": "p15@example.com", "password": "abcdefghijklmno"},
        )
        assert ok.status_code == 200, ok.text

    def test_reset_and_change_password_enforce_min_15(self, env):
        user = _seed_user(env.db, email="policyreset@example.com")
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)

        # 14 characters rejected on change-password; existing password remains.
        change_short = client.post(
            "/auth/change-password",
            json={"current_password": PASSWORD, "new_password": "abcdefghijklmn"},
        )
        assert change_short.status_code == 422

        # 14 characters rejected on reset-password without consuming the token.
        raw_reset = issue_email_token(
            env.db,
            user.id,
            PASSWORD_RESET_PURPOSE,
            timedelta(minutes=30),
        )
        env.db.commit()
        reset_short = client.post(
            "/auth/reset-password",
            json={"token": raw_reset, "new_password": "abcdefghijklmn"},
        )
        assert reset_short.status_code == 422
        reset_ok = client.post(
            "/auth/reset-password",
            json={"token": raw_reset, "new_password": "abcdefghijklmno"},
        )
        assert reset_ok.status_code == 200, reset_ok.text


# ---------------------------------------------------------------------------
# Priority D: step-up proofs
# ---------------------------------------------------------------------------


class TestStepUpProofs:
    def test_service_binding_replay_expiry(self, db):
        user_a = _seed_user(db)
        user_b = _seed_user(db)
        sid_a = _seed_session(db, user_a)
        sid_b = _seed_session(db, user_b)

        raw, ttl = issue_step_up_proof(
            db, user_id=user_a.id, session_id=sid_a, purpose="mfa_enable"
        )
        db.commit()
        assert 1 <= ttl <= 300
        row = db.query(StepUpProof).one()
        assert row.token_hash == hashlib.sha256(raw.encode()).hexdigest()
        assert row.token_hash != raw

        # Wrong user / session / purpose all rejected.
        assert not consume_step_up_proof(
            db, raw, user_id=user_b.id, session_id=sid_b, purpose="mfa_enable"
        )
        assert not consume_step_up_proof(
            db, raw, user_id=user_a.id, session_id=sid_b, purpose="mfa_enable"
        )
        assert not consume_step_up_proof(
            db, raw, user_id=user_a.id, session_id=sid_a, purpose="mfa_disable"
        )
        # Correct binding consumes once.
        assert consume_step_up_proof(
            db, raw, user_id=user_a.id, session_id=sid_a, purpose="mfa_enable"
        )
        db.commit()
        assert not consume_step_up_proof(
            db, raw, user_id=user_a.id, session_id=sid_a, purpose="mfa_enable"
        )

        # Expired proof rejected.
        raw2, _ = issue_step_up_proof(
            db, user_id=user_a.id, session_id=sid_a, purpose="mfa_enable",
            ttl_seconds=99999,  # clamped to <= 300
        )
        db.commit()
        db.rollback()
        raw3, ttl3 = issue_step_up_proof(
            db, user_id=user_a.id, session_id=sid_a, purpose="mfa_enable",
            ttl_seconds=99999,
        )
        assert ttl3 <= 300
        db.commit()
        row2 = (
            db.query(StepUpProof)
            .filter(StepUpProof.token_hash == hashlib.sha256(raw3.encode()).hexdigest())
            .one()
        )
        row2.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        assert not consume_step_up_proof(
            db, raw3, user_id=user_a.id, session_id=sid_a, purpose="mfa_enable"
        )

    def test_require_step_up_raises_403(self, db):
        user = _seed_user(db)
        sid = _seed_session(db, user)
        with pytest.raises(Exception) as exc:
            require_step_up(
                db, None, user_id=user.id, session_id=sid, purpose="broker_credentials"
            )
        assert getattr(exc.value, "status_code", None) == 403

    def test_step_up_endpoint_password_and_mfa_second_factor(self, env):
        # Password account without MFA: password primary factor only.
        user = _seed_user(env.db, email="pw@example.com")
        client = env.make_client()
        assert _login_email(client, user.email, PASSWORD).status_code == 200

        wrong = client.post(
            "/auth/step-up",
            json={"purpose": "broker_credentials", "password": "WrongPasswordLong123"},
        )
        assert wrong.status_code == 401
        ok = client.post(
            "/auth/step-up",
            json={"purpose": "broker_credentials", "password": PASSWORD},
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["ok"] is True
        assert body["purpose"] == "broker_credentials"
        assert 1 <= body["expires_in"] <= 300
        assert body["step_up_token"]

        # Passwordless OAuth-only account fails closed.
        oauth_user = _seed_user(env.db, password=None, identity_source="upstox")
        oauth_sid = _seed_session(env.db, oauth_user)
        oauth_client = env.make_client()
        oauth_client.cookies.set("session_id", oauth_sid)
        pwless = oauth_client.post(
            "/auth/step-up",
            json={"purpose": "analytics_token", "password": "anything"},
        )
        assert pwless.status_code == 403

    def test_step_up_mfa_requires_second_factor_and_preserves_state_on_failure(
        self, env
    ):
        secret = generate_totp_secret()
        codes = generate_recovery_codes()
        hashes = [hash_recovery_code(c) for c in codes]
        user = _seed_user(
            env.db,
            email="mfa2@example.com",
            mfa_enabled=True,
            mfa_secret=secret,
            recovery_hashes=hashes,
        )
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)

        # Password only rejected.
        pw_only = client.post(
            "/auth/step-up",
            json={"purpose": "mfa_recovery_regenerate", "password": PASSWORD},
        )
        assert pw_only.status_code == 401

        # Wrong TOTP rejected, state untouched.
        wrong_code = "000000" if totp_code(secret) != "000000" else "111111"
        bad_code = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_recovery_regenerate",
                "password": PASSWORD,
                "code": wrong_code,
            },
        )
        assert bad_code.status_code == 401
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert fresh.last_totp_counter is None
        assert len(load_recovery_hashes(fresh)) == len(hashes)

        # Wrong recovery rejected, recovery hashes untouched.
        bad_rec = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_disable",
                "password": PASSWORD,
                "recovery_code": "dead-beef",
            },
        )
        assert bad_rec.status_code == 401
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert len(load_recovery_hashes(fresh)) == len(hashes)

        # Valid TOTP second factor succeeds and persists counter.
        totp_ok = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_recovery_regenerate",
                "password": PASSWORD,
                "code": totp_code(secret),
            },
        )
        assert totp_ok.status_code == 200, totp_ok.text
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert fresh.last_totp_counter is not None

        # Replaying same TOTP for a new step-up is rejected.
        replay = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_disable",
                "password": PASSWORD,
                "code": totp_code(secret),
            },
        )
        assert replay.status_code == 401

        # Recovery code second factor works once and is consumed.
        rec_ok = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_recovery_regenerate",
                "password": PASSWORD,
                "recovery_code": codes[0],
            },
        )
        assert rec_ok.status_code == 200, rec_ok.text
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert len(load_recovery_hashes(fresh)) == len(hashes) - 1

    def test_sensitive_routes_require_matching_step_up_and_single_use(self, env):
        user = _seed_user(env.db, email="protected@example.com")
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)
        payload = {
            "broker": "UPSTOX",
            "api_key": "k",
            "api_secret": "s",
        }

        # No proof -> 403.
        assert client.post("/auth/connect", json=payload).status_code == 403

        # Wrong purpose -> 403.
        wrong_raw, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=sid, purpose="analytics_token"
        )
        env.db.commit()
        assert (
            client.post(
                "/auth/connect",
                json=payload,
                headers={"X-Step-Up-Token": wrong_raw},
            ).status_code
            == 403
        )

        # Expired proof -> 403.
        expired_raw, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=sid, purpose="broker_credentials"
        )
        env.db.commit()
        row = (
            env.db.query(StepUpProof)
            .filter(StepUpProof.token_hash == hashlib.sha256(expired_raw.encode()).hexdigest())
            .one()
        )
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        env.db.commit()
        assert (
            client.post(
                "/auth/connect",
                json=payload,
                headers={"X-Step-Up-Token": expired_raw},
            ).status_code
            == 403
        )

        # Proof bound to another session -> 403.
        other_sid = _seed_session(env.db, user)
        other_raw, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=other_sid, purpose="broker_credentials"
        )
        env.db.commit()
        assert (
            client.post(
                "/auth/connect",
                json=payload,
                headers={"X-Step-Up-Token": other_raw},
            ).status_code
            == 403
        )

        # Correct proof succeeds once; replay is rejected.
        raw, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=sid, purpose="broker_credentials"
        )
        env.db.commit()
        auth_rate_limiter.reset()
        ok = client.post(
            "/auth/connect", json=payload, headers={"X-Step-Up-Token": raw}
        )
        assert ok.status_code == 200, ok.text
        auth_rate_limiter.reset()
        replay = client.post(
            "/auth/connect", json=payload, headers={"X-Step-Up-Token": raw}
        )
        assert replay.status_code == 403

    def test_analytics_token_routes_require_matching_step_up(self, env):
        user = _seed_user(env.db, email="analyticsstep@example.com")
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)
        payload = {"broker": "UPSTOX", "analytics_token": "secret-token-value"}

        # Missing proof -> 403 on store and delete.
        assert (
            client.post("/auth/connect-analytics-token", json=payload).status_code
            == 403
        )
        assert (
            client.delete("/auth/analytics-token?broker=UPSTOX").status_code == 403
        )

        # Wrong-purpose proof -> 403.
        wrong_raw, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=sid, purpose="mfa_enroll"
        )
        env.db.commit()
        assert (
            client.post(
                "/auth/connect-analytics-token",
                json=payload,
                headers={"X-Step-Up-Token": wrong_raw},
            ).status_code
            == 403
        )

        # Correct proof succeeds once; replay is rejected.
        raw, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=sid, purpose="analytics_token"
        )
        env.db.commit()
        ok = client.post(
            "/auth/connect-analytics-token",
            json=payload,
            headers={"X-Step-Up-Token": raw},
        )
        assert ok.status_code == 200, ok.text
        replay = client.post(
            "/auth/connect-analytics-token",
            json=payload,
            headers={"X-Step-Up-Token": raw},
        )
        assert replay.status_code == 403

        # Delete requires its own fresh proof.
        raw_delete, _ = issue_step_up_proof(
            env.db, user_id=user.id, session_id=sid, purpose="analytics_token"
        )
        env.db.commit()
        deleted = client.delete(
            "/auth/analytics-token?broker=UPSTOX",
            headers={"X-Step-Up-Token": raw_delete},
        )
        assert deleted.status_code == 200, deleted.text

    def test_mfa_enroll_enable_disable_all_require_step_up(self, env):
        user = _seed_user(env.db, email="mfastep@example.com")
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)
        assert client.post("/auth/mfa/enroll").status_code == 403
        assert client.post(
            "/auth/mfa/enable", json={"code": "000000"}
        ).status_code == 403
        assert client.post("/auth/mfa/disable").status_code == 403

    def test_mfa_disable_requires_combined_password_and_second_factor(self, env):
        secret = generate_totp_secret()
        codes = generate_recovery_codes()
        user = _seed_user(
            env.db,
            email="combined@example.com",
            mfa_enabled=True,
            mfa_secret=secret,
            recovery_hashes=[hash_recovery_code(c) for c in codes],
        )
        sid = _seed_session(env.db, user)
        client = env.make_client()
        client.cookies.set("session_id", sid)

        # Password alone cannot produce a mfa_disable proof.
        pw_only = client.post(
            "/auth/step-up",
            json={"purpose": "mfa_disable", "password": PASSWORD},
        )
        assert pw_only.status_code == 401
        # Wrong password + valid recovery code cannot produce a proof.
        wrong_pw = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_disable",
                "password": "WrongPasswordLong123",
                "recovery_code": codes[0],
            },
        )
        assert wrong_pw.status_code == 401
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert len(load_recovery_hashes(fresh)) == len(codes)

        # Combined password + recovery code yields a single-use proof.
        combined = client.post(
            "/auth/step-up",
            json={
                "purpose": "mfa_disable",
                "password": PASSWORD,
                "recovery_code": codes[0],
            },
        )
        assert combined.status_code == 200, combined.text
        token = combined.json()["step_up_token"]
        disabled = client.post(
            "/auth/mfa/disable", headers={"X-Step-Up-Token": token}
        )
        assert disabled.status_code == 200
        env.db.expire_all()
        fresh = env.db.query(User).filter(User.id == user.id).one()
        assert fresh.mfa_enabled is False


# ---------------------------------------------------------------------------
# Priority E: readiness + sanitized OAuth error redirects
# ---------------------------------------------------------------------------


class TestReadinessAndErrorSanitization:
    def test_readiness_not_configured_unavailable_and_configured(self, env, monkeypatch):
        reset_email_sender()
        not_configured = env.client.get("/readiness")
        assert not_configured.status_code == 503
        data = not_configured.json()
        assert data["status"] == "degraded"
        assert data["checks"]["email_delivery"] == {
            "configured": False,
            "status": "not_configured",
        }

        # Configured sender -> ready.
        set_email_sender(_RecordingSender())
        configured = env.client.get("/readiness")
        assert configured.status_code == 200
        assert configured.json()["status"] == "ready"
        assert configured.json()["checks"]["email_delivery"] == {
            "configured": True,
            "status": "configured",
        }

        # Unavailable email delivery -> degraded.
        import app.services.email_delivery as email_mod

        monkeypatch.setattr(
            email_mod,
            "get_email_delivery_readiness",
            lambda: {"configured": False, "status": "unavailable"},
        )
        unavailable = env.client.get("/readiness")
        assert unavailable.status_code == 503
        assert unavailable.json()["status"] == "degraded"
        assert unavailable.json()["checks"]["email_delivery"] == {
            "configured": False,
            "status": "unavailable",
        }

    def test_oauth_error_redirect_uses_safe_internal_code_only(self, env):
        raw_error = "invalid_request: internal stack trace secret-client-id"
        resp = env.client.get(
            "/auth/callback", params={"error": raw_error}, follow_redirects=False
        )
        assert resp.status_code == 307
        location = resp.headers["location"]
        assert location == f"{settings.FRONTEND_ORIGIN}?login_error=authorization_denied"
        assert "secret-client-id" not in location
        assert "stack" not in location
        # Clearing both short-lived nonce cookies.
        cleared = "; ".join(resp.headers.get_list("set-cookie")).lower()
        assert "oauth_state_nonce=" in cleared
        assert "broker_connect_nonce=" in cleared

    def test_invalid_state_and_missing_code_use_generic_messages(self, env):
        bad_state = env.client.get(
            "/auth/callback",
            params={"code": "secret-code-value", "state": "not-a-real-state"},
            follow_redirects=False,
        )
        assert bad_state.status_code == 400
        assert bad_state.json()["detail"] == "Invalid or expired OAuth state"
        assert "secret-code-value" not in bad_state.text
