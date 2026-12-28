"""P0 account-security remediation regression suite (F-01/F-02/F-03/F-04).

F-01 — account pre-hijacking and verification:
  * pending accounts until email verified, hashed single-use expiring tokens,
    atomic consume, resend invalidation, non-enumerating generic responses,
    IntegrityError handling, legacy account owner-claim, strict Google claims
    and authenticated Google linking.
F-02 — auth anti-automation:
  * progressive per-IP + keyed-hash per-account throttling, trusted-proxy-aware
    client IP, 429 + Retry-After, fail-closed 503, recovery (no lockout).
F-03 — DB-backed session/broker-token validity:
  * platform identity markers are never broker tokens, DB is authoritative
    even on cache hits, cross-user token retrieval denied, WS handshake and
    periodic revalidation.
F-04 — status/me/logout work from the DB after cache loss/restart.

All tests use isolated in-memory SQLite and a recording email sender; no
real email or broker/network calls are made.
"""

from __future__ import annotations

import base64
import json
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

import app.db as db_module
import app.routers.auth as auth_mod
from app.config import settings
from app.crypto import encrypt
from app.db import Base, get_db
from app.identity import (
    CLAIM_ACCOUNT_PURPOSE,
    VERIFY_EMAIL_PURPOSE,
    BrokerConnection,
    BrokerToken,
    EmailVerificationToken,
    GoogleAccountLinkRequiredError,
    User,
    UserSession,
    consume_email_token,
    create_session_record,
    hash_email_token,
    hash_password,
    hash_session_id,
    issue_email_token,
    link_google_to_user,
    resolve_broker_token_for_session,
    resolve_session,
    revoke_session,
    verify_password,
)
from app.main import app
from app.routers import chains, live_gex
from app.routers.auth import (
    GENERIC_CLAIM_RESPONSE,
    GENERIC_REGISTER_RESPONSE,
    GENERIC_RESEND_RESPONSE,
)
from app.services import token_store
from app.services.email_delivery import (
    EmailDeliveryResult,
    EmailDeliveryStatus,
    EmailMessage,
    deliver_email,
    get_email_delivery_readiness,
    reset_email_sender,
    set_email_sender,
)
from app.services.rate_limiter import (
    AuthRateLimiter,
    AuthRateLimitRule,
    auth_rate_limiter,
    enforce_auth_rate_limit,
    get_client_ip,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _RecordingEmailSender:
    """In-memory capture sender for verification/claim emails (no real email)."""

    configured = True

    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        return EmailDeliveryResult(
            accepted=True, status=EmailDeliveryStatus.ACCEPTED
        )

    def last_token(self) -> str | None:
        for message in reversed(self.messages):
            match = re.search(r"#token=([A-Za-z0-9_\-]+)", message.text_body)
            if match:
                return match.group(1)
        return None


class _RejectingEmailSender:
    """Captures the message but reports delivery rejection (no real email)."""

    configured = True

    def __init__(self, *, raise_error: bool = False, raw_result=None):
        self.messages = []
        self.raise_error = raise_error
        self.raw_result = raw_result

    def send(self, message):
        self.messages.append(message)
        if self.raise_error:
            raise RuntimeError("provider unavailable")
        if self.raw_result is not None:
            return self.raw_result
        return EmailDeliveryResult(
            accepted=False,
            status=EmailDeliveryStatus.FAILED,
            error_type="ProviderRejected",
        )

    def last_token(self) -> str | None:
        for message in reversed(self.messages):
            match = re.search(r"#token=([A-Za-z0-9_\-]+)", message.text_body)
            if match:
                return match.group(1)
        return None


@pytest.fixture
def env(monkeypatch):
    """Isolated in-memory DB shared by app.db, auth router, and overrides."""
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
    sender = _RecordingEmailSender()
    set_email_sender(sender)
    try:
        yield SimpleNamespace(
            client=TestClient(app),
            db=db,
            sender=sender,
            Session=TestSession,
            engine=engine,
        )
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _register(client, email="user@example.com", password="Password123!Long"):
    return client.post(
        "/auth/register",
        json={"email": email, "password": password, "display_name": "User"},
    )


def _login(client, email, password):
    return client.post(
        "/auth/login-email", json={"email": email, "password": password}
    )


def _seed_user(
    db,
    *,
    email=None,
    password="Password123!Long",
    status="active",
    email_verified=True,
    google_sub=None,
    google_linked_at=None,
    google_email_verified=None,
    identity_source="email",
):
    user = User(
        id=str(uuid4()),
        email=email or f"user-{uuid4().hex[:8]}@example.com",
        password_hash=hash_password(password) if password else None,
        display_name="Seed User",
        status=status,
        identity_source=identity_source,
        email_verified_at=(
            datetime.now(timezone.utc) if email_verified else None
        ),
        google_sub=google_sub,
        google_linked_at=google_linked_at,
        google_email_verified=google_email_verified,
    )
    db.add(user)
    db.flush()
    return user


def _seed_broker_identity(db, *, token="broker-token-abc", status="active"):
    """Create user + owned BrokerConnection + BrokerToken + UserSession + cache."""
    user_id = str(uuid4())
    connection_id = str(uuid4())
    session_id = token_store.set_token(
        token, connection_id=connection_id, persist_to_db=False
    )
    user = User(
        id=user_id,
        status=status,
        identity_source="upstox",
        broker_provider="UPSTOX",
        broker_user_id=f"broker-{user_id[:8]}",
    )
    db.add(user)
    db.flush()
    connection = BrokerConnection(
        id=connection_id,
        user_id=user_id,
        broker="UPSTOX",
        broker_account_id=f"acct-{connection_id[:8]}",
        status="connected",
        is_default=True,
    )
    db.add(connection)
    db.flush()
    db.add(
        BrokerToken(
            connection_id=connection_id,
            session_hash=hash_session_id(session_id),
            broker_token_encrypted=encrypt(token),
        )
    )
    create_session_record(db, user_id, session_id, broker_connection_id=connection_id)
    db.commit()
    return SimpleNamespace(
        session_id=session_id,
        user_id=user_id,
        connection_id=connection_id,
        token=token,
        user=user,
        connection=connection,
    )


def _verify_register(client, sender, email="user@example.com", password="Password123!Long"):
    resp = _register(client, email, password)
    assert resp.status_code == 200
    token = sender.last_token()
    assert token
    verify = client.post("/auth/verify-email", json={"token": token})
    assert verify.status_code == 200
    return token


# ---------------------------------------------------------------------------
# F-01: registration, verification tokens, resend, claim
# ---------------------------------------------------------------------------


class TestF01RegistrationAndVerification:
    def test_register_generic_pending_hashed_token_no_session(self, env):
        resp = _register(env.client, "new@example.com", "Password123!Long")
        assert resp.status_code == 200
        assert resp.json() == GENERIC_REGISTER_RESPONSE
        assert "session_id" not in resp.json()
        assert "session_id" not in resp.cookies
        assert not resp.headers.get("set-cookie")

        user = env.db.query(User).filter(User.email == "new@example.com").one()
        assert user.status == "pending"
        assert user.email_verified_at is None
        assert user.password_hash != "Password123!Long"
        assert verify_password("Password123!Long", user.password_hash)

        raw_token = env.sender.last_token()
        assert raw_token
        rows = env.db.query(EmailVerificationToken).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.user_id == user.id
        assert row.purpose == VERIFY_EMAIL_PURPOSE
        assert row.token_hash == hash_email_token(raw_token)
        assert row.token_hash != raw_token
        assert row.used_at is None
        assert row.revoked_at is None

    def test_register_duplicate_existing_identical_generic_no_side_effects(self, env):
        first = _register(env.client, "dup@example.com", "OriginalPass123!")
        second = _register(env.client, "dup@example.com", "AttackerPass123!")
        assert first.status_code == second.status_code == 200
        assert first.content == second.content
        assert env.sender.messages and len(env.sender.messages) == 1

        user = env.db.query(User).filter(User.email == "dup@example.com").one()
        assert verify_password("OriginalPass123!", user.password_hash)
        assert not verify_password("AttackerPass123!", user.password_hash)
        assert user.status == "pending"

        # Existing verified account also gets the identical generic response.
        existing = _seed_user(env.db, email="existing@example.com", password="OldPass123!")
        env.db.commit()
        third = _register(env.client, "existing@example.com", "NewSecurePass123!")
        assert third.status_code == 200
        assert third.content == first.content
        env.db.refresh(existing)
        assert verify_password("OldPass123!", existing.password_hash)
        assert not verify_password("NewSecurePass123!", existing.password_hash)

    def test_register_integrity_error_returns_generic_without_leak(self, env, monkeypatch):
        def boom(*args, **kwargs):
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

        monkeypatch.setattr(auth_mod, "issue_email_token", boom)
        resp = _register(env.client, "race@example.com", "Password123!Long")
        assert resp.status_code == 200
        assert resp.json() == GENERIC_REGISTER_RESPONSE
        assert env.sender.messages == []
        assert env.db.query(User).filter(User.email == "race@example.com").one_or_none() is None

    def test_pending_login_checks_password_first(self, env):
        _register(env.client, "pending@example.com", "Password123!Long")
        wrong = _login(env.client, "pending@example.com", "WrongPass123!")
        assert wrong.status_code == 401
        assert wrong.json()["detail"] == "Invalid email or password"

        right = _login(env.client, "pending@example.com", "Password123!Long")
        assert right.status_code == 403
        assert "Email verification required" in right.json()["detail"]
        assert "session_id" not in right.json()

    def test_verify_email_single_use_then_login(self, env):
        raw = _verify_register(env.client, env.sender, "verify@example.com")
        user = env.db.query(User).filter(User.email == "verify@example.com").one()
        assert user.status == "active"
        assert user.email_verified_at is not None
        row = env.db.query(EmailVerificationToken).one()
        assert row.used_at is not None

        # Single use: second consumption is rejected.
        replay = env.client.post("/auth/verify-email", json={"token": raw})
        assert replay.status_code == 400
        assert env.db.query(EmailVerificationToken).one().used_at is not None

        login = _login(env.client, "verify@example.com", "Password123!Long")
        assert login.status_code == 200
        session_id = login.json()["session_id"]
        me = env.client.get("/auth/me", headers={"X-Session-Id": session_id})
        assert me.status_code == 200
        assert me.json()["email"] == "verify@example.com"
        assert me.json()["identity_source"] == "email"
        # Platform identity marker is never returned as a broker token.
        assert token_store.get_token(session_id) is None

    def test_verify_rejects_expired_and_wrong_purpose_tokens(self, env):
        user = _seed_user(
            env.db, email="expired@example.com", status="pending", email_verified=False
        )
        expired = issue_email_token(
            env.db, user.id, VERIFY_EMAIL_PURPOSE, timedelta(seconds=-1)
        )
        claim = issue_email_token(
            env.db, user.id, CLAIM_ACCOUNT_PURPOSE, timedelta(minutes=30)
        )
        env.db.commit()

        resp = env.client.post("/auth/verify-email", json={"token": expired})
        assert resp.status_code == 400
        resp = env.client.post("/auth/verify-email", json={"token": claim})
        assert resp.status_code == 400
        env.db.refresh(user)
        assert user.status == "pending"

    def test_resend_invalidates_previous_token_and_is_generic(self, env):
        _register(env.client, "resend@example.com", "Password123!Long")
        old_token = env.sender.last_token()
        assert old_token

        resp = env.client.post(
            "/auth/resend-verification", json={"email": "resend@example.com"}
        )
        assert resp.status_code == 200
        assert resp.json() == GENERIC_RESEND_RESPONSE
        new_token = env.sender.last_token()
        assert new_token and new_token != old_token
        assert len(env.sender.messages) == 2

        assert env.client.post("/auth/verify-email", json={"token": old_token}).status_code == 400
        assert env.client.post("/auth/verify-email", json={"token": new_token}).status_code == 200

        # Unknown email: identical generic response and no email sent.
        before = len(env.sender.messages)
        unknown = env.client.post(
            "/auth/resend-verification", json={"email": "nobody@example.com"}
        )
        assert unknown.status_code == 200
        assert unknown.content == resp.content
        assert len(env.sender.messages) == before

    def test_issue_revokes_prior_and_consume_is_single_use_atomic(self, env):
        user = _seed_user(
            env.db, email="atomic@example.com", status="pending", email_verified=False
        )
        raw1 = issue_email_token(
            env.db, user.id, VERIFY_EMAIL_PURPOSE, timedelta(minutes=30)
        )
        raw2 = issue_email_token(
            env.db, user.id, VERIFY_EMAIL_PURPOSE, timedelta(minutes=30)
        )
        env.db.commit()
        assert raw1 != raw2

        rows = env.db.query(EmailVerificationToken).order_by(EmailVerificationToken.id).all()
        assert len(rows) == 2
        assert rows[0].revoked_at is not None
        assert rows[1].revoked_at is None
        assert all(r.token_hash not in (raw1, raw2) for r in rows)

        assert consume_email_token(env.db, raw1, VERIFY_EMAIL_PURPOSE) is None
        # Wrong purpose does not consume the token.
        assert consume_email_token(env.db, raw2, CLAIM_ACCOUNT_PURPOSE) is None
        assert consume_email_token(env.db, raw2, VERIFY_EMAIL_PURPOSE) == user.id
        env.db.commit()
        # Second consumption of the same raw token fails (conditional update).
        assert consume_email_token(env.db, raw2, VERIFY_EMAIL_PURPOSE) is None


class TestF01EmailDeliveryContract:
    def test_noop_sender_is_never_success_and_reports_not_configured(self):
        reset_email_sender()
        assert get_email_delivery_readiness() == {
            "configured": False,
            "status": "not_configured",
        }
        result = deliver_email(
            EmailMessage(to="user@example.com", subject="s", text_body="b")
        )
        assert result.accepted is False
        assert result.status is EmailDeliveryStatus.NOT_CONFIGURED

    def test_register_with_noop_sender_leaves_no_token_or_pending_account(self, env):
        reset_email_sender()
        resp = _register(env.client, "noop@example.com", "Password123!Long")
        assert resp.status_code == 200
        assert resp.json() == GENERIC_REGISTER_RESPONSE
        assert (
            env.db.query(User).filter(User.email == "noop@example.com").one_or_none()
            is None
        )
        assert env.db.query(EmailVerificationToken).all() == []

    def test_register_failed_delivery_leaves_no_token_or_pending_account(self, env):
        rejecting = _RejectingEmailSender(raise_error=True)
        set_email_sender(rejecting)
        resp = _register(env.client, "failed@example.com", "Password123!Long")
        assert resp.status_code == 200
        assert resp.json() == GENERIC_REGISTER_RESPONSE
        assert rejecting.last_token()  # a token was generated...
        assert (
            env.db.query(User).filter(User.email == "failed@example.com").one_or_none()
            is None
        )
        assert env.db.query(EmailVerificationToken).all() == []  # ...but not left usable

    def test_resend_failed_delivery_revokes_new_token(self, env):
        _register(env.client, "resendfail@example.com", "Password123!Long")
        old_token = env.sender.last_token()
        assert old_token

        rejecting = _RejectingEmailSender()
        set_email_sender(rejecting)
        resp = env.client.post(
            "/auth/resend-verification", json={"email": "resendfail@example.com"}
        )
        assert resp.status_code == 200
        assert resp.json() == GENERIC_RESEND_RESPONSE
        new_token = rejecting.last_token()
        assert new_token and new_token != old_token
        assert env.client.post("/auth/verify-email", json={"token": new_token}).status_code == 400
        assert env.client.post("/auth/verify-email", json={"token": old_token}).status_code == 400
        rows = env.db.query(EmailVerificationToken).all()
        assert rows and all(row.revoked_at is not None for row in rows)

    def test_claim_failed_delivery_revokes_new_token(self, env):
        user = _seed_user(
            env.db,
            email="claimfail@example.com",
            password="OldPass123!",
            status="active",
            email_verified=False,
        )
        env.db.commit()
        rejecting = _RejectingEmailSender()
        set_email_sender(rejecting)
        resp = env.client.post(
            "/auth/claim/request", json={"email": "claimfail@example.com"}
        )
        assert resp.status_code == 200
        assert resp.json() == GENERIC_CLAIM_RESPONSE
        token = rejecting.last_token()
        assert token
        complete = env.client.post(
            "/auth/claim/complete",
            json={"token": token, "new_password": "BrandNewSecurePass123!"},
        )
        assert complete.status_code == 400
        rows = (
            env.db.query(EmailVerificationToken)
            .filter(EmailVerificationToken.user_id == user.id)
            .all()
        )
        assert rows and all(row.revoked_at is not None for row in rows)

    def test_sender_exception_missing_or_malformed_result_is_failure(self, env):
        rejecting = _RejectingEmailSender(raise_error=True)
        set_email_sender(rejecting)
        failed = deliver_email(
            EmailMessage(to="u@example.com", subject="s", text_body="SECRET-RAW-TOKEN")
        )
        assert failed.accepted is False
        assert failed.status is EmailDeliveryStatus.FAILED
        assert failed.error_type == "RuntimeError"

        class _NoneResultSender:
            configured = True

            def send(self, message):
                return None

        set_email_sender(_NoneResultSender())
        result = deliver_email(
            EmailMessage(to="u@example.com", subject="s", text_body="b")
        )
        assert result.accepted is False
        assert result.status is EmailDeliveryStatus.FAILED
        assert result.error_type == "InvalidSenderResult"

        class _FalseSuccessSender:
            configured = True

            def send(self, message):
                # Claims accepted while reporting not_configured: must fail.
                return EmailDeliveryResult(
                    accepted=True, status=EmailDeliveryStatus.NOT_CONFIGURED
                )

        set_email_sender(_FalseSuccessSender())
        result = deliver_email(
            EmailMessage(to="u@example.com", subject="s", text_body="b")
        )
        assert result.accepted is False
        assert result.status is not EmailDeliveryStatus.ACCEPTED

    def test_delivery_failure_logs_do_not_leak_token_or_body(self, env, caplog):
        set_email_sender(_RejectingEmailSender(raise_error=True))
        with caplog.at_level("DEBUG"):
            deliver_email(
                EmailMessage(
                    to="u@example.com",
                    subject="s",
                    text_body="SECRET-RAW-TOKEN-VALUE",
                )
            )
        assert "SECRET-RAW-TOKEN-VALUE" not in caplog.text
        assert "u@example.com" not in caplog.text

    def test_readiness_reports_email_status_without_secrets(self, env):
        resp = env.client.get("/readiness")
        assert resp.status_code == 200
        data = resp.json()
        email_readiness = data["checks"]["email_delivery"]
        assert set(email_readiness) == {"configured", "status"}
        assert email_readiness == {"configured": True, "status": "configured"}
        assert "resendfail" not in resp.text
        assert "@example.com" not in resp.text

        reset_email_sender()
        resp = env.client.get("/readiness")
        # Required auth operations depend on email delivery: not_configured
        # must make the service report degraded (503).
        assert resp.status_code == 503
        assert resp.json()["status"] == "degraded"
        assert resp.json()["checks"]["email_delivery"] == {
            "configured": False,
            "status": "not_configured",
        }


class TestF01LegacyClaimFlow:
    def test_legacy_password_account_rejected_until_owner_claim(self, env):
        user = _seed_user(
            env.db,
            email="legacy@example.com",
            password="OldPass123!",
            status="active",
            email_verified=False,
            google_sub="legacy-google-sub",
            google_linked_at=None,
            google_email_verified=None,
        )
        # Legacy active session + broker token that must be invalidated on claim.
        userId = user.id
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=userId,
            broker="UPSTOX",
            broker_account_id="legacy-acct",
            status="connected",
            is_default=True,
        )
        env.db.add(conn)
        env.db.flush()
        legacy_session = token_store.set_token(
            "legacy-broker-token", connection_id=conn.id, persist_to_db=False
        )
        env.db.add(
            BrokerToken(
                connection_id=conn.id,
                session_hash=hash_session_id(legacy_session),
                broker_token_encrypted=encrypt("legacy-broker-token"),
            )
        )
        create_session_record(env.db, userId, legacy_session, broker_connection_id=conn.id)
        env.db.commit()

        # Existing credentials do not sign in; account-state oracle is gated by
        # a correct password.
        wrong = _login(env.client, "legacy@example.com", "WrongPass123!")
        assert wrong.status_code == 401
        blocked = _login(env.client, "legacy@example.com", "OldPass123!")
        assert blocked.status_code == 403
        assert "Account verification required" in blocked.json()["detail"]

        # Anonymous re-registration is generic and cannot take over the account.
        before = len(env.sender.messages)
        attempt = _register(env.client, "legacy@example.com", "AttackerPass123!")
        assert attempt.status_code == 200
        assert attempt.json() == GENERIC_REGISTER_RESPONSE
        assert len(env.sender.messages) == before
        env.db.refresh(user)
        assert verify_password("OldPass123!", user.password_hash)

        # Request a claim email.
        req = env.client.post(
            "/auth/claim/request", json={"email": "legacy@example.com"}
        )
        assert req.status_code == 200
        assert req.json() == GENERIC_CLAIM_RESPONSE
        claim_token = env.sender.last_token()
        assert claim_token

        # Complete claim with a new password.
        complete = env.client.post(
            "/auth/claim/complete",
            json={"token": claim_token, "new_password": "BrandNewSecurePass123!"},
        )
        assert complete.status_code == 200
        env.db.refresh(user)
        assert user.email_verified_at is not None
        assert user.status == "active"
        assert verify_password("BrandNewSecurePass123!", user.password_hash)
        # Legacy untrusted Google link is cleared (google_linked_at was NULL).
        assert user.google_sub is None
        assert user.google_email_verified is None
        # All existing sessions are revoked and broker token ciphertext nulled.
        session_rows = env.db.query(UserSession).filter(UserSession.user_id == userId).all()
        assert session_rows and all(s.revoked_at is not None for s in session_rows)
        token_row = env.db.query(BrokerToken).filter(BrokerToken.connection_id == conn.id).one()
        assert token_row.broker_token_encrypted is None

        # Claim token is single-use.
        replay = env.client.post(
            "/auth/claim/complete",
            json={"token": claim_token, "new_password": "AnotherPass123!"},
        )
        assert replay.status_code == 400

        # Old session and old broker token are dead; old password rejected.
        status = env.client.get(
            "/auth/status", headers={"X-Session-Id": legacy_session}
        )
        assert status.json() == {"logged_in": False}
        me = env.client.get("/auth/me", headers={"X-Session-Id": legacy_session})
        assert me.status_code == 401
        with pytest.raises(HTTPException) as exc:
            chains.require_token(legacy_session)
        assert exc.value.status_code == 401

        assert _login(env.client, "legacy@example.com", "OldPass123!").status_code == 401
        assert _login(env.client, "legacy@example.com", "BrandNewSecurePass123!").status_code == 200

    def test_claim_request_generic_for_ineligible_and_unknown(self, env):
        _seed_user(env.db, email="verified@example.com", email_verified=True)
        # Google-only verified account (no password) with verified email.
        _seed_user(
            env.db,
            email="googleonly@example.com",
            password=None,
            email_verified=True,
            google_sub="g-sub-1",
            google_linked_at=datetime.now(timezone.utc),
            google_email_verified=True,
            identity_source="google",
        )
        env.db.commit()

        responses = []
        for email in ("verified@example.com", "googleonly@example.com", "unknown@example.com"):
            resp = env.client.post("/auth/claim/request", json={"email": email})
            assert resp.status_code == 200
            assert resp.json() == GENERIC_CLAIM_RESPONSE
            responses.append(resp.content)
        assert len(set(responses)) == 1
        assert env.sender.messages == []


class TestF01GoogleStrictLinking:
    def _state(self):
        return token_store.create_google_signin_state()

    def test_google_existing_email_requires_authenticated_link(self, env, monkeypatch):
        existing = _seed_user(env.db, email="taken@example.com", email_verified=True)
        env.db.commit()
        monkeypatch.setattr(
            auth_mod,
            "_verify_google_token",
            lambda credential, expected_nonce: {
                "sub": "google-sub-new",
                "email": "taken@example.com",
                "name": "Attacker",
                "email_verified": True,
            },
        )
        resp = env.client.post(
            "/auth/google",
            json={"credential": "fake", "state": self._state()},
        )
        assert resp.status_code == 409
        assert "already exists" in resp.json()["detail"]
        env.db.refresh(existing)
        assert existing.google_sub is None
        assert "session_id" not in resp.json()

    def test_google_legacy_link_untrusted(self, env, monkeypatch):
        legacy = _seed_user(
            env.db,
            email="legacygoogle@example.com",
            password=None,
            email_verified=True,
            google_sub="legacy-sub",
            google_linked_at=None,
            google_email_verified=None,
            identity_source="google",
        )
        env.db.commit()
        monkeypatch.setattr(
            auth_mod,
            "_verify_google_token",
            lambda credential, expected_nonce: {
                "sub": "legacy-sub",
                "email": "legacygoogle@example.com",
                "name": "Legacy",
                "email_verified": True,
            },
        )
        resp = env.client.post(
            "/auth/google",
            json={"credential": "fake", "state": self._state()},
        )
        assert resp.status_code == 409
        assert "re-verification" in resp.json()["detail"]
        assert "session_id" not in resp.json()
        env.db.refresh(legacy)
        assert legacy.google_linked_at is None

    def test_google_new_user_verified_state_single_use(self, env, monkeypatch):
        monkeypatch.setattr(
            auth_mod,
            "_verify_google_token",
            lambda credential, expected_nonce: {
                "sub": "fresh-google-sub",
                "email": "fresh@gmail.com",
                "name": "Fresh",
                "email_verified": True,
            },
        )
        state = self._state()
        resp = env.client.post(
            "/auth/google", json={"credential": "fake", "state": state}
        )
        assert resp.status_code == 200
        session_id = resp.json()["session_id"]
        user = env.db.query(User).filter(User.google_sub == "fresh-google-sub").one()
        assert user.status == "active"
        assert user.identity_source == "google"
        assert user.email_verified_at is not None
        assert user.google_linked_at is not None
        assert user.google_email_verified is True
        assert token_store.get_token(session_id) is None

        # State replay is rejected.
        replay = env.client.post(
            "/auth/google", json={"credential": "fake", "state": state}
        )
        assert replay.status_code == 401

        # Missing state is rejected.
        missing = env.client.post("/auth/google", json={"credential": "fake"})
        assert missing.status_code == 401

    def test_google_route_rejects_unverified_verifier_payload(self, env, monkeypatch):
        monkeypatch.setattr(
            auth_mod,
            "_verify_google_token",
            lambda credential, expected_nonce: {
                "sub": "unverified-sub",
                "email": "unverified@gmail.com",
                "name": "Bad",
                "email_verified": False,
            },
        )
        resp = env.client.post(
            "/auth/google",
            json={"credential": "fake", "state": self._state()},
        )
        assert resp.status_code == 401
        assert env.db.query(User).filter(User.google_sub == "unverified-sub").one_or_none() is None

    def test_verify_google_token_preflight_rejects_bad_claims_without_network(
        self, env, monkeypatch
    ):
        monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id")
        urlopen_mock = MagicMock(side_effect=AssertionError("network must not be reached"))
        monkeypatch.setattr("urllib.request.urlopen", urlopen_mock)

        def make_jwt(payload, header=None):
            header = header or {"alg": "RS256", "typ": "JWT", "kid": "k1"}
            h = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip("=")
            p = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
            return f"{h}.{p}.signature"

        base = {
            "iss": "https://accounts.google.com",
            "sub": "sub-1",
            "email": "user@gmail.com",
            "email_verified": True,
            "nonce": "nonce-expected",
            "aud": "test-client-id",
            "exp": int(time.time()) + 3600,
        }
        bad_cases = []
        for field, value in [
            ("iss", "https://evil.example.com"),
            ("sub", "   "),
            ("email", ""),
            ("email_verified", False),
            ("email_verified", "true"),
            ("nonce", None),
            ("nonce", "different-nonce"),
        ]:
            payload = dict(base)
            payload[field] = value
            bad_cases.append(payload)
        bad_cases.append(dict(base))  # control for bad header below
        bad_header_cases = [
            make_jwt(dict(base), header={"alg": "HS256", "kid": "k1"}),
            make_jwt(dict(base), header={"alg": "RS256"}),
        ]
        for payload in bad_cases[:7]:
            assert (
                auth_mod._verify_google_token(
                    make_jwt(payload), expected_nonce="nonce-expected"
                )
                is None
            )
        for credential in bad_header_cases:
            assert (
                auth_mod._verify_google_token(
                    credential, expected_nonce="nonce-expected"
                )
                is None
            )
        assert (
            auth_mod._verify_google_token("not-a-jwt", expected_nonce="nonce-expected")
            is None
        )
        urlopen_mock.assert_not_called()

    def test_authenticated_google_link_flow(self, env, monkeypatch):
        user = _seed_user(env.db, email="linkme@example.com", password="Password123!Long")
        env.db.commit()
        login = _login(env.client, "linkme@example.com", "Password123!Long")
        assert login.status_code == 200
        session_id = login.json()["session_id"]
        headers = {"X-Session-Id": session_id}

        state = self._state()

        def verify_mismatch(credential, expected_nonce):
            return {
                "sub": "link-sub",
                "email": "other@example.com",
                "name": "Other",
                "email_verified": True,
            }

        monkeypatch.setattr(auth_mod, "_verify_google_token", verify_mismatch)
        mismatch = env.client.post(
            "/auth/google/link",
            json={"credential": "fake", "state": state},
            headers=headers,
        )
        assert mismatch.status_code == 400
        env.db.refresh(user)
        assert user.google_sub is None

        # Unauthenticated link attempt is rejected.
        state = self._state()
        unauth = env.client.post(
            "/auth/google/link", json={"credential": "fake", "state": state}
        )
        assert unauth.status_code == 401

        # Successful link with matching verified email.
        def verify_match(credential, expected_nonce):
            return {
                "sub": "link-sub",
                "email": "linkme@example.com",
                "name": "Linked Name",
                "email_verified": True,
            }

        monkeypatch.setattr(auth_mod, "_verify_google_token", verify_match)
        state = self._state()
        ok = env.client.post(
            "/auth/google/link",
            json={"credential": "fake", "state": state},
            headers=headers,
        )
        assert ok.status_code == 200
        assert ok.json()["linked"] is True
        env.db.refresh(user)
        assert user.google_sub == "link-sub"
        assert user.google_linked_at is not None
        assert user.google_email_verified is True
        assert user.display_name == "Linked Name"

        # A different Google account cannot replace an already-linked one.
        def verify_other(credential, expected_nonce):
            return {
                "sub": "other-sub",
                "email": "linkme@example.com",
                "name": "Other",
                "email_verified": True,
            }

        monkeypatch.setattr(auth_mod, "_verify_google_token", verify_other)
        replace = env.client.post(
            "/auth/google/link",
            json={"credential": "fake", "state": self._state()},
            headers=headers,
        )
        assert replace.status_code == 400
        env.db.refresh(user)
        assert user.google_sub == "link-sub"

    def test_link_google_to_user_unit_rules(self, env):
        user = _seed_user(
            env.db, email="unitlink@example.com", email_verified=False
        )
        other = _seed_user(
            env.db,
            email="other@example.com",
            password=None,
            email_verified=True,
            google_sub="conflict-sub",
            google_linked_at=datetime.now(timezone.utc),
            google_email_verified=True,
            identity_source="google",
        )
        env.db.commit()

        # Unverified account must complete claim first.
        with pytest.raises(ValueError, match="verified"):
            link_google_to_user(
                env.db, user, "new-sub", "unitlink@example.com", "Unit"
            )

        user.email_verified_at = datetime.now(timezone.utc)
        env.db.commit()

        # Email must match.
        with pytest.raises(ValueError, match="does not match"):
            link_google_to_user(
                env.db, user, "new-sub", "other@example.com", "Unit"
            )

        # Sub already linked elsewhere.
        with pytest.raises(GoogleAccountLinkRequiredError):
            link_google_to_user(
                env.db, user, "conflict-sub", "unitlink@example.com", "Unit"
            )


# ---------------------------------------------------------------------------
# F-02: auth anti-automation rate limiting
# ---------------------------------------------------------------------------


class TestF02AuthRateLimiter:
    def test_account_throttle_progressive_hashed_and_recovering(self):
        now = [1000.0]

        def clock():
            return now[0]

        rule = AuthRateLimitRule(
            ip_max_requests=100,
            ip_window_seconds=60,
            account_max_requests=3,
            account_window_seconds=60,
            backoff_base_seconds=2,
            backoff_max_seconds=4,
        )
        limiter = AuthRateLimiter(rule, clock=clock)

        for _ in range(3):
            limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="Victim@Example.com")

        with pytest.raises(HTTPException) as exc:
            limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="victim@example.com")
        assert exc.value.status_code == 429
        assert exc.value.headers["Retry-After"] == "2"
        assert exc.value.detail["error"] == "rate_limit_exceeded"
        assert exc.value.detail["retry_after_seconds"] == 2

        # Hashed source-scoped keys: raw account identifier/IP are never stored.
        keys = list(limiter._account_buckets.keys())
        assert keys and all(
            "victim" not in k and "@" not in k and "1.1.1.1" not in k for k in keys
        )

        # Different account from the same IP is not blocked.
        limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="other@example.com")

        # A different source (e.g. the real owner) is not locked out by the
        # first source's account bucket.
        for _ in range(3):
            limiter.check("/auth/login-email", ip="3.3.3.3", account_identifier="victim@example.com")
        with pytest.raises(HTTPException) as exc:
            limiter.check("/auth/login-email", ip="3.3.3.3", account_identifier="victim@example.com")
        assert exc.value.status_code == 429
        assert exc.value.headers["Retry-After"] == "2"

        # After the backoff expires the same source is not permanently locked.
        now[0] = 1000.0 + 2.05
        for _ in range(3):
            limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="victim@example.com")
        # Next violation escalates the backoff (strike 2 -> 4s, capped at max).
        with pytest.raises(HTTPException) as exc:
            limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="victim@example.com")
        assert exc.value.headers["Retry-After"] == "4"

        # After a long quiet period strikes reset (progressive, not permanent).
        now[0] += 10000.0
        for _ in range(3):
            limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="victim@example.com")
        with pytest.raises(HTTPException) as exc:
            limiter.check("/auth/login-email", ip="1.1.1.1", account_identifier="victim@example.com")
        assert exc.value.headers["Retry-After"] == "2"

    def test_third_party_cannot_lock_out_account_from_other_ip(self):
        now = [1000.0]
        rule = AuthRateLimitRule(
            ip_max_requests=100,
            ip_window_seconds=60,
            account_max_requests=2,
            account_window_seconds=60,
            backoff_base_seconds=30,
            backoff_max_seconds=300,
        )
        limiter = AuthRateLimiter(rule, clock=lambda: now[0])

        # Attacker source burns the account budget for victim@example.com.
        limiter.check("/auth/login-email", ip="203.0.113.10", account_identifier="victim@example.com")
        limiter.check("/auth/login-email", ip="203.0.113.10", account_identifier="victim@example.com")
        with pytest.raises(HTTPException) as exc:
            limiter.check(
                "/auth/login-email",
                ip="203.0.113.10",
                account_identifier="victim@example.com",
            )
        assert exc.value.status_code == 429

        # The owner from another IP still has their full source-scoped budget.
        limiter.check("/auth/login-email", ip="198.51.100.20", account_identifier="victim@example.com")
        limiter.check("/auth/login-email", ip="198.51.100.20", account_identifier="victim@example.com")
        with pytest.raises(HTTPException) as exc:
            limiter.check(
                "/auth/login-email",
                ip="198.51.100.20",
                account_identifier="victim@example.com",
            )
        assert exc.value.status_code == 429

    def test_successful_auth_resets_source_account_failure_state(self):
        now = [1000.0]
        rule = AuthRateLimitRule(
            ip_max_requests=100,
            ip_window_seconds=60,
            account_max_requests=2,
            account_window_seconds=60,
            backoff_base_seconds=10,
            backoff_max_seconds=60,
        )
        limiter = AuthRateLimiter(rule, clock=lambda: now[0])
        limiter.check("/auth/login-email", ip="198.51.100.5", account_identifier="user@example.com")
        limiter.check("/auth/login-email", ip="198.51.100.5", account_identifier="user@example.com")
        # At the limit: next attempt would be throttled until success resets it.
        limiter.record_success(
            "/auth/login-email",
            ip="198.51.100.5",
            account_identifier="user@example.com",
        )
        limiter.check("/auth/login-email", ip="198.51.100.5", account_identifier="user@example.com")
        limiter.check("/auth/login-email", ip="198.51.100.5", account_identifier="user@example.com")
        with pytest.raises(HTTPException) as exc:
            limiter.check(
                "/auth/login-email",
                ip="198.51.100.5",
                account_identifier="user@example.com",
            )
        assert exc.value.status_code == 429
        # IP bucket is retained (pre-auth IP throttling is not reset by success).
        assert len(limiter._ip_buckets["/auth/login-email|ip|198.51.100.5"].hits) == 4

    def test_memory_is_bounded_and_idle_entries_pruned(self, monkeypatch):
        monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_MAX_TRACKED_KEYS", 32)
        now = [100.0]
        rule = AuthRateLimitRule(
            ip_max_requests=1000,
            ip_window_seconds=60,
            account_max_requests=1000,
            account_window_seconds=60,
            backoff_base_seconds=1,
            backoff_max_seconds=10,
        )
        limiter = AuthRateLimiter(rule, clock=lambda: now[0])
        for i in range(100):
            limiter.check("/auth/register", ip=f"10.0.0.{i}")
        assert len(limiter._ip_buckets) <= 32

        for i in range(100):
            limiter.check(
                "/auth/register",
                ip="198.51.100.1",
                account_identifier=f"user{i}@example.com",
            )
        assert len(limiter._account_buckets) <= 32

        # After a long idle period unused entries are pruned on next activity.
        now[0] += 10000.0
        limiter.check("/auth/register", ip="203.0.113.1")
        assert len(limiter._ip_buckets) == 1
        assert len(limiter._account_buckets) == 0

    def test_ip_throttle_and_endpoint_isolation(self):
        now = [100.0]
        rule = AuthRateLimitRule(
            ip_max_requests=2,
            ip_window_seconds=60,
            account_max_requests=100,
            account_window_seconds=60,
            backoff_base_seconds=5,
            backoff_max_seconds=60,
        )
        limiter = AuthRateLimiter(rule, clock=lambda: now[0])

        limiter.check("/auth/register", ip="203.0.113.5")
        limiter.check("/auth/register", ip="203.0.113.5")
        with pytest.raises(HTTPException) as exc:
            limiter.check("/auth/register", ip="203.0.113.5")
        assert exc.value.status_code == 429
        assert exc.value.headers["Retry-After"] == "5"

        # Different IP and different endpoint remain available.
        limiter.check("/auth/register", ip="203.0.113.6")
        limiter.check("/auth/google/state", ip="203.0.113.5")

    def test_get_client_ip_only_honours_xff_from_trusted_proxy(self, monkeypatch):
        def make_request(peer, xff=None):
            headers = []
            if xff is not None:
                headers.append((b"x-forwarded-for", xff.encode()))
            return Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/auth/login",
                    "headers": headers,
                    "client": (peer, 4321),
                }
            )

        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
        assert get_client_ip(make_request("10.0.0.5", "203.0.113.9")) == "10.0.0.5"

        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.0/8")
        assert (
            get_client_ip(make_request("10.0.0.5", "203.0.113.9, 198.51.100.7"))
            == "198.51.100.7"
        )
        # All hops trusted -> leftmost hop is returned.
        assert (
            get_client_ip(make_request("10.0.0.5", "10.1.1.1, 10.2.2.2"))
            == "10.1.1.1"
        )
        # Untrusted direct peer -> XFF is ignored.
        assert (
            get_client_ip(make_request("192.0.2.10", "203.0.113.9"))
            == "192.0.2.10"
        )
        # Trusted peer with no XFF -> direct peer.
        assert get_client_ip(make_request("10.0.0.5")) == "10.0.0.5"

    def test_auth_endpoint_returns_429_retry_after(self, env, monkeypatch):
        monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_ACCOUNT_MAX", 2)
        monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_IP_MAX", 100)
        auth_rate_limiter.reset()

        for _ in range(2):
            resp = _login(env.client, "throttle@example.com", "WrongPass123!")
            assert resp.status_code == 401
        resp = _login(env.client, "throttle@example.com", "WrongPass123!")
        assert resp.status_code == 429
        assert int(resp.headers["retry-after"]) >= 1
        assert resp.json()["detail"]["error"] == "rate_limit_exceeded"

    def test_successful_login_resets_source_account_failures(self, env, monkeypatch):
        _seed_user(env.db, email="resetme@example.com", password="Password123!Long")
        env.db.commit()
        monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_ACCOUNT_MAX", 2)
        monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_IP_MAX", 100)
        auth_rate_limiter.reset()

        assert _login(env.client, "resetme@example.com", "WrongPass123!").status_code == 401
        assert _login(env.client, "resetme@example.com", "Password123!Long").status_code == 200
        # Success cleared the source-scoped account failure budget.
        assert _login(env.client, "resetme@example.com", "WrongPass123!").status_code == 401
        assert _login(env.client, "resetme@example.com", "WrongPass123!").status_code == 401
        assert _login(env.client, "resetme@example.com", "WrongPass123!").status_code == 429

    def test_auth_endpoints_wired_to_rate_limiter(self, env, monkeypatch):
        calls = []
        original = auth_rate_limiter.check

        def spy(endpoint, *, ip, account_identifier=None):
            calls.append(endpoint)
            return original(endpoint, ip=ip, account_identifier=account_identifier)

        monkeypatch.setattr(auth_rate_limiter, "check", spy)
        state = token_store.create_google_signin_state()

        # Each listed endpoint must invoke the limiter before doing work.
        env.client.get("/auth/login", follow_redirects=False)
        env.client.get("/auth/callback", params={"error": "access_denied"}, follow_redirects=False)
        _register(env.client, "limiter1@example.com", "Password123!Long")
        env.client.post("/auth/verify-email", json={"token": "bogus"})
        env.client.post("/auth/resend-verification", json={"email": "x@example.com"})
        env.client.post("/auth/claim/request", json={"email": "x@example.com"})
        env.client.post("/auth/claim/complete", json={"token": "bogus", "new_password": "Password123!Long"})
        _login(env.client, "x@example.com", "Password123!Long")
        env.client.post("/auth/google/state")
        env.client.post("/auth/google", json={"credential": "x", "state": state})

        expected = {
            "/auth/login",
            "/auth/callback",
            "/auth/register",
            "/auth/verify-email",
            "/auth/resend-verification",
            "/auth/claim/request",
            "/auth/claim/complete",
            "/auth/login-email",
            "/auth/google/state",
            "/auth/google",
        }
        assert expected.issubset(set(calls))

    def test_limiter_failure_fails_closed_503(self, env, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("limiter store unavailable")

        monkeypatch.setattr(auth_rate_limiter, "check", broken)
        resp = _register(env.client, "failclosed@example.com", "Password123!Long")
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "5"
        assert resp.json()["detail"]["error"] == "rate_limit_unavailable"

        # Direct call also fails closed.
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [],
                "client": ("127.0.0.1", 1),
            }
        )
        with pytest.raises(HTTPException) as exc:
            enforce_auth_rate_limit("/auth/register", request)
        assert exc.value.status_code == 503
        assert exc.value.headers["Retry-After"] == "5"

    def test_disabled_flag_bypasses_limiter(self, monkeypatch):
        monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_ENABLED", False)
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [],
                "client": ("127.0.0.1", 1),
            }
        )
        enforce_auth_rate_limit("/auth/register", request)  # must not raise


# ---------------------------------------------------------------------------
# F-03: DB-backed session/broker token resolution
# ---------------------------------------------------------------------------


class TestF03SessionAndTokenResolution:
    def test_platform_markers_never_returned_as_broker_tokens(self, env):
        platform_session = token_store.set_token(
            f"email:{uuid4()}:secret", persist_to_db=False
        )
        assert token_store.get_token(platform_session) is None
        google_session = token_store.set_token(
            f"google:{uuid4()}:secret", persist_to_db=False
        )
        assert token_store.get_token(google_session) is None

        # Even a DB token row encrypted with a platform marker is rejected.
        ident = _seed_broker_identity(env.db, token="email:marker-in-db")
        resolved = resolve_session(env.db, ident.session_id)
        assert resolved is not None
        assert resolved.broker_token is None

        # Platform-only user/session: require_token raises 403.
        user = _seed_user(
            env.db,
            email="platform@example.com",
            email_verified=True,
            identity_source="email",
        )
        env.db.commit()
        platform_id = "platform-session-" + uuid4().hex
        create_session_record(env.db, user.id, platform_id)
        env.db.commit()
        assert resolve_session(env.db, platform_id).broker_token is None
        with pytest.raises(HTTPException) as exc:
            chains.require_token(platform_id)
        assert exc.value.status_code == 403

    def test_revoked_session_or_suspended_user_denied_even_with_cached_token(self, env):
        ident = _seed_broker_identity(env.db)
        # Sanity: DB resolution returns the owned broker token.
        assert chains.require_token(ident.session_id) == ident.token
        assert live_gex._require_token(ident.session_id) == ident.token

        # Cache still holds the token (simulating a stale cache fast path).
        assert token_store.get_token(ident.session_id) == ident.token

        # Suspend the user: DB resolution must deny even with cache entry.
        env.db.query(User).filter(User.id == ident.user_id).update({"status": "suspended"})
        env.db.commit()
        assert token_store.get_token(ident.session_id) == ident.token  # cache stale
        resolved = resolve_session(env.db, ident.session_id)
        assert resolved is not None and resolved.user_active is False
        assert resolved.broker_token is None
        with pytest.raises(HTTPException) as exc:
            chains.require_token(ident.session_id)
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc:
            live_gex._require_token(ident.session_id)
        assert exc.value.status_code == 403

        # Restore user, then revoke the session: DB denial with cache hit.
        env.db.query(User).filter(User.id == ident.user_id).update({"status": "active"})
        env.db.commit()
        assert revoke_session(env.db, ident.session_id)
        env.db.commit()
        assert token_store.get_token(ident.session_id) == ident.token  # stale cache
        with pytest.raises(HTTPException) as exc:
            chains.require_token(ident.session_id)
        assert exc.value.status_code == 401
        with pytest.raises(HTTPException) as exc:
            live_gex._require_token(ident.session_id)
        assert exc.value.status_code == 401

    def test_cross_user_connection_token_denied(self, env):
        # User A session with NO broker_connection_id binding; token row points
        # at User B's BrokerConnection.
        user_a = _seed_user(env.db, email="a@example.com", email_verified=True)
        user_b = _seed_user(env.db, email="b@example.com", email_verified=True)
        env.db.flush()
        conn_b = BrokerConnection(
            id=str(uuid4()),
            user_id=user_b.id,
            broker="UPSTOX",
            broker_account_id="acct-b",
            status="connected",
            is_default=True,
        )
        env.db.add(conn_b)
        env.db.flush()
        session_a = "session-a-" + uuid4().hex
        create_session_record(env.db, user_a.id, session_a)
        env.db.add(
            BrokerToken(
                connection_id=conn_b.id,
                session_hash=hash_session_id(session_a),
                broker_token_encrypted=encrypt("user-b-token"),
            )
        )
        env.db.commit()

        resolved = resolve_session(env.db, session_a)
        assert resolved is not None
        assert resolved.user.id == user_a.id
        assert resolved.broker_token is None

        # token_store cache contains a marker for A? No — ensure DB fallback
        # does not return another user's token either.
        token_store._sessions.pop(session_a, None)
        assert token_store.get_token(session_a) is None
        with pytest.raises(HTTPException) as exc:
            chains.require_token(session_a)
        assert exc.value.status_code == 403

    def test_connection_status_expiry_and_session_binding_enforced(self, env):
        ident = _seed_broker_identity(env.db)

        # Disconnected connection -> no token.
        env.db.query(BrokerConnection).filter(
            BrokerConnection.id == ident.connection_id
        ).update({"status": "disconnected"})
        env.db.commit()
        assert resolve_session(env.db, ident.session_id).broker_token is None
        env.db.query(BrokerConnection).filter(
            BrokerConnection.id == ident.connection_id
        ).update({"status": "connected"})
        env.db.commit()

        # Expired broker token -> no token.
        from app.identity import BrokerToken as BT

        env.db.query(BT).filter(
            BT.session_hash == hash_session_id(ident.session_id)
        ).update(
            {
                "broker_token_expires_at": datetime.now(timezone.utc)
                - timedelta(minutes=1)
            }
        )
        env.db.commit()
        assert resolve_session(env.db, ident.session_id).broker_token is None
        env.db.query(BT).filter(
            BT.session_hash == hash_session_id(ident.session_id)
        ).update({"broker_token_expires_at": None})
        env.db.commit()

        # Session bound to a different connection than the token row -> denied.
        other_conn = BrokerConnection(
            id=str(uuid4()),
            user_id=ident.user_id,
            broker="UPSTOX",
            broker_account_id="acct-other",
            status="connected",
            is_default=False,
        )
        env.db.add(other_conn)
        env.db.commit()
        env.db.query(UserSession).filter(
            UserSession.session_hash == hash_session_id(ident.session_id)
        ).update({"broker_connection_id": other_conn.id})
        env.db.commit()
        assert resolve_session(env.db, ident.session_id).broker_token is None

    def test_resolved_token_never_platform_marker_from_direct_call(self, env):
        ident = _seed_broker_identity(env.db)
        session = resolve_session(env.db, ident.session_id).session
        user = env.db.query(User).filter(User.id == ident.user_id).one()
        token = resolve_broker_token_for_session(env.db, session, user)
        assert token == ident.token
        assert not token.startswith(("email:", "google:"))

    def test_candles_resolver_db_backed(self, env):
        from app.routers.candles import _require_session

        ident = _seed_broker_identity(env.db)
        assert _require_session(ident.session_id, env.db) == ident.session_id

        revoke_session(env.db, ident.session_id)
        env.db.commit()
        with pytest.raises(HTTPException) as exc:
            _require_session(ident.session_id, env.db)
        assert exc.value.status_code == 401

        # Suspended user -> 403.
        ident2 = _seed_broker_identity(env.db)
        env.db.query(User).filter(User.id == ident2.user_id).update({"status": "suspended"})
        env.db.commit()
        with pytest.raises(HTTPException) as exc:
            _require_session(ident2.session_id, env.db)
        assert exc.value.status_code == 403

        # Platform-only active session may read candle data over HTTP.
        user = _seed_user(env.db, email="candle@example.com", email_verified=True)
        env.db.flush()
        platform_session = "candle-platform-" + uuid4().hex
        create_session_record(env.db, user.id, platform_session)
        env.db.commit()
        assert _require_session(platform_session, env.db) == platform_session

    def test_candles_endpoint_rejects_revoked_and_accepts_platform_session(self, env):
        user = _seed_user(env.db, email="candles@example.com", email_verified=True)
        env.db.flush()
        platform_session = "candles-platform-" + uuid4().hex
        create_session_record(env.db, user.id, platform_session)
        env.db.commit()

        ok = env.client.get(
            "/candles/count",
            headers={"X-Session-Id": platform_session},
        )
        assert ok.status_code == 200

        revoke_session(env.db, platform_session)
        env.db.commit()
        denied = env.client.get(
            "/candles/count",
            headers={"X-Session-Id": platform_session},
        )
        assert denied.status_code == 401

    def test_ws_handshake_rejects_invalid_platform_and_revoked_sessions(self, env):
        base = "/chains/ws/NIFTY?expiry_date=2026-08-28"

        def close_code(path, session_id=None):
            headers = {"cookie": f"session_id={session_id}"} if session_id else {}
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with env.client.websocket_connect(path, headers=headers) as ws:
                    ws.receive_json()
            return exc_info.value.code

        assert close_code(base) == 4401
        assert close_code(base, "wrong-session") == 4401

        # Platform-only session (no broker token) -> 4401.
        user = _seed_user(env.db, email="wsplatform@example.com", email_verified=True)
        env.db.flush()
        platform_session = "ws-platform-" + uuid4().hex
        create_session_record(env.db, user.id, platform_session)
        env.db.commit()
        assert close_code(base, platform_session) == 4401

        # Revoked broker session -> 4401.
        ident = _seed_broker_identity(env.db)
        revoke_session(env.db, ident.session_id)
        env.db.commit()
        assert close_code(base, ident.session_id) == 4401

    def test_ws_mid_stream_revalidation_closes_on_revocation(self, env, monkeypatch):
        """After handshake, revocation closes the socket on the next check."""
        from app.brokers.adapters.upstox.mapper import UPSTOX_INSTRUMENT_KEYS

        ident = _seed_broker_identity(env.db)
        # Force the HTTP polling fallback path and a short push interval so the
        # test is fast; the DB revalidation runs before every fetch.
        from app.services import upstox_market_feed

        class _FailingFeed:
            def __init__(self, access_token):
                self.access_token = access_token
                self.state = SimpleNamespace(value="disconnected")

        monkeypatch.setattr(upstox_market_feed, "UpstoxMarketFeed", _FailingFeed)
        monkeypatch.setattr(chains, "WS_PUSH_INTERVAL_SECONDS", 0.05)

        calls = {"n": 0}

        def fake_create(broker_id, access_token):
            adapter = MagicMock()

            async def get_option_chain(symbol, expiry_date):
                calls["n"] += 1
                if calls["n"] == 1:
                    # Revoke the session inside the DB after the first fetch.
                    s = env.Session()
                    try:
                        revoke_session(s, ident.session_id)
                        s.commit()
                    finally:
                        s.close()
                return {"symbol": "NIFTY", "expiry_date": expiry_date, "chain": []}

            adapter.get_option_chain = get_option_chain
            return adapter

        monkeypatch.setattr(chains.gateway, "create", fake_create)

        with pytest.raises(WebSocketDisconnect) as exc_info:
            with env.client.websocket_connect(
                "/chains/ws/NIFTY?expiry_date=2026-08-28",
                headers={"cookie": f"session_id={ident.session_id}"},
            ) as ws:
                ws.receive_json()  # first push (before revocation)
                ws.receive_json()  # next loop revalidates -> close 4401
        assert exc_info.value.code == 4401
        assert calls["n"] >= 1


# ---------------------------------------------------------------------------
# F-04: /auth/status, /auth/me, /auth/logout are DB-backed
# ---------------------------------------------------------------------------


class TestF04StatusMeLogout:
    def _email_session(self, env, email="f04@example.com"):
        user = _seed_user(
            env.db, email=email, password="Password123!Long", email_verified=True
        )
        env.db.commit()
        login = _login(env.client, email, "Password123!Long")
        assert login.status_code == 200
        return user, login.json()["session_id"]

    def test_status_and_me_survive_cache_loss(self, env):
        user, session_id = self._email_session(env)
        # Simulate process restart / cache miss without touching the DB.
        token_store._sessions.clear()

        status = env.client.get("/auth/status", headers={"X-Session-Id": session_id})
        assert status.json() == {"logged_in": True}
        me = env.client.get("/auth/me", headers={"X-Session-Id": session_id})
        assert me.status_code == 200
        assert me.json()["user_id"] == user.id

    def test_logout_works_after_cache_loss_revokes_db_and_is_idempotent(self, env):
        user, session_id = self._email_session(env)
        token_store._sessions.clear()

        out = env.client.post("/auth/logout", headers={"X-Session-Id": session_id})
        assert out.status_code == 200
        assert out.json() == {"ok": True}

        session_row = (
            env.db.query(UserSession)
            .filter(UserSession.session_hash == hash_session_id(session_id))
            .one()
        )
        assert session_row.revoked_at is not None

        status = env.client.get("/auth/status", headers={"X-Session-Id": session_id})
        assert status.json() == {"logged_in": False}
        me = env.client.get("/auth/me", headers={"X-Session-Id": session_id})
        assert me.status_code == 401

        # Idempotent for already-revoked and unknown sessions.
        again = env.client.post("/auth/logout", headers={"X-Session-Id": session_id})
        assert again.status_code == 200
        assert again.json() == {"ok": True}
        missing = env.client.post("/auth/logout", headers={"X-Session-Id": "nope"})
        assert missing.status_code == 200
        none = env.client.post("/auth/logout")
        assert none.status_code == 200

    def test_status_and_me_reflect_suspended_account(self, env):
        user, session_id = self._email_session(env, "suspended@example.com")
        env.db.query(User).filter(User.id == user.id).update({"status": "suspended"})
        env.db.commit()

        status = env.client.get("/auth/status", headers={"X-Session-Id": session_id})
        assert status.json() == {"logged_in": False}
        me = env.client.get("/auth/me", headers={"X-Session-Id": session_id})
        assert me.status_code == 403

    def test_session_expiry_is_enforced_by_db(self, env):
        user, session_id = self._email_session(env, "expired-session@example.com")
        env.db.query(UserSession).filter(
            UserSession.session_hash == hash_session_id(session_id)
        ).update(
            {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}
        )
        env.db.commit()

        assert env.client.get(
            "/auth/status", headers={"X-Session-Id": session_id}
        ).json() == {"logged_in": False}
        assert env.client.get(
            "/auth/me", headers={"X-Session-Id": session_id}
        ).status_code == 401


# ---------------------------------------------------------------------------
# CORS regression (auth header transport)
# ---------------------------------------------------------------------------


class TestCORSRegression:
    def test_allowed_origin_and_session_header_preflight(self, env):
        allowed = env.client.options(
            "/auth/me",
            headers={
                "Origin": settings.FRONTEND_URL.split(",")[0].strip(),
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Session-Id",
            },
        )
        assert allowed.status_code in (200, 204)
        assert allowed.headers.get("access-control-allow-origin")
        assert "x-session-id" in allowed.headers.get("access-control-allow-headers", "").lower()

        denied = env.client.options(
            "/auth/me",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in denied.headers
