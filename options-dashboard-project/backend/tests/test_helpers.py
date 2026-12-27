"""Shared test helpers for Phase 10.2A identity setup.

Every test that authenticates via the API must have matching ``users``,
``user_sessions`` and (for broker-token access) an owned ``broker_connections``
+ ``broker_tokens`` row in the test database.  This module provides the
``create_test_identity()`` helper used by affected test files.

F-03: broker tokens are resolved from the database and must belong to a
BrokerConnection owned by the resolved user, so the helper creates real
ownership rows rather than relying on cache entries.
"""

from uuid import uuid4

from app.crypto import encrypt
from app.identity import (
    BrokerConnection,
    BrokerToken,
    User,
    create_session_record,
    hash_session_id,
)
from app.services import token_store


def create_test_identity(db, token: str = "tok-test") -> tuple[str, str]:
    """Create User + BrokerConnection + BrokerToken + UserSession + cache entry.

    Args:
        db: An active SQLAlchemy session for the test database.
        token: The broker token string to store for the owned connection.

    Returns:
        (session_id, user_id) — session_id for headers, user_id for assertions.
    """
    user_id = str(uuid4())
    connection_id = str(uuid4())
    # Generate the session ID and populate the in-memory cache without letting
    # set_token write to a different DB session; ownership rows are added to the
    # caller's ``db`` below so overridden get_db sessions see them.
    session_id = token_store.set_token(
        token,
        connection_id=connection_id,
        persist_to_db=False,
    )

    user = User(
        id=user_id,
        status="active",
        identity_source="upstox",
        broker_provider="UPSTOX",
        broker_user_id=f"test-{user_id[:8]}",
        email_verified_at=None,
    )
    db.add(user)
    db.flush()

    connection = BrokerConnection(
        id=connection_id,
        user_id=user_id,
        broker="UPSTOX",
        broker_account_id=f"acct-{connection_id[:8]}",
        status="connected",
        is_default=True,
    )
    db.add(connection)
    db.flush()

    broker_token = BrokerToken(
        connection_id=connection_id,
        session_hash=hash_session_id(session_id),
        broker_token_encrypted=encrypt(token),
    )
    db.add(broker_token)

    create_session_record(db, user_id, session_id, broker_connection_id=connection_id)

    # Store user_id on the db session for test assertions
    db._test_user_id = user_id

    return session_id, user_id
