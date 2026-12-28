"""Dedicated DB-backed OAuth state helpers (Priority A).

Two independent purpose-specific state tables are used (never a shared generic
OAuth state table):

- ``platform_login_oauth_states`` for anonymous, identity-only platform login;
- ``broker_connect_oauth_states`` for authenticated BYO broker connection,
  bound to the initiating user, platform session, owned connection and broker.

Only the SHA-256 hash of the raw CSPRNG state (and optional protected browser
nonce) is stored.  Raw state/nonces are never logged or persisted.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.identity import (
    BrokerConnectOAuthState,
    PlatformLoginOAuthState,
    hash_session_id,
)

STATE_TTL_SECONDS = 600
MAX_RETURN_PATH_LENGTH = 512


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def generate_state() -> str:
    """Return a fresh URL-safe CSPRNG OAuth state (~256 bits)."""
    return secrets.token_urlsafe(32)


def generate_browser_nonce() -> str:
    """Return a fresh URL-safe CSPRNG browser-binding nonce."""
    return secrets.token_urlsafe(32)


def sanitize_return_path(path: str | None) -> str | None:
    """Validate an optional same-origin relative return path.

    Rejects absolute URLs, protocol-relative URLs, backslashes (including
    percent-encoded), control characters and over-long values.  Returns the
    normalized path or None when invalid/missing so callers fail closed to the
    default post-auth destination.
    """
    if not isinstance(path, str):
        return None
    path = path.strip()
    if not path or len(path) > MAX_RETURN_PATH_LENGTH:
        return None
    if not path.startswith("/") or path.startswith("//"):
        return None
    lowered_path = path.lower()
    if "\\" in path or "%5c" in lowered_path or "%2f" in lowered_path:
        return None
    if any(tok in lowered_path for tok in ("%0a", "%0d", "%00")):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None
    if "://" in path:
        return None
    try:
        parts = urlsplit(path)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    if not parts.path.startswith("/"):
        return None
    return path


def find_oauth_state_kind(db: Session, raw_state: str | None) -> str | None:
    """Return ``"broker"``, ``"platform"`` or ``None`` for a raw state value.

    Read-only lookup used by the single shared callback route to dispatch to
    the correct purpose-specific consumer.  Only hashes are compared; the raw
    state is never persisted or logged.
    """
    if not raw_state or not isinstance(raw_state, str):
        return None
    state_hash = _hash_secret(raw_state)
    broker_row = (
        db.query(BrokerConnectOAuthState.id)
        .filter(BrokerConnectOAuthState.state_hash == state_hash)
        .first()
    )
    if broker_row is not None:
        return "broker"
    platform_row = (
        db.query(PlatformLoginOAuthState.id)
        .filter(PlatformLoginOAuthState.state_hash == state_hash)
        .first()
    )
    if platform_row is not None:
        return "platform"
    return None


def create_platform_login_state(
    db: Session,
    broker: str,
    *,
    return_path: str | None = None,
    ttl_seconds: int = STATE_TTL_SECONDS,
) -> tuple[str, str]:
    """Persist a new platform-login state; return (raw_state, browser_nonce)."""
    raw_state = generate_state()
    browser_nonce = generate_browser_nonce()
    now = _utcnow()
    db.add(
        PlatformLoginOAuthState(
            id=str(uuid4()),
            state_hash=_hash_secret(raw_state),
            broker=(broker or "UPSTOX").upper(),
            browser_nonce_hash=_hash_secret(browser_nonce),
            return_path=sanitize_return_path(return_path),
            created_at=now,
            expires_at=now + timedelta(seconds=max(1, int(ttl_seconds))),
        )
    )
    db.flush()
    return raw_state, browser_nonce


def consume_platform_login_state(
    db: Session,
    raw_state: str | None,
    presented_nonce: str | None,
    *,
    require_browser_binding: bool,
) -> PlatformLoginOAuthState | None:
    """Validate browser binding then atomically consume a platform-login state."""
    if not raw_state or not isinstance(raw_state, str):
        return None
    state_hash = _hash_secret(raw_state)
    row = (
        db.query(PlatformLoginOAuthState)
        .filter(PlatformLoginOAuthState.state_hash == state_hash)
        .execution_options(populate_existing=True)
        .one_or_none()
    )
    if row is None or row.consumed_at is not None:
        return None
    if require_browser_binding:
        stored = row.browser_nonce_hash or ""
        presented = presented_nonce or ""
        if not stored or not presented:
            return None
        if not hmac.compare_digest(stored, _hash_secret(presented)):
            return None
    now = _utcnow()
    result = db.execute(
        update(PlatformLoginOAuthState)
        .where(
            PlatformLoginOAuthState.state_hash == state_hash,
            PlatformLoginOAuthState.consumed_at.is_(None),
            PlatformLoginOAuthState.expires_at > now,
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return None
    consumed = (
        db.query(PlatformLoginOAuthState)
        .filter(PlatformLoginOAuthState.state_hash == state_hash)
        .execution_options(populate_existing=True)
        .one_or_none()
    )
    return consumed


def create_broker_connect_state(
    db: Session,
    *,
    user_id: str,
    session_id: str,
    broker: str,
    connection_id: str | None,
    return_path: str | None = None,
    ttl_seconds: int = STATE_TTL_SECONDS,
) -> tuple[str, str]:
    """Persist a user+session-bound broker-connect state.

    Returns (raw_state, browser_nonce).
    """
    if not user_id or not session_id:
        raise ValueError("Broker connect state requires user_id and session_id")
    raw_state = generate_state()
    browser_nonce = generate_browser_nonce()
    now = _utcnow()
    db.add(
        BrokerConnectOAuthState(
            id=str(uuid4()),
            state_hash=_hash_secret(raw_state),
            user_id=user_id,
            session_hash=hash_session_id(session_id),
            broker=(broker or "UPSTOX").upper(),
            connection_id=connection_id,
            browser_nonce_hash=_hash_secret(browser_nonce),
            return_path=sanitize_return_path(return_path),
            created_at=now,
            expires_at=now + timedelta(seconds=max(1, int(ttl_seconds))),
        )
    )
    db.flush()
    return raw_state, browser_nonce


def consume_broker_connect_state(
    db: Session,
    raw_state: str | None,
    presented_nonce: str | None,
    *,
    user_id: str | None,
    session_id: str | None,
    require_browser_binding: bool,
) -> BrokerConnectOAuthState | None:
    """Validate user/session/browser binding then atomically consume state."""
    if not raw_state or not isinstance(raw_state, str):
        return None
    if not user_id or not session_id:
        return None
    state_hash = _hash_secret(raw_state)
    session_hash = hash_session_id(session_id)
    row = (
        db.query(BrokerConnectOAuthState)
        .filter(BrokerConnectOAuthState.state_hash == state_hash)
        .execution_options(populate_existing=True)
        .one_or_none()
    )
    if row is None or row.consumed_at is not None:
        return None
    if row.user_id != user_id:
        return None
    if not hmac.compare_digest(row.session_hash, session_hash):
        return None
    if require_browser_binding:
        stored = row.browser_nonce_hash or ""
        presented = presented_nonce or ""
        if not stored or not presented:
            return None
        if not hmac.compare_digest(stored, _hash_secret(presented)):
            return None
    now = _utcnow()
    result = db.execute(
        update(BrokerConnectOAuthState)
        .where(
            BrokerConnectOAuthState.state_hash == state_hash,
            BrokerConnectOAuthState.user_id == user_id,
            BrokerConnectOAuthState.session_hash == session_hash,
            BrokerConnectOAuthState.consumed_at.is_(None),
            BrokerConnectOAuthState.expires_at > now,
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return None
    return (
        db.query(BrokerConnectOAuthState)
        .filter(BrokerConnectOAuthState.state_hash == state_hash)
        .execution_options(populate_existing=True)
        .one_or_none()
    )
