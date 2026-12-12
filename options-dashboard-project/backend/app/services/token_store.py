"""Multi-user token storage with per-session isolation and DB persistence.

Phase 10.2B-3: Dual-layer architecture — in-memory cache backed by PostgreSQL.
Tokens survive server restarts via get_token() DB fallback on cache miss.

Each session owns exactly one broker token.  Sessions are identified by
cryptographically strong IDs (``secrets.token_urlsafe(32)``).  Token lookup
is O(1) by session ID via in-memory cache, with DB fallback on cache miss.

Security properties:
- One session's login never overwrites another session's token.
- ``clear_token(session_id)`` only clears the specified session.
- Session IDs are opaque random values; no timing claim is made for
  their comparison. OAuth state signatures are compared with
  ``hmac.compare_digest`` (see ``_verify_state``).
- Expired/revoked sessions cannot access broker tokens.
- Tokens encrypted at rest via Fernet (app.crypto).
- Security-relevant events are logged without exposing secrets.
- OAuth state is HMAC-signed to prevent tampering and carry session binding.
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# In-memory cache (fast path)
# ---------------------------------------------------------------------------

# session_id → {"access_token": str, "created_at": float}
_sessions: dict[str, dict] = {}

# Session TTL (24 hours) — matches the cookie max_age set in auth.py
_SESSION_TTL_SECONDS = 60 * 60 * 24

# Thread-safety for the in-memory cache: the async token path populates
# the cache from a worker thread (see get_token_in_thread). A lock keeps
# dict mutation atomic without moving any DB session across threads.
import threading as _threading

_sessions_lock = _threading.Lock()

# Round-5 per-session synchronization. The global lock is now held only
# for short in-memory dict edits. Database loads, decryption and DB
# clears run OUTSIDE it, so unrelated sessions progress independently.
# A per-session generation counter plus a global generation counter
# decide whether a finished load may publish:
#   - load snapshots (session_generation, global_generation) before work;
#   - set_token / cache_broker_session / clear_token bump the session
#     generation (clear-all bumps the global one);
#   - publish is allowed only when both generations are unchanged and
#     no newer entry exists.
# Linearization point: the short locked publish check. A clear that
# completes before the publish check bumps the generation, so the
# in-flight load sees a changed generation and discards its result.
# A clear that starts after the publish has already linearized, so
# the clear then removes the published entry normally.
_session_generations: dict[str, int] = {}
_global_generation: int = 0


def _session_generation(session_id: str) -> tuple[int, int]:
    with _sessions_lock:
        return (_session_generations.get(session_id, 0), _global_generation)


def _bump_session_generation(session_id: str) -> None:
    with _sessions_lock:
        _session_generations[session_id] = _session_generations.get(session_id, 0) + 1



# ---------------------------------------------------------------------------
# OAuth state management — signed with HMAC
# ---------------------------------------------------------------------------

_STATE_TTL_SECONDS = 600  # 10 minutes

# HMAC signing keys (derived from TOKEN_ENCRYPTION_KEY on first use).
# During a key-rotation window the previous key stays in the verify set,
# so an OAuth state signed just before rotation still verifies; it expires
# within _STATE_TTL_SECONDS anyway. Signing always uses the current key.
#
# SIGNATURE VERIFICATION != CONTINUING AN IN-FLIGHT LOGIN (restart):
# a previous-key signature can still verify after a process restart
# and the state can still be within its TTL, but ``_pending_states``
# is process-local and empty after a restart. ``consume_oauth_state``
# and ``consume_google_oauth_state`` therefore still reject such a
# callback at the pending-state check: the signature proves integrity,
# the pending entry proves this process initiated the flow (CSRF/
# replay protection). The user must start OAuth again. Do not weaken
# the pending check, and do not persist pending states to work around
# this without a full design.
#
# Cache/restart contract: the derived tuple is cached on first use, like
# the Fernet caches in app.crypto. An in-process change to
# TOKEN_ENCRYPTION_KEY / TOKEN_ENCRYPTION_KEY_PREVIOUS therefore does NOT
# refresh this verify set (unlike crypto._configured_keys(), which
# re-reads settings on every call) until the process restarts or the
# cache below is explicitly reset (tests reset it). Key changes are
# deployment changes applied with a restart, so the cache and the
# configured keys always agree in production; do not rely on a live
# settings reload taking effect here without a restart.
_state_hmac_keys: tuple[bytes, ...] | None = None
# Backwards-compatible alias kept for existing tests that reset/inspect it.
_state_hmac_key: bytes | None = None


def _derive_state_hmac_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _configured_state_hmac_keys() -> list[bytes]:
    """[current, *previous] HMAC keys for OAuth state verify (sign=current).

    Uses the canonical configured-key helper from ``app.crypto`` (the
    same package already required for encrypt/decrypt). There is no
    single-key fallback: if that helper is unavailable, or the current
    key is unset, the failure propagates (fail closed) rather than
    silently dropping previous-key verification during a rotation
    window. Never logs key material.
    """
    from app.crypto import _configured_keys

    return [_derive_state_hmac_key(s) for s in _configured_keys()]


def _get_state_hmac_keys() -> tuple[bytes, ...]:
    global _state_hmac_keys, _state_hmac_key
    if _state_hmac_keys is None:
        keys = tuple(_configured_state_hmac_keys())
        _state_hmac_keys = keys
        _state_hmac_key = keys[0]
    return _state_hmac_keys


def _sign_state(b64: str) -> str:
    return hmac.new(_get_state_hmac_keys()[0], b64.encode(), hashlib.sha256).hexdigest()[:32]


def _verify_state(b64: str, sig: str) -> bool:
    """Verify against every configured key; never exit early.

    Each expected signature is compared with ``hmac.compare_digest`` and
    the result is accumulated, so every configured key is checked on
    every call. The work done does not depend on which key (if any)
    matches, which is what makes the comparison timing independent of
    the match position. (The number of configured keys is deployment
    configuration, not a secret.)

    This fixes the comparison count across the configured keys. It is
    not a promise that the Python runtime takes the same wall-clock
    time for every call.
    """
    matched = False
    for key in _get_state_hmac_keys():
        expected = hmac.new(key, b64.encode(), hashlib.sha256).hexdigest()[:32]
        matched |= hmac.compare_digest(sig, expected)
    return matched


def _get_state_hmac_key() -> bytes:
    """Current signing key (first of the verify set; kept for existing callers)."""
    global _state_hmac_key
    keys = _get_state_hmac_keys()
    _state_hmac_key = keys[0]
    return keys[0]


# ---------------------------------------------------------------------------
# Token operations — dual-layer (memory + DB)
# ---------------------------------------------------------------------------


def set_token(token: str, *, connection_id: str | None = None, expires_at=None, persist_to_db: bool = True) -> str:
    """Store a broker token in memory (and optionally DB).

    Returns a new session ID bound to the token.

    Parameters
    ----------
    token : str
        The plaintext broker access token.
    connection_id : str, optional
        The broker connection ID to link this token to.
    expires_at : datetime, optional
        When the token expires (provider-specific).
    persist_to_db : bool, optional
        Whether to persist to DB (default True).  Set to False for
        non-broker sessions (email/password, Google) that don't need
        DB-backed token recovery after restart.
    """
    session_id = secrets.token_urlsafe(32)
    with _sessions_lock:
        _sessions[session_id] = {
            "access_token": token,
            "created_at": time.time(),
        }
        _session_generations[session_id] = _session_generations.get(session_id, 0) + 1
    logger.info(
        "Session created",
        extra={"event": "auth.session.created", "session_prefix": session_id[:8]},
    )

    # Phase A fix: only persist to DB when explicitly requested (broker sessions).
    # Email/password and Google sessions store identity tokens that are not
    # broker access tokens — persisting them to DB is unnecessary and causes
    # a misleading warning.
    if persist_to_db:
        try:
            _persist_token_to_db(session_id, token, connection_id, expires_at)
        except Exception:
            logger.warning(
                "Failed to persist token to DB (non-critical)",
                extra={"event": "auth.token.persist_failed", "session_prefix": session_id[:8]},
            )

    return session_id


# ---------------------------------------------------------------------------
# Session-scoped broker-session API — atomic broker-link persistence.
#
# The broker OAuth callback MUST use this three-step flow instead of
# set_token() so the BrokerToken row is written on the callback's ACTIVE
# SQLAlchemy session (same transaction as the BrokerConnection and
# UserSession rows — UPSTOX_IDENTITY_LINKING_DESIGN.md §10/§17.4):
#
#   session_id = prepare_broker_session(token, expires_at=...)   # memory only
#   persist_broker_token_row(db, session_id, token, conn_id, exp)  # caller's tx
#   ... commit ...
#   cache_broker_session(session_id, token)                      # post-commit
#
# If the caller's transaction rolls back, the memory cache was never
# populated, so no committed broker session can reference a connection
# that does not exist.
# ---------------------------------------------------------------------------


def prepare_broker_session(token: str, *, expires_at=None) -> str:
    """Generate (but do not cache) the broker session id for a callback.

    The id is reserved so the callback can persist the UserSession and
    BrokerToken rows inside its own transaction before anything is
    visible in the in-memory cache.
    """
    return secrets.token_urlsafe(32)


def persist_broker_token_row(
    db,
    session_id: str,
    token: str,
    connection_id: str | None,
    expires_at=None,
    *,
    encrypted_token: str | None = None,
) -> None:
    """Write the encrypted BrokerToken row on the CALLER's active session.

    Runs inside the caller's transaction — no commit, no rollback, no
    separate DB session. Persistence failures propagate to the caller and
    roll back the whole broker-link transaction (never swallowed as
    "non-critical" in this flow).

    ``encrypted_token`` may be supplied by the async callback path,
    which encrypts the plaintext off the event loop BEFORE calling
    this function (encrypt-before-persist). When omitted, the plaintext
    is encrypted synchronously here (the sync contract used by
    synchronous callers and existing tests).
    """
    from datetime import datetime, timezone

    from app.crypto import encrypt
    from app.identity import BrokerToken, hash_session_id

    bt = BrokerToken(
        connection_id=connection_id or "none",
        session_hash=hash_session_id(session_id),
        broker_token_encrypted=encrypted_token if encrypted_token is not None else encrypt(token),
        broker_token_expires_at=expires_at,
        created_at=datetime.now(timezone.utc),
    )
    db.add(bt)
    db.flush()


def persist_fyers_refresh_token(db, session_id: str, refresh_token: str, *, encrypted_refresh_token: str | None = None) -> None:
    """Store the FYERS refresh token encrypted on the session's token row.

    Additive (AD-11): FYERS is the only broker with a refresh token, and
    it may be discontinued — daily re-authentication remains the
    baseline, so this is best-effort persistence (never a session
    strategy). The ``BrokerToken`` model already carries nullable
    ``broker_refresh_token_encrypted`` columns, so no shared-interface
    redesign is required. Runs inside the caller's transaction; the
    token value is never logged.

    ``encrypted_refresh_token`` may be supplied pre-encrypted by the
    async callback path (encrypt-before-persist); otherwise the
    plaintext is encrypted synchronously here.
    """
    from datetime import datetime, timedelta, timezone

    from app.crypto import encrypt
    from app.identity import BrokerToken, hash_session_id

    bt = (
        db.query(BrokerToken)
        .filter(
            BrokerToken.session_hash == hash_session_id(session_id),
            BrokerToken.broker_refresh_token_encrypted.is_(None),
        )
        .one_or_none()
    )
    if bt is None:
        # The row may not exist yet (persist_broker_token_row order) or may
        # already hold a refresh token — never overwrite a stored one.
        return
    bt.broker_refresh_token_encrypted = (
        encrypted_refresh_token if encrypted_refresh_token is not None else encrypt(refresh_token)
    )
    bt.broker_refresh_token_expires_at = datetime.now(timezone.utc) + timedelta(days=15)
    db.flush()


def cache_broker_session(session_id: str, token: str) -> None:
    """Populate the in-memory cache AFTER the caller's transaction commits."""
    with _sessions_lock:
        _sessions[session_id] = {
            "access_token": token,
            "created_at": time.time(),
        }
        _session_generations[session_id] = _session_generations.get(session_id, 0) + 1
    logger.info(
        "Session created",
        extra={"event": "auth.session.created", "session_prefix": session_id[:8]},
    )


def get_token(session_id: str | None) -> str | None:
    """Return the broker access token for the given session.

    Fast path: in-memory cache.  Slow path: DB fallback + decrypt + cache
    publish. The DB load and decryption run OUTSIDE every lock
    (round-5), so unrelated sessions are never serialized behind one
    slow load. Correctness comes from generation counters: the load
    snapshots the session/global generations before it starts and may
    publish only if both are unchanged at publish time and no newer
    entry exists. A clear, a newer store, or a clear-all during the
    load bumps a generation, so the stale load discards its result
    instead of resurrecting a cleared token. The publish check under
    ``_sessions_lock`` is the linearization point.

    Returns None if:
    - session_id is None/empty
    - session_id is not found in memory or DB
    - session has expired
    """
    if not session_id:
        return None

    with _sessions_lock:
        entry = _sessions.get(session_id)
        if entry is not None:
            age = time.time() - entry["created_at"]
            if age <= _SESSION_TTL_SECONDS:
                return entry["access_token"]
            _sessions.pop(session_id, None)
            logger.info(
                "Session expired",
                extra={"event": "auth.session.expired", "session_prefix": session_id[:8]},
            )
            return None

    snapshot = _session_generation(session_id)
    try:
        token = _load_token_from_db(session_id)
    except Exception:
        return None
    if token is None:
        return None

    with _sessions_lock:
        if _session_generation_locked(session_id) != snapshot:
            return None
        existing = _sessions.get(session_id)
        if existing is not None:
            if time.time() - existing["created_at"] <= _SESSION_TTL_SECONDS:
                return existing["access_token"]
            _sessions.pop(session_id, None)
        _sessions[session_id] = {
            "access_token": token,
            "created_at": time.time(),
        }
        return token


def _session_generation_locked(session_id: str) -> tuple[int, int]:
    """Generation snapshot; caller must hold ``_sessions_lock``."""
    return (_session_generations.get(session_id, 0), _global_generation)


async def get_token_in_thread(session_id: str | None) -> str | None:
    """Async-safe token lookup (finding C / PR #190 round-2 finding A).

    The event loop must NEVER wait synchronously on ``_sessions_lock``:
    a worker thread can hold that lock for the whole slow-path DB load
    (see :func:`get_token`), so a blocking ``with _sessions_lock`` here
    would freeze the loop behind a contended lock. Two paths instead:

    1. Non-blocking fast path: ``acquire(blocking=False)`` on the
       event-loop thread. A cache hit returns immediately; anything
       else (miss, expired, or a contended lock) falls through to
       path 2. The uncontended grab costs only a dict read and a
       timestamp comparison, so it cannot stall the loop meaningfully.
    2. Worker path: the WHOLE lookup — lock acquisition, load, and
       publish — runs via ``asyncio.to_thread``. The worker creates,
       uses, and closes its own short-lived DB session; no
       caller-owned session, connection, or transaction crosses
       threads, and only the resolved plaintext string crosses back.

    Load-vs-clear protection (round-5): the load runs unlocked and
    publishes only if the session/global generations are unchanged
    (see :func:`get_token`), and ``clear_token`` bumps the generation
    under a short lock window before its DB work, so a cleared token
    can never be republished. Synchronous callers keep using
    :func:`get_token`.
    """
    import asyncio

    if not session_id:
        return None
    if _sessions_lock.acquire(blocking=False):
        try:
            entry = _sessions.get(session_id)
            if entry is not None and time.time() - entry["created_at"] <= _SESSION_TTL_SECONDS:
                return entry["access_token"]
            if entry is not None:
                # Expired: drop it here (same semantics as get_token's
                # fast path) so the worker path does not re-decide.
                _sessions.pop(session_id, None)
        finally:
            _sessions_lock.release()
    return await asyncio.to_thread(get_token, session_id)


def clear_token(session_id: str | None = None) -> None:
    """Clear a specific session's token, or all tokens if session_id is None.

    Clears both memory cache and DB. Round-5: the memory removal and
    generation bump run under a short lock window; the DB clear runs
    OUTSIDE the lock, so a slow DB write cannot stall unrelated
    sessions. The generation bump is the linearization point against
    in-flight loads: any load that snapshotted before the bump sees a
    changed generation at publish time and discards its result, so a
    cleared token can never be republished.
    """
    global _global_generation
    if session_id is None:
        with _sessions_lock:
            count = len(_sessions)
            _sessions.clear()
            _global_generation += 1
            _session_generations.clear()
        try:
            _clear_all_tokens_in_db()
        except Exception:
            logger.warning("Failed to clear all tokens in DB", extra={"event": "auth.token.clear_all_db_failed"})
        logger.info(
            "All sessions cleared",
            extra={"event": "auth.sessions.cleared_all", "count": count},
        )
    else:
        with _sessions_lock:
            removed = _sessions.pop(session_id, None)
            _session_generations[session_id] = _session_generations.get(session_id, 0) + 1
        try:
            _clear_token_in_db(session_id)
        except Exception:
            logger.warning(
                "Failed to clear token in DB",
                extra={"event": "auth.token.clear_db_failed", "session_prefix": session_id[:8]},
            )
        if removed:
            logger.info(
                "Session cleared",
                extra={"event": "auth.session.cleared", "session_prefix": session_id[:8]},
            )


async def clear_token_in_thread(session_id: str | None = None) -> None:
    """Async-safe :func:`clear_token` (round-2 finding A companion).

    ``clear_token`` runs DB cleanup (bounded but potentially slow)
    that must not run on the event loop. Async callers await this
    wrapper instead: the whole invalidation — memory removal,
    generation bump, DB cleanup — runs in a worker thread via
    ``asyncio.to_thread``. Invalidation semantics are unchanged: the
    generation bump linearizes against in-flight loads, so no load
    can republish a cleared token (see :func:`get_token`).
    """
    import asyncio

    await asyncio.to_thread(clear_token, session_id)


def get_session_count() -> int:
    """Return the number of active sessions (for monitoring)."""
    return len(_sessions)


def get_all_session_ids() -> list[str]:
    """Return all active session IDs (for admin monitoring only).

    Never expose full session IDs in API responses.
    """
    with _sessions_lock:
        return list(_sessions.keys())


# ---------------------------------------------------------------------------
# Startup — DB token health check (no in-memory rehydration)
# ---------------------------------------------------------------------------

# Phase 10.2B-3 design decision:
# In-memory cache cannot be rehydrated because the DB stores session_hash
# (SHA-256), not the plaintext session_id needed as the cache key.
# Instead, get_token() uses a DB fallback on cache miss, which correctly
# looks up by session_hash and repopulates the in-memory cache with the
# correct plaintext key.
#
# This means the first request per session after a server restart goes
# through the slow DB path (decrypt + join), and subsequent requests hit
# the fast in-memory path.  This is the correct trade-off: it avoids
# storing plaintext session IDs in the database.


def startup_db_check() -> int:
    """Verify DB connectivity and count active tokens at startup.

    Returns the number of active (non-expired, non-revoked) tokens in DB.
    These tokens will be loaded on-demand via get_token() DB fallback
    (ownership path). Does NOT populate the in-memory cache.
    """
    count = 0
    try:
        from app.db import SessionLocal
        from app.identity import BrokerAuthorization, BrokerConnection
        from datetime import datetime, timezone

        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            count = (
                db.query(BrokerAuthorization)
                .join(
                    BrokerConnection,
                    BrokerAuthorization.connection_id == BrokerConnection.id,
                )
                .filter(
                    BrokerAuthorization.status == "active",
                    BrokerAuthorization.access_token_encrypted.isnot(None),
                    BrokerConnection.status.in_(("connected", "pending")),
                )
                .count()
            )
        finally:
            db.close()
    except Exception:
        logger.warning(
            "DB token health check failed (non-critical)",
            extra={"event": "auth.startup.db_check_failed"},
        )

    logger.info(
        "DB token health check passed",
        extra={"event": "auth.startup.db_check", "active_tokens": count},
    )
    return count


# ---------------------------------------------------------------------------
# Signed OAuth state — HMAC-signed, carries session_id + broker
# ---------------------------------------------------------------------------


def create_oauth_state(
    session_id: str | None = None,
    broker: str = "UPSTOX",
    popup: bool = False,
) -> str:
    """Create a signed OAuth state value.

    Day 3 security fix: always produces HMAC-signed state with session binding.
    Unsigned fallback is removed.

    The ``popup`` flag is embedded in the signed state itself so it survives
    the broker's redirect back to the callback URL — the broker only preserves
    ``auth_code`` and ``state``, not custom query parameters.
    """
    # Garbage-collect old pending states (under the pending lock: the
    # snapshot, delete and the insert below are one guarded section).
    now = time.time()
    with _pending_states_lock:
        for state_val, created_at in list(_pending_states.items()):
            if now - created_at > _STATE_TTL_SECONDS:
                del _pending_states[state_val]

    # Always produce signed state with session binding
    payload = json.dumps(
        {"sid": session_id or "", "brk": broker.upper(), "popup": bool(popup), "ts": int(now)},
        separators=(",", ":"),
    )
    b64 = base64.urlsafe_b64encode(payload.encode()).decode()
    sig = _sign_state(b64)
    state = f"{b64}.{sig}"

    with _pending_states_lock:
        _pending_states[state] = now
    return state


def consume_oauth_state(state: str | None) -> dict | None:
    """Validate and extract session_id + broker + popup from signed OAuth state.

    Returns {"session_id": "...", "broker": "UPSTOX", "popup": True/False} on success.
    Returns None if state is invalid, expired, or already consumed.

    Day 3 security fix: legacy unsigned states are rejected.
    All states must be HMAC-signed with session binding.
    """
    if not state:
        return None

    # Only HMAC-signed states (containing a dot separator) are accepted.
    # Day 3: Legacy unsigned states are rejected outright.
    #
    # PROCESS-RESTART SEMANTICS (PR #190 finding E): during a key
    # rotation window a state signed under a previous key still
    # verifies cryptographically (see _verify_state), but the
    # in-memory ``_pending_states`` entry below is NOT persisted and
    # is empty after a process restart. Such a callback is therefore
    # still rejected by the pending-state check — correctly: the
    # signature proves integrity, the pending entry proves this
    # process initiated the flow. The user must start the OAuth flow
    # again (a fresh redirect issues a new state). Do not weaken this
    # guard; do not persist pending states without a full design.
    if "." not in state:
        return None

    b64, sig = state.rsplit(".", 1)
    try:
        if not _verify_state(b64, sig):
            return None  # Tampered — reject
        payload = json.loads(base64.urlsafe_b64decode(b64))
        if time.time() - payload.get("ts", 0) > _STATE_TTL_SECONDS:
            return None  # Expired
        with _pending_states_lock:
            created_at = _pending_states.pop(state, None)
        if created_at is None:
            return None  # Already consumed or not from us
        return {
            "session_id": payload.get("sid", ""),
            "broker": payload.get("brk", "UPSTOX"),
            "popup": bool(payload.get("popup", False)),
        }
    except Exception:
        # Corrupted signed state — reject
        return None


# ---------------------------------------------------------------------------
# Pending states (CSRF protection) — kept for backward compat
# ---------------------------------------------------------------------------

_pending_states: dict[str, float] = {}

# Thread-safety for pending OAuth states (round-5). Sync (def) routes run
# on worker threads and async routes on the event loop, so the dict is
# touched from multiple threads. Every read/mutation of the dict is
# guarded by this lock. Signature verification and payload parsing stay
# OUTSIDE the lock; only the single-use pop and the insert/GC mutations
# run under it. The store is process-local: pending-state flows require
# process affinity (one backend process; start and callback on the same
# instance). A callback landing on a different process correctly fails
# closed (no pending entry); do not add multi-process sharing without a
# shared-store design.
_pending_states_lock = _threading.Lock()


# ---------------------------------------------------------------------------
# Google OAuth nonce binding — HMAC-signed state carrying the nonce
# ---------------------------------------------------------------------------
#
# Phase A security fix: The frontend generates a nonce and sends it to
# Google, but the backend never sees it.  To cryptographically bind the
# nonce to the authentication attempt, the backend generates its own
# nonce, embeds it in an HMAC-signed state, and returns it to the
# frontend.  The frontend includes this state in the Google OAuth URL.
# When Google redirects back, the frontend sends both the id_token AND
# the state to POST /auth/google.  The backend validates the HMAC,
# extracts the expected nonce, and compares it against the JWT nonce.
#
# This prevents replay of Google ID tokens from unrelated auth attempts.

def peek_google_oauth_nonce(state: str) -> str | None:
    """Read the nonce from a signed Google OAuth state WITHOUT consuming it.

    Used by POST /auth/google/state to return the nonce to the frontend.
    The state remains in _pending_states for later consumption.
    """
    if not state or "." not in state:
        return None
    b64, sig = state.rsplit(".", 1)
    try:
        if not _verify_state(b64, sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(b64))
        return payload.get("nonce")
    except Exception:
        return None


def create_google_oauth_state(nonce: str | None = None) -> str:
    """Create an HMAC-signed state for Google OAuth nonce binding.

    Generates a random nonce if not provided.  The state carries
    {nonce, ts} and is HMAC-signed with the same key as broker OAuth state.

    Returns the signed state string (base64.signature format).
    """
    now = time.time()
    if nonce is None:
        nonce = secrets.token_urlsafe(32)
    payload = json.dumps(
        {"nonce": nonce, "ts": int(now)},
        separators=(",", ":"),
    )
    b64 = base64.urlsafe_b64encode(payload.encode()).decode()
    sig = _sign_state(b64)
    state = f"{b64}.{sig}"
    with _pending_states_lock:
        _pending_states[state] = now
    return state


def consume_google_oauth_state(state: str | None) -> str | None:
    """Validate and extract the expected nonce from a signed Google OAuth state.

    Returns the nonce string on success.
    Returns None if state is invalid, expired, or already consumed.
    """
    if not state or "." not in state:
        return None
    b64, sig = state.rsplit(".", 1)
    try:
        if not _verify_state(b64, sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(b64))
        if time.time() - payload.get("ts", 0) > _STATE_TTL_SECONDS:
            return None
        with _pending_states_lock:
            created_at = _pending_states.pop(state, None)
        if created_at is None:
            return None  # Already consumed or not from us
        return payload.get("nonce")
    except Exception:
        return None


# ---------------------------------------------------------------------------
# DB persistence helpers — best-effort, never block the request
# ---------------------------------------------------------------------------


def _persist_token_to_db(session_id: str, token: str, connection_id: str | None, expires_at) -> None:
    """Write encrypted token to broker_tokens table."""
    from datetime import datetime, timezone
    from app.db import SessionLocal
    from app.identity import BrokerToken, hash_session_id
    from app.crypto import encrypt

    db = SessionLocal()
    try:
        bt = BrokerToken(
            connection_id=connection_id or "none",
            session_hash=hash_session_id(session_id),
            broker_token_encrypted=encrypt(token),
            broker_token_expires_at=expires_at,
            created_at=datetime.now(timezone.utc),
        )
        db.add(bt)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _load_token_from_db(session_id: str) -> str | None:
    """Load the broker access token for a session — ownership path.

    Broker-authorization architecture: token resolution follows
    UserSession → user → BrokerConnection → active BrokerAuthorization.
    The token is owned by the CONNECTION, not by this browser session —
    so any active session of the connection's user resolves the same
    broker token, and expiring/revoking one session never disconnects
    the broker. A legacy session-scoped BrokerToken remains a fallback
    for rows created before the architecture migration (see the LEGACY
    dual-write note in auth.py); platform-only sessions return None.
    """
    from datetime import datetime, timezone
    from app.db import SessionLocal
    from app.identity import BrokerToken, UserSession, hash_session_id, BrokerAuthorization, BrokerConnection
    from app.services.broker_authorization import resolve_default_broker_authorization
    from app.crypto import decrypt

    session_hash = hash_session_id(session_id)
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)

        # Path 0: platform session validity gate (either style of session).
        us = (
            db.query(UserSession)
            .filter(
                UserSession.session_hash == session_hash,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
            )
            .first()
        )
        if us is not None:
            # PRIMARY (authoritative): ownership path. The authorization
            # belongs to the BrokerConnection — never to this browser
            # session. A session's broker_connection_id is only a HINT for
            # multi-connection users; the connection's user_id must match
            # the session's user (fail closed otherwise).
            conn_id = us.broker_connection_id
            if conn_id:
                conn = (
                    db.query(BrokerConnection)
                    .filter(
                        BrokerConnection.id == conn_id,
                        BrokerConnection.user_id == us.user_id,
                        BrokerConnection.status.in_(("connected", "pending")),
                    )
                    .first()
                )
            else:
                conn = None
            if conn is None:
                # Fresh session without a broker hint (or a stale hint):
                # resolve the user's default connection — same connection,
                # same authorization the consenting session used.
                _conn_r, authz = resolve_default_broker_authorization(
                    db, us.user_id, now=now
                )
            else:
                authz = (
                    db.query(BrokerAuthorization)
                    .filter(
                        BrokerAuthorization.connection_id == conn.id,
                        BrokerAuthorization.status == "active",
                    )
                    .order_by(BrokerAuthorization.issued_at.desc())
                    .first()
                )
            if authz is not None and authz.access_token_encrypted:
                expiry = authz.access_token_expires_at
                if expiry is None or expiry.tzinfo is None or expiry > now:
                    return decrypt(authz.access_token_encrypted)
                # Authorization expired on its own clock.
                authz.status = "expired"
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                    return None
                return None

        # Path 1 (LEGACY fallback): session-scoped BrokerToken —
        # pre-migration rows only. Never written for new connections.
        row = (
            db.query(BrokerToken, UserSession)
            .join(
                UserSession,
                BrokerToken.session_hash == UserSession.session_hash,
            )
            .filter(
                BrokerToken.session_hash == session_hash,
                BrokerToken.broker_token_encrypted.isnot(None),
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
            )
            .first()
        )
        if row is not None:
            bt, _us = row
            return decrypt(bt.broker_token_encrypted)

        return None
    except Exception:
        return None
    finally:
        db.close()


def has_platform_session(session_id: str | None) -> bool:
    """Check whether session_id has a valid UserSession DB record.

    This is a DB-only check — it does NOT use the in-memory cache.
    Use this in require_token() to distinguish 'platform-only session'
    from 'broker session' or 'no session'.

    Returns True if a non-expired, non-revoked UserSession exists.
    """
    if not session_id:
        return False
    try:
        from datetime import datetime, timezone
        from app.db import SessionLocal
        from app.identity import UserSession, hash_session_id

        now = datetime.now(timezone.utc)
        db = SessionLocal()
        try:
            us = (
                db.query(UserSession)
                .filter(
                    UserSession.session_hash == hash_session_id(session_id),
                    UserSession.revoked_at.is_(None),
                    UserSession.expires_at > now,
                )
                .first()
            )
            return us is not None
        finally:
            db.close()
    except Exception:
        return False


def _clear_token_in_db(session_id: str) -> None:
    """NULL the encrypted token in broker_tokens for this session."""
    from app.db import SessionLocal
    from app.identity import BrokerToken, hash_session_id

    session_hash = hash_session_id(session_id)
    db = SessionLocal()
    try:
        bt = db.query(BrokerToken).filter(BrokerToken.session_hash == session_hash).first()
        if bt is not None:
            bt.broker_token_encrypted = None
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _clear_all_tokens_in_db() -> None:
    """NULL all encrypted tokens in broker_tokens (emergency clear)."""
    from app.db import SessionLocal
    from app.identity import BrokerToken

    db = SessionLocal()
    try:
        db.query(BrokerToken).update({"broker_token_encrypted": None})
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()
