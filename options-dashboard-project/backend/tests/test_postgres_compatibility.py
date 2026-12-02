from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base, normalize_database_url
from app.identity import BrokerConnection, User
from app.models import GexSnapshot

ROOT = Path(__file__).resolve().parents[1]


def _postgres_test_url() -> str:
    raw = os.getenv("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("TEST_DATABASE_URL is not configured")
    url = normalize_database_url(raw)
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("TEST_DATABASE_URL must resolve to the psycopg 3 SQLAlchemy dialect")
    return url


@pytest.fixture(scope="session")
def postgres_engine():
    url = _postgres_test_url()
    engine = create_engine(url, pool_pre_ping=True)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1

    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", url)
    alembic_cfg.attributes["connectable"] = engine
    command.upgrade(alembic_cfg, "head")

    try:
        yield engine
    finally:
        engine.dispose()


def test_postgres_url_normalization():
    assert (
        normalize_database_url("postgres://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    explicit = "postgresql+psycopg://user:pass@host:5432/db"
    assert normalize_database_url(explicit) == explicit
    sqlite = "sqlite:////tmp/test.db"
    assert normalize_database_url(sqlite) == sqlite


def test_migration_lock_bootstrap_uses_postgres_text_column(postgres_engine, monkeypatch):
    from app import _migration_lock as migration_lock

    # A unique identifier avoids colliding with the application's real lock table.
    table_name = f"_migration_lock_test_{uuid.uuid4().hex}"
    monkeypatch.setattr(migration_lock, "LOCK_TABLE", table_name)
    connection = postgres_engine.raw_connection()

    try:
        migration_lock._ensure_lock_table(connection)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = %s AND column_name = %s",
                (table_name, "locked_by"),
            )
            assert cursor.fetchone() == ("text",)

            cursor.execute(f"SELECT _id FROM {table_name}")
            assert cursor.fetchone() == (True,)
    finally:
        try:
            connection.rollback()
            with connection.cursor() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS {table_name}")
            connection.commit()
        finally:
            connection.close()


def test_full_alembic_schema_exists_on_postgres(postgres_engine):
    tables = set(inspect(postgres_engine).get_table_names())
    expected = set(Base.metadata.tables.keys())
    missing = sorted(expected - tables)
    assert not missing, f"PostgreSQL is missing ORM tables: {missing}"


def test_postgres_schema_supports_identity_and_gex_provenance(postgres_engine):
    session = sessionmaker(bind=postgres_engine, autoflush=False, autocommit=False)()
    user_id = "postgres-compat-user"
    connection_id = "postgres-compat-connection"

    try:
        # Flush the parent first so PostgreSQL's FK constraint is satisfied.
        session.add(
            User(
                id=user_id,
                email="postgres-compat@example.com",
                identity_source="email",
            )
        )
        session.flush()

        session.add(
            BrokerConnection(
                id=connection_id,
                user_id=user_id,
                broker="UPSTOX",
                broker_account_id="pending",
                is_default=True,
                status="pending",
                capability_mode="data",
                data_status="active",
                trading_status="inactive",
            )
        )
        session.flush()

        snapshot = GexSnapshot(
            owner_id=user_id,
            connection_id=connection_id,
            data_source="analytics_token",
            symbol="NIFTY",
            expiry="2026-12-31",
            spot=25000.0,
            methodology="GEX_STANDARD_V1",
            sign_convention="NAIVE_DEALER_CONVENTION",
            availability_status="available",
            valid_strike_count=2,
            total_strike_count=2,
            captured_at=datetime.now(timezone.utc),
            strike_data="[]",
            expiry_data="[]",
            methodology_metadata="{}",
        )
        session.add(snapshot)
        session.commit()

        loaded = session.get(GexSnapshot, snapshot.id)
        assert loaded is not None
        assert loaded.owner_id == user_id
        assert loaded.connection_id == connection_id
        assert loaded.data_source == "analytics_token"
        assert loaded.symbol == "NIFTY"
    finally:
        session.rollback()
        session.close()


def test_postgres_partial_unique_default_connection_is_enforced(postgres_engine):
    session: Session = sessionmaker(bind=postgres_engine, autoflush=False, autocommit=False)()
    user_id = "postgres-default-index-user"

    try:
        session.add(
            User(
                id=user_id,
                email="postgres-default@example.com",
                identity_source="email",
            )
        )
        session.flush()
        session.add(
            BrokerConnection(
                id="default-connection-1",
                user_id=user_id,
                broker="UPSTOX",
                broker_account_id="account-1",
                is_default=True,
                status="connected",
                capability_mode="trading",
            )
        )
        session.commit()

        session.add(
            BrokerConnection(
                id="default-connection-2",
                user_id=user_id,
                broker="UPSTOX",
                broker_account_id="account-2",
                is_default=True,
                status="connected",
                capability_mode="trading",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
    finally:
        session.close()


def test_postgres_unique_constraint_allows_multiple_non_default_connections(postgres_engine):
    session: Session = sessionmaker(bind=postgres_engine, autoflush=False, autocommit=False)()
    user_id = "postgres-multi-connection-user"

    try:
        session.add(
            User(
                id=user_id,
                email="postgres-multi@example.com",
                identity_source="email",
            )
        )
        session.flush()
        session.add_all(
            [
                BrokerConnection(
                    id="non-default-1",
                    user_id=user_id,
                    broker="UPSTOX",
                    broker_account_id="account-nd-1",
                    is_default=False,
                    status="connected",
                    capability_mode="trading",
                ),
                BrokerConnection(
                    id="non-default-2",
                    user_id=user_id,
                    broker="UPSTOX",
                    broker_account_id="account-nd-2",
                    is_default=False,
                    status="connected",
                    capability_mode="trading",
                ),
            ]
        )
        session.commit()
        count = (
            session.query(BrokerConnection)
            .filter(BrokerConnection.user_id == user_id)
            .count()
        )
        assert count == 2
    finally:
        session.rollback()
        session.close()


def test_runtime_url_fallback_preserves_credentials_during_real_init_db(
    postgres_engine, monkeypatch, caplog
):
    """A fresh password-protected PostgreSQL DB starts without a migrator URL.

    ADR-016 keeps STRIKENOVA_MIGRATION_DATABASE_URL optional. In that mode,
    the migration lock must receive the original runtime credentials rather
    than SQLAlchemy's password-redacted URL string.
    """
    import app.db as db_module
    from alembic.script import ScriptDirectory
    from sqlalchemy.engine import make_url

    database_name = f"issue155_startup_{uuid.uuid4().hex[:16]}"
    admin_engine = create_engine(
        postgres_engine.url.set(database="postgres"), pool_pre_ping=True
    )
    startup_engine = None
    database_created = False

    try:
        # CREATE DATABASE runs outside a transaction, on this disposable CI
        # PostgreSQL service only.
        with admin_engine.connect() as connection:
            connection = connection.execution_options(isolation_level="AUTOCOMMIT")
            connection.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        database_created = True

        startup_url = postgres_engine.url.set(database=database_name)
        startup_engine = create_engine(startup_url, pool_pre_ping=True)
        monkeypatch.setattr(db_module, "engine", startup_engine)
        monkeypatch.setattr(
            db_module, "SessionLocal", sessionmaker(bind=startup_engine)
        )
        monkeypatch.setattr(
            db_module.settings, "STRIKENOVA_MIGRATION_DATABASE_URL", None
        )

        from app.db import init_db

        # Exercise the real startup path first. Before the fix, the lock
        # connection fails password authentication because str(engine.url)
        # replaces the configured password with SQLAlchemy's "***" mask.
        init_db()

        lock_url = db_module._migration_lock_url()
        assert make_url(lock_url).password == startup_url.password

        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "alembic"))
        expected_head = ScriptDirectory.from_config(config).get_current_head()

        with startup_engine.connect() as connection:
            first_revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            lock_type = connection.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "AND table_name = '_migration_lock' "
                    "AND column_name = 'locked_by'"
                )
            ).scalar_one()
            lock_row = connection.execute(
                text(
                    "SELECT _id, locked_by, acquired_at, expires_at "
                    "FROM _migration_lock"
                )
            ).one()
            first_tables = tuple(
                connection.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' "
                        "AND table_type = 'BASE TABLE' ORDER BY table_name"
                    )
                ).scalars()
            )

        assert first_revision == expected_head
        assert lock_type == "text"
        assert tuple(lock_row) == (True, None, None, None)
        assert len(first_tables) >= 50

        # A second full startup must be safe and leave the schema unchanged.
        init_db()
        with startup_engine.connect() as connection:
            second_revision = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            second_tables = tuple(
                connection.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = 'public' "
                        "AND table_type = 'BASE TABLE' ORDER BY table_name"
                    )
                ).scalars()
            )
            second_lock_row = connection.execute(
                text(
                    "SELECT _id, locked_by, acquired_at, expires_at "
                    "FROM _migration_lock"
                )
            ).one()

        assert second_revision == expected_head
        assert second_tables == first_tables
        assert tuple(second_lock_row) == (True, None, None, None)

        # Credentials are never emitted by the startup/lock diagnostics.
        assert f":{startup_url.password}@" not in caplog.text
    finally:
        if startup_engine is not None:
            startup_engine.dispose()
        if database_created:
            with admin_engine.connect() as connection:
                connection = connection.execution_options(isolation_level="AUTOCOMMIT")
                connection.exec_driver_sql(
                    f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'
                )
        admin_engine.dispose()
