from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db


def get_session_id(
    request: Request,
    x_session_id: str | None = Header(default=None),
) -> str | None:
    """Resolve the session identifier from the request.

    The HttpOnly cookie is the browser transport.  The ``X-Session-Id``
    header is honoured only when ``SESSION_HEADER_TRANSPORT_ENABLED`` is
    explicitly enabled (legacy test/CLI clients); it is disabled by default so
    a production browser can never authenticate with a JavaScript-readable
    identifier.
    """
    cookie_name = getattr(settings, "SESSION_COOKIE_NAME", "session_id")
    cookie_value = request.cookies.get(cookie_name)
    if getattr(settings, "SESSION_HEADER_TRANSPORT_ENABLED", False) and x_session_id:
        return x_session_id
    return cookie_value


@dataclass(frozen=True)
class AuthenticatedUser:
    """Canonical application identity resolved from a session.

    ``user_id`` is the durable ``users.id`` (UUID) — the application-level
    identity that every data query must use.  ``access_token`` is the broker
    token required for Upstox API calls, or ``None`` when the session is
    platform-only (Google/email) with no broker connection.
    """
    user_id: str
    access_token: str | None


def _extract_session_id(
    x_session_id: str | None,
    session_id_cookie: str | None,
) -> str:
    """Extract session ID from header/cookie, raising 401 if absent.

    Retained for direct callers; honours the header transport setting.
    """
    if getattr(settings, "SESSION_HEADER_TRANSPORT_ENABLED", False):
        sid = x_session_id or session_id_cookie
    else:
        sid = session_id_cookie
    if not sid:
        raise HTTPException(status_code=401, detail="Not logged in. Visit /auth/login first.")
    return sid


def _resolve_user(db: Session, sid: str) -> AuthenticatedUser:
    """Core resolution: session_id → (user_id, access_token|None).

    F-03: both the platform session/user status and the broker token are
    resolved from the database (``identity.resolve_session``), never from the
    in-memory token_store cache.  A broker token is only returned when it is
    stored against a BrokerConnection owned by the resolved user.

    Raises 401/403 on any failure.  Pure logic, no DI.
    """
    from app.identity import resolve_session

    resolved = resolve_session(db, sid)
    if resolved is None:
        raise HTTPException(status_code=401, detail="Session is invalid or expired.")

    if not resolved.user_active or resolved.user is None:
        raise HTTPException(status_code=403, detail="StrikeNova account is not active.")

    # access_token is None for platform-only sessions (no owned broker token)
    return AuthenticatedUser(
        user_id=resolved.user.id,
        access_token=resolved.broker_token,
    )


def get_current_user(
    request: Request,
    x_session_id: str | None = Header(default=None),
) -> AuthenticatedUser:
    """Resolve session → user identity WITHOUT a shared DB session.

    Creates its own ``SessionLocal`` connection.  Use this when the endpoint
    does NOT need a ``db: Session = Depends(get_db)`` parameter (e.g.
    market-status, broker-profile that only need the access token).

    Phase 10.2A canonical dependency — uses ``user.id`` (UUID) as the
    application-level identity.  ``session_id`` is transport-only.
    """
    sid = get_session_id(request, x_session_id)
    if not sid:
        raise HTTPException(status_code=401, detail="Not logged in. Visit /auth/login first.")
    from app.db import SessionLocal
    own_db = SessionLocal()
    try:
        return _resolve_user(own_db, sid)
    finally:
        own_db.close()


class CurrentUser:
    """FastAPI dependency class that shares the request's DB session.

    Usage in an endpoint::

        user: AuthenticatedUser = Depends(CurrentUser())

    This resolves ``db: Session = Depends(get_db)`` first, then queries the
    ``users`` / ``user_sessions`` tables on that same connection — avoiding a
    second connection and keeping tests on the same in-memory database.

    For endpoints that do NOT need a ``db`` parameter, use the simpler
    ``get_current_user`` function dependency instead.
    """

    def __call__(
        self,
        request: Request,
        db: Session = Depends(get_db),
        x_session_id: str | None = Header(default=None),
    ) -> AuthenticatedUser:
        sid = get_session_id(request, x_session_id)
        if not sid:
            raise HTTPException(status_code=401, detail="Not logged in. Visit /auth/login first.")
        return _resolve_user(db, sid)
