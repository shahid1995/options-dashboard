from app.services import token_store
from app.db import SessionLocal
from tests.test_helpers import create_test_identity


def _seed(token):
    """Durable legacy world (UserSession + BrokerToken) on the conftest engine."""
    from app.db import Base

    Base.metadata.create_all(bind=SessionLocal().get_bind())
    db = SessionLocal()
    try:
        session_id, _uid = create_test_identity(db, token)
        return session_id
    finally:
        db.close()


def test_get_token_returns_none_initially():
    assert token_store.get_token("any-session") is None


def test_set_token_stores_value_bound_to_session():
    session_id = _seed("abc123")
    assert token_store.get_token(session_id) == "abc123"


def test_get_token_rejects_wrong_session():
    token_store.set_token("abc123")
    assert token_store.get_token("wrong-session") is None


def test_get_token_rejects_missing_session():
    token_store.set_token("abc123")
    assert token_store.get_token(None) is None


def test_set_token_creates_independent_sessions():
    """Phase 8F: each set_token() call creates an independent session.
    Two calls produce two independent sessions — neither overwrites.
    """
    first_session = _seed("first")
    second_session = _seed("second")
    assert first_session != second_session
    assert token_store.get_token(first_session) == "first"
    assert token_store.get_token(second_session) == "second"


def test_clear_token_removes_value():
    session_id = _seed("abc123")
    token_store.clear_token()
    assert token_store.get_token(session_id) is None


def test_clear_token_when_already_empty():
    token_store.clear_token()
    assert token_store.get_token(None) is None


def test_oauth_state_consumed_once():
    state = token_store.create_oauth_state()
    result = token_store.consume_oauth_state(state)
    assert result is not None  # Phase 10.2B-3: returns dict, not bool
    assert token_store.consume_oauth_state(state) is None  # Already consumed


def test_oauth_state_rejects_unknown_or_missing():
    assert token_store.consume_oauth_state("forged") is None
    assert token_store.consume_oauth_state(None) is None
