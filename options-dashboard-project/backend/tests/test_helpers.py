"""Shared test helpers for Phase 10.2A identity setup.

Every test that authenticates via the API must have matching ``users``
and ``user_sessions`` rows in the test database.  This module provides
the ``create_test_identity()`` helper used by affected test files.
"""

from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

from app.identity import User, UserSession, create_session_record
from app.services import token_store


@contextmanager
def authorized_pipeline_gate():
    """Test double: allow the governance gate in ingestion-mechanics tests.

    Ingestion pipeline tests in this suite exercise fetching, persistence and
    run-evidence mechanics rather than catalog/rights enforcement.  The real
    fail-closed gate (license, entitlement, ownership mechanism, shared/public
    exposure, transitive rights) is tested directly in
    ``test_historical_data_governance.py``.  Patch only the decision function,
    never the evidence immutability or completeness logic.
    """
    from app.services.historical_data_governance import EffectiveRightsDecision

    decision = EffectiveRightsDecision(
        allowed=True, reasons=[], effective={}, datasets=[],
    )
    with patch(
        "app.services.historical_data_governance.evaluate_effective_rights",
        return_value=decision,
    ):
        yield


def create_test_identity(db, token: str = "tok-test") -> tuple[str, str]:
    """Create a User + UserSession + token_store entry for testing.

    Args:
        db: An active SQLAlchemy session for the test database.
        token: The broker token string to store in token_store.

    Returns:
        (session_id, user_id) — session_id for headers, user_id for assertions.
    """
    user_id = str(uuid4())
    session_id = token_store.set_token(token)

    user = User(
        id=user_id,
        status="active",
        identity_source="upstox",
        broker_provider="UPSTOX",
        broker_user_id=f"test-{user_id[:8]}",
    )
    db.add(user)
    db.flush()

    create_session_record(db, user_id, session_id)

    # Store user_id on the db session for test assertions
    db._test_user_id = user_id

    return session_id, user_id
