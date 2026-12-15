"""Multi-user token storage with per-session isolation and DB persistence.

Phase 10.2B-3: Dual-layer architecture — in-memory cache backed by PostgreSQL.
Tokens survive server restarts via get_token() DB fallback on cache miss.

Each session owns exactly one broker token.  Sessions are identified by
cryptographically strong IDs (``secrets.token_urlsafe(32)``).  Token lookup
is O(1) by session ID via in-memory cache, with DB fallback on cache miss.

Security properties:
- One session's login never overwrites another session's token.
- ``clear_token(session_id)`` only clears the specified session (its
  cache entry and its legacy session-scoped row). A browser session's
  logout never revokes the connection-owned broker authorization.
- ``clear_token(None)`` is the emergency clear-all: it revokes EVERY
  stored credential, authoritative ``BrokerAuthorization`` rows and
  legacy ``BrokerToken`` rows, in one transaction, and fails closed if
  the commit cannot be confirmed.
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

# Round 9.4: safe operational diagnostics. A malformed (invalid-epoch)
# clear intent blocks broker use forever by design, so log ONE safe
# record per 300-second window per process. The record carries ONLY a
# stable reason code and the event type. It never carries the raw
# epoch, ciphertext, DSN, SQL, or exception payload. No operator may
# delete or update the SecurityEvent row to recover; recovery needs a
# future authorized append-only recovery protocol (see PR #190 docs).
_MALFORMED_INTENT_LOG_INTERVAL_SECONDS = 300.0
_malformed_intent_last_logged_at: float | None = None
_malformed_intent_diag_count = 0
import threading as _threading_diag
_malformed_intent_diag_lock = _threading_diag.Lock()


def _log_malformed_clear_intent() -> None:
    """Emit at most one safe diagnostic per interval (process-local).

    Safe by construction: the message and extra fields contain only
    the fixed reason code ``malformed_invalid_epoch`` and the fixed
    event type. No epoch value, no exception text, no DB content.
    """
    global _malformed_intent_last_logged_at, _malformed_intent_diag_count
    now = time.time()
    with _malformed_intent_diag_lock:
        if (
            _malformed_intent_last_logged_at is not None
            and now - _malformed_intent_last_logged_at < _MALFORMED_INTENT_LOG_INTERVAL_SECONDS
        ):
            return
        _malformed_intent_last_logged_at = now
        _malformed_intent_diag_count += 1
    logger.warning(
        "broker clear intent malformed reason=malformed_invalid_epoch event_type=%s",
        _CLEAR_INTENT_EVENT,
        extra={
            "event": "auth.token.clear_intent_malformed",
            "reason": "malformed_invalid_epoch",
            "clear_event_type": _CLEAR_INTENT_EVENT,
        },
    )


class SessionTokenCleared(RuntimeError):
    """A store tried to write into a session whose token was cleared.

    Raised by :func:`persist_broker_token_row` (round 7) inside the
    CALLER's transaction, so the caller rolls back instead of committing a
    session whose credential can never be resolved. The message carries no
    token material and no session id.
    """


class ClearAllOutcome:
    """Explicit result of the two-phase clear-all (round 9.1, Finding C).

    Fields:
      intent_committed -- a durable phase-one intent was committed.
      intent_epoch     -- exact epoch token of that intent (else None).
      phase2_committed -- phase-two revocation+completion committed.
      ok               -- overall success; True only when phase two
                          committed (see ``_clear_all_tokens_in_db``).

    Callers must use these fields. A generic Boolean or a missing
    exception attribute can no longer hide a committed phase one.
    """

    __slots__ = ("intent_committed", "intent_epoch", "phase2_committed")

    def __init__(self, *, intent_committed, intent_epoch, phase2_committed):
        self.intent_committed = bool(intent_committed)
        self.intent_epoch = intent_epoch
        self.phase2_committed = bool(phase2_committed)

    @property
    def ok(self) -> bool:
        return self.phase2_committed

    def __bool__(self) -> bool:
        # Legacy call sites used ``result is not False`` / ``is False``.
        return self.phase2_committed

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        return (
            "ClearAllOutcome(intent_committed=%r, intent_epoch=%r, "
            "phase2_committed=%r)"
            % (self.intent_committed, self.intent_epoch, self.phase2_committed)
        )


class StaleBrokerAuthorization(RuntimeError):
    """An OAuth callback overlapped a confirmed clear-all (round 8).

    Raised inside the callback's transaction when the durable clear-all
    epoch advanced after the callback snapshotted it, so the callback
    must roll back and must NOT report success. The message carries no
    token material and no session or user identifier.
    """


# ---------------------------------------------------------------------------
# Round-8 durable clear-all protocol (existing ``security_events`` table)
#
# The process-local generation counters cannot order a callback COMMIT
# against a clear-all COMMIT in ANOTHER worker, nor survive a restart.
# Round 8 therefore anchors the ordering in the existing append-only
# ``security_events`` audit table — no schema change:
#
# * event_type ``broker_clear_all_intent``     — a clear-all has begun;
#   metadata carries a random ``epoch`` token (no secrets).
# * event_type ``broker_clear_all_completed`` — that clear-all's
#   revocation transaction committed; metadata carries the same ``epoch``.
#
# Lock order (never reversed): (1) the anchor row — the newest
# ``broker_clear_all_completed`` event, locked ``FOR UPDATE`` — then
# (2) ``broker_authorizations`` / ``broker_tokens`` rows. Both the
# callback persistence transaction and the clear-all transaction take
# the anchor lock FIRST, so they serialize on it:
#
# * Callback: ``lock_broker_authorization_anchor(db)`` at the start of
#   its transaction reads (and locks) the newest completed epoch into
#   ``db.info['broker_epoch']``. A ``before_commit`` guard re-reads the
#   epoch under the still-held lock at commit time; if a clear-all
#   committed an intent+completion after the snapshot, the guard raises
#   :class:`StaleBrokerAuthorization` and the transaction rolls back —
#   no active authorization can be committed after a clear-all that
#   linearizes later. A clear-all that starts afterwards blocks on the
#   anchor lock until the callback commits, then revokes the new row.
# * Clear-all: ``_clear_all_tokens_in_db`` inserts the intent, locks the
#   anchor, revokes both credential stores and inserts the completion
#   event, all in ONE transaction. Holding the anchor lock from intent
#   to commit means a callback can only ever observe "before this
#   clear" or "after this clear" — never a torn state.
# * Failure durability: an intent with no later completion (by event
#   order) is a durable fail-closed marker: every worker/restart that
#   reads it refuses to serve cached or loaded broker tokens until a
#   confirmed clear-all retry appends a completion. This replaces the
#   process-local ``_clear_all_failed`` as the cross-process source of
#   truth (the local flag remains as a same-process fast path).
# * Cache hits: ``get_token`` revalidates the durable state (epoch
#   unchanged since load + resolution still yields a credential)
#   before serving a cached entry, so a second worker or a restarted
#   process cannot serve a credential another worker revoked. The
#   in-flight linearization rule is unchanged: a hit that validated
#   BEFORE the revocation commit may complete; one starting after the
#   confirmed revocation must not serve.
#
# ``security_events`` is append-only (a ``before_update`` guard raises),
# has an indexed ``event_type`` and ``occurred_at``, and its ``id`` is a
# UUID string; ordering ties are broken by ``id`` deterministically.
# Events carry only an epoch token in metadata — never credential
# material, session ids, or user ids.
# ---------------------------------------------------------------------------

_CLEAR_INTENT_EVENT = "broker_clear_all_intent"
_CLEAR_COMPLETED_EVENT = "broker_clear_all_completed"
_EPOCH_METADATA_KEY = "epoch"
# Fixed transaction-scoped advisory-lock key (PostgreSQL). One stable
# identity for the whole application: derived once from a namespaced
# constant, never from data, so every worker asks for the same lock.
_REVOCATION_LOCK_KEY = 0x5354524B4E5639  # "STRK9" namespace tag

# ROUND 9 — supersedes the round-8 anchor and TTL design.
# The round-8 anchor (newest completed event, locked FOR UPDATE) was
# defective: before the first clear-all no row exists to lock, and
# after each clear-all the locked row MOVES, so racing transactions
# can lock different rows. Round 9 uses ONE stable primitive:
# PostgreSQL transaction-scoped advisory lock
# ``pg_advisory_xact_lock(<fixed key>)``, taken FIRST by every callback
# persistence transaction and every clear-all transaction, never
# reversed. It exists before the first clear-all, never changes
# identity, and is released at commit/rollback (no pool leak). Lock
# failure RAISES — there is no unlocked fallback. SQLite (tests) has
# no cross-connection locking; the before_commit epoch guard still
# refuses stale commits, and PG16 tests prove real contention.
#
# OAuth initiation binding: create_oauth_state binds the CURRENT
# durable epoch (newest completed clear epoch, or "" before the first
# clear) into the HMAC-signed payload. The callback passes it back as
# consent_epoch; the commit guard refuses when the durable epoch has
# advanced past it or any intent is unconfirmed. A state without the
# binding is rejected at consume time.
#
# Cache validation: the two-second TTL is deleted. Every broker cache
# hit re-reads durable state before serving. Platform values are
# classified explicitly at store time (kind="platform"); text prefixes
# are never consulted. Unknown values default to broker-protected.
# Missing bind/table/row and any DB error REFUSE broker values.
#
# Two-phase clear: phase 1 commits a durable intent alone; phase 2
# (stable lock, revoke both stores, completion per outstanding intent
# epoch) commits separately. A phase-2 failure leaves the durable
# intent blocking every worker until a confirmed retry. If phase 1
# cannot commit, the clear reports failure and claims no success.
# Completion matching is by exact epoch equality, never timestamps.

# ---------------------------------------------------------------------------
# In-memory cache (fast path)
# ---------------------------------------------------------------------------

# session_id → {"access_token": str, "created_at": float}
_sessions: dict[str, dict] = {}

# Session TTL (24 hours) — matches the cookie max_age set in auth.py
_SESSION_TTL_SECONDS = 60 * 60 * 24

# Cache entries carry an explicit "kind" set at publication time:
# "platform" only from set_token(..., kind="platform") callers, and
# "broker" from the broker writers (cache_broker_session, the cold-load
# publish, legacy set_token). Entries with no kind default to
# broker-protected. No writer/persisted marker is consulted by the
# durable gate: only a fresh durable read can authorize a broker hit.

# Thread-safety for the in-memory cache: the async token path populates
# the cache from a worker thread (see get_token_in_thread). A lock keeps
# dict mutation atomic without moving any DB session across threads.
import threading as _threading

_sessions_lock = _threading.Lock()


class _SessionState:
    """Per-session invalidation state (round 6, clear-overlap fix in round 7).

    ``generation``  bumped by every store and by both ends of every clear.
    ``clears``      number of clears CURRENTLY IN PROGRESS for this session.
                    Round 7 replaced the round-6 boolean ``clearing`` with
                    this counter: two overlapping clears each used to reset
                    the shared boolean when they finished, so the first one
                    to finish reopened the publish path while the second
                    was still writing. ``clearing`` remains a read-only
                    derived view, so a barrier is released only by the LAST
                    outstanding clear.
    ``clear_seq``   sequence number of the newest clear started here.
    ``failure_seq`` sequence number of the newest clear whose DB result
                    could NOT be confirmed. A later clear only clears
                    ``revoked`` when it started after that failure was
                    recorded, so a success cannot hide an older unknown.
    ``revoked``     True while an unconfirmed clear may still leave the old
                    credential readable (fail closed).
    ``refs``        number of in-flight loads holding this state. Used to
                    make reclamation safe (never reap while an operation
                    can still publish against it).
    ``store_generation`` generation snapshot taken by
                    ``prepare_broker_session``; ``cache_broker_session``
                    publishes only while it is unchanged, so a store whose
                    database transaction overlapped an invalidation cannot
                    put a possibly-cleared value into memory.
    """

    __slots__ = (
        "generation",
        "clears",
        "clear_seq",
        "failure_seq",
        "revoked",
        "refs",
        "store_generation",
        "store_global_generation",
    )

    def __init__(self) -> None:
        self.generation = 0
        self.clears = 0
        self.clear_seq = 0
        self.failure_seq = 0
        self.revoked = False
        self.refs = 0
        self.store_generation = 0
        # Round 8: global-generation snapshot taken with the store ticket
        # by prepare_broker_session; cache_broker_session refuses to
        # publish when a clear-all advanced it mid-transaction.
        self.store_global_generation = 0

    @property
    def clearing(self) -> bool:
        """True while at least one clear for this session is in progress."""
        return self.clears > 0



# Round-6 per-session token synchronization (invalidation lifecycle)
#
# `_sessions_lock` is a SHORT-CRITICAL-SECTION lock. It guards the cache
# dict, the per-session state map and the global counters, and is never
# held across a DB read, a DB write, a commit or PBKDF2 work. Database
# loads, decryption and DB clears therefore never serialize unrelated
# sessions, and a slow load for session A cannot block a cache hit or a
# clear for session B.
#
# Round 5 compared generation counters only. That was NOT enough: a load
# that started AFTER a clear bumped the generation, but BEFORE that
# clear's DB commit, snapshotted the new generation, read the
# still-present old row, saw an unchanged generation and republished the
# cleared token. Round 6 adds the missing third piece of state,
# ``clearing``, which stays True from the in-memory invalidation until
# the DB clear has been confirmed.
#
# Protocol (all field reads/writes happen under `_sessions_lock`):
#   1. Linearization points. A publish linearizes at the locked publish
#      check (`_publish_allowed_locked`); an invalidation linearizes at
#      the locked mutation that raises the clear counter/bumps the
#      generation. A durable clear linearizes at its COMMIT.
#   2. When a load may begin a DB read: any time. A read alone cannot
#      publish anything.
#   3. When a load may publish: only if the session generation, the
#      global generation, the state identity and the clear/revoked/
#      clear-all flags are all unchanged at the check.
#   4. In-progress invalidation: `state.clears` (a COUNTER, so overlapping
#      clears each hold the barrier until they finish) for one session,
#      `_clear_all_active` (also a counter) for clear-all. Both are raised
#      before any DB work and lowered only after the DB result is known.
#   5. Completed invalidation: counter back to zero plus a second
#      generation bump, so a load that started during the clear fails the
#      generation check even after the barrier drops.
#   6. Stores: `set_token`/`cache_broker_session` bump the generation and
#      clear `revoked`, so a store that lands after a confirmed clear is
#      the new truth and an older load cannot overwrite it. A store whose
#      caller transaction overlapped an invalidation publishes NO cache
#      entry (see `cache_broker_session`): memory then agrees with durable
#      storage instead of claiming a value the clear may have removed.
#   7. Exceptions: every operation lowers its counter and releases its
#      `refs` in a finally block, so a failed load or clear never leaves a
#      barrier or a reference behind, and one operation never releases
#      another operation's barrier.
#   8. Reclamation: state is deleted only when no operation holds it
#      (`refs == 0`), no clear is in progress (`clears == 0`), it is not
#      fail-closed (`revoked`), and the session has no cache entry.
#      Publication also checks state IDENTITY, so a stale holder of a
#      reaped state can never publish (no ABA).
#
# Clear-all serialization: clear-all is a GLOBAL destructive operation, so
# overlapping clear-alls are serialized on `_clear_all_ops_lock` (never on
# `_sessions_lock`). This does not serialize session loads or session
# clears; it only means two emergency wipes take turns, which is what makes
# "the last confirmed clear wins" decidable. Unrelated loads keep running
# concurrently (they are refused, not blocked, while the global barrier is
# up).
_session_states: dict[str, _SessionState] = {}
_global_generation: int = 0
# Clear-all is a global invalidation: every load is refused while it runs,
# and every load that overlapped it fails the global generation check.
_clear_all_active: int = 0
# Derived mirror of `_clear_all_active > 0`, kept for callers/tests.
_clear_all_clearing: bool = False
# A clear-all whose DB write could not be confirmed. Fail closed: lookups
# refuse to serve anything (cache hits included) until a later clear-all
# whose work started after the failure was recorded succeeds.
_clear_all_failed: bool = False
_clear_all_clear_seq: int = 0
_clear_all_failure_seq: int = 0
# Serializes clear-all operations. Never held across a session load.
_clear_all_ops_lock = _threading.Lock()
# Serializes durable-epoch reads for OAuth initiation. The read is a
# short core SELECT; serializing it keeps concurrent create_oauth_state
# calls thread-safe on shared-connection engines (SQLite StaticPool in
# tests) without holding any session/cache lock across DB work.
_epoch_read_lock = _threading.Lock()
# Test-only lifecycle counters (no session identifiers, no secrets).
_reclaimed_states: int = 0
# Round 8: prepare-time global-generation tickets, keyed by session id.
# Not reaped by clear-all state reclamation (bounded by TTL cleanup in
# prepare_broker_session), so the anchor guard can still prove a ticket
# stale after its _SessionState was reclaimed.
_prepare_tickets: dict[str, tuple[int, float]] = {}


def _state_locked(session_id: str) -> _SessionState:
    """Return (creating if needed) the session state. Caller holds the lock."""
    state = _session_states.get(session_id)
    if state is None:
        state = _SessionState()
        _session_states[session_id] = state
    return state


def _register_load_locked(session_id: str) -> tuple[_SessionState, int, int]:
    """Register an in-flight load and snapshot its invalidation state."""
    state = _state_locked(session_id)
    state.refs += 1
    return (state, state.generation, _global_generation)


def _publish_allowed_locked(
    session_id: str, state: _SessionState, generation: int, global_generation: int
) -> bool:
    """Decide whether a finished load may publish. Caller holds the lock.

    This is the publication linearization point. A refused publish is not
    retried: the load returns None, which is fail-soft (the caller simply
    does not get a token) and never resurrects a cleared value.
    """
    if _clear_all_failed or _clear_all_active:
        return False
    if state.generation != generation or _global_generation != global_generation:
        return False
    if state.clears or state.revoked:
        return False
    # Identity check: a reaped (and possibly recreated) state must never
    # accept a publication from an operation that held the old object.
    return _session_states.get(session_id) is state


def _maybe_reap_locked(session_id: str, state: _SessionState) -> bool:
    """Reclaim inactive generation state. Caller holds the lock.

    Reclaim only when provably safe: no operation holds the state, no
    clear is in progress, the session is not fail-closed, and it has no
    cache entry. A reclaimed state object can never publish again (the
    identity check in ``_publish_allowed_locked``), so the new state that
    a later lookup creates starts clean without ABA risk.
    """
    global _reclaimed_states
    if state.refs or state.clears or state.revoked:
        return False
    if _session_states.get(session_id) is not state:
        return False
    if session_id in _sessions:
        return False
    del _session_states[session_id]
    _reclaimed_states += 1
    return True


def _lifecycle_counts() -> dict[str, int]:
    """Test-only instrumentation: lifecycle-state population counters.

    Returns counts only; never a session identifier, token or secret.
    """
    with _sessions_lock:
        return {
            "cached": len(_sessions),
            "states": len(_session_states),
            "reclaimed": _reclaimed_states,
            "refs": sum(state.refs for state in _session_states.values()),
            "clears": sum(state.clears for state in _session_states.values()),
            "revoked": sum(1 for state in _session_states.values() if state.revoked),
            "clear_all_active": _clear_all_active,
            "clear_all_failed": 1 if _clear_all_failed else 0,
        }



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
    return _get_state_hmac_keys()[0]


# ---------------------------------------------------------------------------
# Token operations — dual-layer (memory + DB)
# ---------------------------------------------------------------------------


def set_token(token: str, *, connection_id: str | None = None, expires_at=None, persist_to_db: bool = True, kind: str = "broker") -> str:
    """Store a broker token in memory (and optionally DB).

    The in-memory ``kind`` defaults to ``broker`` (protected by the
    durable gate); platform-only callers pass ``kind="platform"``
    explicitly. Legacy set_token callers therefore can never bypass
    durable validation by omission (round-9 finding B).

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
    # Round 9: explicit trusted classification. Only a caller that
    # passes kind="platform" (email/Google/account platform sessions)
    # stores a platform-only value; everything else defaults to
    # broker-protected. Text prefixes are never consulted.
    entry_kind = "platform" if kind == "platform" else "broker"
    session_id = secrets.token_urlsafe(32)
    with _sessions_lock:
        _sessions[session_id] = {
            "access_token": token,
            "created_at": time.time(),
            "kind": entry_kind,
        }
        state = _state_locked(session_id)
        state.generation += 1
        state.revoked = False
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
            # Broker-kind entries that never became durable must not
            # be served: evict so no cache hit can present them as
            # verified. Platform entries never reach this branch.
            if entry_kind == "broker":
                with _sessions_lock:
                    _sessions.pop(session_id, None)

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


# ---------------------------------------------------------------------------
# Round-8 durable epoch helpers — anchored in ``security_events``
# ---------------------------------------------------------------------------


def _epoch_of(event) -> str | None:
    """Valid epoch from an ORM-loaded event row, or None.

    Retained for callers that already hold an ORM row. Epoch reads
    on the security paths use the raw-text helpers instead: the
    ``JSONText`` ORM type raises on malformed cells, so an ORM read
    of a corrupt row crashes rather than failing closed.
    """
    meta = getattr(event, "metadata_json", None) or {}
    try:
        value = meta.get(_EPOCH_METADATA_KEY)
    except Exception:
        return None
    return value if isinstance(value, str) and value.strip() else None


def _latest_clear_event(db, event_type: str):
    """Newest event of ``event_type`` (occurred_at, then id as tiebreak).

    ORM read: raises on a malformed metadata cell (``JSONText``).
    Security-path epoch reads use ``_latest_completed_epoch_raw``;
    this helper remains for tests/diagnostics only.
    """
    from app.identity import SecurityEvent

    return (
        db.query(SecurityEvent)
        .filter(SecurityEvent.event_type == event_type)
        .order_by(SecurityEvent.occurred_at.desc(), SecurityEvent.id.desc())
        .first()
    )


def _read_current_durable_epoch() -> str:
    """Current durable clear epoch as a string ("" before any clear).

    Read on a short-lived session from the sessionmaker bind. Raises
    on any database problem so ``create_oauth_state`` fails closed
    rather than minting unbound consent. A confirmed clear-all's
    epoch is the newest completed event's epoch; before the first
    clear the epoch is the empty string (a value no real epoch token
    equals, since epochs are random urlsafe tokens).
    """
    from app.db import SessionLocal

    with _epoch_read_lock:
        db = SessionLocal()
        try:
            if _table_missing(db, "security_events"):
                # Provably pre-migration / bare processes have no durable
                # epoch store to consult (round-8 parity for degradation).
                # The initiation epoch is the pre-clear value ""; the
                # callback guard still compares it against durable state
                # once the store exists, and a REAL outage raises above
                # because _table_missing answers False when it cannot
                # prove absence. This is not a browser-supplied value.
                return ""
            epoch = _latest_completed_epoch_raw(db)
            return epoch or ""
        finally:
            db.close()


def _current_durable_epoch(db) -> str | None:
    """Normalized durable epoch for comparisons.

    Returns the newest completed epoch, or "" (empty string) before
    the first clear-all. The empty string is the SAME representation
    ``create_oauth_state`` binds ("epoch": ""), so a pre-clear consent
    epoch compares equal to the pre-clear durable epoch and unequal
    to every real post-clear epoch token. Never returns None.
    """
    if _table_missing(db, "security_events"):
        return ""
    epoch = _latest_completed_epoch_raw(db)
    return epoch or ""


def _has_durable_unconfirmed_clear(db) -> bool:
    """True when any clear intent lacks its matching completion epoch.

    Durable fail-closed marker: a clear-all that crashed, failed, or had
    an uncertain commit leaves an intent whose completion never landed.
    Matching is by exact epoch equality (round 9) — a completion for a
    different epoch never confirms an intent, and timestamp order is
    never consulted. An unreadable intent epoch counts as unconfirmed
    (fail closed). A missing security_events table is the documented
    pre-migration case (nothing was ever recorded); callers that serve
    broker credentials treat a missing table as refuse via their own
    fail-closed checks.
    """
    if _table_missing(db, "security_events"):
        return False

    return _has_any_unresolved_intent(db)


def _acquire_revocation_lock(db) -> None:
    """Take the ONE stable global revocation lock on ``db``.

    PostgreSQL: ``pg_advisory_xact_lock`` — transaction-scoped, so it
    is released at commit/rollback and can never leak through a pooled
    connection. The lock exists before the first clear-all and its
    identity never changes. Acquisition failure RAISES; there is no
    unlocked fallback (fail closed). SQLite has no advisory locks:
    this is a documented no-op there, and the epoch guard in
    ``lock_broker_authorization_anchor`` refuses stale commits;
    PostgreSQL 16 tests prove the real mutual exclusion.

    The sentinel-row path is retained only for non-PostgreSQL engines
    that support row locks: it locks a FIXED deterministic row (the
    earliest event of any type is not stable either, so on such
    engines the insert of the sentinel itself serializes via the
    unique primary key). PostgreSQL never uses it.
    """
    bind = db.get_bind()
    dialect = getattr(bind.dialect, "name", "") if bind is not None else ""
    if dialect in ("postgresql", "cockroachdb"):
        from sqlalchemy import text

        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _REVOCATION_LOCK_KEY})
        return
    if dialect == "sqlite":
        return
    # Other row-locking engines: lock the fixed sentinel row if it
    # exists; creating it is the caller's job (clear phase 1). Failure
    # to lock raises — never fall back to an unlocked read.
    from app.identity import SecurityEvent

    (
        db.query(SecurityEvent)
        .filter(SecurityEvent.event_type == _CLEAR_COMPLETED_EVENT)
        .order_by(SecurityEvent.occurred_at.asc(), SecurityEvent.id.asc())
        .with_for_update()
        .first()
    )


def _valid_epoch_from_cell(cell) -> str | None:
    """Valid nonempty string epoch from one raw metadata cell, else None.

    Round 9.2: missing/NULL/malformed JSON, a non-object document, and
    a missing/empty/whitespace/non-string ``epoch`` are all invalid.
    Invalid intent epochs stay pending; invalid completion epochs
    never resolve anything. This mirrors the SQL gate expression.
    """
    import json as _json

    if cell is None:
        return None
    if isinstance(cell, str):
        try:
            cell = _json.loads(cell)
        except Exception:
            return None
    if isinstance(cell, dict):
        value = cell.get(_EPOCH_METADATA_KEY)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _raw_clear_rows(db):
    """(event_type, valid_epoch_or_None) for every clear event, raw text.

    Reads ``metadata_json`` as TEXT via a core statement so malformed
    rows never crash the JSONText result processor; they simply yield
    a None epoch (fail closed for intents)."""
    from sqlalchemy import text as _sa_text

    rows = db.execute(
        _sa_text(
            "SELECT event_type, metadata_json FROM security_events "
            "WHERE event_type IN (:intent, :completed)"
        ),
        {"intent": _CLEAR_INTENT_EVENT, "completed": _CLEAR_COMPLETED_EVENT},
    ).all()
    return [(row[0], _valid_epoch_from_cell(row[1])) for row in rows]


def _all_clear_epochs(db) -> tuple[list[str], list[str]]:
    """(valid intent epochs, valid completed epochs) in security_events.

    Invalid-epoch rows are EXCLUDED here (they have no epoch to
    return); authorization decisions must use
    ``_has_any_unresolved_intent``, which counts them as pending.
    This helper feeds only the phase-2 completion list.
    """
    intents: list[str] = []
    completions: list[str] = []
    for event_type, epoch in _raw_clear_rows(db):
        if epoch is None:
            continue
        if event_type == _CLEAR_INTENT_EVENT:
            intents.append(epoch)
        else:
            completions.append(epoch)
    return intents, completions


def _pending_clear_epochs(db) -> list[str]:
    """Intent epochs with no matching completion (exact epoch match)."""
    intents, completions = _all_clear_epochs(db)
    done = set(completions)
    seen: list[str] = []
    for epoch in intents:
        if epoch not in done and epoch not in seen:
            seen.append(epoch)
    return seen


def _has_any_unresolved_intent(db) -> bool:
    """True when ANY clear intent lacks an exact valid completion.

    Round 9.3: this is the single authoritative pending-intent
    definition shared by the cache gate (restart reconciliation)
    and the callback commit guard. An intent whose epoch is
    missing, empty, whitespace-only, non-string, or unreadable
    JSON yields a None epoch here and counts as unresolved --
    permanently, until the row no longer exists (append-only
    history is never rewritten). A completion resolves an intent
    only when both epochs are valid and exactly equal; two
    invalid cells can never match through a shared sentinel.
    Raises on any database read error so callers fail closed.
    """
    rows = _raw_clear_rows(db)
    done = {
        epoch
        for event_type, epoch in rows
        if event_type == _CLEAR_COMPLETED_EVENT and epoch is not None
    }
    # Round 9.4 follow-up: evaluate the ENTIRE intent set before
    # deciding. The raw query has no ORDER BY, so row order is not
    # guaranteed; an early return on a valid unresolved intent would
    # suppress the malformed-intent diagnostic when a malformed row
    # appears later. Track both facts independently.
    unresolved = False
    malformed_seen = False
    for event_type, epoch in rows:
        if event_type != _CLEAR_INTENT_EVENT:
            continue
        if epoch is None:
            malformed_seen = True
            unresolved = True
        elif epoch not in done:
            unresolved = True
    if malformed_seen:
        _log_malformed_clear_intent()
    return unresolved


def _latest_completed_epoch_raw(db) -> str | None:
    """Valid epoch of the NEWEST completed event, from raw text.

    Mirrors the former ORM read (newest by occurred_at, then id;
    invalid or absent epoch -> None) without crashing on a
    malformed metadata cell: ``JSONText`` would raise
    ``JSONDecodeError`` on broken text. Only the newest row is
    consulted, exactly as :func:`_latest_clear_event` callers did.
    """
    from sqlalchemy import text as _sa_text

    row = db.execute(
        _sa_text(
            "SELECT metadata_json FROM security_events "
            "WHERE event_type = :completed "
            "ORDER BY occurred_at DESC, id DESC LIMIT 1"
        ),
        {"completed": _CLEAR_COMPLETED_EVENT},
    ).first()
    if row is None:
        return None
    return _valid_epoch_from_cell(row[0])


def lock_broker_authorization_anchor(db, session_id: str | None = None, *, consent_epoch: str | None = None) -> str | None:
    """Begin a callback persistence transaction under the stable lock.

    MUST be called before any credential write on ``db``. Takes the
    stable revocation lock first (fail closed on failure), snapshots
    the current durable epoch, and registers a ``before_commit``
    guard that refuses the commit when:

    * the current durable epoch differs from ``consent_epoch`` (OAuth
      consent predates a confirmed clear-all — the round-9 finding),
    * any clear intent is still unconfirmed, or
    * the prepare ticket's global generation moved (round-8 binding).

    ``consent_epoch=None`` (legacy/internal callers that mint their
    own fresh session inside the transaction, e.g. a test helper)
    binds consent to the epoch observed at lock time instead.
    Returns the snapshotted epoch: the newest completed clear
    epoch string, or None before the first clear-all (the legacy
    snapshot key keeps None; OAuth initiation binds "" for the
    same pre-clear state -- see :func:`_read_current_durable_epoch`).
    The commit guard compares against ``consent_bound``.
    """
    from sqlalchemy import event as sa_event

    _acquire_revocation_lock(db)
    epoch = _latest_completed_epoch_raw(db) if not _table_missing(db, "security_events") else None
    if "broker_epoch_snapshot" not in db.info:
        db.info["broker_epoch_snapshot"] = epoch
    # Bind consent once. A later call with consent_epoch=None (e.g.
    # persist_connection_authorization's internal re-lock) must NEVER
    # overwrite an earlier explicit binding with the current epoch —
    # that would launder stale consent into fresh consent. An
    # explicit later binding may still replace a snapshot-derived one.
    if consent_epoch is not None:
        db.info["broker_consent_epoch"] = consent_epoch
    elif "broker_consent_epoch" not in db.info:
        db.info["broker_consent_epoch"] = epoch
    if session_id is not None:
        with _sessions_lock:
            _st = _session_states.get(session_id)
            _ticket = _prepare_tickets.get(session_id)
            if _ticket is not None:
                ticket_gen = _ticket[0]
            elif _st is not None:
                ticket_gen = _st.store_global_generation
            else:
                ticket_gen = None
            db.info["broker_ticket_global_generation"] = ticket_gen
            db.info["broker_ticket_session_id"] = session_id
            db.info["broker_ticket_observed_generation"] = _global_generation
    if not db.info.get("_broker_epoch_guard_registered"):
        db.info["_broker_epoch_guard_registered"] = True

        @sa_event.listens_for(db, "before_commit")
        def _guard(session):
            # Round 9.3: the pending check uses the SAME
            # authoritative definition as the cache gate
            # (_has_any_unresolved_intent): an intent with an
            # invalid epoch (missing/empty/whitespace/non-string/
            # malformed JSON) is unresolved and refuses here too.
            # The former _pending_clear_epochs-only check silently
            # dropped such intents. Any read error also refuses --
            # there is no permissive fallback.
            try:
                consent_bound = session.info.get("broker_consent_epoch")
                current = _current_durable_epoch(session)
                if consent_bound is not None and current != consent_bound:
                    raise StaleBrokerAuthorization(
                        "broker authorization superseded by a clear-all"
                    )
                # Refuse while ANY clear intent lacks its exact
                # valid completion: a callback must not commit
                # active credentials into a revocation that is
                # durably in progress (newest-completion shortcut
                # was round-8; valid-only filtering was the
                # round-9.2/9.3 defect).
                if not _table_missing(session, "security_events") and (
                    _has_any_unresolved_intent(session)
                ):
                    raise StaleBrokerAuthorization(
                        "broker authorization superseded by a clear-all"
                    )
            except StaleBrokerAuthorization:
                raise
            except Exception as exc:
                # Round 9.4: distinguish infrastructure failure from
                # genuine stale consent in logs WITHOUT leaking detail.
                # Log only the fixed reason code and the exception class
                # name. Never log str(exc), repr(exc), SQL, parameters,
                # DSNs, or tracebacks (no exc_info). Preserve the fixed
                # outward exception and chain the original cause.
                logger.warning(
                    "broker authorization guard read failed reason=guard_read_failed error_type=%s",
                    type(exc).__name__,
                    extra={
                        "event": "auth.token.guard_read_failed",
                        "reason": "guard_read_failed",
                        "error_type": type(exc).__name__,
                    },
                )
                raise StaleBrokerAuthorization(
                    "broker authorization superseded by a clear-all"
                ) from exc
            ticket_gen = session.info.get("broker_ticket_global_generation")
            if ticket_gen is not None:
                with _sessions_lock:
                    observed = _global_generation
                if observed != ticket_gen:
                    raise StaleBrokerAuthorization(
                        "broker authorization superseded by a clear-all"
                    )
            elif session.info.get("broker_ticket_session_id") is not None:
                raise StaleBrokerAuthorization(
                    "broker authorization superseded by a clear-all"
                )

    return epoch


def _durable_state_allows_serving(session_id: str) -> bool:
    """Cross-process check before serving a cached broker credential.

    Round 9 contract (fail closed):

    * An EXPLICITLY platform-classified cache entry
      (``entry["kind"] == "platform"``, set only by trusted callers
      via ``set_token(..., kind="platform")``) is not a broker
      credential and is allowed without a database read. Text
      prefixes (``email:``/``google:``) are NEVER consulted.
    * Every other entry — broker-classified or unknown — must prove,
      on a fresh read of durable state taken NOW (no TTL, no cached
      validation): the UserSession row exists and is active, the
      connection resolves, an active unexpired authorization with
      ciphertext (or a legacy token row) is resolvable, and NO clear
      intent is awaiting its completion epoch. This function runs
      OUTSIDE ``_sessions_lock``; ``get_token`` rechecks the cache
      entry identity after it returns.
    * Missing bind, missing tables, missing session row, unresolvable
      credential, unconfirmed intent, and ANY database error all
      REFUSE (return False). Unknown evidence is never permission to
      serve a broker credential.

    Reads use ONE core statement on an AUTOCOMMIT connection from
    the sessionmaker bind (round 9.1): no ORM session is
    opened/closed (closing a session sharing a pooled connection
    would roll back caller work), and ``_load_token_from_db`` is
    not called (it may commit). Linearization: the single
    statement's snapshot instant is the decision point -- a
    snapshot beginning before a clear-intent commit may serve;
    one beginning after a committed pending intent or after a
    confirmed revocation refuses. Evidence never mixes across
    that boundary.
    """
    with _sessions_lock:
        _entry = _sessions.get(session_id)
        _kind = _entry.get("kind") if _entry is not None else None
    if _kind == "platform":
        return True
    # No process-local lock serializes this read: on the pooled
    # production engines every call draws its own connection, so
    # unrelated lookups run in parallel. (A single-connection SQLite
    # test double is a test-topology defect, not a production lock
    # requirement; affected fixtures use pooled/file engines.)
    try:
        return _durable_broker_state_allows(session_id)
    except Exception:
        # Fail closed: unverifiable broker state is never served.
        # No credential material is logged here.
        return False


def _valid_epoch_expr(dialect_name: str, metadata_column):
    """SQL expression: the valid epoch string for one metadata cell, else NULL.

    Round 9.2: a valid epoch is a JSON object whose ``epoch`` value is
    a nonempty, non-whitespace string. Missing/NULL metadata, broken
    JSON, a non-object document, and a missing/empty/whitespace/
    non-string epoch all yield NULL -- never a shared empty-string
    sentinel, so two invalid cells can never compare equal.

    PostgreSQL/CockroachDB: ``pg_input_is_valid`` (PG16+) proves the
    text is JSON before any ``CAST(... AS jsonb)`` runs; the CASE
    guard then short-circuits broken text to NULL. The column is
    rendered through SQLAlchemy's compiler so aliased tables keep
    their alias. CockroachDB has no pg_input_is_valid; its jsonb cast
    errors on broken text, which fails the whole gate statement
    closed (caller refuses) -- still never a false match. SQLite:
    ``json_valid`` + ``json_type`` read the same shape without
    raising. Other engines return the raw cell (NULL-safe compare).
    """
    from sqlalchemy import func, text

    if dialect_name in ("postgresql", "cockroachdb"):
        _col_sql = str(metadata_column.compile(compile_kwargs={"literal_binds": False}))
        if dialect_name == "postgresql":
            _valid = "pg_input_is_valid(%s, 'jsonb')" % _col_sql
        else:
            _valid = "%s ~ '^\\s*[\\[{]'" % _col_sql
        return text(
            "CASE WHEN %s"
            " AND jsonb_typeof(CAST(%s AS jsonb)) = 'object'"
            " AND jsonb_typeof(CAST(%s AS jsonb) -> 'epoch') = 'string'"
            " AND btrim(CAST(%s AS jsonb) ->> 'epoch') <> ''"
            " THEN CAST(%s AS jsonb) ->> 'epoch' END"
            % (_valid, _col_sql, _col_sql, _col_sql, _col_sql)
        )
    if dialect_name == "sqlite":
        # Text CASE (not func.* compositions): the same column is
        # referenced many times; composed funcs collide on generated
        # bind names when the expression is reused in one statement.
        _col_sql = str(metadata_column.compile(compile_kwargs={"literal_binds": False}))
        return text(
            "CASE WHEN json_valid(%s) = 1"
            " AND json_type(%s) = 'object'"
            " AND json_type(%s, '$.epoch') = 'text'"
            " AND trim(json_extract(%s, '$.epoch')) <> ''"
            " THEN json_extract(%s, '$.epoch') END"
            % (_col_sql, _col_sql, _col_sql, _col_sql, _col_sql)
        )
    return metadata_column



def _durable_broker_state_allows(session_id: str) -> bool:
    """Positive-evidence broker check from ONE atomic snapshot.

    Round 9.1 (Findings A+B). The whole decision -- UserSession,
    legacy BrokerToken, BrokerConnection, BrokerAuthorization and
    clear-intent/completion events -- comes from a SINGLE SQL
    statement on one AUTOCOMMIT connection, so PostgreSQL gives it
    one statement snapshot: it can never combine a pre-revocation
    credential row with a post-revocation completion row. (The old
    code ran several independent AUTOCOMMIT statements.)

    Linearization contract: the single statement's snapshot instant
    (taken when the server starts executing it) is the decision
    point. A snapshot beginning after a committed pending intent or
    after a confirmed revocation refuses. A snapshot beginning
    before the intent commit linearizes BEFORE the clear and may
    serve; the next lookup then refuses. Evidence is never mixed
    across that boundary.

    Strict authorization (Finding B): an active, unexpired
    UserSession is necessary but never sufficient. A broker or
    unknown entry additionally needs POSITIVE durable evidence in
    the same snapshot: a valid legacy credential row for this
    session, or an active authorization with ciphertext (not yet
    expired) for a connection that belongs to the session user --
    the session's hinted connection when one is set (checked for
    ownership and usable status), else any connected/pending
    connection of that user. No resolvable credential, an
    unconfirmed intent, or any DB error refuses. The old
    non-broker-backed allow branch is deleted; only an entry
    classified ``kind="platform"`` at store time bypasses this
    function (see :func:`_durable_state_allows_serving`).
    """
    from sqlalchemy.orm import aliased as _sa_aliased
    from sqlalchemy import literal as _sa_literal
    from sqlalchemy import or_ as _sa_or
    from sqlalchemy import text as _sa_literal_text
    from sqlalchemy import select as _sa_select

    from app.db import SessionLocal
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        SecurityEvent,
        UserSession,
        hash_session_id,
    )

    # Obtain the engine bind WITHOUT opening an ORM session: the
    # sessionmaker's configured bind (``kw['bind']``), falling back to
    # a never-executed query's bind. Opening + closing a session that
    # shares a pooled connection with a caller-managed session rolls
    # back that caller's flushed work (round-8 proof). Any failure
    # raises to the caller, which refuses (fail closed).
    _bind = (getattr(SessionLocal, "kw", {}) or {}).get("bind")
    if _bind is None:
        _bind = getattr(SessionLocal, "bind", None)
    if _bind is None:
        return False
    session_hash = hash_session_id(session_id)
    from datetime import datetime, timezone

    _now_aware = datetime.now(timezone.utc)
    _now_naive = _now_aware.replace(tzinfo=None)
    _dialect = getattr(getattr(_bind, "dialect", None), "name", "") or ""

    # Round 9.3 (Finding B): SQLite stores DateTime values as TEXT.
    # The production writer stores aware datetimes in their original
    # offset (e.g. +05:30), so a raw text comparison against the naive
    # UTC instant would judge an equal instant "greater" purely by
    # its offset suffix. Normalize with datetime(...) inside the SAME
    # statement (UTC-normalized, offset-aware parsing) so the strict
    # > boundary is exact for every stored form. The captured
    # instant is bound as an explicit ISO string, never as a bare
    # datetime: a bare value's SQLAlchemy bind type is inferred from
    # its Python class, and a datetime SUBCLASS instance (exactly
    # what a monkeypatched clock returns) infers NullType, whose
    # SQLite rendering truncates to midnight -- silently widening
    # the window by up to a day. The string form is class-immune.
    # PostgreSQL compares timestamp columns natively and needs no
    # normalization.
    def _expiry_after(column):
        if _dialect == "sqlite":
            from sqlalchemy import func as _sa_func

            return _sa_func.datetime(column) > _sa_func.datetime(
                _now_naive.strftime("%Y-%m-%d %H:%M:%S.%f")
            )
        return column > _now_naive

    _usable = ("connected", "pending")

    def _authz_evidence(conn_expr):
        """EXISTS any active ciphertext-bearing row for a connection.

        Round 9.2: expiry is folded into the EXISTS (NULL = usable,
        else strictly future at the captured instant) instead of a
        MAX() aggregate, whose datetime bind type made SQLite refuse
        a text-only comparison. Same semantics, one statement.
        """
        return _sa_select(_sa_literal(1)).where(
            BrokerAuthorization.connection_id == conn_expr,
            BrokerAuthorization.status == "active",
            BrokerAuthorization.access_token_encrypted.isnot(None),
            _sa_or(
                BrokerAuthorization.access_token_expires_at.is_(None),
                _expiry_after(BrokerAuthorization.access_token_expires_at),
            ),
        ).exists()

    # Round 9.2 (Finding A): the legacy row counts only when its own
    # expiry also proves usability at the SAME captured instant.
    # NULL expiry keeps the established authorization rule (no expiry
    # recorded = usable); a non-NULL expiry must be strictly after
    # now (expiry at the instant is expired). Compared in SQL so the
    # decision stays inside the one statement/one snapshot.
    _legacy_exists = _sa_select(_sa_literal(1)).where(
        BrokerToken.session_hash == UserSession.session_hash,
        BrokerToken.broker_token_encrypted.isnot(None),
        _sa_or(
            BrokerToken.broker_token_expires_at.is_(None),
            # Naive column (app.identity): compare against the naive
            # form of the same captured instant (normalized on
            # SQLite, round 9.3). Binding the aware value would rely
            # on driver/session-timezone conversion.
            _expiry_after(BrokerToken.broker_token_expires_at),
        ),
    ).exists()
    _hint_conn_ok = _sa_select(_sa_literal(1)).where(
        BrokerConnection.id == UserSession.broker_connection_id,
        BrokerConnection.user_id == UserSession.user_id,
        BrokerConnection.status.in_(_usable),
    ).exists()
    _hint_exists = _authz_evidence(UserSession.broker_connection_id)
    _user_conn_ids = _sa_select(BrokerConnection.id).where(
        BrokerConnection.user_id == UserSession.user_id,
        BrokerConnection.status.in_(_usable),
    )
    _user_exists = _sa_select(_sa_literal(1)).where(
        BrokerAuthorization.connection_id.in_(_user_conn_ids),
        BrokerAuthorization.status == "active",
        BrokerAuthorization.access_token_encrypted.isnot(None),
        _sa_or(
            BrokerAuthorization.access_token_expires_at.is_(None),
            # Naive column (app.identity): bound with the naive form
            # of the same captured instant, as for BrokerToken above.
            _expiry_after(BrokerAuthorization.access_token_expires_at),
        ),
    ).exists()
    # Round 9.2 (Finding B): an intent is pending when its valid
    # epoch is NULL (missing/malformed/non-string/empty) OR when no
    # completion carries the SAME valid epoch. Valid epochs are
    # never NULL, so invalid == invalid can never match.
    _completion = _sa_aliased(SecurityEvent)
    _intent_epoch = _valid_epoch_expr(_dialect, SecurityEvent.metadata_json)  # type: ignore[assignment]
    _intent_epoch_sql = str(_intent_epoch.compile(compile_kwargs={"literal_binds": False}))
    _pending_exists = _sa_select(_sa_literal(1)).where(
        SecurityEvent.event_type == _CLEAR_INTENT_EVENT,
        _sa_or(
            _sa_literal_text("(%s) IS NULL" % _intent_epoch),
            ~_sa_select(_sa_literal(1)).where(
                _completion.event_type == _CLEAR_COMPLETED_EVENT,
                _sa_literal_text(
                    "(%s) = (%s)"
                    % (
                        _valid_epoch_expr(_dialect, _completion.metadata_json),
                        _intent_epoch_sql,
                    )
                ),
            ).exists(),
        ),
    ).exists()

    _stmt = (
        _sa_select(
            UserSession.user_id,
            UserSession.broker_connection_id,
            UserSession.revoked_at,
            UserSession.expires_at,
            _legacy_exists.label("legacy_ok"),
            _hint_conn_ok.label("hint_conn_ok"),
            _hint_exists.label("hint_authz_ok"),
            _user_exists.label("user_authz_ok"),
            _pending_exists.label("pending_clear"),
        )
        .select_from(UserSession)
        .where(UserSession.session_hash == session_hash)
    )
    with _bind.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as _conn:
        _row = _conn.execute(_stmt).first()
    if _row is None:
        return False  # No durable session evidence: refuse.
    (
        _user_id,
        _hint_id,
        _revoked_at,
        _expires_at,
        _legacy_ok,
        _hint_conn_ok,
        _hint_authz_ok,
        _user_authz_ok,
        _pending_clear,
    ) = _row
    if _pending_clear:
        return False
    _exp_cmp = (
        _now_naive
        if getattr(_expires_at, "tzinfo", None) is None
        else _now_aware
    )
    if _revoked_at is not None or (_expires_at is not None and _expires_at <= _exp_cmp):
        return False
    if _legacy_ok:
        return True
    if _hint_id is not None:
        return bool(_hint_conn_ok and _hint_authz_ok)
    return bool(_user_authz_ok)

def prepare_broker_session(token: str, *, expires_at=None) -> str:
    """Generate (but do not cache) the broker session id for a callback.

    The id is reserved so the callback can persist the UserSession and
    BrokerToken rows inside its own transaction before anything is
    visible in the in-memory cache.

    Round 7 adds a STORE TICKET: the session generation is snapshotted
    here, before the caller's database transaction. ``cache_broker_session``
    publishes only while that snapshot is unchanged, so a store whose
    transaction overlapped an invalidation never puts a value into memory
    that the invalidation may have removed from durable storage.
    """
    session_id = secrets.token_urlsafe(32)
    with _sessions_lock:
        state = _state_locked(session_id)
        state.generation += 1
        state.store_generation = state.generation
        # Round 8: snapshot the global clear-all generation with the
        # ticket, so a clear-all that commits while the caller's
        # transaction is in flight is detectable at publish time (and
        # the durable anchor in lock_broker_authorization_anchor
        # refuses the commit itself — this is the local fast path).
        state.store_global_generation = _global_generation
        _prepare_tickets[session_id] = (_global_generation, time.time())
        # Bound the registry: drop tickets older than the OAuth TTL
        # window (states expire in _STATE_TTL_SECONDS anyway).
        _cutoff = time.time() - _STATE_TTL_SECONDS - 60
        for _sid in [s for s, (_g, _t) in _prepare_tickets.items() if _t < _cutoff]:
            _prepare_tickets.pop(_sid, None)
    return session_id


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

    session_hash = hash_session_id(session_id)
    # Round-7 CAS guard: never write a token into a session row that a
    # clear already emptied. Re-creating the credential there would make a
    # revoked session usable again. The read runs inside the caller's
    # transaction, immediately before the INSERT, so a clear that committed
    # before this point is visible and wins. A cleared session must start a
    # NEW session id (a new OAuth flow), which is the intended behaviour.
    existing = (
        db.query(BrokerToken.broker_token_encrypted)
        .filter(BrokerToken.session_hash == session_hash)
        .first()
    )
    if existing is not None and existing[0] is None:
        raise SessionTokenCleared(
            "refusing to repopulate a cleared session token row"
        )

    bt = BrokerToken(
        connection_id=connection_id or "none",
        session_hash=session_hash,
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

    Round-7 CAS: the write is ONE conditional UPDATE that only fires while
    the row still holds an access token and has no refresh token yet. A row
    that a clear NULLed (or that a clear nulls concurrently) has no access
    token, so the UPDATE matches nothing and the cleared credential is
    never refilled. The check and the write are the same statement, so a
    clear cannot slip in between them.
    """
    from datetime import datetime, timedelta, timezone

    from app.crypto import encrypt
    from app.identity import BrokerToken, hash_session_id

    updated = (
        db.query(BrokerToken)
        .filter(
            BrokerToken.session_hash == hash_session_id(session_id),
            BrokerToken.broker_token_encrypted.isnot(None),
            BrokerToken.broker_refresh_token_encrypted.is_(None),
        )
        .update(
            {
                "broker_refresh_token_encrypted": (
                    encrypted_refresh_token
                    if encrypted_refresh_token is not None
                    else encrypt(refresh_token)
                ),
                "broker_refresh_token_expires_at": (
                    datetime.now(timezone.utc) + timedelta(days=15)
                ),
            },
            synchronize_session=False,
        )
    )
    if not updated:
        # No live row to attach to: the session was cleared, or the row is
        # not written yet (:func:`persist_broker_token_row` order). Never create
        # refresh material for a session that has no access token.
        return
    db.flush()


def cache_broker_session(session_id: str, token: str) -> bool:
    """Populate the in-memory cache AFTER the caller's transaction commits.

    Returns True when the entry was published, False when it was refused.
    A refusal is deliberate and fail-closed: the store ticket taken by
    :func:`prepare_broker_session` is unchanged only when no invalidation
    and no other store touched this session while the caller's database
    transaction ran. If it changed, or a clear/clear-all is in progress, or
    the global fail-closed state is active, the token is NOT cached; memory
    stays empty and the next lookup resolves whatever is durable. A cache
    entry therefore never claims a value that a clear may have removed.
    """
    with _sessions_lock:
        state = _state_locked(session_id)
        if _clear_all_failed or _clear_all_active:
            return False
        if state.clears or state.revoked:
            return False
        # A fresh (generation 0) state means the ticket that a caller's
        # ``prepare_broker_session`` took was already reclaimed with the old
        # state object. Publishing then would skip the ticket check (no ABA).
        if state.generation == 0 or state.generation != state.store_generation:
            return False
        # Round 8: the store ticket also snapshots the GLOBAL clear-all
        # generation (see prepare_broker_session). A clear-all that ran
        # while this callback's transaction was in flight bumps it, so
        # the ticket is stale even though this session's own generation
        # is untouched — publishing would claim a value the clear-all
        # may already have revoked durably.
        if state.store_global_generation != _global_generation:
            return False
        state.generation += 1
        state.store_generation = state.generation
        state.store_global_generation = _global_generation
        _sessions[session_id] = {
            "access_token": token,
            "created_at": time.time(),
            "kind": "broker",
        }
    logger.info(
        "Session created",
        extra={"event": "auth.session.created", "session_prefix": session_id[:8]},
    )
    return True


def get_token(session_id: str | None) -> str | None:
    """Return the broker access token for the given session.

    Fast path: in-memory cache.  Slow path: DB fallback + decrypt + cache
    publish. The DB load and decryption run OUTSIDE every lock, so
    unrelated sessions are never serialized behind one slow load.
    Correctness comes from the round-6 invalidation state: the load
    registers with the session's `_SessionState` (taking a reference),
    snapshots its generation and the global generation, and may publish
    only if BOTH generations, the state identity and the
    `clearing`/`revoked`/clear-all flags are unchanged at the check. A
    clear sets `clearing` before its DB work and bumps the generation at
    both ends, so a load that started before OR during the clear can
    never republish the cleared row. The publish check under
    ``_sessions_lock`` is the linearization point.

    Returns None if:
    - session_id is None/empty
    - session_id is not found in memory or DB
    - session has expired
    """
    if not session_id:
        return None

    cached_access_token: str | None = None
    with _sessions_lock:
        entry = _sessions.get(session_id)
        if entry is not None:
            age = time.time() - entry["created_at"]
            if age <= _SESSION_TTL_SECONDS:
                # Round-7: a cache hit obeys the SAME invalidation policy as
                # a database reload. A failed clear-all (global fail closed),
                # any in-progress invalidation, or an unconfirmed clear for
                # this session must never be bypassed by an entry that a
                # later store repopulated after the failure.
                state_hint = _session_states.get(session_id)
                if _clear_all_failed or _clear_all_active:
                    return None
                if state_hint is not None and (state_hint.clears or state_hint.revoked):
                    return None
                # Round 9: only an EXPLICITLY platform-classified entry
                # may serve without durable broker validation. Unknown
                # entries (no kind) default to broker-protected.
                if entry.get("kind") == "platform":
                    return entry["access_token"]
                # Defer serving until durable revalidation below
                # (DB work must not run under `_sessions_lock`).
                cached_access_token = entry["access_token"]
            else:
                _sessions.pop(session_id, None)
                state = _session_states.get(session_id)
                if state is not None:
                    # Expiry is a completed invalidation for lifecycle purposes:
                    # reclaim the state now if nothing else holds it.
                    _maybe_reap_locked(session_id, state)
                logger.info(
                    "Session expired",
                    extra={"event": "auth.session.expired", "session_prefix": session_id[:8]},
                )
                return None

    if cached_access_token is not None:
        # Round 8 cache-hit durable revalidation: a second worker or a
        # restarted process must not serve a credential another process
        # revoked (or left unconfirmed-failed). A hit that validated
        # before the revocation commit linearizes before it; one starting
        # after must refuse — `_durable_state_allows_serving` enforces
        # exactly that using durable rows.
        if _durable_state_allows_serving(session_id):
            with _sessions_lock:
                state_hint = _session_states.get(session_id)
                if _clear_all_failed or _clear_all_active:
                    return None
                if state_hint is not None and (state_hint.clears or state_hint.revoked):
                    return None
                current = _sessions.get(session_id)
                if (
                    current is not None
                    and current["access_token"] == cached_access_token
                    and time.time() - current["created_at"] <= _SESSION_TTL_SECONDS
                ):
                    return cached_access_token
            return None
        # Durably revoked or unconfirmed clear: evict and refuse.
        with _sessions_lock:
            _sessions.pop(session_id, None)
        return None

    with _sessions_lock:
        # Fail closed: a clear-all that could not be confirmed, or a
        # session whose DB clear could not be confirmed, must never be
        # repopulated from the DB.
        if _clear_all_failed:
            return None
        existing_state = _session_states.get(session_id)
        if existing_state is not None and existing_state.revoked:
            return None
        state, generation, global_generation = _register_load_locked(session_id)

    try:
        try:
            token = _load_token_from_db(session_id)
        except Exception:
            return None
        if token is None:
            return None

        with _sessions_lock:
            if not _publish_allowed_locked(
                session_id, state, generation, global_generation
            ):
                # Cleared, cleared-all, stored-over, or fail-closed while
                # this load was in flight. Never resurrect the value.
                return None
            existing = _sessions.get(session_id)
            if existing is not None:
                if time.time() - existing["created_at"] <= _SESSION_TTL_SECONDS:
                    return existing["access_token"]
                _sessions.pop(session_id, None)
            _sessions[session_id] = {
                "access_token": token,
                "created_at": time.time(),
                "kind": "broker",
            }
            return token
    finally:
        with _sessions_lock:
            state.refs -= 1
            _maybe_reap_locked(session_id, state)


async def get_token_in_thread(session_id: str | None) -> str | None:
    """Async-safe token lookup (finding C / PR #190 round-2 finding A).

    The event loop must NEVER wait synchronously on ``_sessions_lock``.
    Round 6 keeps that lock's critical sections short (no DB work under
    it), but worker threads can still contend for it under load, so this
    wrapper deliberately does not block the loop on it. Two paths
    instead:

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

    Load-vs-clear protection (round-6): the load runs unlocked and
    publishes only if the round-6 invalidation state allows it (see
    :func:`get_token`). ``clear_token`` sets its in-progress marker and
    bumps the generation under short lock windows, so a cleared token
    can never be republished — including by a lookup that starts after
    the generation bump but before the DB commit. Synchronous callers
    keep using
    :func:`get_token`.
    """
    import asyncio

    if not session_id:
        return None
    if _sessions_lock.acquire(blocking=False):
        try:
            entry = _sessions.get(session_id)
            if entry is not None and time.time() - entry["created_at"] <= _SESSION_TTL_SECONDS:
                # Round-7: the async fast path must enforce the same
                # invalidation policy as get_token. Otherwise a store that
                # lands after a failed clear-all makes a cached credential
                # reachable from async callers only.
                state = _session_states.get(session_id)
                blocked = _clear_all_failed or _clear_all_active
                if state is not None and (state.clears or state.revoked):
                    blocked = True
                if not blocked:
                    # Round 9: the async fast path serves ONLY an
                    # explicitly platform-classified entry directly.
                    # Every broker/unknown hit falls through to the
                    # worker path, which runs the same durable
                    # revalidation as get_token. No TTL shortcut.
                    if entry.get("kind") == "platform":
                        return entry["access_token"]
                    entry = None
                else:
                    entry = None
            if entry is not None:
                # Expired: drop it here (same semantics as get_token's
                # fast path) so the worker path does not re-decide.
                _sessions.pop(session_id, None)
        finally:
            _sessions_lock.release()
    return await asyncio.to_thread(get_token, session_id)


def _begin_session_clear_locked(session_id: str) -> tuple[_SessionState, int, int]:
    """Raise this session's clear barrier. Caller holds ``_sessions_lock``.

    Returns the state, this operation's clear sequence number, and the
    number of unconfirmed failures recorded before it started (used to
    decide whether a success is allowed to clear the fail-closed marker).
    """
    _sessions.pop(session_id, None)
    state = _state_locked(session_id)
    state.clear_seq += 1
    my_seq = state.clear_seq
    start_failure_seq = state.failure_seq
    state.generation += 1
    state.clears += 1
    state.refs += 1
    return state, my_seq, start_failure_seq


def _finish_session_clear_locked(
    session_id: str,
    state: _SessionState,
    my_seq: int,
    start_failure_seq: int,
    ok: bool,
) -> None:
    """Lower THIS operation's barrier only. Caller holds the lock.

    ``state.clears`` is decremented, never zeroed, so an operation that
    finishes first cannot release a barrier another clear still holds. On
    failure the operation records its own sequence as the newest
    unconfirmed failure and fails closed; on success it clears the marker
    only if it observed no newer failure and no other clear is still
    outstanding.
    """
    state.clears = max(0, state.clears - 1)
    state.generation += 1
    if not ok:
        state.failure_seq = my_seq
        state.revoked = True
    elif start_failure_seq == state.failure_seq and state.clears == 0:
        state.revoked = False


def clear_token(session_id: str | None = None) -> None:
    """Clear a specific session's token, or all tokens if session_id is None.

    Clears the memory cache and revokes durable credential material, and
    never waits for an in-flight load of the same session: invalidation is
    expressed through state, not through blocking. Sequence for one
    session — remove the cache entry, bump the generation and RAISE the
    clear counter under the short lock; run the DB clear outside every
    lock; then LOWER the counter, bump the generation again and record the
    fail-closed result if the DB clear was not confirmed. A load that
    started before the clear sees a changed generation; a load that started
    during the clear sees a non-zero counter (and a changed generation once
    the last clear ends); a load that starts after a confirmed clear reads
    a cleared row. All three paths are refused or empty, so a cleared token
    can never be republished.

    Overlapping clears: the counter is per operation, so the first clear to
    finish cannot reopen the publish path while another clear still writes
    (round-7 fix; round 6 used one shared boolean). A success never hides a
    failure it did not observe.

    Clear-all (``session_id is None``) additionally revokes the
    AUTHORITATIVE connection-owned ``BrokerAuthorization`` rows as well as
    the legacy session-scoped ``BrokerToken`` rows, in ONE transaction (see
    :func:`_clear_all_tokens_in_db`). A single-session clear does NOT touch
    connection authorizations: a browser logout must not disconnect the
    user's broker (that separation is deliberate and tested).

    Fail-closed: when a DB clear cannot be confirmed the session is marked
    ``revoked`` (clear-all: ``_clear_all_failed``), and its lookups return
    None — including cache hits — instead of reloading the value the clear
    was supposed to destroy. A later confirmed clear, or a new store for
    that session, clears the session marker; only a confirmed clear-all
    clears the global marker.
    """
    global _global_generation, _clear_all_clearing, _clear_all_failed
    global _clear_all_active, _clear_all_clear_seq, _clear_all_failure_seq
    if session_id is None:
        # Clear-all is a global invalidation. Overlapping clear-alls take
        # turns (`_clear_all_ops_lock`, never `_sessions_lock`), so the
        # barrier is continuous and "the last confirmed clear wins" is
        # decidable. Sequence:
        #
        #   1. Under the short lock: drop every cache entry, bump the
        #      global generation and raise the global barrier count.
        #   2. Outside every lock: the bulk DB transaction. No lock is held,
        #      so a slow DB never blocks unrelated work beyond the intended
        #      global barrier.
        #   3. Under the short lock: lower the barrier count, bump the
        #      global generation again, record the fail-closed result and
        #      reclaim inactive session states.
        with _clear_all_ops_lock:
            with _sessions_lock:
                count = len(_sessions)
                _sessions.clear()
                _global_generation += 1
                _clear_all_active += 1
                _clear_all_clear_seq += 1
                my_seq = _clear_all_clear_seq
                start_failure_seq = _clear_all_failure_seq
                _clear_all_clearing = True
            ok = True
            intent_committed = False
            try:
                # Round 9 two-phase protocol: phase 1 commits the
                # durable intent FIRST; phase 2 revokes and completes.
                # Round 9.1 (Finding C): one explicit outcome carries
                # whether phase one committed -- a phase-2 failure can
                # never be mistaken for "no intent", so no duplicate
                # fallback intent is written for the same operation.
                _outcome = _clear_all_tokens_in_db()
                if isinstance(_outcome, ClearAllOutcome):
                    ok = _outcome.ok
                    intent_committed = _outcome.intent_committed
                else:
                    # Compatibility shim for test doubles that still
                    # return the old Boolean contract. Only an explicit
                    # True claims a confirmed clear-all; None (or any
                    # other value) is NOT success (fail closed).
                    ok = _outcome is True
                    intent_committed = False
            except Exception as exc:
                ok = False
                intent_committed = bool(
                    getattr(exc, "_r9_intent_committed", False)
                )
            if not ok and not intent_committed:
                # Defense in depth (round-8 semantics preserved): only
                # when the two-phase path failed BEFORE a durable
                # phase-1 intent was committed, record one unmatched
                # intent so other workers and restarts stay fail-closed.
                # When phase 1 already committed, the pending epoch is
                # already durable and a second write would be a
                # duplicate. A failed write claims nothing.
                try:
                    _record_unconfirmed_clear_all()
                except Exception:
                    pass
            with _sessions_lock:
                _clear_all_active = max(0, _clear_all_active - 1)
                _clear_all_clearing = _clear_all_active > 0
                _global_generation += 1
                if not ok:
                    _clear_all_failure_seq = my_seq
                    _clear_all_failed = True
                elif (
                    start_failure_seq == _clear_all_failure_seq
                    and _clear_all_active == 0
                ):
                    _clear_all_failed = False
                for sid, state in list(_session_states.items()):
                    _maybe_reap_locked(sid, state)
        if not ok:
            logger.warning(
                "Failed to clear all tokens in DB (fail-closed: lookups refuse to serve until a retry succeeds)",
                extra={"event": "auth.token.clear_all_db_failed"},
            )
        logger.info(
            "All sessions cleared",
            extra={"event": "auth.sessions.cleared_all", "count": count},
        )
        return

    # Single-session invalidation (see the docstring for the sequence).
    with _sessions_lock:
        state, my_seq, start_failure_seq = _begin_session_clear_locked(session_id)
    ok = True
    try:
        try:
            ok = _clear_token_in_db(session_id) is not False
        except Exception:
            ok = False
        if not ok:
            # Round 8: single-session failures are process-local by design
            # (a browser logout must not fail-close other workers); the
            # durable credential rows themselves are what other workers
            # revalidate against on their next cache hit.
            pass
        with _sessions_lock:
            _finish_session_clear_locked(
                session_id, state, my_seq, start_failure_seq, ok
            )
    finally:
        with _sessions_lock:
            state.refs -= 1
            if state.clears == 0 and ok:
                _maybe_reap_locked(session_id, state)
    if not ok:
        logger.warning(
            "Failed to clear token in DB (fail-closed: this session's lookups refuse to serve until a retry succeeds)",
            extra={"event": "auth.token.clear_db_failed", "session_prefix": session_id[:8]},
        )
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
    with _sessions_lock:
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

    # Round 9: bind the CURRENT durable clear epoch at initiation.
    # The value comes from the database, never from the browser. If
    # it cannot be read, state creation fails closed (raises) instead
    # of minting consent that a later commit could not check.
    initiation_epoch = _read_current_durable_epoch()

    # Always produce signed state with session binding
    payload = json.dumps(
        {"sid": session_id or "", "brk": broker.upper(), "popup": bool(popup), "ts": int(now), "epoch": initiation_epoch},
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
        # Round 9: a state without the initiation-epoch binding is
        # rejected (fail closed). This also retires every in-flight
        # pre-round-9 state: its consent predates this protocol.
        if "epoch" not in payload or not isinstance(payload.get("epoch"), str):
            return None
        with _pending_states_lock:
            created_at = _pending_states.pop(state, None)
        if created_at is None:
            return None  # Already consumed or not from us
        return {
            "session_id": payload.get("sid", ""),
            "broker": payload.get("brk", "UPSTOX"),
            "popup": bool(payload.get("popup", False)),
            "epoch": payload.get("epoch", ""),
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


def _table_missing(db, table_name: str) -> bool:
    """True only when ``table_name`` provably does not exist.

    Separates "the clear ran and failed" (fail closed) from "there is no
    such table, so there is nothing to clear" (for example a unit-test or
    pre-migration process). Any inability to answer is treated as "the
    table exists", which keeps the failure path fail-closed.

    Round 9: ``inspect(bind)`` must NOT be used here. On the
    conftest StaticPool the engine shares ONE connection with
    caller-managed sessions; reflection opens/closes it and rolls back
    flushed caller rows (proven in round 8). This probe issues a
    read-only core SELECT on the session's own connection instead
    (sqlite_master / information_schema.tables), which never commits,
    rolls back, or closes anything.
    """
    from sqlalchemy import text as _sa_text

    try:
        bind = db.get_bind()
        dialect = getattr(bind.dialect, "name", "") if bind is not None else ""
        if dialect == "sqlite":
            row = db.execute(
                _sa_text(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"
                ),
                {"t": table_name},
            ).first()
            return row is None
        if dialect == "postgresql":
            row = db.execute(
                _sa_text(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_name=:t AND table_schema=current_schema()"
                ),
                {"t": table_name},
            ).first()
            return row is None
        from sqlalchemy import inspect as _sa_inspect

        return not _sa_inspect(db.get_bind()).has_table(table_name)
    except Exception:
        return False


def _tokens_table_missing(db) -> bool:
    """True only when ``broker_tokens`` provably does not exist."""
    return _table_missing(db, "broker_tokens")


def _clear_token_in_db(session_id: str) -> bool:
    """Clear this session's LEGACY ``BrokerToken`` credential material.

    NULLs the access and refresh ciphertext (and their expiry metadata) on
    the session's row. The authoritative connection-owned
    ``BrokerAuthorization`` is deliberately untouched: a browser session
    ending, or a broker rejecting this session's copy, must not disconnect
    the user's broker connection for their other sessions.

    Returns True only when the DB confirmed the clear, False when it did
    not (the driver raised, or the commit failed). Callers MUST treat
    False as an unconfirmed revocation and fail closed — the old value
    may still be readable, so a later lookup must not repopulate it.
    """
    from app.db import SessionLocal
    from app.identity import BrokerToken, hash_session_id

    session_hash = hash_session_id(session_id)
    db = SessionLocal()
    try:
        bt = db.query(BrokerToken).filter(BrokerToken.session_hash == session_hash).first()
        if bt is not None:
            bt.broker_token_encrypted = None
            bt.broker_token_expires_at = None
            bt.broker_refresh_token_encrypted = None
            bt.broker_refresh_token_expires_at = None
        db.commit()
        return True
    except Exception:
        db.rollback()
        # Nothing stored can exist if the table does not exist.
        return _tokens_table_missing(db)
    finally:
        db.close()


def reconcile_durable_clear_state() -> None:
    """Startup: adopt durable fail-closed state after a restart.

    If any durable clear intent has no matching completion epoch,
    this process starts fail-closed (``_clear_all_failed``) exactly
    as if the clear had just failed here — a restart must never turn
    an unconfirmed clear into a fail-open. DB errors also fail closed.
    """
    global _clear_all_failed
    try:
        from app.db import SessionLocal

        db = SessionLocal()
        try:
            unconfirmed = _has_durable_unconfirmed_clear(db)
        finally:
            db.close()
    except Exception:
        unconfirmed = True
    with _sessions_lock:
        if unconfirmed:
            _clear_all_failed = True


def _clear_intent_phase1() -> str | None:
    """Phase 1: durably commit ONE clear intent (own transaction).

    Takes the stable lock, inserts a ``broker_clear_all_intent`` event
    with a fresh random epoch, commits. From that commit the intent is
    durable: every worker refuses broker serving and callback commits
    until phase 2 completes this epoch. Raises on any failure — the
    caller must then report failure and claim NO success (round-9
    Test V); an intent that could not be committed is never claimed
    durable. Returns the intent epoch, or None when the
    security_events table does not exist (pre-migration): no durable
    intent can be recorded then, so no durability is claimed.
    """
    from uuid import uuid4 as _uuid4

    from app.db import SessionLocal
    from app.identity import SecurityEvent

    epoch = secrets.token_urlsafe(24)
    db = SessionLocal()
    try:
        if _table_missing(db, "security_events"):
            # Pre-migration / bare processes have nowhere to record an
            # intent (round-8 parity). Phase 2 still revokes any
            # credential rows that exist; no durable claim is made.
            return None
        _acquire_revocation_lock(db)
        db.add(
            SecurityEvent(
                id=str(_uuid4()),
                user_id=None,
                event_type=_CLEAR_INTENT_EVENT,
                metadata_json={_EPOCH_METADATA_KEY: epoch},
            )
        )
        db.commit()
        return epoch
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _clear_all_phase2() -> bool:
    """Phase 2: revoke both stores and complete every pending intent.

    One transaction under the stable lock (taken FIRST): bulk-revoke
    ``BrokerAuthorization`` and ``BrokerToken``, then insert one
    ``broker_clear_all_completed`` event per still-uncompleted intent
    epoch read under the lock (exact epoch matching). Commit confirms
    the revocation; success is reported only when no INVALID-epoch
    intent remains (round 9.3 -- such an intent can never complete,
    stays pending forever, and phase 2 returns False after still
    committing the revocation). Any failure rolls back PHASE 2 ONLY;
    the phase-1 intents
    remain durable. Returns True only when the commit was confirmed;
    False when both credential tables provably do not exist.
    """
    from datetime import datetime, timezone
    from uuid import uuid4 as _uuid4

    from app.db import SessionLocal
    from app.identity import BrokerAuthorization, BrokerToken, SecurityEvent

    db = SessionLocal()
    try:
        _acquire_revocation_lock(db)
        pending = _pending_clear_epochs(db)
        # Round 9.3: an intent with an invalid epoch can never be
        # completed by exact matching, and append-only history is
        # never rewritten. Phase 2 still revokes every credential
        # in this transaction, but it must NOT report success
        # while such an intent remains: the commit below lands the
        # revocation, then this returns False so callers stay
        # fail-closed. The malformed row stays forever; recovery
        # needs a future authorized append-only recovery protocol,
        # not deletion or update of the original event (Round 9.4).
        _invalid_intent_pending = False
        if not _table_missing(db, "security_events"):
            _invalid_intent_pending = any(
                event_type == _CLEAR_INTENT_EVENT and epoch is None
                for event_type, epoch in _raw_clear_rows(db)
            )
        db.query(BrokerAuthorization).update(
            {
                "access_token_encrypted": None,
                "access_token_expires_at": None,
                "refresh_token_encrypted": None,
                "refresh_token_expires_at": None,
                "status": "revoked",
                "updated_at": datetime.now(timezone.utc),
            },
            synchronize_session=False,
        )
        db.query(BrokerToken).update(
            {
                "broker_token_encrypted": None,
                "broker_token_expires_at": None,
                "broker_refresh_token_encrypted": None,
                "broker_refresh_token_expires_at": None,
            },
            synchronize_session=False,
        )
        if _table_missing(db, "security_events"):
            pending = []
        for intent_epoch in pending:
            db.add(
                SecurityEvent(
                    id=str(_uuid4()),
                    user_id=None,
                    event_type=_CLEAR_COMPLETED_EVENT,
                    metadata_json={_EPOCH_METADATA_KEY: intent_epoch},
                )
            )
        db.commit()
        # Revocation committed; success is claimed only when no
        # invalid intent remains unresolved (round 9.3).
        return not _invalid_intent_pending
    except Exception:
        db.rollback()
        # Nothing stored can exist if neither table exists.
        return _table_missing(db, "broker_tokens") and _table_missing(
            db, "broker_authorizations"
        )
    finally:
        db.close()


def _clear_all_tokens_in_db() -> ClearAllOutcome:
    """Two-phase clear-all (round 9). Kept as the single entry point.

    Phase 1 commits the durable intent; phase 2 revokes and completes.
    Returns a :class:`ClearAllOutcome` -- never a bare Boolean:

    * phase-1 failure: ``intent_committed=False``, ``intent_epoch=None``,
      ``phase2_committed=False``. No durable intent exists; the caller
      sets the local fail-closed state and its best-effort fallback
      marker (if any) is never reported as durable unless it commits.
    * phase-1 success, phase-2 success: both True, exact epoch set.
    * phase-1 success, phase-2 failure (returns False or raises):
      ``intent_committed=True`` with the exact epoch, so the caller
      must NOT write a duplicate fallback intent; the committed intent
      stays pending and fail-closed across workers/restarts until a
      successful retry completes that exact epoch.

    When phase 1 committed but phase 2 raised, the exception is also
    annotated with ``_r9_intent_committed=True`` (and ``_r9_intent_epoch``)
    before it propagates, for callers that only see exceptions.
    """
    try:
        intent_epoch = _clear_intent_phase1()
    except Exception:
        # No durable intent was accepted: report failure honestly and
        # claim no durability (round-9 protocol: an unrecorded attempt
        # is not a durable marker). ``clear_token`` converts !ok to
        # the local fail-closed state and may write the legacy
        # best-effort marker; nothing here claims success.
        return ClearAllOutcome(
            intent_committed=False, intent_epoch=None, phase2_committed=False
        )
    _committed = intent_epoch is not None
    try:
        _phase2 = _clear_all_phase2()
    except Exception as exc:
        exc._r9_intent_committed = _committed  # type: ignore[attr-defined]
        exc._r9_intent_epoch = intent_epoch  # type: ignore[attr-defined]
        raise
    return ClearAllOutcome(
        intent_committed=_committed,
        intent_epoch=intent_epoch,
        phase2_committed=_phase2 is True,
    )

def _record_unconfirmed_clear_all() -> bool:
    """Legacy failed-clear marker writer (kept for compatibility).

    Round 9 replaces its role with phase 1 (the intent is committed
    BEFORE any destructive work, so it survives phase-2 failure by
    construction). This helper remains only so older tests/imports
    keep working; it inserts one unmatched intent in its own
    transaction and returns False when even that could not be written.
    """
    try:
        _clear_intent_phase1()
        return True
    except Exception:
        return False
