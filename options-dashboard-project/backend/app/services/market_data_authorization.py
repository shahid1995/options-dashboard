"""Canonical read-only market-data credential resolution.

One authoritative path for every market-data consumer (the option-chain
router, the WebSocket live feed, and background GEX capture — which
already resolves through the same underlying ``identity.get_analytics_token``
semantics):

    StrikeNova platform session   (proves WHO the user is)
        → resolve_market_data_token(user_id, broker)
              1. the user's stored Upstox Analytics Token — the preferred
                 read-only market-data credential (encrypted at rest,
                 decrypted server-side only, requires an explicitly
                 authorized connection: ``connected`` + ``data_status
                 == "active"``);
              2. fallback: the user's default connected connection's
                 active OAuth BrokerAuthorization — used only where the
                 architecture intentionally supports OAuth as a
                 market-data source;
        → credential handed to the broker adapter (server-side only)

Security properties:
- Token material is decrypted ONLY in-process; never logged, never
  serialized into API responses or diagnostics.
- A platform session identifier is NEVER returned as a broker
  credential (the caller-side ``is_platform_session_token`` defense
  remains in place).
- Ownership is enforced by ``user_id`` at every query — one user can
  never resolve another user's credential.
- An explicitly pinned ``connection_id`` resolves ONLY that connection:
  no silent cross-connection fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.identity import BrokerAuthorization, BrokerConnection, get_analytics_token
from app.services.broker_authorization import (
    ACTIVE_STATUSES,
    _aware,
    _utcnow,
    resolve_broker_authorization,
    resolve_default_broker_authorization,
)

ANALYTICS_SOURCE = "analytics_token"
OAUTH_SOURCE = "broker_oauth"
# Pre-architecture compatibility source: an in-memory session created by the
# legacy OAuth flow that carries a cached broker token and has no durable
# platform-session row. Kept so existing clients keep working; new logins
# always resolve through the durable platform-session path above.
LEGACY_SESSION_SOURCE = "legacy_session_token"


@dataclass(frozen=True)
class MarketDataCredential:
    """A resolved read-only market-data credential (server-side only).

    ``token`` is the secret material itself — it must never be logged or
    returned by any API endpoint. ``source`` records the credential's
    provenance so callers can distinguish Analytics-Token authorization
    from OAuth fallback (and from legacy compatibility sessions).
    """

    token: str
    source: str
    connection_id: str | None
    broker: str


def _analytics_connection_id(
    db: Session, user_id: str, broker: str
) -> str | None:
    """Pick which connection to consult for the Analytics Token.

    Selection only — ``identity.get_analytics_token`` remains the single
    authority for validity and decryption. Mirrors its default-first,
    oldest-first fallback ordering exactly (``created_at.asc()``), so the
    chosen connection is the one ``get_analytics_token`` itself would use.
    """
    row = (
        db.query(BrokerConnection.id)
        .filter(
            BrokerConnection.user_id == user_id,
            BrokerConnection.broker == broker,
            BrokerConnection.status == "connected",
            BrokerConnection.data_status == "active",
            BrokerConnection.broker_analytics_token_encrypted.isnot(None),
        )
        .order_by(
            BrokerConnection.is_default.desc(),
            BrokerConnection.created_at.asc(),
        )
        .first()
    )
    return row[0] if row else None


def resolve_market_data_token(
    db: Session,
    user_id: str,
    broker: str = "UPSTOX",
    *,
    connection_id: str | None = None,
    now: datetime | None = None,
) -> MarketDataCredential | None:
    """Resolve the user's read-only market-data credential for *broker*.

    1. Analytics Token (preferred): resolves the user's OWN authorized
       connection via ``identity.get_analytics_token`` — the single
       existing Analytics-Token authority shared with background GEX
       capture. Requires ``status == "connected"`` and
       ``data_status == "active"``.
    2. OAuth fallback: the user's default connected connection's active
       ``BrokerAuthorization`` (same ownership path as background GEX
       fallback — no session coupling).
    3. ``None`` when neither is available (the caller turns this into a
       structured "not connected" error).

    When ``connection_id`` is provided, ONLY that user-owned connection
    is consulted (Analytics Token first, then its active OAuth
    authorization) — never another connection.
    """
    from app.crypto import decrypt
    from app.services.broker_authorization import (
        resolve_broker_authorization,
        resolve_default_broker_authorization,
    )

    broker_upper = (broker or "").upper()

    def _analytics(conn_id: str | None) -> MarketDataCredential | None:
        if conn_id is None:
            return None
        token = get_analytics_token(db, user_id, broker_upper, connection_id=conn_id)
        if not token:
            return None
        return MarketDataCredential(
            token=token,
            source=ANALYTICS_SOURCE,
            connection_id=conn_id,
            broker=broker_upper,
        )

    # --- 1. Analytics Token (preferred read-only market-data credential) ---
    if connection_id is not None:
        credential = _analytics(connection_id)
    else:
        credential = _analytics(_analytics_connection_id(db, user_id, broker_upper))
    if credential is not None:
        return credential

    # --- 2. OAuth fallback (intentionally supported market-data source) ---
    if connection_id is not None:
        conn, authz = resolve_broker_authorization(db, user_id, broker_upper, now=now)
        if conn is not None and conn.id != connection_id:
            return None
    else:
        conn, authz = resolve_default_broker_authorization(db, user_id, now=now)
    if (
        conn is not None
        and authz is not None
        and authz.access_token_encrypted
        and conn.broker == broker_upper
    ):
        return MarketDataCredential(
            token=decrypt(authz.access_token_encrypted),
            source=OAUTH_SOURCE,
            connection_id=conn.id,
            broker=conn.broker,
        )

    return None


async def resolve_market_data_token_async(
    db: Session,
    user_id: str,
    broker: str = "UPSTOX",
    *,
    connection_id: str | None = None,
    now: datetime | None = None,
) -> MarketDataCredential | None:
    """Async-safe :func:`resolve_market_data_token` (finding C / round 2 B).

    Transaction ownership (round-2 finding B): **this helper never
    commits or rolls back the caller's session.** The caller's
    ``db`` may be a FastAPI dependency session holding unrelated
    pending writes; committing it here would silently commit work
    credential resolution does not own and pre-empt the caller's own
    commit/rollback decision. The earlier implementation did
    exactly that (``_end_pending_transaction_before_await``); it is
    removed.

    Extraction uses plain Core SELECTs on the caller's own
    session/connection/thread and completes before the await; only
    the selected ciphertext (a plain string) crosses into
    ``decrypt_in_thread``. Why not a dedicated second session, and
    why not a SAVEPOINT (both tried and measured)?

    * Dedicated session (``Session(bind=db.get_bind())``): draws a
      second pooled connection. With a single-connection pool
      (SQLite StaticPool, used throughout the test suite) the
      "second" session shares the caller's connection, and its
      ``close()`` returns that connection to the pool, rolling
      back the caller's uncommitted transaction — pending caller
      rows vanish (measured: 101 paper-suite failures).
    * SAVEPOINT on the caller's session: ``begin_nested()`` +
      rollback leaves the SQLite connection in a state where its
      next write fails with "database is locked" once an
      independent writer has committed in between (rollback of a
      savepoint that opened the transaction does not restore a
      clean deferred state) — measured against the alert path.
    * ORM queries on the caller's session: autoflush writes any
      pending caller objects into the transaction (taking a DB
      write lock) and populates the identity map — leaks the
      extraction into caller state.

    Genuinely Core-only selects (``Model.__table__.c`` columns, not
    mapped attributes) avoid all three failure modes and one more
    measured defect: ORM-enabled selects of mapped attributes
    autoflush pending ORM changes when the caller's Session has
    ``autoflush=True`` (verified against SQLAlchemy 2.0.43; the
    standard ``SessionLocal`` uses ``autoflush=False``, but this
    service accepts any caller Session). A ``no_autoflush`` block
    alone would also suppress that flush; both together make the
    contract structural rather than configured by the caller.
    Core selects never autoflush, never take a write lock, leave
    the caller's session and transaction exactly as found, and
    draw no second connection. Selection mirrors the synchronous
    helpers exactly (analytics first via the same filters/ordering;
    OAuth via the same connection pick + latest active
    authorization + expiry check, minus the ``last_used_at``
    stamp/expire mutations the sync resolver performs). No
    caller-owned session, connection, transaction, or ORM object
    crosses into a worker thread. The caller's own transaction
    remains open across the await exactly as it would for any
    other awaited work in the caller's handler — it is the
    caller's transaction to manage, and at every current call
    site resolution happens before the caller stages writes, so
    it is a read transaction at that point.

    Contract (explicit): reads see **persisted** state — committed
    rows plus the caller's own already-flushed (uncommitted)
    writes on the same connection. Pending (unflushed) ORM
    changes are NOT flushed as a side effect and are NOT visible
    to this resolver, even when they touch
    ``BrokerConnection``/``BrokerAuthorization``; the caller must
    flush (and only the caller commits or rolls back) work it
    wants this read to see. The synchronous resolver keeps its
    historical autoflush semantics; this async resolver does not
    promise autoflush-dependent visibility.
    """
    from app.crypto import decrypt_in_thread

    broker_upper = (broker or "").upper()
    effective_now = now or _utcnow()

    # --- Phase 1: read-only Core extraction on the caller's session ---
    # All SELECTs complete here, on the caller's thread, before any
    # await. Plain strings are all that leave this phase.
    # Genuinely Core-only: table columns via ``.c``, never mapped
    # attributes, inside an explicit no_autoflush boundary — an
    # autoflush=True caller Session must not have its pending ORM
    # work flushed (or write-locked) by credential resolution.
    conn_t = BrokerConnection.__table__
    authz_t = BrokerAuthorization.__table__
    source = None
    selected_conn_id = None
    selected_broker = broker_upper
    selected_cipher = None

    def _extract_analytics(conn_id: str | None) -> str | None:
        if conn_id is None:
            return None
        row = db.execute(
            select(conn_t.c.broker_analytics_token_encrypted).where(
                conn_t.c.id == conn_id,
                conn_t.c.user_id == user_id,
                conn_t.c.broker == broker_upper,
                conn_t.c.status == "connected",
                conn_t.c.data_status == "active",
                conn_t.c.broker_analytics_token_encrypted.isnot(None),
            )
        ).first()
        return row[0] if row is not None else None

    def _extract_oauth() -> tuple[str | None, str, str | None]:
        # (connection_id, broker, ciphertext) — mirrors
        # extract_broker_authorization_ciphertext /
        # extract_default_authorization_ciphertext selection.
        if connection_id is not None:
            conn_row = db.execute(
                select(
                    conn_t.c.id,
                    conn_t.c.broker,
                ).where(
                    conn_t.c.user_id == user_id,
                    conn_t.c.broker == broker_upper,
                    conn_t.c.status.in_(("connected", "pending")),
                ).order_by(
                    conn_t.c.is_default.desc(),
                    conn_t.c.created_at.desc(),
                ).limit(1)
            ).first()
        else:
            conn_row = db.execute(
                select(
                    conn_t.c.id,
                    conn_t.c.broker,
                ).where(
                    conn_t.c.user_id == user_id,
                    conn_t.c.status.in_(("connected", "pending")),
                ).order_by(
                    conn_t.c.is_default.desc(),
                    conn_t.c.connected_at.desc(),
                ).limit(1)
            ).first()
        if conn_row is None:
            return None, broker_upper, None
        conn_id, conn_broker = conn_row[0], conn_row[1]
        if connection_id is not None and conn_id != connection_id:
            return None, broker_upper, None
        authz_row = db.execute(
            select(
                authz_t.c.access_token_encrypted,
                authz_t.c.access_token_expires_at,
            ).where(
                authz_t.c.connection_id == conn_id,
                authz_t.c.status.in_(ACTIVE_STATUSES),
            ).order_by(authz_t.c.issued_at.desc()).limit(1)
        ).first()
        if authz_row is None:
            return conn_id, (conn_broker or broker_upper), None
        expiry = _aware(authz_row[1])
        if expiry is not None and expiry <= effective_now:
            return conn_id, (conn_broker or broker_upper), None
        return conn_id, (conn_broker or broker_upper), authz_row[0]

    def _analytics_conn_id() -> str | None:
        if connection_id is not None:
            return connection_id
        row = db.execute(
            select(conn_t.c.id).where(
                conn_t.c.user_id == user_id,
                conn_t.c.broker == broker_upper,
                conn_t.c.status == "connected",
                conn_t.c.data_status == "active",
                conn_t.c.broker_analytics_token_encrypted.isnot(None),
            ).order_by(
                conn_t.c.is_default.desc(),
                conn_t.c.created_at.asc(),
            ).limit(1)
        ).first()
        return row[0] if row is not None else None

    with db.no_autoflush:
        analytics_conn_id = _analytics_conn_id()
        analytics_cipher = _extract_analytics(analytics_conn_id)
        if analytics_cipher:
            source = ANALYTICS_SOURCE
            selected_conn_id = analytics_conn_id
            selected_cipher = analytics_cipher
        else:
            oauth_conn_id, oauth_broker, oauth_cipher = _extract_oauth()
            if oauth_cipher and oauth_broker == broker_upper:
                source = OAUTH_SOURCE
                selected_conn_id = oauth_conn_id
                selected_broker = oauth_broker
                selected_cipher = oauth_cipher

    if selected_cipher is None:
        return None

    # --- Phase 2: offloaded decryption only (plain string crosses threads) ---
    token = await decrypt_in_thread(selected_cipher)
    if not token:
        return None
    return MarketDataCredential(
        token=token,
        source=source,
        connection_id=selected_conn_id,
        broker=selected_broker,
    )
