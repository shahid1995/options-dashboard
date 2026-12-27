"""Isolated local-SQLite migration tests for the P0 account security schema.

Covers the two dedicated migrations:
- e1f2a3b4c5d6: dedicated platform-login / broker-connect OAuth state tables
  and step-up proof table (no generic ``oauth_states`` table).
- f2a3b4c5d6e7: per-user TOTP replay-prevention counter column.

Only temporary local SQLite files are used; no shared/staging/production
database is ever contacted.
"""

from __future__ import annotations

import pathlib

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

BACKEND_ROOT = pathlib.Path(__file__).resolve().parent.parent
MIGRATION_1 = "e1f2a3b4c5d6"
MIGRATION_2 = "f2a3b4c5d6e7"
PREVIOUS_HEAD = "d5e6f7a8b9c0"
STATE_TABLES = (
    "platform_login_oauth_states",
    "broker_connect_oauth_states",
    "step_up_proofs",
)


@pytest.fixture()
def alembic_cfg(tmp_path):
    db_path = tmp_path / "p0_migration.db"
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _engine(cfg: Config):
    return create_engine(cfg.get_main_option("sqlalchemy.url"))


def _db_state(cfg: Config):
    engine = _engine(cfg)
    try:
        insp = inspect(engine)
        tables = set(insp.get_table_names())
        with engine.connect() as conn:
            version = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
        user_cols = (
            {c["name"] for c in insp.get_columns("users")}
            if "users" in tables
            else set()
        )
        return version, tables, user_cols, insp
    finally:
        engine.dispose()


def _exec(cfg: Config, statement: str, params: dict | None = None) -> None:
    engine = _engine(cfg)
    try:
        with engine.begin() as conn:
            conn.execute(text(statement), params or {})
    finally:
        engine.dispose()


def _insert_user(cfg: Config, user_id: str = "u-1") -> None:
    _exec(
        cfg,
        "INSERT INTO users (id, status, identity_source, created_at, updated_at) "
        "VALUES (:id, 'active', 'email', '2026-01-01 00:00:00', "
        "'2026-01-01 00:00:00')",
        {"id": user_id},
    )


def _insert_platform_state(cfg: Config) -> None:
    _exec(
        cfg,
        "INSERT INTO platform_login_oauth_states "
        "(id, state_hash, broker, created_at, expires_at) VALUES "
        "('s-1', 'hash-platform-1', 'UPSTOX', '2026-01-01 00:00:00', "
        "'2026-01-01 00:10:00')",
    )


def _insert_broker_state(cfg: Config, user_id: str = "u-1") -> None:
    _insert_user(cfg, user_id)
    _exec(
        cfg,
        "INSERT INTO broker_connect_oauth_states "
        "(id, state_hash, user_id, session_hash, broker, created_at, expires_at) "
        "VALUES ('b-1', 'hash-broker-1', :uid, 'sess-hash-1', 'UPSTOX', "
        "'2026-01-01 00:00:00', '2026-01-01 00:10:00')",
        {"uid": user_id},
    )


def _insert_step_up_proof(cfg: Config, user_id: str = "u-1") -> None:
    _insert_user(cfg, user_id)
    _exec(
        cfg,
        "INSERT INTO step_up_proofs "
        "(token_hash, user_id, session_hash, purpose, created_at, expires_at) "
        "VALUES ('proof-hash-1', :uid, 'sess-hash-1', 'mfa_enable', "
        "'2026-01-01 00:00:00', '2026-01-01 00:05:00')",
        {"uid": user_id},
    )


def test_migration_chain_is_linear_and_extends_previous_head():
    script = ScriptDirectory.from_config(
        Config(str(BACKEND_ROOT / "alembic.ini"))
    )
    assert script.get_heads() == [MIGRATION_2]
    rev1 = script.get_revision(MIGRATION_1)
    rev2 = script.get_revision(MIGRATION_2)
    assert rev1.down_revision == PREVIOUS_HEAD
    assert rev2.down_revision == MIGRATION_1


def test_upgrade_head_creates_dedicated_schema(alembic_cfg):
    command.upgrade(alembic_cfg, "head")
    version, tables, user_cols, insp = _db_state(alembic_cfg)
    inspect_engine = _engine(alembic_cfg)
    try:
        version, tables, user_cols = version, tables, user_cols
        insp = inspect(inspect_engine)

        assert version == MIGRATION_2
        for table in STATE_TABLES:
            assert table in tables
        # Explicitly excluded generic / rejected tables.
        assert "oauth_states" not in tables
        assert "broker_api_keys" not in tables
        assert "broker_credentials" not in tables
        assert "last_totp_counter" in user_cols

        platform_cols = {
            c["name"] for c in insp.get_columns("platform_login_oauth_states")
        }
        assert {
            "state_hash",
            "broker",
            "browser_nonce_hash",
            "return_path",
            "created_at",
            "expires_at",
            "consumed_at",
        } <= platform_cols
        # No ownership FK on anonymous platform-login state.
        assert insp.get_foreign_keys("platform_login_oauth_states") == []

        broker_cols = {
            c["name"] for c in insp.get_columns("broker_connect_oauth_states")
        }
        assert {
            "state_hash",
            "user_id",
            "session_hash",
            "broker",
            "connection_id",
            "browser_nonce_hash",
            "return_path",
            "created_at",
            "expires_at",
            "consumed_at",
        } <= broker_cols
        broker_fks = insp.get_foreign_keys("broker_connect_oauth_states")
        fk_by_col = {fk["constrained_columns"][0]: fk for fk in broker_fks}
        assert fk_by_col["user_id"]["referred_table"] == "users"
        assert fk_by_col["connection_id"]["referred_table"] == "broker_connections"
        assert fk_by_col["connection_id"]["options"].get("ondelete") == "SET NULL"

        step_cols = {c["name"] for c in insp.get_columns("step_up_proofs")}
        assert {
            "token_hash",
            "user_id",
            "session_hash",
            "purpose",
            "created_at",
            "expires_at",
            "used_at",
        } <= step_cols
        assert any(
            idx["unique"] and idx["column_names"] == ["state_hash"]
            for idx in insp.get_indexes("platform_login_oauth_states")
        )
        assert any(
            idx["unique"] and idx["column_names"] == ["state_hash"]
            for idx in insp.get_indexes("broker_connect_oauth_states")
        )
        assert any(
            idx["unique"] and idx["column_names"] == ["token_hash"]
            for idx in insp.get_indexes("step_up_proofs")
        )
    finally:
        inspect_engine.dispose()


def test_clean_downgrade_and_reupgrade_cycle(alembic_cfg):
    command.upgrade(alembic_cfg, "head")

    # One migration down: counter column removed, state tables retained.
    command.downgrade(alembic_cfg, MIGRATION_1)
    version, tables, user_cols, _ = _db_state(alembic_cfg)
    assert version == MIGRATION_1
    assert "last_totp_counter" not in user_cols
    for table in STATE_TABLES:
        assert table in tables

    # To previous head: state tables removed.
    command.downgrade(alembic_cfg, PREVIOUS_HEAD)
    version, tables, user_cols, _ = _db_state(alembic_cfg)
    assert version == PREVIOUS_HEAD
    for table in STATE_TABLES:
        assert table not in tables
    assert "last_totp_counter" not in user_cols

    # Re-upgrade restores the full P0 schema.
    command.upgrade(alembic_cfg, "head")
    version, tables, user_cols, _ = _db_state(alembic_cfg)
    assert version == MIGRATION_2
    assert "last_totp_counter" in user_cols
    for table in STATE_TABLES:
        assert table in tables


@pytest.mark.parametrize(
    "seeder",
    [_insert_platform_state, _insert_broker_state, _insert_step_up_proof],
)
def test_downgrade_refuses_when_state_tables_contain_rows(alembic_cfg, seeder):
    command.upgrade(alembic_cfg, "head")
    seeder(alembic_cfg)

    # Combined downgrade below the first migration must refuse before
    # partially dropping the column from f2a3b4c5d6e7.
    with pytest.raises(RuntimeError, match="Refusing downgrade"):
        command.downgrade(alembic_cfg, PREVIOUS_HEAD)

    version, tables, user_cols, _ = _db_state(alembic_cfg)
    assert version == MIGRATION_2
    assert "last_totp_counter" in user_cols
    for table in STATE_TABLES:
        assert table in tables

    # Single-step downgrade to MIGRATION_1 is also refused and intact.
    with pytest.raises(RuntimeError, match="Refusing downgrade"):
        command.downgrade(alembic_cfg, MIGRATION_1)
    version, tables, user_cols, _ = _db_state(alembic_cfg)
    assert version == MIGRATION_2
    assert "last_totp_counter" in user_cols
    for table in STATE_TABLES:
        assert table in tables


def test_downgrade_of_state_migration_refuses_with_rows(alembic_cfg):
    command.upgrade(alembic_cfg, MIGRATION_1)
    _insert_platform_state(alembic_cfg)

    with pytest.raises(RuntimeError, match="Refusing downgrade"):
        command.downgrade(alembic_cfg, PREVIOUS_HEAD)

    version, tables, _, _ = _db_state(alembic_cfg)
    assert version == MIGRATION_1
    for table in STATE_TABLES:
        assert table in tables


def test_downgrade_refuses_when_totp_counter_present(alembic_cfg):
    command.upgrade(alembic_cfg, "head")
    _insert_user(alembic_cfg, "u-counter")
    _exec(
        alembic_cfg,
        "UPDATE users SET last_totp_counter = 60000000 WHERE id = 'u-counter'",
    )

    with pytest.raises(RuntimeError, match="last_totp_counter"):
        command.downgrade(alembic_cfg, MIGRATION_1)

    version, tables, user_cols, _ = _db_state(alembic_cfg)
    assert version == MIGRATION_2
    assert "last_totp_counter" in user_cols
    for table in STATE_TABLES:
        assert table in tables
    # Counter value is preserved after the refused downgrade.
    engine = _engine(alembic_cfg)
    try:
        with engine.connect() as conn:
            value = conn.execute(
                text(
                    "SELECT last_totp_counter FROM users WHERE id = 'u-counter'"
                )
            ).scalar()
        assert value == 60000000
    finally:
        engine.dispose()
