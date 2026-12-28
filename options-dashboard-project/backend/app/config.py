from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # DEPRECATED in Phase 10.2B-2: per-user credentials in broker_connections.
    # Kept for backward compatibility during migration.  Remove in 10.2B-6.
    # New code MUST use resolve_user_credentials() instead.
    UPSTOX_API_KEY: str = ""
    UPSTOX_API_SECRET: str = ""
    # Phase 10.2B-6: UPSTOX_REDIRECT_URI is now optional.
    # If empty, auto-derived from RAILWAY_PUBLIC_DOMAIN or BACKEND_URL.
    UPSTOX_REDIRECT_URI: str = ""
    # Primary frontend URL used for OAuth redirects and CORS.
    # Supports comma-separated origins for multiple Vercel preview deployments.
    FRONTEND_URL: str = "http://localhost:3000"
    # Additional CORS origins (comma-separated) for Vercel preview branches.
    # Example: "https://options-dashboard-git-branch.vercel.app,https://options-dashboard-ruddy.vercel.app"
    ADDITIONAL_CORS_ORIGINS: str = ""
    # Phase 9C: CORS — set ALLOW_LOCALHOST_CORS=True only in development
    ALLOW_LOCALHOST_CORS: bool = False
    DEBUG: bool = False
    # Paper trading journal database. Defaults to a local SQLite file; point at
    # a PostgreSQL URL (e.g. a Railway Postgres DATABASE_URL) for durable,
    # shared production storage.
    DATABASE_URL: str | None = None
    # Historical IV foundation (Phase 4.1): the persistence model and
    # repository exist, but collection is DISABLED by default. A future phase
    # that turns it on must honour these bounds to avoid uncontrolled
    # database growth (sampling interval, retention, per-key caps).
    IV_HISTORY_ENABLED: bool = False
    IV_HISTORY_SAMPLE_SECONDS: int = 300
    IV_HISTORY_RETENTION_DAYS: int = 90
    # Historical GEX snapshots (Phase 7.3): persistence model and repository.
    # Collection is DISABLED by default.  A future phase that enables it must
    # honour these bounds to avoid uncontrolled database growth.
    GEX_HISTORY_ENABLED: bool = False
    GEX_HISTORY_SAMPLE_SECONDS: int = 60   # 1-minute live GEX snapshot interval
    GEX_HISTORY_RETENTION_DAYS: int = 90   # matches IV history retention
    # Historical NIFTY candles (Phase 7.7 research)
    CANDLE_RETENTION_DAYS: int = 365
    CANDLE_INTERVAL: str = "3min"
    CANDLE_BACKFILL_ENABLED: bool = False
    # Bounded contract-lifetime range: how many days before expiry a chunked
    # expired-option backfill walks.  Keeps requests bounded (see candle_range).
    CANDLE_CONTRACT_LOOKBACK_DAYS: int = 90

    # Phase 10.2B-1: Broker credential encryption key.
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(32))"
    # Changing this key invalidates all existing encrypted ciphertext —
    # rotation requires re-encrypting every row in broker_connections
    # and broker_tokens before deployment.
    TOKEN_ENCRYPTION_KEY: str = ""
    # Comma-separated previous keys retained for decrypt-only during rotation.
    # New ciphertext always uses TOKEN_ENCRYPTION_KEY.
    TOKEN_ENCRYPTION_PREVIOUS_KEYS: str = ""

    # Phase A: Google OAuth

    # GEX capture configuration:
    # - GEX_HISTORY_ENABLED: controls UI display of historical GEX data
    # - GEX_CAPTURE_ENABLED: controls background capture loop (requires GEX_USER_ID)
    # Customer Analytics Tokens must NEVER be used as implicit platform credentials.
    # GEX_CAPTURE_ENABLED=True + GEX_USER_ID enables capture for that specific user.
    GEX_CAPTURE_ENABLED: bool = False
    GEX_USER_ID: str = ""

    GOOGLE_CLIENT_ID: str = ""

    # F-01: email ownership verification and legacy account claim tokens.
    EMAIL_VERIFICATION_TOKEN_TTL_MINUTES: int = 60
    ACCOUNT_CLAIM_TOKEN_TTL_MINUTES: int = 60
    PASSWORD_RESET_TOKEN_TTL_MINUTES: int = 30
    MFA_CHALLENGE_TTL_MINUTES: int = 5

    # Account security hardening (F-05..F-15).
    # Browser session transport: HttpOnly cookie is the only browser transport.
    # X-Session-Id remains available only when explicitly enabled for legacy
    # test/CLI clients (default off so production browsers never receive a
    # JavaScript-readable session identifier).
    SESSION_HEADER_TRANSPORT_ENABLED: bool = False
    SESSION_COOKIE_NAME: str = "session_id"
    SESSION_COOKIE_SECURE: bool = True
    SESSION_COOKIE_SAMESITE: str = "none"
    SESSION_COOKIE_MAX_AGE_SECONDS: int = 86400
    # Bind OAuth state to the initiating browser via an HttpOnly nonce cookie.
    REQUIRE_BROWSER_STATE_BINDING: bool = True
    # Enforce synchronizer CSRF token on cookie-authenticated unsafe requests.
    CSRF_ENFORCED: bool = True
    # MFA (TOTP + single-use recovery codes).
    MFA_ENABLED: bool = True
    # Step-up re-authentication proof TTL (must be <= 300 seconds).
    STEP_UP_TTL_SECONDS: int = 300
    # Password policy (NIST-style length policy; no composition rules).
    PASSWORD_MIN_LENGTH: int = 15
    PASSWORD_MAX_LENGTH: int = 128

    # F-02: auth anti-automation.  Process-local only (single-process honesty).
    AUTH_RATE_LIMIT_ENABLED: bool = True
    AUTH_RATE_LIMIT_IP_MAX: int = 20
    AUTH_RATE_LIMIT_IP_WINDOW_SECONDS: int = 300
    AUTH_RATE_LIMIT_ACCOUNT_MAX: int = 5
    AUTH_RATE_LIMIT_ACCOUNT_WINDOW_SECONDS: int = 300
    AUTH_RATE_LIMIT_BACKOFF_BASE_SECONDS: int = 2
    AUTH_RATE_LIMIT_BACKOFF_MAX_SECONDS: int = 900
    AUTH_RATE_LIMIT_MAX_TRACKED_KEYS: int = 10000
    # Comma-separated reverse-proxy IPs/CIDRs trusted for X-Forwarded-For.
    # Empty means never trust forwarded headers (use the direct peer IP).
    TRUSTED_PROXY_IPS: str = ""

    # Phase 10.2B-6: Optional backend URL for auto-deriving UPSTOX_REDIRECT_URI
    BACKEND_URL: str = ""

    @property
    def FRONTEND_ORIGIN(self) -> str:
        """Primary frontend URL for OAuth redirects.
        Returns the first URL when FRONTEND_URL is comma-separated.
        """
        url = self.FRONTEND_URL.strip()
        if "," in url:
            url = url.split(",")[0].strip()
        return url

    class Config:
        env_file = ".env"


settings = Settings()

# Phase 10.2B-6: Auto-derive UPSTOX_REDIRECT_URI if not set.
# Priority: explicit env var > BACKEND_URL > RAILWAY_PUBLIC_DOMAIN
if not settings.UPSTOX_REDIRECT_URI:
    import os as _os
    _backend_url = (
        settings.BACKEND_URL
        or _os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
        or _os.environ.get("BACKEND_URL", "")
    )
    if _backend_url:
        _backend_url = _backend_url.rstrip("/")
        if not _backend_url.startswith("http"):
            _backend_url = f"https://{_backend_url}"
        settings.UPSTOX_REDIRECT_URI = f"{_backend_url}/auth/callback"
