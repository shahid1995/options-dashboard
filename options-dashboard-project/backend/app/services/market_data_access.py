"""Canonical read-only market-data token resolution for request routes.

Market-data routes must work for BOTH:
  - a broker OAuth session (the session's own broker access token), and
  - a platform-only session (Google/email sign-in) whose user owns a valid
    stored read-only Analytics Token.

Trading/account routes continue to use the broker OAuth session token only.
An Analytics Token can never authorize trading because this resolver is
used only by read-only market-data routes, and the token stays user-scoped
through ``get_analytics_connection``.

The resolver never returns a protocol session identity marker as a broker
token and never falls back across users.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.identity import User, get_active_session, get_analytics_connection
from app.services import token_store

SOURCE_BROKER_OAUTH = "broker_oauth"
SOURCE_ANALYTICS_TOKEN = "analytics_token"

_UNSET = object()


@dataclass(frozen=True)
class MarketDataAccess:
    token: str
    source: str
    connection_id: str | None = None


def resolve_market_data_access(
    session_id: str | None,
    *,
    broker_token: object = _UNSET,
    db: Session | None = None,
) -> MarketDataAccess:
    """Resolve the caller's read-only market-data token.

    Raises 401 when there is no valid platform session, and 403 when the
    session is valid but has neither a broker token nor an active Analytics
    Token (or the account is inactive).
    """
    if broker_token is _UNSET:
        broker_token = token_store.get_token(session_id) if session_id else None

    if broker_token and not token_store.is_platform_session_marker(broker_token):
        return MarketDataAccess(token=broker_token, source=SOURCE_BROKER_OAUTH)

    if not session_id:
        raise HTTPException(
            status_code=401,
            detail="Not logged in. Visit /auth/login first.",
        )

    own_db = False
    session_db = db
    if session_db is None:
        from app.db import SessionLocal

        session_db = SessionLocal()
        own_db = True
    try:
        active = get_active_session(session_db, session_id)
        if active is not None:
            user = (
                session_db.query(User).filter(User.id == active.user_id).one_or_none()
            )
            if user is not None and user.status == "active":
                conn = get_analytics_connection(
                    session_db, user.id, "UPSTOX"
                )
                if conn is not None and conn.broker_analytics_token_encrypted:
                    from app.crypto import decrypt

                    return MarketDataAccess(
                        token=decrypt(conn.broker_analytics_token_encrypted),
                        source=SOURCE_ANALYTICS_TOKEN,
                        connection_id=conn.id,
                    )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "No broker token available. Connect your broker or add "
                        "a read-only Analytics Token in Connections."
                    ),
                )
            if user is not None:
                raise HTTPException(
                    status_code=403, detail="StrikeNova account is not active."
                )

        # A cached platform marker without a valid database session is not
        # a logged-in session.
        raise HTTPException(
            status_code=401,
            detail="Not logged in. Visit /auth/login first.",
        )
    finally:
        if own_db:
            session_db.close()
