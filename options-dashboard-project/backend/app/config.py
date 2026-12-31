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

    # Phase 10.2B-1: Broker credential encryption key (the CURRENT key).
    # Generate with: python -c "import secrets; print(secrets.token_urlsafe(32))"
    # Decryption tries this key first, then any retired keys configured in
    # TOKEN_ENCRYPTION_PREVIOUS_KEYS. During a controlled rotation, existing
    # ciphertext stays decryptable for as long as the key that encrypted it
    # remains configured there. Rotation and re-encryption are operational
    # procedures, NOT automatic: changing this value does not re-encrypt or
    # migrate stored credentials. Keep the retired key configured until every
    # ciphertext it encrypted has been re-encrypted and verified — removing it
    # early makes that ciphertext undecryptable. See SECURITY.md §6.2/§6.4.
    TOKEN_ENCRYPTION_KEY: str = ""

    # Retired encryption keys used only for decryption during a rotation.
    # Three forms are supported (leading whitespace around the prefix is
    # tolerated):
    #   1. json:[...]  — explicit JSON array of exact key strings, e.g.
    #        'json:["old,key", " old-key "]'
    #      Elements are used verbatim (no trimming or splitting).
    #   2. str:...     — force the legacy comma-separated parse of the
    #      remainder, e.g. 'str:old-key,older-key'.
    #   3. Bare value  — if it is a valid JSON array of strings it is parsed
    #      as form 1; otherwise it is treated as legacy comma-separated (form 2).
    # The legacy comma-separated form splits on every comma and trims
    # whitespace, so it cannot represent a key containing a comma or meaningful
    # surrounding whitespace — use the json: form for such keys.
    # Decryption tries TOKEN_ENCRYPTION_KEY first, then each previous key in
    # order. Explicitly selected malformed configuration (an invalid/non-array
    # json: value, non-string or empty entries) fails closed with
    # CryptoConfigurationError (a ValueError subclass) rather than silently
    # skipping entries; a bare value that is not a valid JSON array of strings
    # falls back to form 3 (legacy comma-separated). Empty by default.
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
