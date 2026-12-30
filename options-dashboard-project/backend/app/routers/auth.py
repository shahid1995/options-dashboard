import asyncio
import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from fastapi.responses import JSONResponse, RedirectResponse

from app.brokers.domain.errors import BrokerError, BrokerErrorCode
from app.brokers.gateway import gateway
from app.config import settings
from app.db import SessionLocal, get_db
from app.identity import (
    BrokerConnection,
    BrokerToken,
    User,
    create_session_record,
    get_active_session,
    get_or_create_connection,
    get_or_create_user_from_google,
    get_or_create_user_from_upstox,
    hash_password,
    hash_session_id,
    remove_analytics_token,
    resolve_user_credentials,
    revoke_session,
    store_analytics_token,
    store_credentials,
    verify_password,
)
from app.routers.deps import (
    CurrentUser,
    AuthenticatedUser,
    SessionContext,
    get_session_context,
    get_session_id,
)
from app.services import token_store

logger = logging.getLogger(__name__)

def _serialize_utc(dt) -> str | None:
    """Serialize a datetime to ISO 8601 with explicit UTC offset.

    SQLite strips timezone info, so datetimes read back are naive UTC.
    This re-attaches UTC and produces +00:00 offset.
    """
    if dt is None:
        return None
    if hasattr(dt, "tzinfo") and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat() if hasattr(dt, "isoformat") else str(dt)


router = APIRouter()

SESSION_COOKIE = "session_id"


# ---------------------------------------------------------------------------
# Session cookie helpers
# ---------------------------------------------------------------------------

def _set_session_cookie(response, session_id: str) -> None:
    """Set the HttpOnly session cookie with the canonical attributes.

    The cookie value is the session ID only; it is never readable by scripts
    and only sent over HTTPS. ``path="/"`` is explicit so deletion uses the
    exact same scope.
    """
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        path="/",
        httponly=True,
        secure=True,
        samesite="none",
        max_age=60 * 60 * 24,
    )


def _clear_session_cookie(response) -> None:
    """Expire the session cookie using the same attributes it was set with.

    Browsers only remove a cookie when the deletion matches its name, path
    and domain. The cookie is set without a Domain attribute (host-only) with
    ``path="/"``, so deletion must use exactly the same combination.
    """
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        httponly=True,
        secure=True,
        samesite="none",
    )


# ---------------------------------------------------------------------------
# OAuth callback — vetted login-failure messages
# ---------------------------------------------------------------------------
#
# A login failure is reported to the browser via the login_error query
# parameter only as a vetted static message selected by the canonical broker
# error code. Provider response bodies, transport exception text and raw
# BrokerError.message values are never reflected into the redirect URL.

_BROKER_LOGIN_ERROR_MESSAGES = {
    BrokerErrorCode.AUTH_REQUIRED: "Upstox authentication failed. Please try again.",
    BrokerErrorCode.TOKEN_EXPIRED: "Upstox authentication failed. Please try again.",
    BrokerErrorCode.RATE_LIMITED: (
        "Upstox rate limit reached. Please try again shortly."
    ),
    BrokerErrorCode.MAINTENANCE: (
        "Upstox is currently unavailable for maintenance. Please try again later."
    ),
    BrokerErrorCode.NETWORK_ERROR: "Could not reach Upstox. Please try again.",
    BrokerErrorCode.UPSTREAM_ERROR: "Upstox login failed. Please try again later.",
    BrokerErrorCode.ACCOUNT_RESTRICTED: "Upstox login failed. Please try again later.",
}
_BROKER_LOGIN_ERROR_FALLBACK = "Broker login failed. Please try again later."


def _broker_login_error_message(code) -> str:
    """Vetted, user-readable login-failure message for a canonical error code."""
    try:
        key = code if isinstance(code, BrokerErrorCode) else BrokerErrorCode(code)
    except ValueError:
        return _BROKER_LOGIN_ERROR_FALLBACK
    return _BROKER_LOGIN_ERROR_MESSAGES.get(key, _BROKER_LOGIN_ERROR_FALLBACK)


# ---------------------------------------------------------------------------
# GET /auth/login — Phase 10.2B-2: BYOB-aware login
# ---------------------------------------------------------------------------

def _login_rejected(
    error_code: str,
    *,
    session: SessionContext | None = None,
    clear_cookie: bool = False,
) -> RedirectResponse:
    """Consistent, non-leaking rejection for a login that must not proceed.

    Only a fixed, generic error code is placed in the redirect. Tokens,
    credentials, ciphertext, key material and internal exception text never
    appear in the response.

    ``clear_cookie`` is honoured only when the rejected credential was
    actually supplied by the browser's HttpOnly ``session_id`` cookie. That
    lets a stale cookie be dropped so the user can retry OAuth, while an
    invalid X-Session-Id header (which may accompany a valid cookie) and
    operational failures on a valid session never delete a cookie. The
    request itself is still rejected.
    """
    response = RedirectResponse(
        f"{settings.FRONTEND_ORIGIN}?login_error={quote(error_code)}"
    )
    if clear_cookie and session is not None and session.source == "cookie":
        _clear_session_cookie(response)
    return response


@router.get("/login")
def login(
    broker: str = Query(default="UPSTOX"),
    session: SessionContext = Depends(get_session_context),
):
    """Redirect the browser to the broker's OAuth login page.

    Session policy (fail closed):

    - No session identifier supplied: genuinely anonymous request. The
      documented backward-compatible platform-credential OAuth flow is used
      and the OAuth state is unbound.
    - Session identifier supplied: the durable ``UserSession`` is the source
      of truth. It must exist and be active (not expired, not revoked), and
      its owner account must be active. Invalid, expired or revoked sessions
      are rejected — they never downgrade to a platform-credential or unbound
      OAuth flow.
    - A valid *platform-only* session (active ``UserSession`` with no broker
      binding — no ``broker_connection_id`` and no ``BrokerToken`` row, as
      created by email/password and Google login) stays valid after a restart
      without an in-memory or DB broker token. It proceeds with session-bound
      OAuth state and the same BYOB credential rules below.
    - A valid *broker-bound* session (has a ``broker_connection_id`` or a
      ``BrokerToken`` row) must still resolve a usable broker access token;
      a missing token or credentials that exist but cannot be decrypted are
      rejected with distinct log events.
    - Active session with genuinely absent broker credentials: platform
      fallback is permitted (BYOB credentials are optional per user).
    - Active session with stored credentials: they are decrypted and
      validated for THIS user; any database, decryption, configuration or
      validation error rejects the request.

    A rejected cookie-supplied session identifier also clears the stale
    HttpOnly session cookie so the user can retry OAuth without manually
    deleting it. Nothing is cleared for failures on a valid session or for
    header-supplied identifiers.

    ``gateway.create()`` is only reached after the session (when supplied)
    has been validated, so an invalid session can never create a broker
    adapter or receive platform credentials.
    """
    broker_id = broker.upper()
    session_id = session.session_id

    # Resolve per-user credentials (BYOB path).
    user_credentials: dict = {}
    if session_id is not None:
        # A supplied session identifier must be honoured or rejected; it must
        # never silently become an anonymous/platform-credential request.
        try:
            db = SessionLocal()
        except Exception:  # pylint: disable=broad-exception-caught  # fail closed on DB errors
            logger.error(
                "Login rejected: session lookup failed",
                extra={"event": "auth.login.session_lookup_failed"},
            )
            return _login_rejected("session_invalid", session=session)

        try:
            try:
                db_session = get_active_session(db, session_id)
            except Exception:  # pylint: disable=broad-exception-caught  # fail closed on DB errors
                logger.error(
                    "Login rejected: session lookup failed",
                    extra={"event": "auth.login.session_lookup_failed"},
                )
                return _login_rejected("session_invalid", session=session)
            if db_session is None:
                # The supplied identifier is not a live durable session
                # (missing, expired or revoked). Reject. If it came from the
                # browser cookie it is stale, so expire that cookie too —
                # otherwise every retry would resend the same rejected value.
                logger.warning(
                    "Login rejected: bound session is not active",
                    extra={"event": "auth.login.session_inactive"},
                )
                return _login_rejected(
                    "session_invalid", session=session, clear_cookie=True
                )

            try:
                user = db.query(User).filter(User.id == db_session.user_id).one_or_none()
            except Exception:  # pylint: disable=broad-exception-caught  # fail closed on DB errors
                logger.error(
                    "Login rejected: session lookup failed",
                    extra={"event": "auth.login.session_lookup_failed"},
                )
                return _login_rejected("session_invalid", session=session)
            if user is None or user.status != "active":
                logger.warning(
                    "Login rejected: account is not active",
                    extra={"event": "auth.login.account_inactive"},
                )
                return _login_rejected("session_invalid", session=session)

            # Session-type-aware policy: distinguish a genuine platform-only
            # session from a broker-bound session that is missing its token.
            try:
                broker_token_row = (
                    db.query(BrokerToken)
                    .filter(BrokerToken.session_hash == hash_session_id(session_id))
                    .first()
                )
            except Exception:  # pylint: disable=broad-exception-caught  # fail closed on DB errors
                logger.error(
                    "Login rejected: session lookup failed",
                    extra={"event": "auth.login.session_lookup_failed"},
                )
                return _login_rejected("session_invalid", session=session)
            is_broker_bound = (
                db_session.broker_connection_id is not None
                or broker_token_row is not None
            )
            if is_broker_bound:
                try:
                    # A broker-bound session must present a real broker token;
                    # a cached platform identity marker (email:/google:) is
                    # not a broker credential.
                    token = token_store.get_broker_token(session_id)
                except Exception:  # pylint: disable=broad-exception-caught  # fail closed on token-store/DB errors
                    logger.error(
                        "Login rejected: session token lookup failed",
                        extra={"event": "auth.login.token_lookup_failed"},
                    )
                    return _login_rejected("session_invalid", session=session)
                if token is None:
                    # Distinguish "no broker token is stored" from "a broker
                    # token exists but is not usable (decryption/config
                    # failure, or expired cache entry)". Both fail closed.
                    if (
                        broker_token_row is not None
                        and broker_token_row.broker_token_encrypted
                    ):
                        # Operational possibility (bad key config / corrupt
                        # ciphertext): keep the cookie on a valid durable
                        # session rather than logging the browser out.
                        logger.warning(
                            "Login rejected: broker credentials could not be decrypted",
                            extra={
                                "event": "auth.login.broker_credentials_unreadable"
                            },
                        )
                        return _login_rejected("session_invalid", session=session)
                    # The broker token was cleared or never stored (for example
                    # after a broker session error). Retrying with the same
                    # cookie would fail identically, so a cookie-supplied
                    # identifier is stale: expire it to break the OAuth retry
                    # loop. A header-supplied identifier never touches the cookie.
                    logger.warning(
                        "Login rejected: broker session has no broker token",
                        extra={"event": "auth.login.broker_token_missing"},
                    )
                    return _login_rejected(
                        "session_invalid", session=session, clear_cookie=True
                    )
            # Platform-only session: durable session + active user are
            # sufficient; no broker token is required.

            try:
                # Check for genuinely absent credentials first.
                conn = (
                    db.query(BrokerConnection)
                    .filter(
                        BrokerConnection.user_id == db_session.user_id,
                        BrokerConnection.broker == broker_id,
                        BrokerConnection.broker_api_key_encrypted.isnot(None),
                    )
                    .first()
                )
                if conn is not None:
                    # Stored credentials exist: decrypt and validate. Any
                    # crypto/config/ciphertext/empty-key failure raises.
                    user_credentials = resolve_user_credentials(
                        db_session.user_id, broker_id, db
                    )
                # conn is None: genuinely absent — platform fallback permitted.
            except Exception:  # pylint: disable=broad-exception-caught  # fail closed on DB/crypto/credential errors
                # Log the event only: exception text can carry
                # credential-adjacent detail and must not reach logs or the
                # response.
                logger.error(
                    "Login rejected: credential resolution failed",
                    extra={"event": "auth.login.credential_resolution_failed"},
                )
                return _login_rejected("credential_resolution_failed", session=session)
        finally:
            db.close()

    # Phase 10.2B-3: Embed session_id in signed OAuth state for callback
    # binding (authenticated-first flow). Only a validated session reaches
    # this point; an anonymous request gets an unbound CSRF-only state.
    try:
        if session_id is not None:
            state = token_store.create_oauth_state(session_id=session_id, broker=broker_id)
        else:
            state = token_store.create_oauth_state()  # genuinely anonymous
    except Exception:  # pylint: disable=broad-exception-caught  # fail closed: no adapter without a valid state
        logger.error(
            "Login rejected: could not create OAuth state",
            extra={"event": "auth.login.state_creation_failed"},
        )
        return _login_rejected("login_unavailable", session=session)

    adapter = gateway.create(broker_id, **user_credentials)
    return RedirectResponse(adapter.get_authorization_url(state))


# ---------------------------------------------------------------------------
# GET /auth/callback — Phase 10.2B-2: BYOB-aware callback
# ---------------------------------------------------------------------------

def _persist_oauth_identity_sync(
    profile: dict,
    broker_id: str,
    broker_account_id: str | None,
    access_token: str,
    expires_at,
) -> tuple[str, str | None]:
    """Run the whole OAuth persistence unit of work synchronously.

    Executed on a worker thread via asyncio.to_thread. It opens and closes its
    own SessionLocal, so no SQLAlchemy session crosses threads and no database
    transaction is held across an await on the event loop. Everything (user,
    broker connection, encrypted broker token and the session record) is
    committed atomically in one transaction; on any failure the transaction is
    rolled back and any in-memory token created for this attempt is removed.

    Returns ``(session_id, connection_id)``.
    """
    db = SessionLocal()
    session_id: str | None = None
    try:
        user = get_or_create_user_from_upstox(db, profile)
        if user.status != "active":
            db.rollback()
            raise HTTPException(status_code=403, detail="StrikeNova account is not active")

        connection = None
        if broker_account_id:
            connection = get_or_create_connection(
                db, user.id, broker_id, broker_account_id
            )
        else:
            logger.warning(
                "Could not extract broker account ID from %s profile", broker_id
            )

        connection_id = connection.id if connection else None
        # db_session=db: the token row joins THIS transaction (flush only, no
        # own commit). set_token still encrypts the token here on the worker
        # thread, so the 480k-iteration PBKDF2 never runs on the event loop.
        session_id = token_store.set_token(
            access_token,
            connection_id=connection_id,
            expires_at=expires_at,
            db_session=db,
        )
        create_session_record(
            db, user.id, session_id,
            broker_connection_id=connection_id,
        )
        db.commit()
        return session_id, connection_id
    except Exception:
        db.rollback()
        if session_id:
            try:
                # Remove the in-memory token created above; its DB row was
                # rolled back, so _clear_token_in_db is a no-op.
                token_store.clear_token(session_id)
            except Exception:  # pylint: disable=broad-exception-caught  # pragma: no cover - defensive cleanup
                logger.error(
                    "Failed to clear token after callback persistence error",
                    extra={"event": "auth.callback.persist_cleanup_failed"},
                )
        raise
    finally:
        db.close()


def _discard_cancelled_login_sync(session_id: str) -> None:
    """Best-effort cleanup for a login whose callback was cancelled after the
    worker committed a session: revoke the session record and clear the token
    (memory + DB). Runs on a worker thread with its own session."""
    from sqlalchemy.exc import SQLAlchemyError

    db = SessionLocal()
    try:
        revoke_session(db, session_id)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "Could not revoke session after cancelled OAuth callback",
            extra={"event": "auth.callback.cancel_revoke_failed", "session_prefix": session_id[:8]},
        )
    finally:
        db.close()
    try:
        token_store.clear_token(session_id)
    except Exception:  # pylint: disable=broad-exception-caught  # best-effort cleanup boundary
        logger.warning(
            "Could not clear token after cancelled OAuth callback",
            extra={"event": "auth.callback.cancel_clear_failed", "session_prefix": session_id[:8]},
        )


async def _await_worker_settled(work: "asyncio.Future"):
    """Wait for a shielded worker future to finish, absorbing repeated
    cancellation. Returns its result on success; re-raises on failure so
    the caller can observe worker exceptions instead of silently treating
    them as ``None``."""
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:  # NOSONAR python:S7497 -- only called from inside an active cancellation handler; absorbs *repeated* cancellation while the shielded worker settles, and the callback always re-raises the original CancelledError
            continue  # still pending: keep waiting so cleanup can be accurate
        except Exception:  # pylint: disable=broad-exception-caught,try-except-raise  # worker result retrieval boundary
            # Re-raise so the caller observes the failure.
            raise
    if work.cancelled():
        raise asyncio.CancelledError()
    exc = work.exception()
    if exc is not None:
        raise exc
    return work.result()


@router.get("/callback")
async def callback(
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
    broker: str = Query(default="UPSTOX"),
):
    """Complete broker OAuth using USER's per-user credentials (BYOB).

    Both the authorization-code exchange AND the profile fetch use the
    SAME user's API key/secret.  No shared platform credentials in BYOB path.
    """
    if error:
        return RedirectResponse(f"{settings.FRONTEND_ORIGIN}?login_error={quote(error)}")
    # Phase 10.2B-3: Extract session_id + broker from signed OAuth state.
    # This eliminates the race condition — we know EXACTLY which user initiated OAuth.
    state_data = token_store.consume_oauth_state(state)
    if state_data is None:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    if not code:
        raise HTTPException(status_code=400, detail="Missing authorization code")

    bound_session_id = state_data.get("session_id", "")
    broker_id = state_data.get("broker", broker.upper())

    # Resolve user's per-user credentials from the bound session.
    # Deterministic: we know exactly which session initiated this OAuth flow.
    user_credentials: dict = {}

    if bound_session_id:
        def _resolve_credentials_sync() -> tuple[str | None, dict | None]:
            """Run credential resolution (including PBKDF2 decryption) on a
            worker thread so the async event loop is never blocked.

            Returns (user_id, credentials) on success, (user_id, None) when
            credentials are genuinely absent (platform fallback allowed), or
            raises on any database/crypto/decryption failure (fail closed)."""
            db = SessionLocal()
            try:
                session = get_active_session(db, bound_session_id)
                if session is None:
                    # Invalid/expired/revoked/missing session: fail closed.
                    raise ValueError("bound session is not active")
                uid = session.user_id
                # Check for genuinely absent credentials WITHOUT decrypting.
                conn = (
                    db.query(BrokerConnection)
                    .filter(
                        BrokerConnection.user_id == uid,
                        BrokerConnection.broker == broker_id,
                        BrokerConnection.broker_api_key_encrypted.isnot(None),
                    )
                    .first()
                )
                if conn is None:
                    # Genuinely absent — platform fallback permitted.
                    return uid, None
                # Credentials exist; decrypt and validate. Any failure here
                # (CryptoConfigurationError, InvalidToken, empty key, DB error)
                # propagates and fails closed.
                creds = resolve_user_credentials(uid, broker_id, db)
                return uid, creds
            finally:
                db.close()

        try:
            _uid, resolved = await asyncio.to_thread(
                _resolve_credentials_sync
            )
        except Exception:  # pylint: disable=broad-exception-caught  # fail closed
            # Fixed message + event only: the exception may carry credential
            # material (API key/secret, ciphertext, key) and must never be logged.
            logger.error(
                "Credential resolution failed for bound session",
                extra={"event": "auth.callback.credential_resolution_failed"},
            )
            return RedirectResponse(
                f"{settings.FRONTEND_ORIGIN}?login_error=credential_resolution_failed"
            )
        if resolved is None:
            # Genuinely absent — use platform fallback (backward compat).
            user_credentials = {}
        else:
            user_credentials = resolved

    try:
        # Create adapter with USER's credentials — both exchange and profile
        # use the same user's API key (single adapter creation, no double-bug)
        adapter = gateway.create(broker_id, **user_credentials)
        access_token = await adapter.exchange_authorization_code(code)
        profile = await gateway.create(
            broker_id, access_token=access_token, **user_credentials
        ).get_profile()
    except BrokerError as e:
        # Log only the stable error code / HTTP status. The exception object
        # and message stay out of logs, and the browser receives only the
        # vetted static message for the canonical code — never provider
        # response text or transport exception details.
        logger.error(
            "Token/profile exchange failed",
            extra={
                "event": "auth.callback.token_exchange_failed",
                "error_code": e.code.value,
                "status_code": e.status_code,
            },
        )
        login_error = _broker_login_error_message(e.code)
        return RedirectResponse(
            f"{settings.FRONTEND_ORIGIN}?login_error={quote(login_error)}"
        )

    # Phase 10.1: persist StrikeNova identity and durable session ownership.
    #
    # The ENTIRE persistence unit of work (user, connection, encrypted token,
    # session record + commit) runs synchronously in ONE worker thread with its
    # own SessionLocal. The event loop therefore never awaits while a database
    # transaction or row lock is open, and no SQLAlchemy session crosses
    # threads. The token write's PBKDF2 also runs off the event loop.
    broker_account_id = adapter.extract_account_id(profile)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    try:
        work = asyncio.ensure_future(
            asyncio.to_thread(
                _persist_oauth_identity_sync,
                profile,
                broker_id,
                broker_account_id,
                access_token,
                expires_at,
            )
        )
    except Exception:  # pylint: disable=broad-exception-caught  # pragma: no cover - scheduling failure: any error means redirect with login error
        logger.error(
            "Failed to schedule OAuth identity persistence",
            extra={"event": "auth.callback.persistence_schedule_failed"},
        )
        return RedirectResponse(
            f"{settings.FRONTEND_ORIGIN}?login_error=account_setup_failed"
        )

    try:
        session_id, _connection_id = await asyncio.shield(work)
    except asyncio.CancelledError:
        # The callback was cancelled while the worker was running. The worker
        # keeps running (a thread cannot be cancelled); wait for it to settle
        # so we know whether it committed a session, then clean that up before
        # re-raising. Nothing is left as a live session or cached token.
        # The original CancelledError is always re-raised below, even when the
        # worker or the cleanup itself fails: the task stays cancelled and the
        # failure is only logged.
        result = None
        try:
            result = await _await_worker_settled(work)
        except Exception:  # pylint: disable=broad-exception-caught  # worker failure boundary: log; cancellation still propagates
            # Event only: the failure may embed the broker access token or
            # credentials, and the original CancelledError still propagates.
            logger.error(
                "OAuth persistence worker failed during cancellation",
                extra={"event": "auth.callback.persistence_worker_failed"},
            )
        if result is not None:
            committed_session_id = result[0]
            # Run cleanup in a single shielded worker so repeated cancellation
            # cannot start overlapping cleanup threads. _discard_cancelled_login_sync
            # is already idempotent at the DB level (revoke_session checks
            # revoked_at IS NULL, clear_token is safe to repeat).
            cleanup_work = asyncio.ensure_future(
                asyncio.to_thread(_discard_cancelled_login_sync, committed_session_id)
            )
            try:
                # _await_worker_settled keeps shielding this same cleanup worker
                # through any repeated cancellation until it finishes, so a
                # second cleanup thread is never started. Worker failures are
                # logged; the original CancelledError still propagates below.
                await _await_worker_settled(cleanup_work)
            except Exception:  # pylint: disable=broad-exception-caught  # defensive cleanup: log; cancellation still propagates
                logger.error(
                    "Cleanup after cancelled OAuth callback failed",
                    extra={"event": "auth.callback.cleanup_worker_failed"},
                )
        raise
    except HTTPException:
        raise
    except Exception:  # pylint: disable=broad-exception-caught  # OAuth callback boundary: redirect with a login error instead of a 500
        logger.error(
            "Failed to persist StrikeNova identity/session",
            extra={"event": "auth.callback.persistence_failed"},
        )
        return RedirectResponse(
            f"{settings.FRONTEND_ORIGIN}?login_error=account_setup_failed"
        )

    # Phase 7.24.8: Also persist the token for CLI tools.
    try:
        from app.services.upstox_token_manager import UpstoxTokenManager

        _mgr = UpstoxTokenManager()
        _mgr.save(access_token, expires_at=expires_at)
    except Exception:  # pylint: disable=broad-exception-caught  # optional CLI token cache; failure must not fail the login
        logger.debug("Could not persist token to cache (non-critical)")

    # Send the user back to the dashboard. The session ID is passed in the
    # URL fragment because it is not sent to servers as a query parameter.
    response = RedirectResponse(
        f"{settings.FRONTEND_ORIGIN}/dashboard#session_id={session_id}"
    )
    _set_session_cookie(response, session_id)
    return response


# ---------------------------------------------------------------------------
# POST /auth/connect — Phase 10.2B-2: Store broker credentials (BYOB)
# ---------------------------------------------------------------------------

@router.post("/connect")
def connect_broker(
    broker: str = Body(..., embed=True),
    api_key: str = Body(..., embed=True),
    api_secret: str = Body(..., embed=True),
    redirect_uri: str | None = Body(default=None, embed=True),
    display_label: str | None = Body(default=None, embed=True),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Store a user's broker Developer App credentials (BYOB onboarding).

    The user must be authenticated to StrikeNova first.
    Credentials are encrypted and stored in broker_connections.

    Validation:
    - api_key and api_secret must be non-empty strings
    - Maximum length: 512 characters each
    """
    # Input validation
    api_key = api_key.strip()
    api_secret = api_secret.strip()

    if not api_key:
        raise HTTPException(status_code=422, detail="api_key must not be empty")
    if len(api_key) > 512:
        raise HTTPException(
            status_code=422, detail="api_key must be 512 characters or fewer"
        )
    if not api_secret:
        raise HTTPException(status_code=422, detail="api_secret must not be empty")
    if len(api_secret) > 512:
        raise HTTPException(
            status_code=422, detail="api_secret must be 512 characters or fewer"
        )

    conn = store_credentials(
        db,
        user_id=user.user_id,
        broker=broker,
        api_key=api_key,
        api_secret=api_secret,
        redirect_uri=redirect_uri,
        display_label=display_label,
    )
    db.commit()

    return {
        "ok": True,
        "connection_id": conn.id,
        "broker": conn.broker,
        "status": conn.status,
    }


# ---------------------------------------------------------------------------
# POST /auth/register — Email/password registration (minimal)
# ---------------------------------------------------------------------------

@router.post("/register")
def register(
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
    display_name: str | None = Body(default=None, embed=True),
    db: Session = Depends(get_db),
):
    """Register a new StrikeNova account with email/password.

    This is a minimal registration endpoint for manual verification.
    The primary auth flow remains Upstox OAuth.
    """
    email = email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="A valid email address is required")
    if len(email) > 320:
        raise HTTPException(status_code=422, detail="Email must be 320 characters or fewer")
    if not password:
        raise HTTPException(status_code=422, detail="Password must not be empty")
    if len(password) < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters")
    if len(password) > 128:
        raise HTTPException(status_code=422, detail="Password must be 128 characters or fewer")

    # An anonymous registration request proves nothing about ownership of an
    # existing account, so it must never attach or replace local credentials.
    # Every pre-existing account shape fails closed with the same generic
    # response: otherwise the route both enables account takeover (an attacker
    # supplies an OAuth user's email and chooses their password) and leaks
    # whether the address belongs to an OAuth or a local account.
    # Linking a local password to an existing account requires a separate
    # authenticated + recent-authentication (or verified single-use token)
    # flow, which this endpoint deliberately does not implement.
    existing = db.query(User).filter(User.email == email).one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=409, detail="An account with this email already exists"
        )

    user = User(
        id=str(uuid4()),
        email=email,
        password_hash=hash_password(password),
        display_name=display_name or email.split("@")[0],
        status="active",
        identity_source="email",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    return {"ok": True, "message": "Account created", "user_id": user.id}


# ---------------------------------------------------------------------------
# POST /auth/login-email — Email/password login
# ---------------------------------------------------------------------------

@router.post("/login-email")
def login_email(
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Authenticate with email/password and return a session.

    Returns session_id in the response body (not in a cookie) so the
    frontend can store it in localStorage and send as X-Session-Id.
    """
    email = email.strip().lower()
    if not email or not password:
        raise HTTPException(status_code=422, detail="Email and password are required")

    user = db.query(User).filter(User.email == email).one_or_none()
    if user is None or not user.password_hash:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    if not verify_password(password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Create session — generate a unique session-bound token (not a broker
    # access token; email login has no broker token).  Each login gets a
    # distinct, non-guessable value so two users cannot share a session
    # and DB fallback after restart returns the correct per-session value.
    from app.services.token_store import set_token

    user.last_login_at = datetime.now(timezone.utc)
    session_token = f"email:{user.id}:{secrets.token_urlsafe(24)}"
    session_id = set_token(
        session_token,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        persist_to_db=False,  # Platform sessions use UserSession, not BrokerToken
    )
    create_session_record(db, user.id, session_id)
    db.commit()

    return {
        "ok": True,
        "session_id": session_id,
        "user": {
            "user_id": user.id,
            "email": user.email,
            "display_name": user.display_name,
        },
    }


# ---------------------------------------------------------------------------
# POST /auth/google/state — Generate HMAC-signed state for nonce binding
# ---------------------------------------------------------------------------

@router.post("/google/state")
def google_oauth_state():
    """Generate an HMAC-signed state value for Google OAuth nonce binding.

    The frontend calls this before redirecting to Google.  It stores a
    random nonce in HMAC-signed state and returns the state string.
    The frontend includes this state in the Google OAuth URL.
    When Google redirects back, the frontend sends the state alongside
    the id_token to POST /auth/google.
    """
    state = token_store.create_google_oauth_state()
    # Return both state and nonce.  The frontend must use the nonce value
    # (not generate its own) as the Google OAuth nonce parameter, so the
    # backend can later compare it against the JWT nonce claim.
    nonce = token_store.peek_google_oauth_nonce(state)
    return {"state": state, "nonce": nonce}


# ---------------------------------------------------------------------------
# POST /auth/google — Google One Tap / Sign-In
# ---------------------------------------------------------------------------

@router.post("/google")
def google_auth(
    credential: str = Body(..., embed=True),
    state: str | None = Body(default=None, embed=True),
    db: Session = Depends(get_db),
):
    """Authenticate via Google Sign-In (One Tap / GIS).

    Accepts a Google ID token (JWT), verifies it against Google's public
    keys, extracts the user's identity, and creates or links a StrikeNova
    account.

    Account linking:
    - If a user with this Google sub exists → login.
    - If a user with this email exists → link Google to existing account.
    - Otherwise → create new account.

    Returns session_id and user info (same shape as /auth/login-email).
    """
    if not credential:
        raise HTTPException(status_code=422, detail="Google credential is required")

    # Phase A security: state is MANDATORY for nonce binding.
    # The HMAC-signed state carries a nonce that must match the JWT nonce.
    # Without state, an attacker could replay a stolen Google ID token.
    if not state:
        raise HTTPException(
            status_code=401,
            detail="Google OAuth state is required. Please restart the sign-in flow.",
        )

    expected_nonce = token_store.consume_google_oauth_state(state)
    if expected_nonce is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired Google OAuth state",
        )

    # Verify the Google ID token
    google_user = _verify_google_token(credential, expected_nonce=expected_nonce)
    if google_user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired Google credential")

    # Get or create the StrikeNova user
    try:
        user = get_or_create_user_from_google(
            db,
            google_sub=google_user["sub"],
            email=google_user.get("email"),
            display_name=google_user.get("name"),
        )
    except Exception as exc:
        db.rollback()
        logger.error(
            "Failed to create/link Google user",
            extra={"event": "auth.google.user_link_failed"},
        )
        raise HTTPException(status_code=500, detail="Account creation failed") from exc

    if user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")

    # Create session (same pattern as email login)
    user.last_login_at = datetime.now(timezone.utc)
    session_token = f"google:{user.id}:{secrets.token_urlsafe(24)}"
    session_id = token_store.set_token(
        session_token,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        persist_to_db=False,  # Platform sessions use UserSession, not BrokerToken
    )
    create_session_record(db, user.id, session_id)
    db.commit()

    return {
        "ok": True,
        "session_id": session_id,
        "user": {
            "user_id": user.id,
            "email": user.email,
            "display_name": user.display_name,
            "identity_source": user.identity_source,
        },
    }


def _verify_google_token(credential: str, expected_nonce: str) -> dict | None:
    """Verify a Google ID token (JWT) and return the payload.

    Uses Google's public JWKS endpoint to verify the token signature.
    Returns the decoded payload with at minimum 'sub' and optionally
    'email', 'name', 'picture'.

    Returns None if verification fails.
    """
    import binascii
    import json
    from urllib.request import Request, urlopen
    import base64 as _b64

    client_id = settings.GOOGLE_CLIENT_ID
    if not client_id:
        logger.error("GOOGLE_CLIENT_ID not configured")
        raise HTTPException(
            status_code=500,
            detail="Google authentication is not configured",
        )

    try:
        # Split the JWT
        parts = credential.split(".")
        if len(parts) != 3:
            return None

        header_b64, payload_b64, _signature_b64 = parts

        # Decode header to get kid
        header_json = _b64.urlsafe_b64decode(header_b64 + "==")
        header = json.loads(header_json)
        kid = header.get("kid")
        alg = header.get("alg")
        if alg != "RS256" or not kid:
            return None

        # Phase A security: Pre-flight checks on payload BEFORE JWKS fetch.
        # Decode the payload to check issuer and nonce early — avoids an
        # unnecessary network round-trip to Google JWKS for obviously
        # invalid tokens.
        try:
            payload_pre = json.loads(_b64.urlsafe_b64decode(payload_b64 + "=="))
        except (binascii.Error, ValueError):
            return None

        # Explicit issuer validation — prevents acceptance of JWTs from
        # non-Google issuers.
        valid_issuers = {"https://accounts.google.com", "accounts.google.com"}
        if payload_pre.get("iss") not in valid_issuers:
            # Do not log the untrusted issuer value: it is credential-derived
            # and attacker-controlled. Fixed message + event only.
            logger.warning(
                "Google token rejected: invalid issuer",
                extra={"event": "auth.google.token_rejected_invalid_issuer"},
            )
            return None

        # Nonce validation — MANDATORY.
        # The expected_nonce comes from the HMAC-signed state (required by
        # POST /auth/google).  The JWT nonce MUST match exactly.
        # This cryptographically binds the token to this specific auth attempt.
        jwt_nonce = payload_pre.get("nonce")
        if not jwt_nonce:
            logger.warning("Google token rejected: missing nonce claim")
            return None
        if expected_nonce is None:
            # Defensive: should never reach here (state is required upstream)
            logger.warning("Google token rejected: no expected nonce (state missing)")
            return None
        if jwt_nonce != expected_nonce:
            logger.warning(
                "Google token rejected: nonce mismatch (expected from state, got from JWT)",
            )
            return None

        # Fetch Google's public keys
        jwks_url = "https://www.googleapis.com/oauth2/v3/certs"
        req = Request(jwks_url, headers={"User-Agent": "StrikeNova/1.0"})
        with urlopen(req, timeout=10) as resp:
            jwks = json.loads(resp.read())

        # Find the matching key and build RSA public key directly
        from jwt import decode as jwt_decode
        from jwt.algorithms import RSAAlgorithm

        rsa_key = None
        for key in jwks.get("keys", []):
            if key.get("kid") == kid:
                rsa_key = RSAAlgorithm.from_jwk(key)
                break
        if rsa_key is None:
            return None

        payload = jwt_decode(
            credential,
            rsa_key,
            algorithms=["RS256"],
            audience=client_id,
            options={"verify_exp": True},
        )

        return {
            "sub": payload["sub"],
            "email": payload.get("email"),
            "name": payload.get("name"),
            "picture": payload.get("picture"),
        }
    except Exception:  # pylint: disable=broad-exception-caught  # fail-closed verification boundary: any malformed/invalid credential returns None
        # Phase A fix: remove debug print, use structured logging only.
        # Never log the credential/token itself, the exception text (which
        # may embed the token) or a traceback: fixed message + event only.
        logger.warning(
            "Google token verification failed",
            extra={"event": "auth.google.token_verification_failed"},
        )
        return None


# ---------------------------------------------------------------------------
# Remaining endpoints (unchanged from 10.2A)
# ---------------------------------------------------------------------------

@router.get("/status")
def status(session_id: str | None = Depends(get_session_id)):
    """Frontend calls this to check if the current session is valid."""
    return {"logged_in": token_store.get_token(session_id) is not None}


@router.get("/me")
def me(session_id: str | None = Depends(get_session_id), db: Session = Depends(get_db)):
    """Return the authenticated StrikeNova account without broker secrets."""
    if token_store.get_token(session_id) is None:
        raise HTTPException(status_code=401, detail="Not logged in")

    session = get_active_session(db, session_id)
    if session is None:
        raise HTTPException(status_code=401, detail="StrikeNova session is invalid or expired")

    user = db.query(User).filter(User.id == session.user_id).one_or_none()
    if user is None or user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")

    return {
        "user_id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "status": user.status,
        "identity_source": user.identity_source,
        "broker_provider": user.broker_provider,
        "created_at": _serialize_utc(user.created_at),
        "last_login_at": _serialize_utc(user.last_login_at),
    }


@router.post("/logout")
def logout(
    session: SessionContext = Depends(get_session_context),
    db: Session = Depends(get_db),
):
    """Revoke the supplied session and expire the browser's session cookie.

    Recovery-safe: logout must always be able to clear a stale HttpOnly cookie
    even when the broker token is already gone in memory and in the database
    (expired, cleared after a broker error, or lost across a restart). It
    therefore does NOT require a live token lookup to succeed.

    Scoped strictly to the supplied session identifier (``revoke_session``
    matches by the hash of that exact ID), so it can never revoke another
    user's or another browser's session. A request that supplies no session
    identifier at all still fails with 401.
    """
    session_id = session.session_id
    if not session_id:
        raise HTTPException(status_code=401, detail="Not logged in")

    revoke_session(db, session_id)
    db.commit()

    # Best-effort for a session that may already be absent: removes the
    # in-memory entry and any durable BrokerToken row for this session only.
    token_store.clear_token(session_id)
    response = JSONResponse({"ok": True})
    _clear_session_cookie(response)
    return response


# ---------------------------------------------------------------------------
# Analytics Token endpoints (Phase 10.2B-4)
# ---------------------------------------------------------------------------


@router.post("/connect-analytics-token")
def connect_analytics_token(
    broker: str = Body(default="UPSTOX", embed=True),
    analytics_token: str = Body(..., embed=True),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Store the user's Analytics Token for read-only market data access.

    The user must have an active broker connection for this broker.
    The Analytics Token is encrypted and stored on the broker_connection row.

    Validation:
    - analytics_token must be non-empty
    - Maximum length: 512 characters
    """
    analytics_token = analytics_token.strip()
    if not analytics_token:
        raise HTTPException(status_code=422, detail="analytics_token must not be empty")
    if len(analytics_token) > 512:
        raise HTTPException(
            status_code=422, detail="analytics_token must be 512 characters or fewer"
        )

    try:
        store_analytics_token(db, user.user_id, broker, analytics_token)
        db.commit()
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    return {"ok": True, "broker": broker.upper(), "message": "Analytics Token stored"}


@router.get("/analytics-token/status")
def analytics_token_status(
    broker: str = Query(default="UPSTOX"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Check if the user has an Analytics Token stored for this broker.

    Does NOT return the actual token — only whether it exists.
    """
    conn = (
        db.query(BrokerConnection)
        .filter(
            BrokerConnection.user_id == user.user_id,
            BrokerConnection.broker == broker.upper(),
            BrokerConnection.status == "connected",
            BrokerConnection.is_default == True,
        )
        .first()
    )
    if conn is None:
        return {
            "has_analytics_token": False,
            "broker": broker.upper(),
            "message": "No connected broker found",
        }

    return {
        "has_analytics_token": conn.broker_analytics_token_encrypted is not None,
        "broker": broker.upper(),
        "connection_id": conn.id,
    }


@router.delete("/analytics-token")
def delete_analytics_token(
    broker: str = Query(default="UPSTOX"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Remove the user's Analytics Token for this broker."""
    removed = remove_analytics_token(db, user.user_id, broker)
    db.commit()

    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"No Analytics Token found for {broker.upper()}",
        )

    return {"ok": True, "broker": broker.upper(), "message": "Analytics Token removed"}
