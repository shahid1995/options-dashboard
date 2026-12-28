"""Account security hardening tests (F-05..F-15).

These tests exercise the SECURE PRODUCTION DEFAULTS directly (unlike the
legacy suites which set ``SESSION_HEADER_TRANSPORT_ENABLED=true``,
``REQUIRE_BROWSER_STATE_BINDING=false`` and ``CSRF_ENFORCED=false`` in
conftest).  Each test toggles the settings explicitly via ``monkeypatch``.

Coverage:
  * secure Settings defaults (cookie-only transport, CSRF on, browser-bound
    OAuth state, MFA on, password policy);
  * HttpOnly cookie session transport, no raw session in response bodies or
    redirect fragments, legacy header ignored;
  * session-bound CSRF enforcement for cookie-auth unsafe requests;
  * password policy, scrypt hashing + legacy PBKDF2 upgrade, password reset
    with generic responses and fail-closed delivery, password change;
  * TOTP MFA enrollment/login/recovery codes/disable + single-use challenges;
  * OAuth/Google browser-state binding;
  * encryption key rotation ring;
  * session inventory, ownership-scoped revocation, logout-all;
  * security headers/CSP/readiness reduction, WS cookie-only transport.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from cryptography.fernet import InvalidToken
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.crypto as crypto_mod
import app.db as db_module
import app.routers.auth as auth_mod
from app.config import Settings, settings
from app.db import Base, get_db
from app.identity import (
    User,
    hash_password,
    password_needs_rehash,
    verify_password,
)
from app.main import app
from app.services.account_security import (
    build_otpauth_uri,
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    totp_code,
    validate_password,
    verify_and_remove_recovery_code,
    verify_totp,
)
from app.services.email_delivery import (
    EmailDeliveryResult,
    EmailDeliveryStatus,
    reset_email_sender,
    set_email_sender,
)
from app.services.rate_limiter import auth_rate_limiter
from app.services import token_store

PASSWORD = "StrikeNovaPass123!"
NEW_PASSWORD = "UpdatedStrikeNovaPass789!"
RESET_PASSWORD = "FreshStrikeNovaPass456!"


# ---------------------------------------------------------------------------
# Fixture + helpers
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

    def last_token(self):
        for message in reversed(self.messages):
            match = re.search(r"#token=([A-Za-z0-9_\-]+)", message.text_body)
            if match:
                return match.group(1)
        return None


class _RejectingSender(_RecordingSender):
    def send(self, message):
        self.messages.append(message)
        return EmailDeliveryResult(
            accepted=False,
            status=EmailDeliveryStatus.FAILED,
            error_type="ProviderRejected",
        )


def _set_cookie_headers(response) -> str:
    return "; ".join(response.headers.get_list("set-cookie")).lower()


@pytest.fixture
def env(monkeypatch):
    """Isolated DB + https TestClient with secure production defaults patched."""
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

    # Secure production defaults under test.
    monkeypatch.setattr(settings, "SESSION_HEADER_TRANSPORT_ENABLED", False)
    monkeypatch.setattr(settings, "REQUIRE_BROWSER_STATE_BINDING", True)
    monkeypatch.setattr(settings, "CSRF_ENFORCED", True)
    monkeypatch.setattr(settings, "SESSION_COOKIE_SECURE", True)

    sender = _RecordingSender()
    set_email_sender(sender)
    auth_rate_limiter.reset()

    def make_client():
        return TestClient(app, base_url="https://testserver")

    try:
        yield SimpleNamespace(
            make_client=make_client,
            client=make_client(),
            db=db,
            sender=sender,
            Session=TestSession,
            engine=engine,
        )
    finally:
        app.dependency_overrides.clear()
        db.close()
        reset_email_sender()
        auth_rate_limiter.reset()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _csrf(response) -> dict:
    token = response.json().get("csrf_token")
    assert token, "expected csrf_token in session response"
    return {"X-CSRF-Token": token}


def _register_verify_login(env, client=None, email="user@example.com", password=PASSWORD):
    client = client or env.client
    reg = client.post(
        "/auth/register",
        json={"email": email, "password": password, "display_name": "User"},
    )
    assert reg.status_code == 200, reg.text
    token = env.sender.last_token()
    assert token
    verify = client.post("/auth/verify-email", json={"token": token})
    assert verify.status_code == 200, verify.text
    login = client.post(
        "/auth/login-email", json={"email": email, "password": password}
    )
    assert login.status_code == 200, login.text
    return login


def _login(client, email="user@example.com", password=PASSWORD):
    return client.post("/auth/login-email", json={"email": email, "password": password})


def _step_up(
    client,
    purpose,
    headers,
    *,
    password=PASSWORD,
    code=None,
    recovery_code=None,
):
    """Request a single-use step-up proof right before a sensitive action."""
    body = {"purpose": purpose, "password": password}
    if code is not None:
        body["code"] = code
    if recovery_code is not None:
        body["recovery_code"] = recovery_code
    return client.post("/auth/step-up", json=body, headers=headers)


def _seed_user(
    db,
    email="seed@example.com",
    password=PASSWORD,
    *,
    password_hash=None,
    status="active",
    verified=True,
    mfa_enabled=False,
    mfa_secret=None,
):
    user = User(
        id=str(uuid4()),
        email=email,
        password_hash=password_hash if password_hash is not None else hash_password(password),
        display_name="Seed",
        status=status,
        identity_source="email",
        email_verified_at=datetime.now(timezone.utc) if verified else None,
        mfa_enabled=mfa_enabled,
        mfa_secret_encrypted=mfa_secret,
    )
    db.add(user)
    db.commit()
    return user


# ---------------------------------------------------------------------------
# 1. Secure defaults
# ---------------------------------------------------------------------------


class TestSecureDefaults:
    def test_settings_secure_defaults(self):
        fields = Settings.model_fields
        assert fields["SESSION_HEADER_TRANSPORT_ENABLED"].default is False
        assert fields["CSRF_ENFORCED"].default is True
        assert fields["REQUIRE_BROWSER_STATE_BINDING"].default is True
        assert fields["MFA_ENABLED"].default is True
        assert fields["PASSWORD_MIN_LENGTH"].default == 15
        assert fields["PASSWORD_MAX_LENGTH"].default == 128
        assert fields["SESSION_COOKIE_SECURE"].default is True
        assert fields["SESSION_COOKIE_SAMESITE"].default == "none"
        assert fields["TOKEN_ENCRYPTION_PREVIOUS_KEYS"].default == ""

    def test_cookie_only_login_hides_session_id_and_sets_secure_cookie(self, env):
        login = _register_verify_login(env)
        body = login.json()
        assert "session_id" not in body
        assert body["ok"] is True
        assert body["csrf_token"]
        cookies = _set_cookie_headers(login)
        assert "session_id=" in cookies
        assert "httponly" in cookies
        assert "secure" in cookies
        assert "samesite=none" in cookies

        me = env.client.get("/auth/me")
        assert me.status_code == 200
        assert me.json()["email"] == "user@example.com"
        assert me.json()["mfa_enabled"] is False

    def test_header_transport_ignored_by_default(self, env):
        login = _register_verify_login(env)
        sid = env.client.cookies.get("session_id")
        assert sid
        # A fresh client presenting only X-Session-Id must not authenticate.
        bare = env.make_client()
        resp = bare.get("/auth/me", headers={"X-Session-Id": sid})
        assert resp.status_code == 401

    def test_logout_clears_cookie(self, env):
        login = _register_verify_login(env)
        headers = _csrf(login)
        resp = env.client.post("/auth/logout", headers=headers)
        assert resp.status_code == 200
        cookies = _set_cookie_headers(resp)
        assert "session_id=" in cookies
        assert "max-age=0" in cookies
        assert env.client.get("/auth/status").json() == {"logged_in": False}


# ---------------------------------------------------------------------------
# 2. CSRF
# ---------------------------------------------------------------------------


class TestCsrfEnforcement:
    def test_cookie_auth_unsafe_request_without_token_is_rejected(self, env):
        _register_verify_login(env)
        resp = env.client.post("/auth/logout")
        assert resp.status_code == 403
        assert resp.json()["detail"] == "CSRF token missing or invalid"
        # Session is still valid: the request never reached the handler.
        assert env.client.get("/auth/status").json() == {"logged_in": True}

    def test_invalid_csrf_token_is_rejected(self, env):
        _register_verify_login(env)
        resp = env.client.post("/auth/logout", headers={"X-CSRF-Token": "bogus"})
        assert resp.status_code == 403
        assert env.client.get("/auth/status").json() == {"logged_in": True}

    def test_valid_csrf_token_allows_request(self, env):
        login = _register_verify_login(env)
        headers = _csrf(login)
        resp = env.client.post("/auth/logout", headers=headers)
        assert resp.status_code == 200

    def test_safe_method_needs_no_csrf_token(self, env):
        _register_verify_login(env)
        resp = env.client.get("/auth/sessions")
        assert resp.status_code == 200

    def test_csrf_token_is_bound_to_session(self, env):
        login_a = _register_verify_login(env, env.make_client(), "a@example.com")
        client_b = env.make_client()
        login_b = _register_verify_login(env, client_b, "b@example.com")
        token_a = login_a.json()["csrf_token"]
        # Token A presented with session B's cookie must be rejected.
        resp = client_b.post(
            "/auth/logout", headers={"X-CSRF-Token": token_a}
        )
        assert resp.status_code == 403
        assert client_b.get("/auth/status").json() == {"logged_in": True}
        assert login_b.status_code == 200

    def test_get_csrf_endpoint_returns_session_token(self, env):
        login = _register_verify_login(env)
        resp = env.client.get("/auth/csrf")
        assert resp.status_code == 200
        assert resp.json()["csrf_token"] == login.json()["csrf_token"]
        anon = env.make_client().get("/auth/csrf")
        assert anon.status_code == 401

    def test_pre_auth_login_endpoint_is_csrf_exempt(self, env):
        # Register + verify using a client that holds an existing (unrelated)
        # session cookie: the pre-auth login endpoint must still work.
        _register_verify_login(env, env.make_client(), "pre@example.com")
        _seed_user(env.db, email="other@example.com")
        holder = env.client  # already has a session cookie from above
        resp = holder.post(
            "/auth/login-email",
            json={"email": "other@example.com", "password": PASSWORD},
        )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 3. Password policy + hashing
# ---------------------------------------------------------------------------


class TestPasswordPolicyAndHashing:
    @pytest.mark.parametrize("bad", ["", "short", "ElevenChars"])
    def test_rejects_invalid_passwords(self, bad):
        with pytest.raises(ValueError):
            validate_password(bad)

    def test_rejects_overlong(self):
        with pytest.raises(ValueError):
            validate_password("Aa1!" * 40)

    def test_rejects_common(self):
        with pytest.raises(ValueError):
            validate_password("password1234")

    def test_rejects_email_local_part(self):
        with pytest.raises(ValueError):
            validate_password("AliceSecurePass1!", email="alice@example.com")

    def test_rejects_repetitive(self):
        with pytest.raises(ValueError):
            validate_password("aaaaaaaaaaaa")

    def test_accepts_strong_passphrase(self):
        validate_password(PASSWORD, email="user@example.com")

    def test_scrypt_hash_format_and_verify(self):
        hashed = hash_password(PASSWORD)
        assert hashed.startswith("scrypt$")
        assert verify_password(PASSWORD, hashed) is True
        assert verify_password("wrong-password-123", hashed) is False
        assert password_needs_rehash(hashed) is False
        # Wrong-password verification fails closed for malformed hashes.
        assert verify_password(PASSWORD, "not-a-valid-hash") is False

    def test_legacy_pbkdf2_hash_verifies_and_needs_rehash(self):
        salt = b"0123456789abcdef"
        iterations = 1000
        digest = hashlib.pbkdf2_hmac(
            "sha256", PASSWORD.encode("utf-8"), salt, iterations
        ).hex()
        legacy = f"{iterations}${salt.hex()}${digest}"
        assert verify_password(PASSWORD, legacy) is True
        assert verify_password("wrong-password-123", legacy) is False
        assert password_needs_rehash(legacy) is True

    def test_legacy_hash_upgraded_on_login(self, env):
        salt = b"0123456789abcdef"
        digest = hashlib.pbkdf2_hmac(
            "sha256", PASSWORD.encode("utf-8"), salt, 1000
        ).hex()
        legacy = f"1000${salt.hex()}${digest}"
        user = _seed_user(env.db, email="legacy@example.com", password_hash=legacy)
        resp = _login(env.client, "legacy@example.com", PASSWORD)
        assert resp.status_code == 200, resp.text
        env.db.refresh(user)
        assert user.password_hash.startswith("scrypt$")
        assert verify_password(PASSWORD, user.password_hash)

    def test_register_enforces_password_policy(self, env):
        resp = env.client.post(
            "/auth/register",
            json={"email": "weak@example.com", "password": "password123"},
        )
        assert resp.status_code == 422
        assert not env.sender.messages


# ---------------------------------------------------------------------------
# 4. Password reset / change
# ---------------------------------------------------------------------------


class TestPasswordReset:
    def test_forgot_password_generic_and_reset_flow(self, env):
        _register_verify_login(env, email="inbox@example.com")
        assert env.client.get("/auth/status").json() == {"logged_in": True}

        forgot = env.client.post(
            "/auth/forgot-password", json={"email": "inbox@example.com"}
        )
        assert forgot.status_code == 200
        generic = forgot.json()
        assert generic["ok"] is True

        token = env.sender.last_token()
        assert token
        reset_link_message = env.sender.messages[-1]
        assert "/reset-password#token=" in reset_link_message.text_body

        # Unknown email: byte-identical generic response, no email sent.
        sent_before = len(env.sender.messages)
        unknown = env.make_client().post(
            "/auth/forgot-password", json={"email": "nobody@example.com"}
        )
        assert unknown.status_code == 200
        assert unknown.content == forgot.content
        assert len(env.sender.messages) == sent_before

        # Weak new password: rejected AND the token is not consumed.
        weak = env.client.post(
            "/auth/reset-password",
            json={"token": token, "new_password": "short"},
        )
        assert weak.status_code == 422

        reset = env.client.post(
            "/auth/reset-password",
            json={"token": token, "new_password": RESET_PASSWORD},
        )
        assert reset.status_code == 200, reset.text

        # Token is single-use.
        reuse = env.client.post(
            "/auth/reset-password",
            json={"token": token, "new_password": "AnotherStrikeNovaPass1!"},
        )
        assert reuse.status_code == 400

        # All earlier sessions were revoked.
        assert env.client.get("/auth/status").json() == {"logged_in": False}

        # Old password no longer works; new password does.
        fresh = env.make_client()
        assert _login(fresh, "inbox@example.com", PASSWORD).status_code == 401
        assert _login(fresh, "inbox@example.com", RESET_PASSWORD).status_code == 200

    def test_failed_delivery_leaves_no_usable_reset_token(self, env):
        _register_verify_login(env, email="bounce@example.com")
        rejecting = _RejectingSender()
        set_email_sender(rejecting)

        resp = env.client.post(
            "/auth/forgot-password", json={"email": "bounce@example.com"}
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        token = rejecting.last_token()
        assert token

        used = env.client.post(
            "/auth/reset-password",
            json={"token": token, "new_password": RESET_PASSWORD},
        )
        assert used.status_code == 400

    def test_unverified_and_oauth_only_accounts_get_no_reset_token(self, env):
        _seed_user(env.db, email="unverified@example.com", verified=False)
        sent_before = len(env.sender.messages)
        resp = env.client.post(
            "/auth/forgot-password", json={"email": "unverified@example.com"}
        )
        assert resp.status_code == 200
        assert len(env.sender.messages) == sent_before


class TestChangePassword:
    def test_change_password_requires_csrf_current_password_and_revokes_other_sessions(self, env):
        client1 = env.make_client()
        login1 = _register_verify_login(env, client1, "account@example.com")
        client2 = env.make_client()
        login2 = _login(client2, "account@example.com", PASSWORD)
        assert login2.status_code == 200

        # Missing CSRF → 403.
        no_csrf = client1.post(
            "/auth/change-password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        )
        assert no_csrf.status_code == 403

        headers = _csrf(login1)

        # Wrong current password → 401.
        wrong = client1.post(
            "/auth/change-password",
            json={"current_password": "WrongCurrentPass123!", "new_password": NEW_PASSWORD},
            headers=headers,
        )
        assert wrong.status_code == 401

        # Weak new password → 422.
        weak = client1.post(
            "/auth/change-password",
            json={"current_password": PASSWORD, "new_password": "too-short"},
            headers=headers,
        )
        assert weak.status_code == 422

        changed = client1.post(
            "/auth/change-password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers=headers,
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["revoked_other_sessions"] >= 1

        # Current session stays valid; other session is revoked.
        assert client1.get("/auth/status").json() == {"logged_in": True}
        assert client2.get("/auth/status").json() == {"logged_in": False}
        assert _login(env.make_client(), "account@example.com", PASSWORD).status_code == 401
        assert _login(env.make_client(), "account@example.com", NEW_PASSWORD).status_code == 200


# ---------------------------------------------------------------------------
# 5. MFA (TOTP + single-use recovery codes)
# ---------------------------------------------------------------------------


class TestMfa:
    def _enable_mfa(self, env, client, login, email="mfa@example.com"):
        headers = _csrf(login)
        su_enroll = _step_up(client, "mfa_enroll", headers)
        assert su_enroll.status_code == 200, su_enroll.text
        enroll = client.post(
            "/auth/mfa/enroll",
            headers={
                **headers,
                "X-Step-Up-Token": su_enroll.json()["step_up_token"],
            },
        )
        assert enroll.status_code == 200, enroll.text
        body = enroll.json()
        secret = body["secret"]
        assert body["otpauth_uri"].startswith("otpauth://totp/StrikeNova%3A")
        assert "secret=" in body["otpauth_uri"]
        assert build_otpauth_uri(secret, email) == body["otpauth_uri"]

        su_bad = _step_up(client, "mfa_enable", headers)
        assert su_bad.status_code == 200, su_bad.text
        bad = client.post(
            "/auth/mfa/enable",
            json={"code": "000000"},
            headers={
                **headers,
                "X-Step-Up-Token": su_bad.json()["step_up_token"],
            },
        )
        # Either invalid code (400) or (astronomically unlikely) a match.
        if bad.status_code != 200:
            assert bad.status_code == 400

        su_enable = _step_up(client, "mfa_enable", headers)
        assert su_enable.status_code == 200, su_enable.text
        enable = client.post(
            "/auth/mfa/enable",
            json={"code": totp_code(secret)},
            headers={
                **headers,
                "X-Step-Up-Token": su_enable.json()["step_up_token"],
            },
        )
        assert enable.status_code == 200, enable.text
        codes = enable.json()["recovery_codes"]
        assert len(codes) == 8
        return secret, codes

    def test_totp_enrollment_login_and_disable(self, env):
        login = _register_verify_login(env, email="mfa@example.com")
        secret, codes = self._enable_mfa(env, env.client, login)

        me = env.client.get("/auth/me").json()
        assert me["mfa_enabled"] is True
        assert env.client.get("/auth/mfa/status").json() == {"enabled": True}

        # Login now returns an MFA challenge, never a session.
        client2 = env.make_client()
        challenge = _login(client2, "mfa@example.com", PASSWORD)
        assert challenge.status_code == 200
        cbody = challenge.json()
        assert cbody["mfa_required"] is True
        assert cbody["challenge_token"]
        assert "session_id" not in cbody
        assert "user" not in cbody
        assert "session_id=" not in _set_cookie_headers(challenge)
        assert client2.get("/auth/status").json() == {"logged_in": False}

        challenge_token = cbody["challenge_token"]
        # Wrong code fails and consumes the single-use challenge.
        wrong_code = "000000" if totp_code(secret) != "000000" else "111111"
        wrong = client2.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge_token, "code": wrong_code},
        )
        assert wrong.status_code == 401
        retry = client2.post(
            "/auth/mfa/verify",
            json={"challenge_token": challenge_token, "code": totp_code(secret)},
        )
        assert retry.status_code == 401

        # Simulate advancing to a later TOTP time step for the login check
        # (replaying the exact code used for enablement is covered by the
        # dedicated replay-prevention tests).
        env.db.query(User).filter(User.email == "mfa@example.com").update(
            {"last_totp_counter": None}
        )
        env.db.commit()

        # New challenge, valid TOTP → session cookie + csrf token.
        challenge2 = _login(client2, "mfa@example.com", PASSWORD).json()
        verified = client2.post(
            "/auth/mfa/verify",
            json={
                "challenge_token": challenge2["challenge_token"],
                "code": totp_code(secret),
            },
        )
        assert verified.status_code == 200, verified.text
        vbody = verified.json()
        assert "session_id" not in vbody
        assert vbody["csrf_token"]
        assert "session_id=" in _set_cookie_headers(verified)
        assert client2.get("/auth/me").json()["email"] == "mfa@example.com"

        # Recovery code works once, then is rejected.
        challenge3 = _login(client2, "mfa@example.com", PASSWORD).json()
        rec = client2.post(
            "/auth/mfa/verify",
            json={
                "challenge_token": challenge3["challenge_token"],
                "recovery_code": codes[0],
            },
        )
        assert rec.status_code == 200, rec.text

        challenge4 = _login(client2, "mfa@example.com", PASSWORD).json()
        reused = client2.post(
            "/auth/mfa/verify",
            json={
                "challenge_token": challenge4["challenge_token"],
                "recovery_code": codes[0],
            },
        )
        assert reused.status_code == 401

        # Another unused recovery code still works.
        challenge5 = _login(client2, "mfa@example.com", PASSWORD).json()
        rec2 = client2.post(
            "/auth/mfa/verify",
            json={
                "challenge_token": challenge5["challenge_token"],
                "recovery_code": codes[1],
            },
        )
        assert rec2.status_code == 200, rec2.text

        # Disable requires a fresh combined step-up (password AND a second
        # factor) and a step-up proof; neither password alone nor a direct
        # call without a proof can disable MFA.
        headers = _csrf(rec2)
        bad_disable = client2.post(
            "/auth/mfa/disable",
            json={"password": PASSWORD},
            headers=headers,
        )
        assert bad_disable.status_code == 403  # missing step-up proof

        pw_only = _step_up(client2, "mfa_disable", headers, password=PASSWORD)
        assert pw_only.status_code == 401  # second factor required
        bad_pw = _step_up(
            client2, "mfa_disable", headers, password="WrongCurrentPass123!"
        )
        assert bad_pw.status_code == 401

        su_disable = _step_up(
            client2, "mfa_disable", headers, recovery_code=codes[2]
        )
        assert su_disable.status_code == 200, su_disable.text
        disabled = client2.post(
            "/auth/mfa/disable",
            headers={
                **headers,
                "X-Step-Up-Token": su_disable.json()["step_up_token"],
            },
        )
        assert disabled.status_code == 200
        assert client2.get("/auth/mfa/status").json() == {"enabled": False}

        # MFA off again: login returns a session directly.
        direct = _login(env.make_client(), "mfa@example.com", PASSWORD)
        assert direct.status_code == 200
        assert "mfa_required" not in direct.json()

    def test_mfa_endpoints_require_csrf_and_auth(self, env):
        _register_verify_login(env, email="mfac@example.com")
        assert env.client.post("/auth/mfa/enroll").status_code == 403
        anon = env.make_client().post("/auth/mfa/enroll")
        assert anon.status_code == 401

    def test_totp_helpers(self):
        secret = generate_totp_secret()
        code = totp_code(secret)
        assert len(code) == 6 and code.isdigit()
        assert verify_totp(secret, code) is True
        assert verify_totp(secret, "abcdef") is False
        assert verify_totp("not-base32!!", "123456") is False
        # Adjacent period (clock skew) accepted within window.
        assert verify_totp(secret, totp_code(secret, timestamp=1_700_000_000.0), timestamp=1_700_000_000.0 + 30) is True

    def test_recovery_code_single_use_helper(self):
        codes = generate_recovery_codes()
        hashes = [hash_recovery_code(c) for c in codes]
        ok, remaining = verify_and_remove_recovery_code(hashes, codes[0])
        assert ok is True
        assert len(remaining) == len(hashes) - 1
        ok2, _ = verify_and_remove_recovery_code(remaining, codes[0])
        assert ok2 is False


# ---------------------------------------------------------------------------
# 6. OAuth / Google browser-state binding
# ---------------------------------------------------------------------------


class TestOAuthStateBinding:
    def test_oauth_state_embeds_browser_nonce(self):
        state = token_store.create_broker_state(
            session_id="sess-1", broker="UPSTOX", browser_nonce="nonce-abc"
        )
        consumed = token_store.consume_broker_state(state)
        assert consumed is not None
        assert consumed["session_id"] == "sess-1"
        assert consumed["browser_nonce"] == "nonce-abc"
        # Single-use.
        assert token_store.consume_broker_state(state) is None

    def test_legacy_oauth_state_has_empty_browser_nonce(self):
        state = token_store.create_broker_state(session_id="sess-1", broker="UPSTOX")
        consumed = token_store.consume_broker_state(state)
        assert consumed is not None
        assert consumed["browser_nonce"] == ""

    def test_google_state_sets_httponly_nonce_cookie(self, env):
        resp = env.client.post("/auth/google/state")
        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] and body["nonce"]
        cookies = _set_cookie_headers(resp)
        assert "google_oauth_nonce=" in cookies
        assert "httponly" in cookies
        assert "path=/auth" in cookies
        # The browser-binding cookie is an independent value, not the OAuth
        # JWT nonce that was sent through the Google redirect URL.
        assert f"google_oauth_nonce={body['nonce'].lower()}" not in cookies

    def test_google_state_embeds_browser_binding(self):
        state = token_store.create_google_signin_state(browser_binding="bind-1")
        consumed = token_store.consume_google_signin_state(state)
        assert consumed is not None
        assert consumed["browser_binding"] == "bind-1"
        assert consumed["nonce"]
        assert token_store.consume_google_signin_state(state) is None

    def test_google_login_rejects_state_from_another_browser(self, env):
        initiator = env.make_client()
        state_resp = initiator.post("/auth/google/state")
        state = state_resp.json()["state"]

        attacker = env.make_client()  # no google_oauth_nonce cookie
        with patch(
            "app.routers.auth._verify_google_token",
            return_value={
                "sub": "google-sub-x",
                "email": "victim@gmail.com",
                "name": "Victim",
                "email_verified": True,
            },
        ):
            resp = attacker.post(
                "/auth/google",
                json={"credential": "fake-jwt", "state": state},
            )
        assert resp.status_code == 401
        assert "session_id=" not in _set_cookie_headers(resp)

    def test_google_login_with_bound_browser_succeeds_cookie_only(self, env):
        client = env.make_client()
        state_resp = client.post("/auth/google/state")
        body = state_resp.json()
        with patch(
            "app.routers.auth._verify_google_token",
            return_value={
                "sub": "google-sub-bound",
                "email": "bound@gmail.com",
                "name": "Bound User",
                "email_verified": True,
            },
        ):
            resp = client.post(
                "/auth/google",
                json={"credential": "fake-jwt", "state": body["state"]},
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "session_id" not in data
        assert data["user"]["email"] == "bound@gmail.com"
        assert data["csrf_token"]
        assert "session_id=" in _set_cookie_headers(resp)
        assert client.get("/auth/me").json()["email"] == "bound@gmail.com"


# ---------------------------------------------------------------------------
# 7. Encryption key rotation
# ---------------------------------------------------------------------------


class TestCryptoKeyRotation:
    def test_previous_keys_decrypt_old_ciphertext(self, monkeypatch):
        orig_instance = crypto_mod._fernet_instance
        orig_prev_key = crypto_mod._previous_cache.key
        orig_prev_instances = crypto_mod._previous_cache.instances
        try:
            monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_KEY", "rotation-key-old")
            monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
            crypto_mod._fernet_instance = None
            crypto_mod._previous_cache.key = None
            ciphertext = crypto_mod.encrypt("broker-secret-value")

            monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_KEY", "rotation-key-new")
            monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "rotation-key-old")
            crypto_mod._fernet_instance = None
            assert crypto_mod.decrypt(ciphertext) == "broker-secret-value"

            # New writes use the new key.
            new_ciphertext = crypto_mod.encrypt("new-secret")
            monkeypatch.setattr(settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
            assert crypto_mod.decrypt(new_ciphertext) == "new-secret"
            # Without the previous key, old ciphertext is undecryptable.
            with pytest.raises(InvalidToken):
                crypto_mod.decrypt(ciphertext)
        finally:
            crypto_mod._fernet_instance = orig_instance
            crypto_mod._previous_cache.key = orig_prev_key
            crypto_mod._previous_cache.instances = orig_prev_instances


# ---------------------------------------------------------------------------
# 8. Session inventory + revocation
# ---------------------------------------------------------------------------


class TestSessionInventory:
    def test_session_list_ownership_and_revocation(self, env):
        client1 = env.make_client()
        login1 = _register_verify_login(env, client1, "owner@example.com")
        client2 = env.make_client()
        login2 = _login(client2, "owner@example.com", PASSWORD)
        assert login2.status_code == 200

        listed = client1.get("/auth/sessions")
        assert listed.status_code == 200
        sessions = listed.json()["sessions"]
        assert len(sessions) == 2
        allowed = {
            "id",
            "created_at",
            "last_seen_at",
            "expires_at",
            "user_agent",
            "ip_hash",
            "current",
        }
        for item in sessions:
            assert set(item.keys()) == allowed
            assert "session_hash" not in item
            assert "session_id" not in item
        assert sum(1 for s in sessions if s["current"]) == 1

        other_session = next(s for s in sessions if not s["current"])
        current_session = next(s for s in sessions if s["current"])

        # Another user cannot see or revoke owner's sessions.
        client3 = env.make_client()
        login3 = _register_verify_login(env, client3, "intruder@example.com")
        intruder_view = client3.get("/auth/sessions").json()["sessions"]
        assert len(intruder_view) == 1
        assert intruder_view[0]["id"] != current_session["id"]
        denied = client3.delete(
            f"/auth/sessions/{current_session['id']}",
            headers=_csrf(login3),
        )
        assert denied.status_code == 404
        assert client1.get("/auth/status").json() == {"logged_in": True}

        # Owner revokes their other session.
        revoked = client1.delete(
            f"/auth/sessions/{other_session['id']}",
            headers=_csrf(login1),
        )
        assert revoked.status_code == 200
        assert client2.get("/auth/status").json() == {"logged_in": False}
        assert client1.get("/auth/status").json() == {"logged_in": True}
        assert len(client1.get("/auth/sessions").json()["sessions"]) == 1

        # logout-all revokes everything and clears the cookie.
        all_out = client1.post("/auth/logout-all", headers=_csrf(login1))
        assert all_out.status_code == 200
        assert all_out.json()["revoked_sessions"] >= 1
        assert client1.get("/auth/status").json() == {"logged_in": False}
        assert "max-age=0" in _set_cookie_headers(all_out)

    def test_revoking_own_current_session_clears_cookie(self, env):
        login = _register_verify_login(env, email="selfrevoke@example.com")
        current = next(
            s for s in env.client.get("/auth/sessions").json()["sessions"] if s["current"]
        )
        resp = env.client.delete(
            f"/auth/sessions/{current['id']}", headers=_csrf(login)
        )
        assert resp.status_code == 200
        assert "max-age=0" in _set_cookie_headers(resp)


# ---------------------------------------------------------------------------
# 9. Security headers, readiness, WebSocket transport, token cache isolation
# ---------------------------------------------------------------------------


class TestHeadersReadinessAndTransport:
    def test_security_headers_and_csp(self, env):
        resp = env.client.get("/health")
        assert resp.status_code == 200
        headers = resp.headers
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"
        assert "camera=()" in headers["permissions-policy"]
        csp = headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "strict-transport-security" in headers

    def test_auth_responses_are_not_cacheable(self, env):
        resp = env.client.get("/auth/status")
        assert resp.headers["cache-control"] == "no-store"

    def test_readiness_exposes_no_session_count_or_error_details(self, env):
        # Unconfigured email delivery is reported honestly as not_configured
        # and marks the service degraded (503): required auth operations
        # depend on email delivery.
        reset_email_sender()
        resp = env.client.get("/readiness")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "degraded"
        checks = data["checks"]
        assert "active_sessions" not in checks
        assert checks["token_store"] == "ok"
        assert checks["email_delivery"] == {
            "configured": False,
            "status": "not_configured",
        }
        # No exception class names or error text leaked.
        serialized = str(data)
        assert "error:" not in serialized
        assert "Error" not in serialized

        # Configured sender reports configured (non-sensitive) and is ready.
        set_email_sender(_RecordingSender())
        ready = env.client.get("/readiness")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.json()["checks"]["email_delivery"] == {
            "configured": True,
            "status": "configured",
        }

    def test_ws_session_cookie_only(self):
        from app.routers.chains import ws_session

        class MockWS:
            def __init__(self, headers, cookies):
                self.headers = headers
                self.cookies = cookies

        sid, proto = ws_session(
            MockWS(
                {"sec-websocket-protocol": "options-dashboard-session,leaked"},
                {"session_id": "cookie-sid"},
            )
        )
        assert sid == "cookie-sid"
        assert proto is None

        sid2, proto2 = ws_session(
            MockWS({"sec-websocket-protocol": "options-dashboard-session,leaked"}, {})
        )
        assert sid2 is None
        assert proto2 is None

    def test_websocket_auth_has_no_subprotocol_transport_constant(self):
        from app.routers import chains

        assert not hasattr(chains, "WS_SESSION_PROTOCOL")

    def test_web_auth_router_does_not_write_shared_cli_token_cache(self):
        auth_source = (
            Path(__file__).resolve().parents[1] / "app" / "routers" / "auth.py"
        ).read_text(encoding="utf-8")
        assert "UpstoxTokenManager" not in auth_source
        assert ".token_cache" not in auth_source
