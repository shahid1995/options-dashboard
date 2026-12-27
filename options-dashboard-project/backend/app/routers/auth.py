import logging
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from fastapi.responses import JSONResponse, RedirectResponse

from app.brokers.domain.errors import BrokerError
from app.brokers.gateway import gateway
from app.config import settings
from app.db import SessionLocal, get_db
from app.identity import (
    CLAIM_ACCOUNT_PURPOSE,
    MFA_LOGIN_PURPOSE,
    PASSWORD_RESET_PURPOSE,
    VERIFY_EMAIL_PURPOSE,
    BrokerConnection,
    EmailVerificationToken,
    GoogleAccountLinkRequiredError,
    GoogleLinkUntrustedError,
    User,
    accept_totp_counter,
    consume_recovery_code_atomic,
    find_credential_connection,
    hash_email_token,
    hash_password,
    hash_session_id,
    persist_broker_token_for_session,
    resolve_connection_credentials,
    revoke_all_user_sessions,
    revoke_email_tokens,
    revoke_other_user_sessions,
    revoke_session,
    revoke_user_session,
    save_recovery_hashes,
    store_analytics_token,
    store_credentials,
    verify_password,
)  # noqa: F401  (re-exports used by tests/helpers historically)
from app.identity import (
    consume_email_token,
    create_session_record,
    get_active_session,
    get_or_create_user_from_google,
    get_or_create_user_from_upstox,
    issue_email_token,
    link_google_to_user,
    list_active_sessions,
    password_needs_rehash,
    remove_analytics_token,
)
from app.routers.deps import CurrentUser, AuthenticatedUser, get_session_id
from app.services.account_security import (
    build_otpauth_uri,
    create_csrf_token,
    generate_recovery_codes,
    generate_totp_secret,
    hash_client_ip,
    hash_recovery_code,
    match_totp_counter,
    sanitize_user_agent,
    validate_password,
    verify_and_remove_recovery_code,
)
from app.services import token_store
from app.services.oauth_state import (
    consume_broker_connect_state,
    consume_platform_login_state,
    create_broker_connect_state,
    create_platform_login_state,
    find_oauth_state_kind,
    sanitize_return_path,
)
from app.services.rate_limiter import (
    enforce_auth_rate_limit,
    record_auth_success,
)
from app.services.step_up import (
    STEP_UP_PURPOSES,
    issue_step_up_proof,
    pick_step_up_token,
    require_step_up,
    require_step_up_any,
)

logger = logging.getLogger(__name__)

# F-01: byte-for-byte identical response for every registration outcome so an
# anonymous caller cannot distinguish new, duplicate, OAuth-existing, or
# race-condition accounts.
GENERIC_REGISTER_RESPONSE = {
    "ok": True,
    "message": (
        "If this email can be registered, verification instructions will be "
        "sent to it."
    ),
}

GENERIC_RESEND_RESPONSE = {
    "ok": True,
    "message": (
        "If this account needs verification, verification instructions will "
        "be sent."
    ),
}

GENERIC_CLAIM_RESPONSE = {
    "ok": True,
    "message": (
        "If this account is eligible, claim instructions will be sent."
    ),
}

GENERIC_PASSWORD_RESET_RESPONSE = {
    "ok": True,
    "message": (
        "If an account exists for this email, password reset instructions "
        "will be sent."
    ),
}


def _deliver_action_email(email: str, raw_token: str, purpose: str, ttl_minutes: int):
    """Send a verification/claim/reset link through the pluggable delivery boundary.

    Returns the explicit delivery result.  Raw tokens are never logged and the
    caller must not treat a non-accepted result as delivered.
    """
    from app.services.email_delivery import EmailMessage, build_action_link, deliver_email

    link = build_action_link(raw_token, purpose, settings.FRONTEND_ORIGIN)
    if purpose == CLAIM_ACCOUNT_PURPOSE:
        subject = "Claim your StrikeNova account"
        body = (
            f"Use this link within {ttl_minutes} minutes to verify ownership of "
            f"your StrikeNova account and set a new password:\n\n{link}\n\n"
            "If you did not request this, you can ignore this email."
        )
    elif purpose == PASSWORD_RESET_PURPOSE:
        subject = "Reset your StrikeNova password"
        body = (
            f"Use this link within {ttl_minutes} minutes to reset your "
            f"StrikeNova password:\n\n{link}\n\n"
            "If you did not request this, you can ignore this email. Your "
            "existing sessions remain active until the password is reset."
        )
    else:
        subject = "Verify your StrikeNova email"
        body = (
            f"Use this link within {ttl_minutes} minutes to verify your email:\n\n"
            f"{link}\n\nIf you did not request this, you can ignore this email."
        )
    return deliver_email(EmailMessage(to=email, subject=subject, text_body=body))


# ---------------------------------------------------------------------------
# Session transport helpers (cookie-only browser transport)
# ---------------------------------------------------------------------------

# Legacy alias retained for callers/tests that reference the cookie name.
SESSION_COOKIE = settings.SESSION_COOKIE_NAME
OAUTH_BROWSER_NONCE_COOKIE = "oauth_state_nonce"
BROKER_CONNECT_NONCE_COOKIE = "broker_connect_nonce"
GOOGLE_BROWSER_NONCE_COOKIE = "google_oauth_nonce"

# Small allowlist of internal OAuth error codes used in redirects.  Raw
# provider/exception strings are never placed in URLs.
SAFE_OAUTH_ERROR_CODES = frozenset(
    {
        "authorization_denied",
        "sign_in_failed",
        "account_inactive",
        "account_setup_failed",
        "broker_connection_failed",
    }
)


def _safe_error_redirect(
    code: str,
    *,
    clear_platform_nonce: bool = False,
    clear_broker_nonce: bool = False,
) -> RedirectResponse:
    safe_code = code if code in SAFE_OAUTH_ERROR_CODES else "sign_in_failed"
    response = RedirectResponse(
        f"{settings.FRONTEND_ORIGIN}?login_error={safe_code}"
    )
    if clear_platform_nonce:
        _clear_short_cookie(response, OAUTH_BROWSER_NONCE_COOKIE)
    if clear_broker_nonce:
        _clear_short_cookie(response, BROKER_CONNECT_NONCE_COOKIE)
    return response


def _cookie_settings() -> dict:
    return {
        "httponly": True,
        "secure": bool(settings.SESSION_COOKIE_SECURE),
        "samesite": settings.SESSION_COOKIE_SAMESITE,
        "path": "/",
    }


def _set_session_cookie(response, session_id: str):
    response.set_cookie(
        settings.SESSION_COOKIE_NAME,
        session_id,
        max_age=int(settings.SESSION_COOKIE_MAX_AGE_SECONDS),
        **_cookie_settings(),
    )
    return response


def _clear_cookie(response, name: str):
    response.delete_cookie(name, **_cookie_settings())
    return response


def _set_short_cookie(response, name: str, value: str, max_age: int = 600):
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        httponly=True,
        secure=bool(settings.SESSION_COOKIE_SECURE),
        samesite=settings.SESSION_COOKIE_SAMESITE,
        path="/auth",
    )
    return response


def _clear_short_cookie(response, name: str):
    response.delete_cookie(
        name,
        path="/auth",
        httponly=True,
        secure=bool(settings.SESSION_COOKIE_SECURE),
        samesite=settings.SESSION_COOKIE_SAMESITE,
    )
    return response


def _client_metadata(request: Request | None) -> tuple[str | None, str | None]:
    if request is None:
        return None, None
    ua = sanitize_user_agent(request.headers.get("user-agent"))
    client = getattr(request, "client", None)
    return ua, hash_client_ip(getattr(client, "host", None))


def _issue_platform_session(
    db: Session,
    user: User,
    request: Request | None,
    *,
    prefix: str = "email",
) -> str:
    """Create a platform session identifier and its DB record only.

    Platform sessions are NEVER broker tokens and are never registered in the
    in-memory broker token cache (``token_store.set_token``).  The DB
    ``UserSession`` row is the sole authority.
    """
    user.last_login_at = datetime.now(timezone.utc)
    session_id = f"{prefix}:{user.id}:{secrets.token_urlsafe(24)}"
    ua, ip_hash = _client_metadata(request)
    create_session_record(
        db, user.id, session_id, user_agent=ua, ip_hash=ip_hash
    )
    return session_id


def _session_payload(
    user: User, session_id: str, *, include_identity_source: bool = False
) -> dict:
    """Build the session response body.

    The raw session identifier is only included in the body when the legacy
    header transport is explicitly enabled; browsers receive it solely in an
    HttpOnly cookie.  A session-bound CSRF token is always returned (it is
    not a credential by itself).
    """
    user_data = {
        "user_id": user.id,
        "email": user.email,
        "display_name": user.display_name,
    }
    if include_identity_source:
        user_data["identity_source"] = user.identity_source
    body = {
        "ok": True,
        "user": user_data,
        "csrf_token": create_csrf_token(session_id),
    }
    if settings.SESSION_HEADER_TRANSPORT_ENABLED:
        body["session_id"] = session_id
    return body


def _session_json_response(
    user: User, session_id: str, *, include_identity_source: bool = False
) -> JSONResponse:
    body = _session_payload(
        user, session_id, include_identity_source=include_identity_source
    )
    response = JSONResponse(body)
    _set_session_cookie(response, session_id)
    return response


def _validate_new_password(password: str, email: str | None) -> None:
    try:
        validate_password(password, email=email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _start_mfa_challenge(db: Session, user: User) -> JSONResponse | None:
    """If the account has MFA enabled, return a challenge response instead of a session."""
    if not getattr(user, "mfa_enabled", False):
        return None
    challenge_token = issue_email_token(
        db,
        user.id,
        MFA_LOGIN_PURPOSE,
        timedelta(minutes=int(settings.MFA_CHALLENGE_TTL_MINUTES)),
    )
    db.commit()
    return JSONResponse(
        {
            "ok": True,
            "mfa_required": True,
            "challenge_token": challenge_token,
        }
    )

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


# ---------------------------------------------------------------------------
# GET /auth/login — identity-only anonymous platform login (Priority A)
# ---------------------------------------------------------------------------

@router.get("/login")
def login(
    request: Request,
    broker: str = Query(default="UPSTOX"),
    return_path: str | None = Query(default=None),
):
    """Start the anonymous, identity-only platform login flow.

    Platform login establishes ONLY a StrikeNova identity/session.  It never
    reads BYO broker credentials, never stores a BrokerConnection/token and
    never falls back to platform credentials for a BYO connection.  The state
    is persisted (hashed) in the dedicated ``platform_login_oauth_states``
    table and bound to this browser via a protected HttpOnly nonce cookie.
    """
    enforce_auth_rate_limit("/auth/login", request)
    broker_id = (broker or "UPSTOX").upper()

    try:
        # Platform-level OAuth app credentials only (no per-user fallback).
        adapter = gateway.create(broker_id)
    except BrokerError as exc:
        logger.warning("Platform login broker unavailable: %s", type(exc).__name__)
        raise HTTPException(status_code=400, detail="Unsupported broker") from exc

    db = SessionLocal()
    try:
        raw_state, browser_nonce = create_platform_login_state(
            db, broker_id, return_path=sanitize_return_path(return_path)
        )
        db.commit()
    finally:
        db.close()

    response = RedirectResponse(adapter.get_authorization_url(raw_state))
    _set_short_cookie(response, OAUTH_BROWSER_NONCE_COOKIE, browser_nonce)
    return response


# ---------------------------------------------------------------------------
# GET /auth/callback — dispatch platform login vs authenticated broker connect
# ---------------------------------------------------------------------------

async def _complete_platform_login(
    request: Request,
    db: Session,
    *,
    code: str,
    broker_id: str,
    return_path: str | None,
) -> RedirectResponse:
    """Exchange the platform code and establish an identity-only session."""
    try:
        adapter = gateway.create(broker_id)
        access_token = await adapter.exchange_authorization_code(code)
        profile = await gateway.create(
            broker_id, access_token=access_token
        ).get_profile()
    except BrokerError as exc:
        # Never log raw provider messages/codes/tokens.
        logger.error("Platform OAuth exchange failed: %s", type(exc).__name__)
        return _safe_error_redirect("sign_in_failed", clear_platform_nonce=True)
    except Exception as exc:  # pylint: disable=broad-exception-caught  # OAuth callback boundary
        logger.error("Platform OAuth login failed: %s", type(exc).__name__)
        return _safe_error_redirect("sign_in_failed", clear_platform_nonce=True)

    try:
        user = get_or_create_user_from_upstox(db, profile)
        if user.status != "active":
            db.rollback()
            return _safe_error_redirect(
                "account_inactive", clear_platform_nonce=True
            )
        session_id = _issue_platform_session(
            db, user, request, prefix="upstox"
        )
        db.commit()
    except ValueError:
        db.rollback()
        logger.warning("Platform identity profile missing a verified subject")
        return _safe_error_redirect("sign_in_failed", clear_platform_nonce=True)
    except Exception:  # pylint: disable=broad-exception-caught  # OAuth callback boundary
        db.rollback()
        logger.error("Failed to persist platform identity/session")
        return _safe_error_redirect(
            "account_setup_failed", clear_platform_nonce=True
        )

    destination = sanitize_return_path(return_path) or "/dashboard"
    target = f"{settings.FRONTEND_ORIGIN}{destination}"
    if settings.SESSION_HEADER_TRANSPORT_ENABLED and session_id:
        target = f"{target}#session_id={session_id}"
    response = RedirectResponse(target)
    _set_session_cookie(response, session_id)
    _clear_short_cookie(response, OAUTH_BROWSER_NONCE_COOKIE)
    return response


async def _complete_broker_connect(
    db: Session,
    *,
    code: str | None,
    user_id: str,
    session_id: str,
    broker_id: str,
    connection_id: str | None,
    return_path: str | None,
) -> RedirectResponse:
    """Attach the broker OAuth token to the bound owned connection/session."""
    if not code:
        raise HTTPException(status_code=400, detail="Missing authorization code")

    active = get_active_session(db, session_id)
    if active is None or active.user_id != user_id:
        return _safe_error_redirect(
            "broker_connection_failed", clear_broker_nonce=True
        )
    user = db.query(User).filter(User.id == user_id).one_or_none()
    if user is None or user.status != "active":
        return _safe_error_redirect("account_inactive", clear_broker_nonce=True)
    connection = None
    if connection_id:
        connection = (
            db.query(BrokerConnection)
            .filter(
                BrokerConnection.id == connection_id,
                BrokerConnection.user_id == user_id,
            )
            .one_or_none()
        )
    if connection is None or connection.broker != broker_id:
        return _safe_error_redirect(
            "broker_connection_failed", clear_broker_nonce=True
        )

    # Fail closed: resolve credentials ONLY from this owned connection.
    try:
        credentials = resolve_connection_credentials(connection)
    except ValueError:
        return _safe_error_redirect(
            "broker_connection_failed", clear_broker_nonce=True
        )

    try:
        adapter = gateway.create(broker_id, **credentials)
        access_token = await adapter.exchange_authorization_code(code)
        profile = await gateway.create(
            broker_id, access_token=access_token, **credentials
        ).get_profile()
    except BrokerError as exc:
        logger.error("Broker connect exchange failed: %s", type(exc).__name__)
        return _safe_error_redirect(
            "broker_connection_failed", clear_broker_nonce=True
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught  # OAuth callback boundary
        logger.error("Broker connect failed: %s", type(exc).__name__)
        return _safe_error_redirect(
            "broker_connection_failed", clear_broker_nonce=True
        )

    try:
        broker_account_id = adapter.extract_account_id(profile)
        if not broker_account_id:
            return _safe_error_redirect(
                "broker_connection_failed", clear_broker_nonce=True
            )
        collision = (
            db.query(BrokerConnection)
            .filter(
                BrokerConnection.user_id == user_id,
                BrokerConnection.broker == broker_id,
                BrokerConnection.broker_account_id == broker_account_id,
                BrokerConnection.id != connection.id,
            )
            .one_or_none()
        )
        if collision is not None:
            return _safe_error_redirect(
                "broker_connection_failed", clear_broker_nonce=True
            )
        current_account_id = connection.broker_account_id
        if current_account_id not in (None, "", "pending") and (
            current_account_id != broker_account_id
        ):
            return _safe_error_redirect(
                "broker_connection_failed", clear_broker_nonce=True
            )

        connection.broker_account_id = broker_account_id
        connection.status = "connected"
        connection.connected_at = datetime.now(timezone.utc)
        connection.disconnected_at = None
        persist_broker_token_for_session(
            db,
            connection_id=connection.id,
            session_id=session_id,
            access_token=access_token,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )
        active.broker_connection_id = connection.id
        db.commit()
    except Exception:  # pylint: disable=broad-exception-caught  # OAuth callback boundary
        db.rollback()
        logger.error("Failed to persist broker connection/token")
        return _safe_error_redirect(
            "broker_connection_failed", clear_broker_nonce=True
        )

    destination = sanitize_return_path(return_path) or "/settings"
    response = RedirectResponse(f"{settings.FRONTEND_ORIGIN}{destination}")
    _clear_short_cookie(response, BROKER_CONNECT_NONCE_COOKIE)
    return response


@router.get("/callback")
async def callback(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
    broker: str = Query(default="UPSTOX"),
    x_session_id: str | None = Header(default=None),
):
    """Complete platform login or authenticated BYO broker connect.

    Error redirects contain only a small internal allowlisted error code —
    never raw provider or exception strings.  Raw state values and codes are
    never logged.
    """
    enforce_auth_rate_limit("/auth/callback", request)

    if error:
        return _safe_error_redirect(
            "authorization_denied",
            clear_platform_nonce=True,
            clear_broker_nonce=True,
        )

    if not state:
        raise HTTPException(
            status_code=400, detail="Invalid or expired OAuth state"
        )

    db = SessionLocal()
    try:
        kind = find_oauth_state_kind(db, state)
        if kind is None:
            raise HTTPException(
                status_code=400, detail="Invalid or expired OAuth state"
            )

        require_binding = bool(
            getattr(settings, "REQUIRE_BROWSER_STATE_BINDING", True)
        )

        if kind == "broker":
            sid = get_session_id(request, x_session_id)
            active = get_active_session(db, sid) if sid else None
            if active is None or not sid:
                raise HTTPException(
                    status_code=400, detail="Invalid or expired OAuth state"
                )
            consumed = consume_broker_connect_state(
                db,
                state,
                request.cookies.get(BROKER_CONNECT_NONCE_COOKIE),
                user_id=active.user_id,
                session_id=sid,
                require_browser_binding=require_binding,
            )
            if consumed is None:
                db.rollback()
                raise HTTPException(
                    status_code=400, detail="Invalid or expired OAuth state"
                )
            bound = {
                "user_id": consumed.user_id,
                "session_id": sid,
                "broker": consumed.broker,
                "connection_id": consumed.connection_id,
                "return_path": sanitize_return_path(consumed.return_path),
            }
            # Persist single-use consumption before any external call.
            db.commit()
            return await _complete_broker_connect(
                db,
                code=code,
                user_id=bound["user_id"],
                session_id=bound["session_id"],
                broker_id=bound["broker"],
                connection_id=bound["connection_id"],
                return_path=bound["return_path"],
            )

        consumed = consume_platform_login_state(
            db,
            state,
            request.cookies.get(OAUTH_BROWSER_NONCE_COOKIE),
            require_browser_binding=require_binding,
        )
        if consumed is None:
            db.rollback()
            raise HTTPException(
                status_code=400, detail="Invalid or expired OAuth state"
            )
        broker_id = consumed.broker or (broker or "UPSTOX").upper()
        return_path = sanitize_return_path(consumed.return_path)
        db.commit()
        if not code:
            raise HTTPException(
                status_code=400, detail="Missing authorization code"
            )
        return await _complete_platform_login(
            request,
            db,
            code=code,
            broker_id=broker_id,
            return_path=return_path,
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# POST /auth/broker/connect/start — authenticated BYO broker connect
# ---------------------------------------------------------------------------

@router.post("/broker/connect/start")
def broker_connect_start(
    request: Request,
    broker: str = Body(default="UPSTOX", embed=True),
    return_path: str | None = Body(default=None, embed=True),
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Begin authenticated BYO broker OAuth using the user's OWN credentials.

    Requires a step-up proof bound to this user/session.  Fails closed when no
    owned credential-bearing connection exists; platform-level credentials are
    NEVER used as a fallback.  State is bound to user+session+connection and a
    protected browser nonce cookie.
    """
    if not session_id:
        raise HTTPException(status_code=401, detail="Not logged in.")
    enforce_auth_rate_limit(
        "/auth/broker/connect/start", request, account_identifier=user.user_id
    )
    broker_id = (broker or "UPSTOX").upper()

    connection = find_credential_connection(db, user.user_id, broker_id)
    if connection is None:
        raise HTTPException(
            status_code=409,
            detail="No broker credentials are configured for this broker",
        )
    try:
        credentials = resolve_connection_credentials(connection)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="Stored broker credentials are invalid; update them first",
        ) from exc

    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up_any(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purposes=("broker_credentials", "broker_reconnect"),
    )

    raw_state, browser_nonce = create_broker_connect_state(
        db,
        user_id=user.user_id,
        session_id=session_id,
        broker=broker_id,
        connection_id=connection.id,
        return_path=sanitize_return_path(return_path),
    )
    adapter = gateway.create(broker_id, **credentials)
    authorization_url = adapter.get_authorization_url(raw_state)
    db.commit()

    response = JSONResponse(
        {
            "ok": True,
            "broker": broker_id,
            "connection_id": connection.id,
            "authorization_url": authorization_url,
        }
    )
    _set_short_cookie(response, BROKER_CONNECT_NONCE_COOKIE, browser_nonce)
    return response


# ---------------------------------------------------------------------------
# POST /auth/connect — Store broker credentials (BYOB, step-up protected)
# ---------------------------------------------------------------------------

@router.post("/connect")
def connect_broker(
    request: Request,
    broker: str = Body(..., embed=True),
    api_key: str = Body(..., embed=True),
    api_secret: str = Body(..., embed=True),
    redirect_uri: str | None = Body(default=None, embed=True),
    display_label: str | None = Body(default=None, embed=True),
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Store a user's broker Developer App credentials (BYOB onboarding).

    Sensitive credential change: requires a fresh, single-use step-up proof
    bound to this user/session/purpose (``broker_credentials``).
    """
    enforce_auth_rate_limit(
        "/auth/connect", request, account_identifier=user.user_id
    )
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

    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="broker_credentials",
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
    request: Request,
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
    display_name: str | None = Body(default=None, embed=True),
    db: Session = Depends(get_db),
):
    """Register a new StrikeNova account with email/password.

    This is a minimal registration endpoint for manual verification.
    The primary auth flow remains Upstox OAuth.
    """
    email = email.strip().lower() if isinstance(email, str) else ""
    enforce_auth_rate_limit("/auth/register", request, account_identifier=email or None)
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="A valid email address is required")
    if len(email) > 320:
        raise HTTPException(status_code=422, detail="Email must be 320 characters or fewer")
    _validate_new_password(password, email)

    # F-01: an anonymous registration request proves nothing about ownership of
    # an existing account.  Every outcome (new, duplicate, OAuth-existing,
    # concurrent IntegrityError) returns the same generic response with no
    # user_id, no session and no cookie — preventing both pre-hijacking and
    # account enumeration.
    existing = db.query(User).filter(User.email == email).one_or_none()
    if existing is not None:
        return dict(GENERIC_REGISTER_RESPONSE)

    ttl_minutes = settings.EMAIL_VERIFICATION_TOKEN_TTL_MINUTES
    user = User(
        id=str(uuid4()),
        email=email,
        password_hash=hash_password(password),
        display_name=display_name or email.split("@")[0],
        status="pending",
        identity_source="email",
        email_verified_at=None,
    )
    db.add(user)
    try:
        db.flush()
        raw_token = issue_email_token(
            db, user.id, VERIFY_EMAIL_PURPOSE, timedelta(minutes=ttl_minutes)
        )
        db.commit()
    except IntegrityError:
        # Concurrent registration for the same email — fail closed with the
        # same generic response and do not send a verification email.
        db.rollback()
        return dict(GENERIC_REGISTER_RESPONSE)

    delivery = _deliver_action_email(
        email, raw_token, VERIFY_EMAIL_PURPOSE, ttl_minutes
    )
    if not delivery.accepted:
        # Failed/no-op delivery must not leave a usable undelivered token (or
        # a stranded pending account that could be squatted).
        db.query(EmailVerificationToken).filter(
            EmailVerificationToken.user_id == user.id
        ).delete(synchronize_session=False)
        db.delete(user)
        db.commit()
    return dict(GENERIC_REGISTER_RESPONSE)


@router.post("/verify-email")
def verify_email(
    request: Request,
    token: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Consume a single-use verification token and activate a pending account."""
    enforce_auth_rate_limit("/auth/verify-email", request, account_identifier=token or None)
    user_id = consume_email_token(db, token, VERIFY_EMAIL_PURPOSE)
    if user_id is None:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired verification token")

    user = db.query(User).filter(User.id == user_id).one_or_none()
    if user is None:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired verification token")

    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(timezone.utc)
    if user.status == "pending":
        user.status = "active"
    db.commit()
    return {"ok": True, "message": "Email verified. You can now sign in."}


@router.post("/resend-verification")
def resend_verification(
    request: Request,
    email: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Re-issue a verification email, invalidating any previous token.

    Always returns the same generic response (no account enumeration).
    """
    email = email.strip().lower() if isinstance(email, str) else ""
    enforce_auth_rate_limit("/auth/resend-verification", request, account_identifier=email or None)
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="A valid email address is required")
    if len(email) > 320:
        raise HTTPException(status_code=422, detail="Email must be 320 characters or fewer")

    user = db.query(User).filter(User.email == email).one_or_none()
    if (
        user is not None
        and user.email_verified_at is None
        and user.password_hash is not None
        and user.status == "pending"
    ):
        ttl_minutes = settings.EMAIL_VERIFICATION_TOKEN_TTL_MINUTES
        raw_token = issue_email_token(
            db, user.id, VERIFY_EMAIL_PURPOSE, timedelta(minutes=ttl_minutes)
        )
        db.commit()
        delivery = _deliver_action_email(
            email, raw_token, VERIFY_EMAIL_PURPOSE, ttl_minutes
        )
        if not delivery.accepted:
            revoke_email_tokens(db, user.id, VERIFY_EMAIL_PURPOSE)
            db.commit()
    return dict(GENERIC_RESEND_RESPONSE)


@router.post("/claim/request")
def claim_request(
    request: Request,
    email: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Request an owner-claim email for a legacy/unverified account.

    F-01: legacy accounts are never silently upgraded or linked.  The owner
    must prove control of the account email, set a new password, and have all
    existing sessions/broker tokens invalidated.  Always returns the same
    generic response.
    """
    email = email.strip().lower() if isinstance(email, str) else ""
    enforce_auth_rate_limit("/auth/claim/request", request, account_identifier=email or None)
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="A valid email address is required")
    if len(email) > 320:
        raise HTTPException(status_code=422, detail="Email must be 320 characters or fewer")

    user = db.query(User).filter(User.email == email).one_or_none()
    eligible = (
        user is not None
        and user.email_verified_at is None
        and (user.password_hash is not None or user.google_sub is not None)
    )
    if eligible:
        ttl_minutes = settings.ACCOUNT_CLAIM_TOKEN_TTL_MINUTES
        raw_token = issue_email_token(
            db, user.id, CLAIM_ACCOUNT_PURPOSE, timedelta(minutes=ttl_minutes)
        )
        db.commit()
        delivery = _deliver_action_email(
            email, raw_token, CLAIM_ACCOUNT_PURPOSE, ttl_minutes
        )
        if not delivery.accepted:
            revoke_email_tokens(db, user.id, CLAIM_ACCOUNT_PURPOSE)
            db.commit()
    return dict(GENERIC_CLAIM_RESPONSE)


@router.post("/claim/complete")
def claim_complete(
    request: Request,
    token: str = Body(..., embed=True),
    new_password: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Consume a claim token: verify email, set a new password, revoke sessions."""
    enforce_auth_rate_limit("/auth/claim/complete", request, account_identifier=token or None)
    if not new_password:
        raise HTTPException(status_code=422, detail="Password must not be empty")

    user_id = consume_email_token(db, token, CLAIM_ACCOUNT_PURPOSE)
    if user_id is None:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired claim token")
    user = db.query(User).filter(User.id == user_id).one_or_none()
    if user is None:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired claim token")
    try:
        validate_password(new_password, email=user.email)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    user.password_hash = hash_password(new_password)
    user.password_changed_at = now
    if user.email_verified_at is None:
        user.email_verified_at = now
    if user.status == "pending":
        user.status = "active"
    # Historical Google links (google_linked_at IS NULL) are untrusted: clear
    # them so the owner must re-link through the authenticated flow.
    if user.google_linked_at is None:
        user.google_sub = None
        user.google_email_verified = None
    revoke_all_user_sessions(db, user.id)
    db.commit()
    return {"ok": True, "message": "Account claim complete. Sign in with your new password."}


# ---------------------------------------------------------------------------
# POST /auth/login-email — Email/password login
# ---------------------------------------------------------------------------

@router.post("/login-email")
def login_email(
    request: Request,
    email: str = Body(..., embed=True),
    password: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Authenticate with email/password and establish a session.

    The session identifier is delivered in an HttpOnly cookie; the response
    body never contains the raw session identifier unless the legacy header
    transport is explicitly enabled.  Accounts with MFA enabled receive a
    short-lived single-use challenge token instead of a session.
    """
    email = email.strip().lower() if isinstance(email, str) else ""
    enforce_auth_rate_limit("/auth/login-email", request, account_identifier=email or None)
    if not email or not password:
        raise HTTPException(status_code=422, detail="Email and password are required")
    if len(password) > int(settings.PASSWORD_MAX_LENGTH):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    user = db.query(User).filter(User.email == email).one_or_none()
    # F-01: verify the password BEFORE revealing status/verification state so
    # the endpoint is not an account-state oracle.
    if (
        user is None
        or not user.password_hash
        or not verify_password(password, user.password_hash)
    ):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    if user.status == "pending":
        raise HTTPException(
            status_code=403,
            detail="Email verification required. Check your inbox or request a new verification email.",
        )
    if user.email_verified_at is None:
        # Legacy password account (pre-F-01).  Owner must complete the claim
        # flow and set a new password; existing credentials do not sign in.
        raise HTTPException(
            status_code=403,
            detail="Account verification required. Request an account claim email to set a new password.",
        )
    if user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")

    # Transparently upgrade legacy PBKDF2 hashes on successful login.
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        db.flush()

    # MFA: do not create a session until the second factor is verified.
    mfa_response = _start_mfa_challenge(db, user)
    if mfa_response is not None:
        record_auth_success(
            "/auth/login-email", request, account_identifier=email or None
        )
        return mfa_response

    # Create session — generate a unique session-bound token (not a broker
    # access token; email login has no broker token).  Each login gets a
    # distinct, non-guessable value so two users cannot share a session
    # and DB fallback after restart returns the correct per-session value.
    session_id = _issue_platform_session(db, user, request, prefix="email")
    db.commit()
    record_auth_success(
        "/auth/login-email", request, account_identifier=email or None
    )
    return _session_json_response(user, session_id)


# ---------------------------------------------------------------------------
# Password recovery / change (F-06)
# ---------------------------------------------------------------------------

@router.post("/forgot-password")
def forgot_password(
    request: Request,
    email: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Request a password reset email.

    Always returns the same generic response (no account enumeration).
    A reset token is only issued for an active, email-verified account with
    a password; if delivery fails the token is revoked immediately so no
    usable undelivered token exists.
    """
    email = email.strip().lower() if isinstance(email, str) else ""
    enforce_auth_rate_limit("/auth/forgot-password", request, account_identifier=email or None)
    if not email or "@" not in email:
        raise HTTPException(status_code=422, detail="A valid email address is required")
    if len(email) > 320:
        raise HTTPException(status_code=422, detail="Email must be 320 characters or fewer")

    user = db.query(User).filter(User.email == email).one_or_none()
    eligible = (
        user is not None
        and user.password_hash is not None
        and user.email_verified_at is not None
        and user.status == "active"
    )
    if eligible:
        ttl_minutes = settings.PASSWORD_RESET_TOKEN_TTL_MINUTES
        raw_token = issue_email_token(
            db, user.id, PASSWORD_RESET_PURPOSE, timedelta(minutes=ttl_minutes)
        )
        db.commit()
        delivery = _deliver_action_email(
            email, raw_token, PASSWORD_RESET_PURPOSE, ttl_minutes
        )
        if not delivery.accepted:
            revoke_email_tokens(db, user.id, PASSWORD_RESET_PURPOSE)
            db.commit()
    return dict(GENERIC_PASSWORD_RESET_RESPONSE)


@router.post("/reset-password")
def reset_password(
    request: Request,
    token: str = Body(..., embed=True),
    new_password: str = Body(..., embed=True),
    db: Session = Depends(get_db),
):
    """Consume a single-use reset token and set a new password.

    All existing sessions are revoked and broker token ciphertext cleared.
    """
    enforce_auth_rate_limit("/auth/reset-password", request, account_identifier=token or None)
    if not new_password:
        raise HTTPException(status_code=422, detail="Password must not be empty")

    user_id = consume_email_token(db, token, PASSWORD_RESET_PURPOSE)
    if user_id is None:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired password reset token")
    user = db.query(User).filter(User.id == user_id).one_or_none()
    if user is None or user.status != "active":
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid or expired password reset token")
    try:
        validate_password(new_password, email=user.email)
    except ValueError as exc:
        # Roll back the consume so the user can retry with a compliant password.
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    user.password_hash = hash_password(new_password)
    user.password_changed_at = now
    revoke_all_user_sessions(db, user.id)
    db.commit()
    return {"ok": True, "message": "Password reset complete. Sign in with your new password."}


@router.post("/change-password")
def change_password(
    request: Request,
    current_password: str = Body(..., embed=True),
    new_password: str = Body(..., embed=True),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Change the password for the signed-in account.

    Requires the current password; revokes every other session while keeping
    the current session active.
    """
    enforce_auth_rate_limit("/auth/change-password", request, account_identifier=user.user_id)
    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    if (
        not db_user.password_hash
        or not current_password
        or len(current_password) > int(settings.PASSWORD_MAX_LENGTH)
        or not verify_password(current_password, db_user.password_hash)
    ):
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    try:
        validate_password(new_password, email=db_user.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    db_user.password_hash = hash_password(new_password)
    db_user.password_changed_at = datetime.now(timezone.utc)
    revoked = revoke_other_user_sessions(db, db_user.id, session_id)
    db.commit()
    return {
        "ok": True,
        "message": "Password updated. Other sessions were signed out.",
        "revoked_other_sessions": revoked,
    }


# ---------------------------------------------------------------------------
# MFA — TOTP enrollment, verification, disable (F-07)
# ---------------------------------------------------------------------------
# Step-up re-authentication (Priority D)
# ---------------------------------------------------------------------------

@router.post("/step-up")
def step_up(
    request: Request,
    purpose: str = Body(..., embed=True),
    password: str | None = Body(default=None, embed=True),
    code: str | None = Body(default=None, embed=True),
    recovery_code: str | None = Body(default=None, embed=True),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Re-authenticate immediately before a sensitive account action.

    Issues a short-lived (<= 5 minutes), single-use proof bound to the exact
    user, session and purpose.  The raw proof is returned once in the JSON
    body (never in a URL or log) and must be sent via ``X-Step-Up-Token`` or
    the ``step_up_token`` body field on the protected action.

    - Password accounts require the primary password.
    - MFA-enabled accounts ALSO require a second factor (TOTP or one-time
      recovery code); the primary password alone is never sufficient.
    - ``mfa_disable`` always requires BOTH the password AND a second factor.
    - Failed second-factor checks never consume the TOTP counter or a
      recovery code.
    - Passwordless accounts fail closed until a password is configured.
    """
    enforce_auth_rate_limit(
        "/auth/step-up", request, account_identifier=user.user_id
    )
    if purpose not in STEP_UP_PURPOSES:
        raise HTTPException(status_code=422, detail="Unsupported step-up purpose")
    if not session_id:
        raise HTTPException(status_code=401, detail="Not logged in.")

    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")

    if not db_user.password_hash:
        # No password set (e.g. anonymous OAuth-only identity): there is no
        # primary factor to re-authenticate.  Fail closed.
        raise HTTPException(
            status_code=403,
            detail="Step-up re-authentication is unavailable for this account",
        )
    if (
        not password
        or len(password) > int(settings.PASSWORD_MAX_LENGTH)
        or not verify_password(password, db_user.password_hash)
    ):
        raise HTTPException(status_code=401, detail="Re-authentication failed")

    require_second_factor = bool(db_user.mfa_enabled) or purpose == "mfa_disable"
    if require_second_factor:
        second_ok = False
        if code:
            secret = _mfa_decrypt_secret(db_user.mfa_secret_encrypted)
            if secret:
                counter = match_totp_counter(secret, code)
                if counter is not None and accept_totp_counter(
                    db, db_user.id, counter
                ):
                    second_ok = True
        elif recovery_code:
            second_ok = consume_recovery_code_atomic(
                db,
                db_user.id,
                lambda hashes: verify_and_remove_recovery_code(
                    hashes, recovery_code
                ),
            )
        if not second_ok:
            db.rollback()
            raise HTTPException(status_code=401, detail="Re-authentication failed")

    raw_token, ttl = issue_step_up_proof(
        db,
        user_id=db_user.id,
        session_id=session_id,
        purpose=purpose,
    )
    db.commit()
    record_auth_success(
        "/auth/step-up", request, account_identifier=user.user_id
    )
    return {
        "ok": True,
        "step_up_token": raw_token,
        "purpose": purpose,
        "expires_in": ttl,
    }


# ---------------------------------------------------------------------------
# MFA — TOTP enrollment, verification, disable (F-07 / Priorities B, D)
# ---------------------------------------------------------------------------

def _mfa_decrypt_secret(encrypted: str | None) -> str | None:
    if not encrypted:
        return None
    from cryptography.fernet import InvalidToken

    from app.crypto import decrypt

    try:
        return decrypt(encrypted)
    except (ValueError, InvalidToken):
        return None


@router.get("/mfa/status")
def mfa_status(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    return {"enabled": bool(db_user is not None and db_user.mfa_enabled)}


@router.post("/mfa/enroll")
def mfa_enroll(
    request: Request,
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Start TOTP enrollment (step-up protected; not yet enabled)."""
    enforce_auth_rate_limit(
        "/auth/mfa/enroll", request, account_identifier=user.user_id
    )
    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="mfa_enroll",
    )
    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    if db_user.mfa_enabled:
        raise HTTPException(status_code=409, detail="MFA is already enabled")

    from app.crypto import encrypt

    secret = generate_totp_secret()
    db_user.mfa_secret_encrypted = encrypt(secret)
    db_user.last_totp_counter = None
    save_recovery_hashes(db_user, [])
    db.commit()
    record_auth_success(
        "/auth/mfa/enroll", request, account_identifier=user.user_id
    )
    return {
        "ok": True,
        "secret": secret,
        "otpauth_uri": build_otpauth_uri(secret, db_user.email or db_user.id),
    }


@router.post("/mfa/enable")
def mfa_enable(
    request: Request,
    code: str = Body(..., embed=True),
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Verify an enrollment TOTP code and enable MFA with recovery codes."""
    enforce_auth_rate_limit(
        "/auth/mfa/enable", request, account_identifier=user.user_id
    )
    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="mfa_enable",
    )
    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    if db_user.mfa_enabled:
        raise HTTPException(status_code=409, detail="MFA is already enabled")
    secret = _mfa_decrypt_secret(db_user.mfa_secret_encrypted)
    if not secret:
        raise HTTPException(
            status_code=400,
            detail="MFA enrollment has not been started; call /auth/mfa/enroll first",
        )

    counter = match_totp_counter(secret, code)
    if counter is None or not accept_totp_counter(db, db_user.id, counter):
        raise HTTPException(status_code=400, detail="Invalid authentication code")

    recovery_codes = generate_recovery_codes()
    save_recovery_hashes(
        db_user, [hash_recovery_code(c) for c in recovery_codes]
    )
    db_user.mfa_enabled = True
    db.commit()
    record_auth_success(
        "/auth/mfa/enable", request, account_identifier=user.user_id
    )
    return {"ok": True, "enabled": True, "recovery_codes": recovery_codes}


@router.post("/mfa/disable")
def mfa_disable(
    request: Request,
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Disable MFA.

    Requires a step-up proof bound to purpose ``mfa_disable``.  That step-up
    itself requires the combined primary password AND a second factor (TOTP or
    recovery code), so neither password alone nor TOTP alone can disable MFA.
    """
    enforce_auth_rate_limit(
        "/auth/mfa/disable", request, account_identifier=user.user_id
    )
    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="mfa_disable",
    )
    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    if not db_user.mfa_enabled:
        raise HTTPException(status_code=409, detail="MFA is not enabled")

    db_user.mfa_enabled = False
    db_user.mfa_secret_encrypted = None
    db_user.last_totp_counter = None
    save_recovery_hashes(db_user, [])
    db.commit()
    record_auth_success(
        "/auth/mfa/disable", request, account_identifier=user.user_id
    )
    return {"ok": True, "enabled": False}


@router.post("/mfa/recovery-codes/regenerate")
def mfa_regenerate_recovery_codes(
    request: Request,
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Regenerate recovery codes (step-up protected); invalidates old codes."""
    enforce_auth_rate_limit(
        "/auth/mfa/recovery-codes/regenerate",
        request,
        account_identifier=user.user_id,
    )
    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="mfa_recovery_regenerate",
    )
    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    if not db_user.mfa_enabled:
        raise HTTPException(status_code=409, detail="MFA is not enabled")

    recovery_codes = generate_recovery_codes()
    save_recovery_hashes(
        db_user, [hash_recovery_code(c) for c in recovery_codes]
    )
    db.commit()
    record_auth_success(
        "/auth/mfa/recovery-codes/regenerate",
        request,
        account_identifier=user.user_id,
    )
    return {"ok": True, "recovery_codes": recovery_codes}


@router.post("/mfa/verify")
def mfa_verify(
    request: Request,
    challenge_token: str = Body(..., embed=True),
    code: str | None = Body(default=None, embed=True),
    recovery_code: str | None = Body(default=None, embed=True),
    db: Session = Depends(get_db),
):
    """Complete an MFA-gated login with a TOTP or single-use recovery code.

    The challenge token is single-use: every verification attempt consumes
    it (success or failure).  Rate limiting is keyed by the stable account id
    resolved from the challenge (not by the rotating challenge token).
    TOTP replay is prevented by accepting only strictly newer time-step
    counters; failed attempts never advance the counter or consume a recovery
    code.  Recovery-code consumption is atomic.
    """
    challenge_user_id = None
    if challenge_token:
        token_row = (
            db.query(EmailVerificationToken)
            .filter(
                EmailVerificationToken.token_hash
                == hash_email_token(challenge_token),
                EmailVerificationToken.purpose == MFA_LOGIN_PURPOSE,
            )
            .one_or_none()
        )
        if token_row is not None:
            challenge_user_id = token_row.user_id
    enforce_auth_rate_limit(
        "/auth/mfa/verify",
        request,
        account_identifier=challenge_user_id or None,
    )
    if not challenge_token or (not code and not recovery_code):
        raise HTTPException(
            status_code=422,
            detail="A valid authentication or recovery code is required",
        )

    user_id = consume_email_token(db, challenge_token, MFA_LOGIN_PURPOSE)
    if user_id is None:
        db.rollback()
        raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")
    user = db.query(User).filter(User.id == user_id).one_or_none()
    if (
        user is None
        or user.status != "active"
        or not user.mfa_enabled
        or not user.mfa_secret_encrypted
    ):
        db.commit()  # persist challenge consumption
        raise HTTPException(status_code=401, detail="Invalid or expired MFA challenge")

    verified = False
    if recovery_code:
        verified = consume_recovery_code_atomic(
            db,
            user.id,
            lambda hashes: verify_and_remove_recovery_code(hashes, recovery_code),
        )
    elif code:
        secret = _mfa_decrypt_secret(user.mfa_secret_encrypted)
        counter = match_totp_counter(secret, code) if secret else None
        verified = bool(
            counter is not None and accept_totp_counter(db, user.id, counter)
        )

    if not verified:
        db.commit()  # consume the single-use challenge on failure too
        raise HTTPException(status_code=401, detail="Invalid authentication code")

    session_id = _issue_platform_session(db, user, request, prefix="mfa")
    db.commit()
    record_auth_success(
        "/auth/mfa/verify", request, account_identifier=user.id
    )
    return _session_json_response(user, session_id, include_identity_source=True)


# ---------------------------------------------------------------------------
# CSRF token + session inventory (F-09, F-12)
# ---------------------------------------------------------------------------

@router.get("/csrf")
def get_csrf_token(
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Return the session-bound CSRF synchronizer token for the caller."""
    session = get_active_session(db, session_id)
    if session is None:
        raise HTTPException(status_code=401, detail="StrikeNova session is invalid or expired")
    user = db.query(User).filter(User.id == session.user_id).one_or_none()
    if user is None or user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    return {"csrf_token": create_csrf_token(session_id)}


@router.get("/sessions")
def get_sessions(
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """List the authenticated user's active sessions (no secrets exposed)."""
    current_hash = hash_session_id(session_id) if session_id else None
    rows = list_active_sessions(db, user.user_id)
    return {
        "sessions": [
            {
                "id": row.id,
                "created_at": _serialize_utc(row.created_at),
                "last_seen_at": _serialize_utc(row.last_seen_at),
                "expires_at": _serialize_utc(row.expires_at),
                "user_agent": row.user_agent,
                "ip_hash": row.ip_hash,
                "current": bool(
                    current_hash
                    and secrets.compare_digest(row.session_hash, current_hash)
                ),
            }
            for row in rows
        ]
    }


@router.delete("/sessions/{session_row_id}")
def delete_session(
    session_row_id: int,
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Revoke one of the authenticated user's sessions by its opaque row id."""
    if not revoke_user_session(db, user.user_id, session_row_id):
        raise HTTPException(status_code=404, detail="Session not found")
    db.commit()
    response = JSONResponse({"ok": True})
    # If the caller just revoked its own session, clear the cookie/cache.
    if session_id and get_active_session(db, session_id) is None:
        token_store.clear_token(session_id)
        _clear_cookie(response, settings.SESSION_COOKIE_NAME)
    return response


@router.post("/logout-all")
def logout_all(
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Revoke every active session for the authenticated account."""
    count = revoke_all_user_sessions(db, user.user_id)
    db.commit()
    if session_id:
        token_store.clear_token(session_id)
    response = JSONResponse({"ok": True, "revoked_sessions": count})
    _clear_cookie(response, settings.SESSION_COOKIE_NAME)
    return response


# ---------------------------------------------------------------------------
# POST /auth/google/state — Generate HMAC-signed state for nonce binding
# ---------------------------------------------------------------------------

@router.post("/google/state")
def google_oauth_state(request: Request):
    """Generate an HMAC-signed state value for Google OAuth nonce binding.

    The frontend calls this before redirecting to Google.  It stores a
    random nonce in HMAC-signed state and returns the state string.
    The frontend includes this state in the Google OAuth URL.
    When Google redirects back, the frontend sends the state alongside
    the id_token to POST /auth/google.
    """
    enforce_auth_rate_limit("/auth/google/state", request)
    browser_binding = (
        secrets.token_urlsafe(32) if settings.REQUIRE_BROWSER_STATE_BINDING else None
    )
    state = token_store.create_google_signin_state(browser_binding=browser_binding)
    # Return both state and nonce.  The frontend must use the nonce value
    # (not generate its own) as the Google OAuth nonce parameter, so the
    # backend can later compare it against the JWT nonce claim.
    nonce = token_store.peek_google_nonce(state)
    response = JSONResponse({"state": state, "nonce": nonce})
    if browser_binding:
        # Bind the Google state to the browser that requested it using an
        # independent random value (never the OAuth JWT nonce itself).
        _set_short_cookie(response, GOOGLE_BROWSER_NONCE_COOKIE, browser_binding)
    return response


def _require_google_browser_binding(
    request: Request, expected_binding: str | None
) -> None:
    if not settings.REQUIRE_BROWSER_STATE_BINDING:
        return
    presented = request.cookies.get(GOOGLE_BROWSER_NONCE_COOKIE) or ""
    if (
        not expected_binding
        or not presented
        or not secrets.compare_digest(expected_binding, presented)
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired Google OAuth state",
        )


# ---------------------------------------------------------------------------
# POST /auth/google — Google One Tap / Sign-In
# ---------------------------------------------------------------------------

@router.post("/google")
def google_auth(
    request: Request,
    credential: str = Body(..., embed=True),
    state: str | None = Body(default=None, embed=True),
    db: Session = Depends(get_db),
):
    """Authenticate via Google Sign-In (One Tap / GIS).

    Accepts a Google ID token (JWT), verifies it against Google's public
    keys, extracts the user's identity, and creates or links a StrikeNova
    account.

    F-01 rules:
    - Trusted Google link (created under the verified-email linking policy) → login.
    - Legacy Google link → rejected as untrusted (owner must claim/re-link).
    - Email matches an existing account → rejected with guidance to sign in
      through the existing method and use authenticated POST /auth/google/link.
    - Otherwise → create a new verified Google account.

    Returns session_id and user info (same shape as /auth/login-email).
    """
    enforce_auth_rate_limit("/auth/google", request)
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

    state_data = token_store.consume_google_signin_state(state)
    expected_nonce = state_data.get("nonce") if state_data else None
    if not expected_nonce:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired Google OAuth state",
        )
    _require_google_browser_binding(
        request, state_data.get("browser_binding") if state_data else None
    )

    # Verify the Google ID token
    google_user = _verify_google_token(credential, expected_nonce=expected_nonce)
    if google_user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired Google credential")
    # Defense in depth: only a strictly verified Google email may proceed.
    if google_user.get("email_verified") is not True:
        raise HTTPException(status_code=401, detail="Invalid or expired Google credential")

    # Get or create the StrikeNova user
    try:
        user = get_or_create_user_from_google(
            db,
            google_sub=google_user["sub"],
            email=google_user.get("email"),
            display_name=google_user.get("name"),
        )
    except GoogleAccountLinkRequiredError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                "An account with this email already exists. Sign in with your "
                "existing method and link Google from your account settings."
            ),
        ) from exc
    except GoogleLinkUntrustedError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                "This Google link requires re-verification. Request an account "
                "claim email, set a new password, then link Google from your account."
            ),
        ) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=401, detail="Invalid or expired Google credential") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Failed to create/link Google user")
        raise HTTPException(status_code=500, detail="Account creation failed") from exc

    if user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")

    # MFA: an account with MFA enabled requires the second factor even when
    # signing in through Google.
    mfa_response = _start_mfa_challenge(db, user)
    if mfa_response is not None:
        _clear_short_cookie(mfa_response, GOOGLE_BROWSER_NONCE_COOKIE)
        return mfa_response

    # Create session (same pattern as email login)
    session_id = _issue_platform_session(db, user, request, prefix="google")
    db.commit()

    response = _session_json_response(
        user, session_id, include_identity_source=True
    )
    _clear_short_cookie(response, GOOGLE_BROWSER_NONCE_COOKIE)
    return response


@router.post("/google/link")
def google_link(
    request: Request,
    credential: str = Body(..., embed=True),
    state: str | None = Body(default=None, embed=True),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Authenticated linking of a verified Google identity to the current user.

    F-01: replaces silent auto-linking.  Requires a valid platform session,
    a fresh Google state/nonce, and a verified Google email that matches the
    authenticated account.  Legacy unverified accounts must complete the
    owner-claim flow first.
    """
    enforce_auth_rate_limit("/auth/google/link", request, account_identifier=user.user_id)
    if not credential:
        raise HTTPException(status_code=422, detail="Google credential is required")
    if not state:
        raise HTTPException(
            status_code=401,
            detail="Google OAuth state is required. Please restart the link flow.",
        )
    state_data = token_store.consume_google_signin_state(state)
    expected_nonce = state_data.get("nonce") if state_data else None
    if not expected_nonce:
        raise HTTPException(status_code=401, detail="Invalid or expired Google OAuth state")
    _require_google_browser_binding(
        request, state_data.get("browser_binding") if state_data else None
    )
    google_user = _verify_google_token(credential, expected_nonce=expected_nonce)
    if google_user is None or google_user.get("email_verified") is not True:
        raise HTTPException(status_code=401, detail="Invalid or expired Google credential")

    db_user = db.query(User).filter(User.id == user.user_id).one_or_none()
    if db_user is None or db_user.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")
    try:
        link_google_to_user(
            db,
            db_user,
            google_sub=google_user["sub"],
            email=google_user.get("email"),
            display_name=google_user.get("name"),
        )
        db.commit()
    except GoogleAccountLinkRequiredError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"ok": True, "linked": True, "email": db_user.email}


def _verify_google_token(credential: str, expected_nonce: str) -> dict | None:
    """Verify a Google ID token (JWT) and return the payload.

    Uses Google's public JWKS endpoint to verify the token signature.
    Returns the decoded payload with at minimum 'sub' and optionally
    'email', 'name', 'picture'.

    Returns None if verification fails.
    """
    import binascii
    import json
    from urllib.request import Request as UrlRequest, urlopen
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
            logger.warning(
                "Google token rejected: invalid issuer %s",
                payload_pre.get("iss"),
            )
            return None

        # F-01: require verified email address (strict boolean True), a
        # non-empty subject and a non-empty email before any network fetch.
        pre_sub = payload_pre.get("sub")
        pre_email = payload_pre.get("email")
        if not isinstance(pre_sub, str) or not pre_sub.strip():
            logger.warning("Google token rejected: missing sub claim")
            return None
        if not isinstance(pre_email, str) or not pre_email.strip():
            logger.warning("Google token rejected: missing email claim")
            return None
        if payload_pre.get("email_verified") is not True:
            logger.warning("Google token rejected: email not verified")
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
        req = UrlRequest(jwks_url, headers={"User-Agent": "StrikeNova/1.0"})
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
            options={
                "verify_exp": True,
                "verify_aud": True,
                "require": ["exp", "iss", "aud", "sub", "nonce"],
            },
        )

        # Post-decode re-validation (defense in depth against preflight drift).
        if payload.get("iss") not in valid_issuers:
            return None
        if payload.get("nonce") != expected_nonce:
            return None
        if payload.get("email_verified") is not True:
            return None
        sub = payload.get("sub")
        email = payload.get("email")
        if not isinstance(sub, str) or not sub.strip():
            return None
        if not isinstance(email, str) or not email.strip():
            return None

        return {
            "sub": sub,
            "email": email,
            "email_verified": True,
            "name": payload.get("name"),
            "picture": payload.get("picture"),
        }
    except Exception as e:  # pylint: disable=broad-exception-caught  # fail-closed verification boundary: any malformed/invalid credential returns None
        # Phase A fix: remove debug print, use structured logging only.
        # Never log the credential/token itself.
        logger.warning(
            "Google token verification failed: %s: %s",
            type(e).__name__, e,
            exc_info=True,
        )
        return None


# ---------------------------------------------------------------------------
# Remaining endpoints (unchanged from 10.2A)
# ---------------------------------------------------------------------------

@router.get("/status")
def status(
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Frontend calls this to check if the current session is valid.

    F-04: DB session validity + active account status, never the broker-token
    cache, so revoked/expired sessions and disabled accounts are reported
    correctly after a restart or cache miss.
    """
    session = get_active_session(db, session_id)
    if session is None:
        return {"logged_in": False}
    user = db.query(User).filter(User.id == session.user_id).one_or_none()
    return {"logged_in": bool(user is not None and user.status == "active")}


@router.get("/me")
def me(session_id: str | None = Depends(get_session_id), db: Session = Depends(get_db)):
    """Return the authenticated StrikeNova account without broker secrets."""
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
        "mfa_enabled": bool(user.mfa_enabled),
    }


@router.post("/logout")
def logout(session_id: str | None = Depends(get_session_id), db: Session = Depends(get_db)):
    """Revoke the DB session and clear cached token state.

    F-04: works after restart/cache miss (DB-backed), revokes the durable
    record and is idempotent for already-invalid/missing sessions.
    """
    if session_id:
        revoke_session(db, session_id)
        db.commit()
        token_store.clear_token(session_id)

    response = JSONResponse({"ok": True})
    _clear_cookie(response, settings.SESSION_COOKIE_NAME)
    return response


# ---------------------------------------------------------------------------
# Analytics Token endpoints (Phase 10.2B-4)
# ---------------------------------------------------------------------------


@router.post("/connect-analytics-token")
def connect_analytics_token(
    request: Request,
    broker: str = Body(default="UPSTOX", embed=True),
    analytics_token: str = Body(..., embed=True),
    step_up_token: str | None = Body(default=None, embed=True),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Store/replace the user's Analytics Token (step-up protected).

    The Analytics Token is encrypted at rest.  Requires a single-use step-up
    proof bound to user/session/purpose ``analytics_token``.
    """
    enforce_auth_rate_limit(
        "/auth/connect-analytics-token",
        request,
        account_identifier=user.user_id,
    )
    analytics_token = analytics_token.strip()
    if not analytics_token:
        raise HTTPException(status_code=422, detail="analytics_token must not be empty")
    if len(analytics_token) > 512:
        raise HTTPException(
            status_code=422, detail="analytics_token must be 512 characters or fewer"
        )

    token = pick_step_up_token(step_up_token, x_step_up_token)
    require_step_up(
        db,
        token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="analytics_token",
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
    request: Request,
    broker: str = Query(default="UPSTOX"),
    x_step_up_token: str | None = Header(default=None, alias="X-Step-Up-Token"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    session_id: str | None = Depends(get_session_id),
    db: Session = Depends(get_db),
):
    """Remove the user's Analytics Token for this broker (step-up protected)."""
    enforce_auth_rate_limit(
        "/auth/delete-analytics-token",
        request,
        account_identifier=user.user_id,
    )
    require_step_up(
        db,
        x_step_up_token,
        user_id=user.user_id,
        session_id=session_id,
        purpose="analytics_token",
    )
    removed = remove_analytics_token(db, user.user_id, broker)
    db.commit()

    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"No Analytics Token found for {broker.upper()}",
        )

    return {"ok": True, "broker": broker.upper(), "message": "Analytics Token removed"}
