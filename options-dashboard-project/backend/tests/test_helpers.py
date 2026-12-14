"""Shared test helpers for Phase 10.2A identity setup.

Every test that authenticates via the API must have matching ``users``
and ``user_sessions`` rows in the test database.  This module provides
the ``create_test_identity()`` helper used by affected test files.

Round 9 fixture contract: the token is a BROKER credential (every
caller treats it as one), so the helper writes the full durable
state a legacy-compatible broker session carries, on the caller's
own session/engine: User + BrokerConnection + a session-scoped
BrokerToken row with ciphertext + the UserSession row. (No
connection BrokerAuthorization: those survive single-session clears
by design, and helpers' callers exercise session resolution and
single-clear semantics; authorization-backed worlds are seeded by
the round-8/round-9 and broker-authorization suites.) The cache
entry is then a genuine production
warm entry (``kind="broker"`` via ``set_token(persist_to_db=False)``
— persistence already happened atomically above on the same
engine), never an unverifiable in-memory-only value. The durable
vision gate reads ``app.db.SessionLocal``'s bind, so callers must
keep that factory on the same engine (the auth/broker-authorization
fixtures already patch both names, as production has one).
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.crypto import encrypt as _encrypt
from app.identity import (
    BrokerConnection,
    BrokerToken,
    User,
    UserSession,
    create_session_record,
    hash_session_id,
)
from app.services import token_store


def create_test_identity(db, token: str = "tok-test") -> tuple[str, str]:
    """Create a User + UserSession + token_store entry for testing.

    Args:
        db: An active SQLAlchemy session for the test database.
        token: The broker token string to store in token_store.

    Returns:
        (session_id, user_id) — session_id for headers, user_id for assertions.
    """
    user_id = str(uuid4())
    conn_id = str(uuid4())
    session_id = token_store.set_token(token, persist_to_db=False)

    user = User(
        id=user_id,
        status="active",
        identity_source="upstox",
        broker_provider="UPSTOX",
        broker_user_id=f"test-{user_id[:8]}",
    )
    db.add(user)
    db.flush()

    now = datetime.now(timezone.utc)
    db.add(
        BrokerConnection(
            id=conn_id,
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id=f"UCC-TEST-{user_id[:6]}",
            status="connected",
            data_status="active",
            data_source="oauth",
            is_default=True,
            connected_at=now,
        )
    )
    # Legacy session-scoped row: the row a single-session clear removes.
    # (Connection authorizations are deliberately NOT created here: they
    # survive single-session clears by design, and these fixtures
    # exercise identity/session resolution and single-clear semantics.)
    db.add(
        BrokerToken(
            connection_id=conn_id,
            session_hash=hash_session_id(session_id),
            broker_token_encrypted=_encrypt(token),
            broker_token_expires_at=now + timedelta(hours=24),
            created_at=now,
        )
    )
    db.flush()
    create_session_record(db, user_id, session_id)
    # Commit: the round-9 gate reads durable state on a FRESH
    # connection (AUTOCOMMIT), so flushed-but-uncommitted rows are
    # invisible to it — production rows are always committed by the
    # callback before the cache entry is published.
    db.commit()
    # Store user_id on the db session for test assertions
    db._test_user_id = user_id

    return session_id, user_id


def seed_full_broker_state(db, user_id, session_id, token):
    """Write full production broker state on an existing session/engine:
    a connected BrokerConnection, an active BrokerAuthorization whose
    ciphertext decrypts to ``token``, a flush, and the linked
    UserSession row. The caller owns commit/rollback semantics.

    Shared by fixture setups that need broker-backed sessions whose
    cache token matches the durable ciphertext plaintext.
    """
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.identity import BrokerAuthorization, BrokerConnection

    now = datetime.now(timezone.utc)
    conn_id = str(uuid4())
    db.add(
        BrokerConnection(
            id=conn_id,
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id=f"UCC-TEST-{user_id[:6]}",
            status="connected",
            data_status="active",
            data_source="oauth",
            is_default=True,
            connected_at=now,
        )
    )
    db.add(
        BrokerAuthorization(
            id=str(uuid4()),
            connection_id=conn_id,
            access_token_encrypted=_enc(token),
            access_token_expires_at=now + timedelta(hours=24),
            status="active",
            method="oauth_callback",
            issued_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    db.flush()
    from app.identity import create_session_record

    create_session_record(db, user_id, session_id, broker_connection_id=conn_id)
    return conn_id

def seed_authoritative_world(factory, *, access, refresh, session_prefix):
    """Seed User + connection + ACTIVE authorization (access+refresh
    ciphertext) + legacy BrokerToken (access only) + linked UserSession
    on ``factory()``'s engine, committed. Returns the ids dict.

    Shared by the round-7/8 SQLite suites (``_seed_authoritative_world``
    and ``_seed_world``); behavior matches both former copies.
    """
    from app.crypto import encrypt as _enc
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        User,
    )

    ids = {
        "user_id": str(uuid4()),
        "conn_id": str(uuid4()),
        "authz_id": str(uuid4()),
        "session_id": session_prefix + uuid4().hex,
    }
    now = datetime.now(timezone.utc)
    db = factory()
    try:
        db.add(
            User(
                id=ids["user_id"],
                status="active",
                identity_source="email",
                broker_provider=None,
            )
        )
        db.add(
            BrokerConnection(
                id=ids["conn_id"],
                user_id=ids["user_id"],
                broker="UPSTOX",
                broker_account_id="UCC-" + session_prefix.upper().rstrip("-") + "-" + ids["user_id"][:6],
                status="connected",
                data_status="active",
                data_source="oauth",
                is_default=True,
                connected_at=now,
            )
        )
        db.add(
            BrokerAuthorization(
                id=ids["authz_id"],
                connection_id=ids["conn_id"],
                access_token_encrypted=_enc(access),
                access_token_expires_at=now + timedelta(hours=24),
                refresh_token_encrypted=_enc(refresh),
                refresh_token_expires_at=now + timedelta(days=15),
                status="active",
                method="oauth_callback",
                issued_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            BrokerToken(
                connection_id=ids["conn_id"],
                session_hash=hash_session_id(ids["session_id"]),
                broker_token_encrypted=_enc(session_prefix + "legacy-access"),
                broker_token_expires_at=now + timedelta(hours=24),
                created_at=now,
            )
        )
        create_session_record(
            db, ids["user_id"], ids["session_id"], broker_connection_id=ids["conn_id"]
        )
        db.commit()
    finally:
        db.close()
    return ids
