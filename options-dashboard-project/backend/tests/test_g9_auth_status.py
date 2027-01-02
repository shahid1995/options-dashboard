from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.identity import User, UserSession, create_session_record, hash_password
from app.main import app
from app.services import token_store


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture
def client(db_session):
    def override_get_db():
        yield db_session

    import app.routers.auth as auth_mod

    _orig = auth_mod.SessionLocal
    auth_mod.SessionLocal = lambda: db_session
    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        auth_mod.SessionLocal = _orig


def _platform_session(db, token="email:test-user:session"):
    user_id = str(uuid4())
    user = User(id=user_id, status="active", identity_source="email", email=f"{user_id}@test.com")
    db.add(user)
    db.flush()
    session_id = token_store.set_token(token, persist_to_db=False)
    create_session_record(db, user_id, session_id)
    db.commit()
    return session_id, user_id


def _broker_session(db, token="tok-xyz"):
    from tests.test_helpers import create_test_identity

    session_id, user_id = create_test_identity(db, token)
    db.commit()
    return session_id, user_id


def test_broker_session_token_cleared_returns_false(client, db_session):
    session_id, _ = _broker_session(db_session)
    token_store.clear_token(session_id)
    resp = client.get("/auth/status", cookies={"session_id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": False}


def test_platform_session_no_broker_token_returns_true(client, db_session):
    session_id, _ = _platform_session(db_session)
    resp = client.get("/auth/status", cookies={"session_id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": True}


def test_platform_session_cache_loss_remains_valid(client, db_session):
    session_id, _ = _platform_session(db_session)
    token_store.clear_token(session_id)  # clears in-memory; platform marker not in DB anyway
    resp = client.get("/auth/status", cookies={"session_id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": True}


def test_expired_session_rejected(client, db_session):
    session_id, _ = _broker_session(db_session)
    # expire the session record
    from datetime import datetime, timedelta, timezone

    rec = db_session.query(UserSession).filter(UserSession.session_hash == __import__("app.identity", fromlist=["hash_session_id"]).hash_session_id(session_id)).first()
    rec.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.commit()
    resp = client.get("/auth/status", cookies={"session_id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": False}


def test_disabled_user_rejected(client, db_session):
    session_id, user_id = _broker_session(db_session)
    user = db_session.query(User).filter(User.id == user_id).first()
    user.status = "disabled"
    db_session.commit()
    resp = client.get("/auth/status", cookies={"session_id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": False}


def test_revoked_session_rejected(client, db_session):
    session_id, _ = _broker_session(db_session)
    from app.identity import revoke_session

    revoke_session(db_session, session_id)
    db_session.commit()
    resp = client.get("/auth/status", cookies={"session_id": session_id})
    assert resp.status_code == 200
    assert resp.json() == {"logged_in": False}
