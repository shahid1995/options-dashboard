from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.db import Base, SessionLocal
from app.identity import User, create_session_record, get_active_session
from app.routers.deps import _resolve_user, _session_authentication_state
from app.services import token_store


def _db():
    setup_db = SessionLocal()
    try:
        Base.metadata.create_all(setup_db.get_bind())
    finally:
        setup_db.close()
    return SessionLocal()


def test_platform_login_with_platform_marker():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = token_store.set_token(f"email:{user_id}:x", persist_to_db=False)
        rec = create_session_record(db, user_id, sid, session_type="platform")
        db.commit()
        assert rec.session_type == "platform"
    finally:
        db.close()


def test_platform_login_after_cache_loss():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = token_store.set_token(f"email:{user_id}:x", persist_to_db=False)
        create_session_record(db, user_id, sid, session_type="platform")
        db.commit()
        token_store.clear_token(sid)
        # session record remains platform
        rec = get_active_session(db, sid)
        assert rec.session_type == "platform"
        ok, code, uid, tok = _session_authentication_state(db, sid)
        assert ok is True
        assert uid == user_id
    finally:
        db.close()


def test_broker_oauth_login_cached_token():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = token_store.set_token("broker-oauth-token")
        conn_id = None
        rec = create_session_record(db, user_id, sid, broker_connection_id=None, session_type="broker")
        db.commit()
        assert rec.session_type == "broker"
    finally:
        db.close()


def test_broker_oauth_login_missing_cache_at_creation():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = f"broker-session-{uuid4()}"
        # no cached token
        rec = create_session_record(db, user_id, sid, broker_connection_id="conn-1", session_type=None)
        db.commit()
        assert rec.session_type == "broker"
        assert rec.broker_connection_id == "conn-1"
    finally:
        db.close()


def test_google_linked_upstox_account():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active", identity_source="upstox", google_sub="g-1"))
        db.flush()
        sid = token_store.set_token(f"google:{user_id}:x", persist_to_db=False)
        rec = create_session_record(db, user_id, sid, session_type="platform")
        db.commit()
        assert rec.session_type == "platform"
        assert rec.user_id == user_id
    finally:
        db.close()


def test_broker_session_missing_token_rejected():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = f"broker-session-{uuid4()}"
        create_session_record(db, user_id, sid, broker_connection_id="conn-1", session_type="broker")
        db.commit()
        from fastapi import HTTPException

        with __import__("pytest").raises(HTTPException) as exc_info:
            _resolve_user(db, sid)
        assert exc_info.value.status_code == 401
    finally:
        db.close()


def test_ownership_and_linkage():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        sid = token_store.set_token("broker-oauth-token")
        rec = create_session_record(db, user_id, sid, broker_connection_id="conn-42", session_type="broker")
        db.commit()
        assert rec.user_id == user_id
        assert rec.broker_connection_id == "conn-42"
    finally:
        db.close()