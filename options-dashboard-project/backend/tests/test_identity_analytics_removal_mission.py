from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from app.db import Base, SessionLocal
from app.identity import BrokerConnection, User, remove_analytics_token, get_analytics_token
from app.crypto import encrypt


def _db():
    setup_db = SessionLocal()
    try:
        Base.metadata.create_all(setup_db.get_bind())
    finally:
        setup_db.close()
    return SessionLocal()


def test_remove_active_expired_inactive():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        for status in ("active", "expired", "inactive"):
            conn = BrokerConnection(
                id=str(uuid4()),
                user_id=user_id,
                broker="UPSTOX",
                broker_account_id=f"acct-{status}",
                status="connected",
                data_status=status,
                broker_analytics_token_encrypted=encrypt("tok"),
                connected_at=datetime.now(timezone.utc),
            )
            db.add(conn)
            db.flush()
            # mark active data for encrypted token presence already; removal should work
            removed = remove_analytics_token(db, user_id, "UPSTOX", connection_id=conn.id)
            assert removed is True
        db.commit()
    finally:
        db.close()


def test_remove_missing_token_false():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="acct",
            status="connected",
            data_status="active",
            broker_analytics_token_encrypted=None,
            connected_at=datetime.now(timezone.utc),
        )
        db.add(conn)
        db.commit()
        removed = remove_analytics_token(db, user_id, "UPSTOX", connection_id=conn.id)
        assert removed is False
    finally:
        db.close()


def test_remove_wrong_broker_false():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active"))
        db.flush()
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker="OTHER",
            broker_account_id="acct",
            status="connected",
            data_status="active",
            broker_analytics_token_encrypted=encrypt("tok"),
            connected_at=datetime.now(timezone.utc),
        )
        db.add(conn)
        db.commit()
        removed = remove_analytics_token(db, user_id, "UPSTOX", connection_id=conn.id)
        assert removed is False
    finally:
        db.close()


def test_remove_cross_user_false():
    db = _db()
    try:
        owner = str(uuid4())
        attacker = str(uuid4())
        db.add(User(id=owner, status="active"))
        db.add(User(id=attacker, status="active"))
        db.flush()
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=owner,
            broker="UPSTOX",
            broker_account_id="acct",
            status="connected",
            data_status="active",
            broker_analytics_token_encrypted=encrypt("tok"),
            connected_at=datetime.now(timezone.utc),
        )
        db.add(conn)
        db.commit()
        removed = remove_analytics_token(db, attacker, "UPSTOX", connection_id=conn.id)
        assert removed is False
        assert get_analytics_token(db, owner, "UPSTOX") == "tok"
    finally:
        db.close()