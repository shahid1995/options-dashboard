"""Phase 10 identity foundation.

This module deliberately sits beside the existing auth/session implementation
while the application migrates from broker-coupled identity to a durable
StrikeNova account. It owns only identity metadata and session ownership;
broker tokens remain in the existing token store.
"""

from __future__ import annotations

import hashlib
import hmac as _hmac
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

logger = logging.getLogger(__name__)

from cryptography.fernet import InvalidToken
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    update,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db import Base


SESSION_TTL = timedelta(hours=24)

# Email-verification / account-claim / password-reset / MFA token purposes.
VERIFY_EMAIL_PURPOSE = "verify_email"
CLAIM_ACCOUNT_PURPOSE = "claim_account"
PASSWORD_RESET_PURPOSE = "password_reset"
MFA_LOGIN_PURPOSE = "mfa_login"


class GoogleAccountLinkRequiredError(Exception):
    """Raised when Google sign-in matches an existing account by email.

    Linking requires an authenticated, explicit re-authentication flow; an
    anonymous Google sign-in must never attach a new google_sub to an existing
    password or legacy account.
    """


class GoogleLinkUntrustedError(Exception):
    """Raised when a historical Google link cannot be trusted.

    Accounts linked before email-verified Google linking was enforced have
    ``google_linked_at IS NULL`` and must be treated as unlinked until the
    owner completes the claim/link flow.
    """


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def hash_password(password: str) -> str:
    """Hash a password with scrypt and a random salt.

    Format: ``scrypt$N$r$p$salt_hex$digest_hex``.  Legacy PBKDF2 hashes
    (``iterations$salt$digest``) remain verifiable and are transparently
    upgraded on successful login (see ``password_needs_rehash``).
    """
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}"
        f"${salt.hex()}${dk.hex()}"
    )


def password_needs_rehash(stored_hash: str | None) -> bool:
    """Return True when a stored hash is not the current scrypt format."""
    return not (isinstance(stored_hash, str) and stored_hash.startswith("scrypt$"))


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt or legacy PBKDF2 hash.

    Returns True if the password matches, False otherwise (fail closed).
    """
    try:
        parts = stored_hash.split("$")
        if len(parts) == 6 and parts[0] == "scrypt":
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = bytes.fromhex(parts[4])
            expected = bytes.fromhex(parts[5])
            dk = hashlib.scrypt(
                password.encode("utf-8"),
                salt=salt,
                n=n,
                r=r,
                p=p,
                dklen=len(expected),
            )
            return _hmac.compare_digest(dk, expected)
        if len(parts) == 3:
            iterations, salt_hex, expected_hex = int(parts[0]), parts[1], parts[2]
            salt = bytes.fromhex(salt_hex)
            dk = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), salt, iterations
            )
            return _hmac.compare_digest(dk.hex(), expected_hex)
        return False
    except (TypeError, ValueError):
        # Malformed stored hashes must fail closed, not raise.
        return False


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, index=True, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    identity_source: Mapped[str] = mapped_column(String(32), default="upstox")
    broker_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    broker_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    google_sub: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # F-01: email ownership and Google-link provenance.  NULL means the
    # address/link was never verified under the current policy; legacy rows
    # are never backfilled as verified.
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    google_email_verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    google_linked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Account security hardening: MFA (TOTP + single-use recovery codes).
    # The TOTP secret is stored encrypted at rest; recovery code hashes are
    # stored as a JSON array of SHA-256 digests.
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mfa_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    mfa_recovery_codes_hashed: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Highest accepted TOTP time-step counter (replay prevention).
    last_totp_counter: Mapped[int | None] = mapped_column(Integer, nullable=True)
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("broker_provider", "broker_user_id", name="uq_users_broker_identity"),
    )


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    session_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    broker_connection_id: Mapped[str | None] = mapped_column(
        ForeignKey("broker_connections.id"), nullable=True
    )
    # Session inventory metadata (non-sensitive: sanitized UA + HMAC-hashed IP).
    user_agent: Mapped[str | None] = mapped_column(String(256), nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class EmailVerificationToken(Base):
    """Hashed, single-use, expiring email-ownership token (F-01).

    Only the SHA-256 hash of the raw token is stored.  A token is consumable
    once via an atomic conditional UPDATE; issuing a new token for the same
    user/purpose revokes all prior unconsumed tokens.  Purposes:
      - ``verify_email``  : activate a pending email/password account
      - ``claim_account`` : prove ownership of a legacy account, set a new
                            password and invalidate existing sessions
    """

    __tablename__ = "email_verification_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    purpose: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PlatformLoginOAuthState(Base):
    """Dedicated DB-backed OAuth state for anonymous platform login.

    Identity-only flow: no user/session/connection ownership is stored.  Only
    the SHA-256 hash of the raw CSPRNG state is persisted; the optional browser
    binding nonce is stored hashed and compared against an HttpOnly cookie.
    """

    __tablename__ = "platform_login_oauth_states"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    broker: Mapped[str] = mapped_column(String(32), default="UPSTOX")
    browser_nonce_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    return_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class BrokerConnectOAuthState(Base):
    """Dedicated DB-backed OAuth state for authenticated BYO broker connect.

    Bound to the initiating user, platform session, broker, and optional
    protected browser nonce.  No shared/generic OAuth state table is used.
    """

    __tablename__ = "broker_connect_oauth_states"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    session_hash: Mapped[str] = mapped_column(String(64), index=True)
    broker: Mapped[str] = mapped_column(String(32), default="UPSTOX")
    # The owned BrokerConnection whose BYO credentials authorise this connect.
    # Nullable only for defensive compatibility; the broker-connect route
    # requires a credential-bearing owned connection and fails closed otherwise.
    connection_id: Mapped[str | None] = mapped_column(
        ForeignKey("broker_connections.id", ondelete="SET NULL"), nullable=True
    )
    browser_nonce_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    return_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class StepUpProof(Base):
    """Single-use, short-lived step-up re-authentication proof.

    Only the SHA-256 hash of the raw proof is stored.  Proofs are bound to
    the exact user, session, and purpose and consumed with a conditional
    UPDATE so concurrent requests can only use a proof once.
    """

    __tablename__ = "step_up_proofs"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    session_hash: Mapped[str] = mapped_column(String(64), index=True)
    purpose: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class BrokerConnection(Base):
    """Persistent broker connection owned by a StrikeNova user. (AD-4)

    Stores the user's per-user broker credentials (encrypted) and
    connection metadata. Each row represents one broker account
    linked to one StrikeNova user. (AD-2, AD-5)

    Three independent capabilities (Phase 10.2B-6):
      1. Authentication — OAuth identity, profile, funds
      2. Market Data — option chain, quotes, Greeks, GEX, historical
      3. Trading — order placement, modification, cancellation

    Status lifecycle:
      pending  → connected → expired | disconnected
      pending:  credentials stored via POST /auth/connect, no OAuth yet
      connected: first OAuth completed, broker_account_id populated

    broker_account_id lifecycle:
      1. Initially "pending" when credentials are stored (POST /auth/connect)
         before the first OAuth completes.
      2. After first successful OAuth, updated to the broker's account ID
         (e.g. Upstox user_id, FYERS app_id).  Immutable thereafter.
      3. Required (NOT NULL) — "pending" is a sentinel for pre-OAuth rows.
      4. Part of unique constraint (user_id, broker, broker_account_id).
         "pending" allows one pre-OAuth row per (user, broker).

    is_default invariant:
      At most one connection per (user_id, broker) may have is_default=True.
      Enforced via partial unique index uq_one_default_per_user_broker.
    """

    __tablename__ = "broker_connections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    broker: Mapped[str] = mapped_column(String(32), index=True)
    broker_account_id: Mapped[str] = mapped_column(String(128))
    display_label: Mapped[str | None] = mapped_column(String(160), nullable=True)
    is_default: Mapped[bool] = mapped_column(default=True)
    status: Mapped[str] = mapped_column(String(20), default="connected")
    capability_mode: Mapped[str] = mapped_column(String(20), default="trading")  # DEPRECATED: use data_status + trading_status

    # Phase 10.2B-6: Independent capability status
    data_status: Mapped[str] = mapped_column(String(20), default="inactive")  # "inactive" | "active" | "expired"
    data_source: Mapped[str | None] = mapped_column(String(20), nullable=True)  # "analytics_token" | "oauth_token"
    trading_status: Mapped[str] = mapped_column(String(20), default="inactive")  # "inactive" | "active" | "expired"
    trading_static_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)  # per-user static IP for trading

    # Per-user broker credentials (encrypted — AD-2, AD-3)
    broker_api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_api_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_analytics_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_redirect_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_static_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)

    # Provider-specific metadata
    app_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_metadata_json: Mapped[str] = mapped_column(Text, default="{}")

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
    connected_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "broker", "broker_account_id", name="uq_broker_connection"),
        # Partial unique index: at most one default connection per (user, broker).
        # Enforced ONLY at the schema level via Alembic migration
        # (125e1807df8d).  NOT declared here because cross-dialect partial
        # indexes (PostgreSQL WHERE vs SQLite WHERE) cannot be expressed
        # portably in SQLAlchemy ORM metadata — create_all() would create
        # a plain unique index on (user_id, broker) in SQLite, blocking
        # legitimate multi-connection rows.
    )


class BrokerToken(Base):
    """Session-scoped broker token. (§5.2)

    One row per (connection, session) pair. Tokens are encrypted at rest.
    """

    __tablename__ = "broker_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("broker_connections.id", ondelete="CASCADE"), index=True
    )
    session_hash: Mapped[str] = mapped_column(String(64), index=True)
    broker_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    broker_refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_refresh_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("connection_id", "session_hash", name="uq_broker_token_per_session"),
    )


def hash_session_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def hash_email_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_email_token(
    db: Session,
    user_id: str,
    purpose: str,
    ttl: timedelta,
) -> str:
    """Issue a new raw email token, revoking active tokens for this purpose.

    Returns the raw token (never stored); callers must deliver it to the
    account email and must not log it.
    """
    now = _utcnow()
    db.execute(
        update(EmailVerificationToken)
        .where(
            EmailVerificationToken.user_id == user_id,
            EmailVerificationToken.purpose == purpose,
            EmailVerificationToken.used_at.is_(None),
            EmailVerificationToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    raw = secrets.token_urlsafe(32)
    db.add(
        EmailVerificationToken(
            user_id=user_id,
            token_hash=hash_email_token(raw),
            purpose=purpose,
            created_at=now,
            expires_at=now + ttl,
        )
    )
    db.flush()
    return raw


def revoke_email_tokens(db: Session, user_id: str, purpose: str) -> int:
    """Revoke all active tokens of ``purpose`` for ``user_id``.

    Used when delivery of a freshly issued token fails so an undelivered
    token can never be consumed.  Serialized transactionally by the caller
    via commit/rollback.
    """
    now = _utcnow()
    result = db.execute(
        update(EmailVerificationToken)
        .where(
            EmailVerificationToken.user_id == user_id,
            EmailVerificationToken.purpose == purpose,
            EmailVerificationToken.used_at.is_(None),
            EmailVerificationToken.revoked_at.is_(None),
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


def consume_email_token(db: Session, raw_token: str | None, purpose: str) -> str | None:
    """Atomically consume a single-use token and return its user_id.

    The conditional UPDATE guarantees that two concurrent consumers cannot
    both succeed.  Returns None for unknown, revoked, expired, already-used
    or wrong-purpose tokens.
    """
    if not raw_token:
        return None
    now = _utcnow()
    token_hash = hash_email_token(raw_token)
    result = db.execute(
        update(EmailVerificationToken)
        .where(
            EmailVerificationToken.token_hash == token_hash,
            EmailVerificationToken.purpose == purpose,
            EmailVerificationToken.used_at.is_(None),
            EmailVerificationToken.revoked_at.is_(None),
            EmailVerificationToken.expires_at > now,
        )
        .values(used_at=now)
        # Avoid SQLAlchemy's in-Python criteria re-evaluation against
        # SQLite's naive datetimes (aware/naive comparison error); the
        # conditional UPDATE itself remains the atomic consume guard.
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return None
    row = (
        db.query(EmailVerificationToken)
        .filter(EmailVerificationToken.token_hash == token_hash)
        .execution_options(populate_existing=True)
        .one_or_none()
    )
    return row.user_id if row is not None else None


def revoke_all_user_sessions(db: Session, user_id: str) -> int:
    """Revoke every active session for a user and null broker token ciphertext.

    Used on account claim/password reset.  Returns the number of sessions
    revoked.
    """
    now = _utcnow()
    sessions = (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .all()
    )
    hashes = [s.session_hash for s in sessions]
    for session in sessions:
        session.revoked_at = now
    if hashes:
        db.query(BrokerToken).filter(BrokerToken.session_hash.in_(hashes)).update(
            {
                "broker_token_encrypted": None,
                "broker_refresh_token_encrypted": None,
            },
            synchronize_session=False,
        )
    db.flush()
    return len(sessions)


def get_or_create_user_from_upstox(db: Session, profile: dict) -> User:
    """Map the authenticated Upstox identity to one durable StrikeNova user.

    Identity-only mapping (Priority A):
    - Lookup is strictly by the stable verified provider subject
      ``(broker_provider, broker_user_id)``.  Never link by email.
    - A broker-supplied email is only attached to a NEW account when it is not
      already owned by another StrikeNova account.  An existing account's email
      is never overwritten by broker data.
    - ``email_verified_at`` is never set from broker profile data.
    - Platform-owned disabled/suspended states are never reactivated here.
    """
    data = profile.get("data") if isinstance(profile, dict) else None
    data = data if isinstance(data, dict) else {}

    broker_user_id = str(data.get("user_id") or "").strip()
    if not broker_user_id:
        raise ValueError("Upstox profile did not contain a broker user_id")

    # Provider identity is fixed for this adapter: the verified subject is the
    # Upstox user_id, not a profile-supplied broker string.
    provider = "UPSTOX"
    email = str(data.get("email") or "").strip().lower() or None
    display_name = str(data.get("user_name") or "").strip() or None
    broker_active = bool(data.get("is_active", True))

    user = (
        db.query(User)
        .filter(User.broker_provider == provider, User.broker_user_id == broker_user_id)
        .one_or_none()
    )

    if user is None:
        # Never silently attach an email already owned by another account.
        safe_email = None
        if email:
            owner = db.query(User).filter(User.email == email).one_or_none()
            if owner is None:
                safe_email = email
        user = User(
            id=str(uuid4()),
            email=safe_email,
            display_name=display_name,
            status="active" if broker_active else "suspended",
            identity_source="upstox",
            broker_provider=provider,
            broker_user_id=broker_user_id,
            last_login_at=_utcnow(),
        )
        db.add(user)
    else:
        # Never attach or overwrite an email on an existing account from broker
        # profile data; email is only attached at initial account creation.
        user.display_name = display_name or user.display_name
        # Do not let broker login silently undo a future StrikeNova admin
        # suspension/disable action. Only an active account may be refreshed
        # by broker activity; disabled/suspended are platform-owned states.
        if user.status == "active" and not broker_active:
            user.status = "suspended"
        user.last_login_at = _utcnow()

    db.flush()
    return user


def create_session_record(
    db: Session,
    user_id: str,
    session_id: str,
    broker_connection_id: str | None = None,
    user_agent: str | None = None,
    ip_hash: str | None = None,
) -> UserSession:
    """Create a durable session record linking session → user.

    broker_connection_id links the session to the specific broker
    connection used for authentication (nullable for backward compat).
    """
    now = _utcnow()
    record = UserSession(
        user_id=user_id,
        session_hash=hash_session_id(session_id),
        broker_connection_id=broker_connection_id,
        created_at=now,
        expires_at=now + SESSION_TTL,
        user_agent=user_agent,
        ip_hash=ip_hash,
        last_seen_at=now,
    )
    db.add(record)
    db.flush()
    db.refresh(record)
    return record


def revoke_session(db: Session, session_id: str) -> bool:
    record = (
        db.query(UserSession)
        .filter(UserSession.session_hash == hash_session_id(session_id), UserSession.revoked_at.is_(None))
        .one_or_none()
    )
    if record is None:
        return False
    record.revoked_at = _utcnow()
    db.flush()
    return True


def get_active_session(db: Session, session_id: str | None) -> UserSession | None:
    if not session_id:
        return None
    now = _utcnow()
    return (
        db.query(UserSession)
        .filter(
            UserSession.session_hash == hash_session_id(session_id),
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
        )
        .one_or_none()
    )


def list_active_sessions(db: Session, user_id: str) -> list[UserSession]:
    """Return the user's non-revoked, non-expired sessions, newest first."""
    now = _utcnow()
    return (
        db.query(UserSession)
        .filter(
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
        )
        .order_by(UserSession.created_at.desc())
        .all()
    )


def revoke_user_session(db: Session, user_id: str, session_row_id: int) -> bool:
    """Revoke one of *user_id*'s sessions by its opaque row id.

    Ownership is enforced by the query itself; another user's session can
    never be revoked.  Broker token ciphertext for the session is cleared.
    """
    record = (
        db.query(UserSession)
        .filter(
            UserSession.id == session_row_id,
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
        )
        .one_or_none()
    )
    if record is None:
        return False
    record.revoked_at = _utcnow()
    db.query(BrokerToken).filter(
        BrokerToken.session_hash == record.session_hash
    ).update(
        {
            "broker_token_encrypted": None,
            "broker_refresh_token_encrypted": None,
        },
        synchronize_session=False,
    )
    db.flush()
    return True


def revoke_other_user_sessions(
    db: Session, user_id: str, keep_session_id: str | None
) -> int:
    """Revoke every active session for *user_id* except *keep_session_id*."""
    keep_hash = hash_session_id(keep_session_id) if keep_session_id else None
    now = _utcnow()
    sessions = (
        db.query(UserSession)
        .filter(
            UserSession.user_id == user_id,
            UserSession.revoked_at.is_(None),
        )
        .all()
    )
    revoked = 0
    for session in sessions:
        if keep_hash is not None and _hmac.compare_digest(
            session.session_hash, keep_hash
        ):
            continue
        session.revoked_at = now
        revoked += 1
    db.flush()
    return revoked


def load_recovery_hashes(user: User) -> list[str]:
    """Parse the stored recovery-code hash list (fail closed on corruption)."""
    import json

    raw = getattr(user, "mfa_recovery_codes_hashed", None)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if isinstance(item, str)]


def save_recovery_hashes(user: User, hashes: list[str]) -> None:
    import json

    user.mfa_recovery_codes_hashed = json.dumps(list(hashes)) if hashes else None


def accept_totp_counter(db: Session, user_id: str, counter: int) -> bool:
    """Atomically persist the highest accepted TOTP time-step for *user_id*.

    Returns True only when *counter* is strictly newer than the stored counter
    (or no counter has been accepted yet).  The conditional UPDATE makes
    concurrent submissions of the same code resolve to exactly one winner.
    """
    if not isinstance(counter, int) or counter < 0:
        return False
    from sqlalchemy import or_

    result = db.execute(
        update(User)
        .where(
            User.id == user_id,
            or_(User.last_totp_counter.is_(None), User.last_totp_counter < counter),
        )
        .values(last_totp_counter=counter)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def consume_recovery_code_atomic(
    db: Session, user_id: str, matcher
) -> bool:
    """Atomically consume a single-use recovery code via compare-and-swap.

    *matcher* receives the current list of stored hashes and returns
    ``(matched, remaining_hashes)``.  The JSON column is updated with a
    conditional ``UPDATE ... WHERE mfa_recovery_codes_hashed = <old>`` so two
    concurrent consumers of the same code cannot both succeed.  Retries a few
    times on a lost race, then fails closed.
    """
    import json

    for _ in range(5):
        row = (
            db.query(User)
            .filter(User.id == user_id)
            .execution_options(populate_existing=True)
            .one_or_none()
        )
        if row is None:
            return False
        old_raw = row.mfa_recovery_codes_hashed
        hashes = load_recovery_hashes(row)
        matched, remaining = matcher(hashes)
        if not matched:
            return False
        new_raw = json.dumps(list(remaining)) if remaining else None
        stmt = update(User).where(User.id == user_id)
        if old_raw is None:
            stmt = stmt.where(User.mfa_recovery_codes_hashed.is_(None))
        else:
            stmt = stmt.where(User.mfa_recovery_codes_hashed == old_raw)
        result = db.execute(
            stmt.values(mfa_recovery_codes_hashed=new_raw).execution_options(
                synchronize_session=False
            )
        )
        if result.rowcount == 1:
            db.expire(row)
            return True
    return False


# ---------------------------------------------------------------------------
# Platform session / broker token resolution
# ---------------------------------------------------------------------------

# Platform identity markers must never be interpreted as broker access tokens.
PLATFORM_SESSION_MARKER_PREFIXES = ("email:", "google:", "upstox:", "mfa:")


def is_platform_session_marker(value: str | None) -> bool:
    """Return True when *value* is a platform identity marker, not a broker token."""
    return isinstance(value, str) and value.startswith(PLATFORM_SESSION_MARKER_PREFIXES)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ResolvedSession:
    """Authoritative DB-backed session resolution result (F-03)."""

    session: UserSession
    user: User | None
    user_active: bool
    broker_token: str | None


def resolve_broker_token_for_session(
    db: Session,
    session: UserSession,
    user: User | None,
) -> str | None:
    """Resolve a broker token from the DB for a validated session/user pair.

    F-03 security properties:
    - The database is authoritative; the in-memory token_store cache is never
      consulted, so revoking a session/account takes effect even on a cache hit.
    - The user must be active.
    - ``BrokerToken.connection_id`` must reference a ``BrokerConnection`` owned
      by the resolved user.  Tokens attached to another user's connection are
      denied (cross-user token retrieval).
    - When the session is bound to a ``broker_connection_id``, the token must
      belong to that exact connection.
    - Platform markers (``email:``/``google:``) are never returned as broker
      tokens.
    - Expired broker tokens are denied.
    """
    if user is None or user.status != "active":
        return None
    now = _utcnow()
    query = (
        db.query(BrokerToken)
        .join(BrokerConnection, BrokerToken.connection_id == BrokerConnection.id)
        .filter(
            BrokerToken.session_hash == session.session_hash,
            BrokerToken.broker_token_encrypted.isnot(None),
            BrokerConnection.user_id == user.id,
            BrokerConnection.status == "connected",
        )
    )
    if session.broker_connection_id is not None:
        query = query.filter(BrokerToken.connection_id == session.broker_connection_id)
    row = query.first()
    if row is None:
        return None
    expires_at = _as_utc(row.broker_token_expires_at)
    if expires_at is not None and expires_at <= now:
        return None
    try:
        from app.crypto import decrypt

        token = decrypt(row.broker_token_encrypted)
    except (InvalidToken, ValueError, AttributeError, UnicodeError):
        logger.warning(
            "Broker token could not be decrypted during session resolution",
            extra={"event": "auth.broker_token.resolve_failed"},
        )
        return None
    if not token or is_platform_session_marker(token):
        return None
    return token


def resolve_session(db: Session, session_id: str | None) -> ResolvedSession | None:
    """Resolve session_id → DB-backed session, user status, and broker token.

    Returns None only when the session itself is missing/expired/revoked.
    A resolved session may carry ``user_active=False`` (suspended/disabled or
    missing user) or ``broker_token=None`` (platform-only / no owned broker).
    """
    session = get_active_session(db, session_id)
    if session is None:
        return None
    user = db.query(User).filter(User.id == session.user_id).one_or_none()
    active = bool(user is not None and user.status == "active")
    broker_token = (
        resolve_broker_token_for_session(db, session, user) if active else None
    )
    return ResolvedSession(
        session=session,
        user=user,
        user_active=active,
        broker_token=broker_token,
    )


def resolve_session_by_id(session_id: str | None) -> ResolvedSession | None:
    """DB-backed resolution using a short-lived SessionLocal (WS/token helpers)."""
    if not session_id:
        return None
    try:
        from app.db import SessionLocal

        db = SessionLocal()
        try:
            return resolve_session(db, session_id)
        finally:
            db.close()
    except (ImportError, SQLAlchemyError):
        return None


def resolve_platform_session(session_id: str | None) -> str | None:
    """Resolve session_id → user_id for a valid platform session.

    Returns the user_id if the session exists, is not expired/revoked, and the
    owning user is active.  Returns None otherwise.

    This is the canonical platform-identity resolver — it NEVER returns a
    broker token.  Use resolve_session()/resolve_broker_token_for_session() for
    broker authorization.
    """
    if not session_id:
        return None
    try:
        from app.db import SessionLocal

        now = _utcnow()
        db = SessionLocal()
        try:
            us = (
                db.query(UserSession)
                .join(User, User.id == UserSession.user_id)
                .filter(
                    UserSession.session_hash == hash_session_id(session_id),
                    UserSession.revoked_at.is_(None),
                    UserSession.expires_at > now,
                    User.status == "active",
                )
                .first()
            )
            return us.user_id if us is not None else None
        finally:
            db.close()
    except (ImportError, SQLAlchemyError):
        return None


def resolve_broker_token_by_session_hash(session_hash: str | None) -> str | None:
    """Resolve session_hash → decrypted broker access token.

    Queries BrokerToken joined with UserSession by session_hash.
    Returns the decrypted broker token if:
      - BrokerToken exists with non-null encrypted token
      - UserSession is not expired and not revoked
    Returns None otherwise.

    This avoids the double-hashing bug of passing session_hash to
    get_token() which expects plaintext session_id.
    """
    if not session_hash:
        return None
    try:
        from app.db import SessionLocal
        from app.crypto import decrypt

        now = _utcnow()
        db = SessionLocal()
        try:
            row = (
                db.query(BrokerToken, UserSession)
                .join(
                    UserSession,
                    BrokerToken.session_hash == UserSession.session_hash,
                )
                .join(User, User.id == UserSession.user_id)
                .filter(
                    BrokerToken.session_hash == session_hash,
                    BrokerToken.broker_token_encrypted.isnot(None),
                    UserSession.revoked_at.is_(None),
                    UserSession.expires_at > now,
                    User.status == "active",
                )
                .first()
            )
            if row is not None:
                bt, _us = row
                token = decrypt(bt.broker_token_encrypted)
                if not token or is_platform_session_marker(token):
                    return None
                return token
            return None
        finally:
            db.close()
    except (ImportError, InvalidToken, ValueError, AttributeError, UnicodeError, SQLAlchemyError):
        # Undecryptable/absent credentials resolve to "no token", never an error.
        return None


# ---------------------------------------------------------------------------
# Phase 10.2B-2 — BYOB Credential Management
# ---------------------------------------------------------------------------


def resolve_user_credentials(
    user_id: str, broker: str, db: Session
) -> dict:
    """Resolve a user's encrypted broker credentials from broker_connections.

    Selects the default connection (or most recent) for the given
    (user_id, broker) where credentials are available.

    Returns a dict suitable for passing to the adapter constructor:
      {"api_key": "...", "api_secret": "...", "redirect_uri": "..."}

    Raises ValueError if no credential-bearing connection exists.

    Security: this function NEVER returns platform-level credentials.
    It only returns per-user encrypted values from broker_connections.
    """
    from app.crypto import decrypt

    conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker.upper(),
            BrokerConnection.broker_api_key_encrypted.isnot(None),
        )
        .order_by(
            BrokerConnection.is_default.desc(),
            BrokerConnection.created_at.desc(),
        )
        .first()
    )
    if conn is None:
        raise ValueError(
            f"No {broker} credentials found for user {user_id}. "
            f"Use POST /auth/connect to store your broker credentials first."
        )

    credentials = {}
    api_key = decrypt(conn.broker_api_key_encrypted)
    if not api_key:
        raise ValueError(
            f"Stored API key for {broker} is empty after decryption"
        )
    credentials["api_key"] = api_key

    if conn.broker_api_secret_encrypted:
        api_secret = decrypt(conn.broker_api_secret_encrypted)
        if api_secret:
            credentials["api_secret"] = api_secret

    if conn.broker_redirect_uri:
        credentials["redirect_uri"] = conn.broker_redirect_uri

    return credentials


def store_credentials(
    db: Session,
    user_id: str,
    broker: str,
    api_key: str,
    api_secret: str,
    *,
    redirect_uri: str | None = None,
    display_label: str | None = None,
) -> BrokerConnection:
    """Encrypt and store a user's broker Developer App credentials.

    Creates or updates a BrokerConnection row.  New connections are created
    with broker_account_id="pending" and status="pending" — the real
    broker_account_id is populated after the first successful OAuth.

    Returns the BrokerConnection row.
    """
    from app.crypto import encrypt

    broker_upper = broker.upper()

    # Check for existing pending OR data-only connection for this (user, broker).
    # A data-only connection (created by store_analytics_token) can be upgraded
    # to hold broker credentials without creating a duplicate row.
    conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.broker_account_id.in_(["pending", "data-only"]),
        )
        .first()
    )

    if conn is None:
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker=broker_upper,
            broker_account_id="pending",
            status="pending",
            display_label=display_label,
            connected_at=_utcnow(),
        )
        # is_default defaults to True via ORM metadata — this is correct for
        # the first connection per (user, broker).  The partial unique index
        # uq_one_default_per_user_broker enforces at most one default per
        # (user, broker) at the schema level.
        db.add(conn)

    conn.broker_api_key_encrypted = encrypt(api_key)
    conn.broker_api_secret_encrypted = encrypt(api_secret)
    if redirect_uri:
        conn.broker_redirect_uri = redirect_uri
    if display_label:
        conn.display_label = display_label

    conn.updated_at = _utcnow()
    db.flush()
    return conn


def find_credential_connection(
    db: Session,
    user_id: str,
    broker: str,
) -> BrokerConnection | None:
    """Return an owned credential-bearing connection for BYO broker connect.

    Requires BOTH an encrypted API key and API secret (fail closed if either is
    missing).  Preference: pending (newest) → connected default → newest.
    """
    broker_upper = broker.upper()
    rows = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.broker_api_key_encrypted.isnot(None),
            BrokerConnection.broker_api_secret_encrypted.isnot(None),
        )
        .order_by(BrokerConnection.created_at.desc())
        .all()
    )
    if not rows:
        return None
    for row in rows:
        if row.status == "pending":
            return row
    for row in rows:
        if row.is_default:
            return row
    return rows[0]


def resolve_connection_credentials(connection: BrokerConnection) -> dict:
    """Resolve credentials from ONE specific owned connection, failing closed.

    Never falls back to platform-level settings or another connection.
    """
    from app.crypto import decrypt

    if not connection.broker_api_key_encrypted or not connection.broker_api_secret_encrypted:
        raise ValueError("Broker connection has no stored API credentials")
    try:
        api_key = decrypt(connection.broker_api_key_encrypted)
        api_secret = decrypt(connection.broker_api_secret_encrypted)
    except (InvalidToken, ValueError, AttributeError, UnicodeError) as exc:
        raise ValueError("Stored broker credentials could not be decrypted") from exc
    if not api_key or not api_secret:
        raise ValueError("Stored broker credentials are incomplete")
    credentials = {"api_key": api_key, "api_secret": api_secret}
    if connection.broker_redirect_uri:
        credentials["redirect_uri"] = connection.broker_redirect_uri
    return credentials


def persist_broker_token_for_session(
    db: Session,
    *,
    connection_id: str,
    session_id: str,
    access_token: str,
    expires_at: datetime | None = None,
) -> BrokerToken:
    """Persist an encrypted broker token bound to an existing session."""
    from app.crypto import encrypt

    if not access_token or is_platform_session_marker(access_token):
        raise ValueError("Refusing to persist an empty or platform-marker token")
    session_hash = hash_session_id(session_id)
    row = (
        db.query(BrokerToken)
        .filter(
            BrokerToken.connection_id == connection_id,
            BrokerToken.session_hash == session_hash,
        )
        .one_or_none()
    )
    if row is None:
        row = BrokerToken(connection_id=connection_id, session_hash=session_hash)
        db.add(row)
    row.broker_token_encrypted = encrypt(access_token)
    row.broker_token_expires_at = expires_at
    row.created_at = _utcnow()
    db.flush()
    return row


def get_or_create_connection(
    db: Session,
    user_id: str,
    broker: str,
    broker_account_id: str,
    *,
    status: str = "connected",
) -> BrokerConnection:
    """Create or update a BrokerConnection after successful OAuth.

    Called after OAuth callback to:
      1. Replace broker_account_id="pending" with the real account ID
      2. Set status="connected"
      3. Update connected_at timestamp

    If a connection with the real broker_account_id already exists,
    it is updated (re-login scenario).

    broker_account_id must be pre-extracted by the adapter layer (AD-6).
    """
    broker_upper = broker.upper()

    # First: check if a pending row exists for this (user, broker)
    pending_conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.broker_account_id == "pending",
        )
        .first()
    )

    # Second: check if a connected row with this account ID exists
    existing_conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.broker_account_id == broker_account_id,
        )
        .first()
    )

    if existing_conn is not None:
        # Re-login to existing connection
        conn = existing_conn
    elif pending_conn is not None:
        # Transition from pending → connected
        conn = pending_conn
    else:
        # New connection (e.g. first OAuth without prior credential storage)
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker=broker_upper,
            broker_account_id=broker_account_id,
            connected_at=_utcnow(),
        )
        db.add(conn)

    conn.broker_account_id = broker_account_id
    conn.status = status
    conn.disconnected_at = None
    conn.connected_at = _utcnow()
    conn.updated_at = _utcnow()
    db.flush()
    return conn


# ---------------------------------------------------------------------------
# Google OAuth identity (Phase A)
# ---------------------------------------------------------------------------


def get_or_create_user_from_google(
    db: Session,
    google_sub: str,
    email: str | None,
    display_name: str | None,
) -> User:
    """Map a verified Google identity to a durable StrikeNova user (F-01).

    Rules:
    1. Existing user with this google_sub:
       - trusted only when ``google_linked_at`` and ``google_email_verified``
         were set by the current linking policy; legacy links raise
         ``GoogleLinkUntrustedError``.
    2. Existing user with the same email (password, Upstox, pending, legacy):
       never auto-link; raise ``GoogleAccountLinkRequiredError`` so the owner
       must sign in through the existing method and use the authenticated
       ``/auth/google/link`` flow.
    3. Otherwise create a new active Google-verified account.

    Callers must only pass identity data from a Google ID token whose
    ``email_verified`` claim was strictly ``True``.
    """
    google_sub = (google_sub or "").strip()
    email = (email or "").strip().lower() or None
    display_name = (display_name or "").strip() or None
    if not google_sub:
        raise ValueError("Google identity did not contain a subject")
    if not email:
        raise ValueError("Google identity did not contain a verified email")

    # 1. Existing Google user
    existing = (
        db.query(User)
        .filter(User.google_sub == google_sub)
        .one_or_none()
    )
    if existing is not None:
        if existing.google_linked_at is None or existing.google_email_verified is not True:
            raise GoogleLinkUntrustedError(
                "This Google link predates verified linking and must be re-established."
            )
        # Never overwrite an address owned by another account.
        if email and existing.email != email:
            other = db.query(User).filter(User.email == email).one_or_none()
            if other is not None and other.id != existing.id:
                raise GoogleAccountLinkRequiredError(
                    "An account with this email already exists."
                )
            existing.email = email
        existing.display_name = display_name or existing.display_name
        existing.last_login_at = _utcnow()
        db.flush()
        return existing

    # 2. Existing user with same email — never silently link.
    existing_email = (
        db.query(User)
        .filter(User.email == email)
        .one_or_none()
    )
    if existing_email is not None:
        raise GoogleAccountLinkRequiredError(
            "An account with this email already exists."
        )

    # 3. New user — Google has verified ownership of this email.
    now = _utcnow()
    user = User(
        id=str(uuid4()),
        email=email,
        google_sub=google_sub,
        google_email_verified=True,
        google_linked_at=now,
        email_verified_at=now,
        display_name=display_name,
        status="active",
        identity_source="google",
        last_login_at=now,
    )
    db.add(user)
    db.flush()
    db.refresh(user)
    return user


def link_google_to_user(
    db: Session,
    user: User,
    google_sub: str,
    email: str | None,
    display_name: str | None,
) -> User:
    """Authenticated linking of a verified Google identity to an account.

    Requires the Google email to match the account's verified email and the
    google_sub not to be attached to any other account.  Does not alter
    verification state for legacy unverified accounts (those must complete
    the owner-claim flow first).
    """
    google_sub = (google_sub or "").strip()
    email = (email or "").strip().lower() or None
    if not google_sub:
        raise ValueError("Google identity did not contain a subject")
    if not email or not user.email or email != user.email.strip().lower():
        raise ValueError("Google email does not match the authenticated account")
    if user.email_verified_at is None:
        raise ValueError("Account email must be verified before linking Google")
    conflict = (
        db.query(User)
        .filter(User.google_sub == google_sub, User.id != user.id)
        .one_or_none()
    )
    if conflict is not None:
        raise GoogleAccountLinkRequiredError("This Google account is already linked elsewhere")
    if user.google_sub and user.google_sub != google_sub and user.google_linked_at is not None:
        raise ValueError("A different Google account is already linked")

    now = _utcnow()
    user.google_sub = google_sub
    user.google_email_verified = True
    user.google_linked_at = now
    user.display_name = (display_name or "").strip() or user.display_name
    db.flush()
    return user


# ---------------------------------------------------------------------------
# Analytics Token management (Phase 10.2B-4)
# ---------------------------------------------------------------------------


def store_analytics_token(
    db: Session,
    user_id: str,
    broker: str,
    analytics_token: str,
) -> BrokerConnection:
    """Store an encrypted Analytics Token on the user's default connection.

    Phase 10.2B-6: Supports both data-only and full OAuth connections.
    If no connected connection exists, creates a data-only connection
    with broker_account_id='data-only' and status='connected'.

    The Analytics Token is encrypted at rest via Fernet (app.crypto).
    Only one Analytics Token per (user, broker) — overwrites existing.

    Returns the BrokerConnection row.
    """
    from app.crypto import encrypt

    broker_upper = broker.upper()

    # Try to find an existing connected default connection
    conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.status == "connected",
            BrokerConnection.is_default == True,
        )
        .first()
    )

    # If no connected connection exists, create a data-only connection
    # This allows users to connect market data without completing OAuth
    if conn is None:
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker=broker_upper,
            broker_account_id="data-only",
            status="connected",
            data_status="active",
            data_source="analytics_token",
            display_label=f"{broker_upper} (Data Only)",
            connected_at=_utcnow(),
        )
        db.add(conn)
        db.flush()

    conn.broker_analytics_token_encrypted = encrypt(analytics_token)
    conn.data_status = "active"
    conn.data_source = "analytics_token"
    conn.updated_at = _utcnow()
    db.flush()
    return conn


def get_analytics_token(
    db: Session,
    user_id: str,
    broker: str,
    *,
    connection_id: str | None = None,
) -> str | None:
    """Retrieve and decrypt the Analytics Token for a user's broker connection.

    Phase 10.2B-6: Works with both data-only and full OAuth connections.
    Requires data_status == 'active' for explicit data authorization.

    Resolution:
      1. If connection_id is provided, resolve exactly that connection
         (verifies user ownership and data authorization).
      2. Otherwise, prefer is_default=True connection.
      3. Fallback: first connected connection with active data.

    Returns None if no Analytics Token is stored or data is inactive.
    """
    from app.crypto import decrypt

    broker_upper = broker.upper()

    # Path 1: Exact connection_id — deterministic, user-scoped
    if connection_id is not None:
        conn = (
            db.query(BrokerConnection)
            .filter(
                BrokerConnection.id == connection_id,
                BrokerConnection.user_id == user_id,
                BrokerConnection.broker == broker_upper,
                BrokerConnection.status == "connected",
                BrokerConnection.data_status == "active",
                BrokerConnection.broker_analytics_token_encrypted.isnot(None),
            )
            .first()
        )
        if conn is None:
            return None
        return decrypt(conn.broker_analytics_token_encrypted)

    # Path 2: No connection_id — prefer default, fallback to first active
    conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.status == "connected",
            BrokerConnection.data_status == "active",
            BrokerConnection.broker_analytics_token_encrypted.isnot(None),
            BrokerConnection.is_default == True,
        )
        .first()
    )
    if conn is None:
        # Fallback: any connected connection with active data
        conn = (
            db.query(BrokerConnection)
            .filter(
                BrokerConnection.user_id == user_id,
                BrokerConnection.broker == broker_upper,
                BrokerConnection.status == "connected",
                BrokerConnection.data_status == "active",
                BrokerConnection.broker_analytics_token_encrypted.isnot(None),
            )
            .order_by(BrokerConnection.is_default.desc(), BrokerConnection.created_at.asc())
            .first()
        )
    if conn is None:
        return None
    return decrypt(conn.broker_analytics_token_encrypted)


def remove_analytics_token(
    db: Session,
    user_id: str,
    broker: str,
) -> bool:
    """Remove the Analytics Token from a user's broker connection.

    Phase 10.2B-6: If this was a data-only connection (broker_account_id='data-only'),
    also update data_status to 'inactive'.

    Returns True if a token was removed, False if none existed.
    """
    broker_upper = broker.upper()
    conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker_upper,
            BrokerConnection.status == "connected",
            BrokerConnection.is_default == True,
        )
        .first()
    )
    if conn is None or conn.broker_analytics_token_encrypted is None:
        return False
    conn.broker_analytics_token_encrypted = None
    conn.data_status = "inactive"
    conn.data_source = None
    conn.updated_at = _utcnow()
    db.flush()
    return True
