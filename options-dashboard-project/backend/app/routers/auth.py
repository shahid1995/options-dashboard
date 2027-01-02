import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from fastapi.responses import JSONResponse, RedirectResponse

from app.brokers.domain.errors import BrokerError
from app.brokers.gateway import gateway
from app.config import settings
from app.db import SessionLocal, get_db
from app.identity import (
    User,
    create_session_record,
    get_active_session,
    get_analytics_connection,
    get_or_create_connection,
    get_or_create_user_from_google,
    get_or_create_user_from_upstox,
    hash_password,
    remove_analytics_token,
    resolve_user_credentials,
    revoke_session,
    store_analytics_token,
    store_credentials,
    verify_password,
)
from app.routers.deps import CurrentUser, AuthenticatedUser, get_session_id
from app.services import token_store
from app.services.analytics_token_validation import (
    ENTITLEMENT,
    ENTITLEMENT_MESSAGE,
    FORBIDDEN,
    FORBIDDEN_MESSAGE,
    INVALID,
    INVALID_CREDENTIALS_MESSAGE,
    UNAVAILABLE,
    UNAVAILABLE_MESSAGE,
    VALID,
    validate_upstox_analytics_token,
)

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
# GET /auth/login — Phase 10.2B-2: BYOB-aware login
# ---------------------------------------------------------------------------

@router.get("/login")
def login(
    broker: str = Query(default="UPSTOX"),
    session_id: str | None = Depends(get_session_id),
):
    """Redirect the browser to the broker's OAuth login page.

    BYOB path: if the user is authenticated and has stored credentials
    for this broker, use their per-user API key for the OAuth URL.
    Fallback: use platform-level settings.UPSTOX_API_KEY (backward compat).

    The user MUST be authenticated (have a valid session) to initiate
    BYOB OAuth.  This avoids the OAuth-state-to-user-identity problem
    entirely (authenticated-first flow).
    """
    broker_id = broker.upper()

    # Try to resolve user's per-user credentials (BYOB path)
    user_credentials: dict = {}
    if session_id:
        token = token_store.get_token(session_id)
        if token is not None:
            # User is authenticated — try to find their broker credentials
            db = SessionLocal()
            try:
                session = get_active_session(db, session_id)
                if session is not None:
                    try:
                        user_credentials = resolve_user_credentials(
                            session.user_id, broker_id, db
                        )
                    except ValueError:
                        pass  # No stored credentials — fall back to platform key
            finally:
                db.close()

    # Phase 10.2B-3: Embed session_id in signed OAuth state for callback binding.
    # This eliminates the race condition where the callback couldn't identify
    # which user initiated the OAuth flow.
    if session_id and token_store.get_token(session_id):
        state = token_store.create_oauth_state(session_id=session_id, broker=broker_id)
    else:
        state = token_store.create_oauth_state()  # fallback: no session binding

    adapter = gateway.create(broker_id, **user_credentials)
    return RedirectResponse(adapter.get_authorization_url(state))


# ---------------------------------------------------------------------------
# GET /auth/callback — Phase 10.2B-2: BYOB-aware callback
# ---------------------------------------------------------------------------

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
    user_id_for_connection: str | None = None

    if bound_session_id:
        pre_db = SessionLocal()
        try:
            session = get_active_session(pre_db, bound_session_id)
            if session is not None:
                user_id_for_connection = session.user_id
                try:
                    user_credentials = resolve_user_credentials(
                        user_id_for_connection, broker_id, pre_db
                    )
                except ValueError:
                    pass  # No stored credentials — will use platform key fallback
        finally:
            pre_db.close()

    try:
        # Create adapter with USER's credentials — both exchange and profile
        # use the same user's API key (single adapter creation, no double-bug)
        adapter = gateway.create(broker_id, **user_credentials)
        access_token = await adapter.exchange_authorization_code(code)
        profile = await gateway.create(
            broker_id, access_token=access_token, **user_credentials
        ).get_profile()
    except BrokerError as e:
        logger.error("Token/profile exchange failed: %s", e)
        return RedirectResponse(f"{settings.FRONTEND_ORIGIN}?login_error={quote(e.message)}")

    # Phase 10.1: persist StrikeNova identity and durable session ownership.
    db = SessionLocal()
    session_id = None
    try:
        user = get_or_create_user_from_upstox(db, profile)
        if user.status != "active":
            db.rollback()
            raise HTTPException(status_code=403, detail="StrikeNova account is not active")

        # Extract broker_account_id using adapter-specific logic (AD-6)
        broker_account_id = adapter.extract_account_id(profile)
        connection = None
        if broker_account_id:
            connection = get_or_create_connection(
                db, user.id, broker_id, broker_account_id
            )
        else:
            logger.warning(
                "Could not extract broker account ID from %s profile", broker_id
            )

        session_id = token_store.set_token(
            access_token,
            connection_id=connection.id if connection else None,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )
        create_session_record(
            db, user.id, session_id,
            broker_connection_id=connection.id if connection else None,
            session_type="broker",
        )
        db.commit()  # Commit all DB changes from this callback
    except HTTPException:
        if session_id:
            token_store.clear_token(session_id)
        raise
    except Exception:  # pylint: disable=broad-exception-caught  # OAuth callback boundary: roll back and redirect with a login error instead of a 500
        db.rollback()
        if session_id:
            token_store.clear_token(session_id)
        logger.exception("Failed to persist StrikeNova identity/session")
        return RedirectResponse(
            f"{settings.FRONTEND_ORIGIN}?login_error=account_setup_failed"
        )
    finally:
        db.close()

    # Phase 7.24.8: Also persist the token for CLI tools.
    try:
        from app.services.upstox_token_manager import UpstoxTokenManager

        _mgr = UpstoxTokenManager()
        _mgr.save(access_token, expires_at=datetime.now(timezone.utc) + timedelta(hours=24))
    except Exception:  # pylint: disable=broad-exception-caught  # optional CLI token cache; failure must not fail the login
        logger.debug("Could not persist token to cache (non-critical)")

    # Send the user back to the dashboard. The session ID is passed in the
    # URL fragment because it is not sent to servers as a query parameter.
    response = RedirectResponse(
        f"{settings.FRONTEND_ORIGIN}/dashboard#session_id={session_id}"
    )
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        httponly=True,
        secure=True,
        samesite="none",
        max_age=60 * 60 * 24,
    )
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
    create_session_record(db, user.id, session_id, session_type="platform")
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
def google_oauth_state(redirect: str | None = Body(default=None, embed=True)):
    """Generate an HMAC-signed state value for Google OAuth nonce binding.

    The frontend calls this before redirecting to Google.  It stores a
    random nonce in HMAC-signed state and returns the state string.
    The frontend includes this state in the Google OAuth URL.
    When Google redirects back, the frontend sends the state alongside
    the id_token to POST /auth/google.

    An optional ``redirect`` value is embedded (signed) in the state so
    the frontend can recover a validated return path after the callback.
    """
    state = token_store.create_google_oauth_state(redirect=redirect)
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
        logger.exception("Failed to create/link Google user")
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
    create_session_record(db, user.id, session_id, session_type="platform")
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
            logger.warning(
                "Google token rejected: invalid issuer %s",
                payload_pre.get("iss"),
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

    Uses the same canonical authentication evaluation as ``CurrentUser`` /
    ``_resolve_user`` so broker sessions whose token has been cleared are
    not reported as logged in, while valid platform sessions without a
    broker OAuth token remain authenticated.
    """
    from app.routers.deps import _session_authentication_state

    if not session_id:
        return {"logged_in": False}
    authenticated, _code, _user_id, _token = _session_authentication_state(
        db, session_id
    )
    return {"logged_in": authenticated}


@router.get("/me")
def me(
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Return the authenticated StrikeNova account without broker secrets."""
    account = db.query(User).filter(User.id == user.user_id).one_or_none()
    if account is None or account.status != "active":
        raise HTTPException(status_code=403, detail="StrikeNova account is not active")

    return {
        "user_id": account.id,
        "email": account.email,
        "display_name": account.display_name,
        "status": account.status,
        "identity_source": account.identity_source,
        "broker_provider": account.broker_provider,
        "created_at": _serialize_utc(account.created_at),
        "last_login_at": _serialize_utc(account.last_login_at),
    }


@router.post("/logout")
def logout(session_id: str | None = Depends(get_session_id), db: Session = Depends(get_db)):
    session = get_active_session(db, session_id)
    if token_store.get_token(session_id) is None and session is None:
        raise HTTPException(status_code=401, detail="Not logged in")

    revoke_session(db, session_id)
    db.commit()

    token_store.clear_token(session_id)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=True, samesite="none")
    return response


# ---------------------------------------------------------------------------
# Analytics Token endpoints (Phase 10.2B-4)
# ---------------------------------------------------------------------------


@router.post("/connect-analytics-token")
async def connect_analytics_token(
    broker: str = Body(default="UPSTOX", embed=True),
    analytics_token: str = Body(..., embed=True),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Validate and store the user's Analytics Token for read-only market data.

    The token is checked against Upstox read-only market data before it is
    stored, so an invalid or expired token is never shown as connected.
    The token is encrypted at rest on the user-owned connection row and is
    never returned by any endpoint.
    """
    analytics_token = analytics_token.strip()
    if not analytics_token:
        raise HTTPException(status_code=422, detail="analytics_token must not be empty")
    if len(analytics_token) > 512:
        raise HTTPException(
            status_code=422, detail="analytics_token must be 512 characters or fewer"
        )

    broker_id = broker.upper()
    if broker_id == "UPSTOX":
        # Verify ownership of an eligible connected broker connection before
        # any external Upstox validation request is made.
        from app.identity import BrokerConnection

        eligible_connection = (
            db.query(BrokerConnection)
            .filter(
                BrokerConnection.user_id == user.user_id,
                BrokerConnection.broker == broker_id,
                BrokerConnection.status == "connected",
            )
            .first()
        )
        if eligible_connection is None:
            raise HTTPException(
                status_code=404,
                detail="No connected Upstox broker connection found",
            )
        validation = await validate_upstox_analytics_token(analytics_token)
        if validation.status == INVALID:
            raise HTTPException(
                status_code=400,
                detail=validation.message or INVALID_CREDENTIALS_MESSAGE,
            )
        if validation.status == ENTITLEMENT:
            raise HTTPException(
                status_code=403,
                detail=validation.message or ENTITLEMENT_MESSAGE,
            )
        if validation.status == FORBIDDEN:
            raise HTTPException(
                status_code=403,
                detail=validation.message or FORBIDDEN_MESSAGE,
            )
        if validation.status == UNAVAILABLE:
            raise HTTPException(
                status_code=502,
                detail=validation.message or UNAVAILABLE_MESSAGE,
            )
        if validation.status != VALID:
            raise HTTPException(status_code=502, detail=UNAVAILABLE_MESSAGE)

    try:
        store_analytics_token(db, user.user_id, broker_id, analytics_token)
        db.commit()
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    conn = get_analytics_connection(db, user.user_id, broker_id)
    if broker_id == "UPSTOX":
        valid, state, message = True, "connected", "Analytics Token validated and stored"
    else:
        valid, state, message = (
            None,
            "unverified",
            "Analytics Token stored; validity cannot be verified for this broker.",
        )
    return {
        "ok": True,
        "has_analytics_token": True,
        "valid": valid,
        "status": state,
        "broker": broker_id,
        "connection_id": conn.id if conn else None,
        "message": message,
    }


@router.get("/analytics-token/status")
async def analytics_token_status(
    broker: str = Query(default="UPSTOX"),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Check stored Analytics Token presence AND Upstox validity.

    Returns only metadata — never the token value.  ``has_analytics_token``
    remains for backward compatibility; ``status`` is one of ``connected``,
    ``invalid``, ``entitlement``, ``forbidden``, ``unverified``, or
    ``not_connected``.
    """
    broker_id = broker.upper()
    conn = get_analytics_connection(db, user.user_id, broker_id)
    if conn is None or not conn.broker_analytics_token_encrypted:
        return {
            "has_analytics_token": False,
            "valid": False,
            "status": "not_connected",
            "broker": broker_id,
            "connection_id": None,
            "message": "No Analytics Token stored",
        }

    if broker_id != "UPSTOX":
        return {
            "has_analytics_token": True,
            "valid": None,
            "status": "unverified",
            "broker": broker_id,
            "connection_id": conn.id,
            "message": "Token validity cannot be verified for this broker.",
        }

    from app.crypto import decrypt

    token = decrypt(conn.broker_analytics_token_encrypted)
    validation = await validate_upstox_analytics_token(token)
    if validation.status == VALID:
        valid, state, message = True, "connected", None
    elif validation.status == INVALID:
        valid, state, message = False, "invalid", validation.message
    elif validation.status == ENTITLEMENT:
        valid, state, message = False, "entitlement", validation.message
    elif validation.status == FORBIDDEN:
        valid, state, message = False, "forbidden", validation.message
    else:
        valid, state, message = None, "unverified", validation.message

    return {
        "has_analytics_token": True,
        "valid": valid,
        "status": state,
        "broker": broker_id,
        "connection_id": conn.id,
        "message": message,
    }


@router.delete("/analytics-token")
def delete_analytics_token(
    broker: str = Query(default="UPSTOX"),
    connection_id: str | None = Query(default=None),
    user: AuthenticatedUser = Depends(CurrentUser()),
    db: Session = Depends(get_db),
):
    """Remove the user's Analytics Token for this broker.

    When ``connection_id`` is supplied it must identify a user-owned, connected
    connection for this broker with an active stored token. Without it, the
    same owned-connection selection used by status is applied.
    """
    broker_id = broker.upper()
    removed = remove_analytics_token(
        db, user.user_id, broker_id, connection_id=connection_id
    )
    db.commit()

    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"No Analytics Token found for {broker_id}",
        )

    return {"ok": True, "broker": broker_id, "message": "Analytics Token removed"}
