"""Regression tests for corrupted Analytics Token ciphertext handling."""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.crypto import encrypt
from app.db import Base, SessionLocal
from app.identity import (
    BrokerConnection,
    User,
    UserSession,
    get_analytics_token,
    hash_session_id,
    store_analytics_token,
)
from app.services import token_store


def _db():
    setup_db = SessionLocal()
    try:
        Base.metadata.create_all(setup_db.get_bind())
    finally:
        setup_db.close()
    return SessionLocal()


@pytest.fixture(autouse=True)
def clear_tokens():
    token_store.clear_token()
    yield
    token_store.clear_token()


def _make_user_and_connection():
    db = _db()
    try:
        user_id = str(uuid4())
        db.add(User(id=user_id, status="active", identity_source="google"))
        db.flush()
        conn = BrokerConnection(
            id=str(uuid4()),
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="data-only",
            status="connected",
            data_status="active",
            data_source="analytics_token",
            connected_at=__import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ),
        )
        db.add(conn)
        db.flush()
        db.commit()
        return user_id, conn.id
    finally:
        db.close()


def test_valid_encrypted_token_decrypts_successfully():
    user_id, _ = _make_user_and_connection()
    db = _db()
    try:
        store_analytics_token(db, user_id, "UPSTOX", "valid-secret-token")
        db.commit()
        assert get_analytics_token(db, user_id, "UPSTOX") == "valid-secret-token"
    finally:
        db.close()


def test_corrupted_ciphertext_fails_closed():
    user_id, conn_id = _make_user_and_connection()
    db = _db()
    try:
        # Store a valid token, then corrupt its ciphertext in place.
        store_analytics_token(db, user_id, "UPSTOX", "valid-secret-token")
        db.commit()
        conn = db.query(BrokerConnection).filter(BrokerConnection.id == conn_id).one()
        conn.broker_analytics_token_encrypted = "gAAAAA" + "A" * 40
        db.commit()

        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()


def test_corrupted_ciphertext_does_not_expose_secret_material(caplog):
    user_id, conn_id = _make_user_and_connection()
    db = _db()
    try:
        store_analytics_token(db, user_id, "UPSTOX", "super-secret-value")
        db.commit()
        conn = db.query(BrokerConnection).filter(BrokerConnection.id == conn_id).one()
        conn.broker_analytics_token_encrypted = "not-a-valid-fernet-token"
        db.commit()

        with caplog.at_level("WARNING"):
            result = get_analytics_token(db, user_id, "UPSTOX")
        assert result is None
        assert "super-secret-value" not in caplog.text
        assert "not-a-valid-fernet-token" not in caplog.text
    finally:
        db.close()


def test_existing_authorization_status_behavior_remains_intact():
    user_id, _ = _make_user_and_connection()
    db = _db()
    try:
        # No token stored initially.
        assert get_analytics_token(db, user_id, "UPSTOX") is None
    finally:
        db.close()
