"""Tests for the init_db startup path after Phase 10.1B (Alembic cutover).

Phase 10.1B removes create_all() and ensure_column() from production startup.
Alembic is now the sole authoritative schema management mechanism.

These tests verify:
- Alembic upgrade creates all 42 application tables
- init_db() does NOT call create_all()
- init_db() does NOT call ensure_column()
- init_db() is idempotent
- init_db() preserves existing data
- The backfill session uses the correct engine
"""

import json
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def temp_engine(tmp_path):
    """File-based SQLite engine for migration tests.

    In-memory SQLite gives each engine its own database, so Alembic's
    internal engine would be separate from the test engine. File-based
    databases ensure both point to the same file.
    """
    db_path = tmp_path / "test_migration.db"
    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    yield engine
    engine.dispose()


def _existing_columns(engine, table: str) -> set[str]:
    """Helper to check columns on a table."""
    with engine.connect() as conn:
        rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
        return {r[1] for r in rows}


def test_init_db_uses_alembic_not_create_all(monkeypatch, temp_engine):
    """init_db() must NOT call Base.metadata.create_all().

    Phase 10.1B: Alembic is the sole schema management mechanism.
    """
    import inspect
    import app.db as db_module
    source = inspect.getsource(db_module.init_db)
    assert "create_all" not in source, (
        "init_db() must not call create_all() after Phase 10.1B. "
        "Alembic is the sole schema management mechanism."
    )


def test_init_db_uses_alembic_not_ensure_column(monkeypatch, temp_engine):
    """init_db() must NOT call ensure_column().

    Phase 10.1B: all legacy ensure_column columns are in the Alembic baseline.
    """
    import inspect
    import app.db as db_module
    source = inspect.getsource(db_module.init_db)
    assert "ensure_column" not in source, (
        "init_db() must not call ensure_column() after Phase 10.1B. "
        "All legacy columns are in the Alembic baseline."
    )


def test_ensure_column_function_removed():
    """The ensure_column() and _existing_columns() functions should be removed."""
    import app.db as db_module
    assert not hasattr(db_module, "ensure_column"), (
        "ensure_column() must be removed from db.py after Phase 10.1B"
    )
    assert not hasattr(db_module, "_existing_columns"), (
        "_existing_columns() must be removed from db.py after Phase 10.1B"
    )


def test_init_db_uses_alembic(monkeypatch, temp_engine):
    """init_db() must run Alembic migrations to create all tables."""
    monkeypatch.setattr("app.db.engine", temp_engine)
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=temp_engine))

    from app.db import init_db
    init_db()

    with temp_engine.connect() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }

    # Core application tables + alembic_version (schema asserted below)
    assert "users" in tables
    assert "user_sessions" in tables
    assert "trades" in tables
    assert "positions" in tables
    assert "paper_orders" in tables
    assert "alembic_version" in tables

    # Account-security lifecycle tables (Alembic c1d2e3f4a5b6)
    assert "email_verification_tokens" in tables
    assert "password_reset_tokens" in tables
    assert "pending_email_changes" in tables
    assert "security_events" in tables

    # Broker raw-ingress internals (Day41) and Day41.2 lock table
    assert "broker_raw_observation" in tables
    assert "order_family_sync_lock" in tables
    assert "broker_authorizations" in tables

    # Day 45 admin control plane (Issue #90) adds its two tables.
    assert "admin_controls" in tables
    assert "admin_audit_events" in tables

    # 42 application tables + alembic_version.
    # History: 24 app tables at the Phase 10.1B Alembic cutover; 37 after the
    # broker_sync expansions; 39 after Day41.2 (order_family_sync_lock +
    # broker_authorizations via the merge head); 43 since Auth account-security
    # c1d2e3f4a5b6 added email_verification_tokens, password_reset_tokens,
    # pending_email_changes, security_events; 49 since Issue #17 research
    # schema e9f8a7b6c5d4 added the six gap_* research tables (research-only);
    # 51 since Day 45 (admin_controls, admin_audit_events); 52 since Day 46
    # (notification_events, Issue #92); 55 since d47aa0000001 added
    # background_jobs and d48aa0000001 added historical_dataset_governance +
    # historical_ingestion_runs (schema drift already on the branch; unrelated
    # to Issue #145, which changes no schema).
    # Day 50 (PR #178) adds ingestion_checkpoint_history.
    assert len(tables) == 56


def test_init_db_creates_legacy_columns_via_baseline(monkeypatch, temp_engine):
    """Columns previously managed by ensure_column() must exist after Alembic.

    These 15 columns were the ones ensure_column() used to add. They are
    now in the Alembic baseline and created by alembic upgrade head.
    """
    monkeypatch.setattr("app.db.engine", temp_engine)
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=temp_engine))

    from app.db import init_db
    init_db()

    # Phase 5.0 columns on trades
    cols = _existing_columns(temp_engine, "trades")
    assert "strategy_execution_id" in cols
    assert "client_order_id" in cols

    # Phase 6.10/7.0 columns on strategy_executions
    cols = _existing_columns(temp_engine, "strategy_executions")
    assert "execution_metadata" in cols
    assert "tags" in cols
    assert "notes" in cols

    # Phase 6.8B columns on strategy_template_legs
    cols = _existing_columns(temp_engine, "strategy_template_legs")
    assert "strike_mode" in cols
    assert "strike_offset" in cols
    assert "expiry_mode" in cols
    assert "formula_version" in cols

    # Phase 7.6/8F columns on gex_snapshots
    cols = _existing_columns(temp_engine, "gex_snapshots")
    assert "sweep_data" in cols
    assert "owner_id" in cols


def test_init_db_is_idempotent(monkeypatch, temp_engine):
    """Running init_db() twice must not raise or corrupt schema."""
    monkeypatch.setattr("app.db.engine", temp_engine)
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=temp_engine))

    from app.db import init_db
    init_db()
    init_db()  # Second call must not raise

    with temp_engine.connect() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }
    assert "users" in tables
    assert "alembic_version" in tables


def test_init_db_preserves_existing_data(monkeypatch, temp_engine):
    """init_db() must not delete existing rows."""
    monkeypatch.setattr("app.db.engine", temp_engine)
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=temp_engine))

    from app.db import init_db

    # First init to create schema
    init_db()

    # Insert test data
    with temp_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, status, identity_source, created_at, updated_at) "
                "VALUES (:id, :status, :source, :created, :updated)"
            ),
            {
                "id": "test-preservation-user",
                "status": "active",
                "source": "upstox",
                "created": "2026-01-01 00:00:00",
                "updated": "2026-01-01 00:00:00",
            },
        )

    # Second init — must preserve data
    init_db()

    with temp_engine.connect() as conn:
        count = conn.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :id"),
            {"id": "test-preservation-user"},
        ).scalar()
    assert count == 1, "init_db() must not delete existing data"


def test_init_db_session_uses_same_engine(monkeypatch, temp_engine):
    """The backfill session in init_db() must use the current engine variable.

    This is critical for tests that monkeypatch the engine.
    """
    monkeypatch.setattr("app.db.engine", temp_engine)
    monkeypatch.setattr("app.db.SessionLocal", sessionmaker(bind=temp_engine))

    from app.db import init_db

    # Must not raise — the backfill session must see the tables
    init_db()

    with temp_engine.connect() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }
    assert "positions" in tables

    # Verify the backfill session could query without error
    from app.models import Position
    from sqlalchemy import select

    with temp_engine.connect() as conn:
        result = conn.execute(select(Position.user_id).distinct())
        assert result.fetchall() == []


def test_bootstrap_mode_flags_resolve_to_one_explicit_action():
    """``--verify`` must be a real selector, not inert CLI surface.

    Verification is the default, so ``--verify`` is the explicit spelling of
    the default mode; the point of this test is that the flag is read and maps
    to the same mode the bare command selects, while the other two flags map
    to their own modes.
    """
    from app.migrate import _bootstrap_mode, build_parser

    parser = build_parser()

    assert _bootstrap_mode(parser.parse_args(["bootstrap-lease"])) == ("verify", None)
    assert _bootstrap_mode(
        parser.parse_args(["bootstrap-lease", "--verify"])
    ) == ("verify", None)
    assert _bootstrap_mode(
        parser.parse_args(["bootstrap-lease", "--close-barrier"])
    ) == ("close_barrier", None)
    assert _bootstrap_mode(
        parser.parse_args(["bootstrap-lease", "--upgrade-protocol", "2"])
    ) == ("upgrade", 2)


def test_bootstrap_mode_flags_are_mutually_exclusive():
    """A second mode flag is refused by the parser, so one mode always wins."""
    from app.migrate import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["bootstrap-lease", "--verify", "--close-barrier"])
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["bootstrap-lease", "--verify", "--upgrade-protocol", "2"]
        )


# --- Third OpenCodeReview round: operator CLI and §8.3 helper boundaries -----


def test_alias_declaration_refuses_wildcards_and_accepts_literal_pairs(monkeypatch):
    """Wildcards are refused by the one check that needs to; literals group.

    The wildcard clause used to repeat ``not left or not right`` after an
    earlier block had already raised for exactly that condition, so the
    redundant half was dead and misleading. Only the character check remains;
    this test pins both sides of its behaviour.
    """
    import app.db as db_module
    from app._migration_lease import LeaseError

    monkeypatch.setattr(
        db_module.settings,
        "STRIKENOVA_MIGRATION_TARGET_ALIASES",
        "ep-x-pooler.eu.aws.neon.tech=ep-x.eu.aws.neon.tech",
    )
    assert db_module._declared_endpoint_aliases() == {
        "ep-x-pooler.eu.aws.neon.tech": {
            "ep-x-pooler.eu.aws.neon.tech",
            "ep-x.eu.aws.neon.tech",
        }
    }

    for invalid in (
        "*.example.com=direct.example.com",
        "db.example.com/path=direct.example.com",
        "db example.com=direct.example.com",
        "onlyone.example.com",
        "same.example.com=same.example.com",
    ):
        monkeypatch.setattr(
            db_module.settings, "STRIKENOVA_MIGRATION_TARGET_ALIASES", invalid
        )
        with pytest.raises(LeaseError) as exc:
            db_module._declared_endpoint_aliases()
        assert "STRIKENOVA_MIGRATION_TARGET_ALIASES" in str(exc.value)


class _ScalarConnection:
    """Connection double for the §8.3 Topology A restriction (no server)."""

    def __init__(self, sequence, *, table_present=True):
        self.sequence = sequence
        self.table_present = table_present
        self.queries = []
        self.executed = []
        self._last = None

    def execute(self, statement, params=None):
        text = str(statement)
        self.queries.append((text, dict(params or {})))
        if "to_regclass" in text:
            self._last = (1,) if self.table_present else (None,)
        elif "pg_get_serial_sequence" in text:
            self._last = (self.sequence,)
        else:
            self._last = (None,)
        return self

    def scalar(self):
        return self._last[0]

    def exec_driver_sql(self, statement, *args, **kwargs):
        self.executed.append(statement)
        return self


def test_sequence_lookup_is_bound_and_a_missing_sequence_fails_loudly(monkeypatch):
    """The catalog lookup binds the relation and a missing sequence refuses.

    The table name used to be interpolated into a SQL string literal. It now
    travels as a bind parameter, and a table that exists without the id
    sequence the §8.3 restriction applies to is a schema that does not meet
    the contract instead of a silently skipped revoke.
    """
    from app import db as db_module
    from app._migration_lease import LeaseError

    monkeypatch.setattr(db_module.settings, "STRIKENOVA_OWNER_ROLE", "")
    monkeypatch.setattr(
        db_module.settings, "STRIKENOVA_MIGRATOR_ROLE", "sn_test_migrator"
    )

    conn = _ScalarConnection("public.strategy_leg_exposures_id_seq")
    assert db_module.apply_migrator_privilege_restrictions(conn) == 4

    lookups = [
        (text, params)
        for text, params in conn.queries
        if "pg_get_serial_sequence" in text
    ]
    assert len(lookups) == 1
    statement, params = lookups[0]
    assert ":relation" in statement
    assert "public.strategy_leg_exposures" not in statement
    # ``pg_get_serial_sequence`` parses its argument as a textual name, so it
    # receives the canonical unquoted form. The identifier-quoted form is what
    # the DDL below uses (and what a future name needing quoting would need).
    assert params == {"relation": "public.strategy_leg_exposures"}
    assert any(
        "GRANT USAGE ON SEQUENCE public.strategy_leg_exposures_id_seq" in statement
        for statement in conn.executed
    )
    # The REVOKE/GRANT statements target the quoted relation, not the canonical
    # lookup form: the two roles are deliberately different.
    assert any(
        'REVOKE ALL ON SEQUENCE public."strategy_leg_exposures"' not in statement
        and "REVOKE ALL ON SEQUENCE public.strategy_leg_exposures_id_seq" in statement
        for statement in conn.executed
    )

    missing = _ScalarConnection(None)
    with pytest.raises(LeaseError) as exc:
        db_module.apply_migrator_privilege_restrictions(missing)
    assert "no id sequence" in str(exc.value)
    assert not [s for s in missing.executed if "SEQUENCE" in s]


def test_a_table_the_chain_never_created_is_still_skipped(monkeypatch):
    """Only a present table without a sequence is a contract failure."""
    from app import db as db_module

    monkeypatch.setattr(db_module.settings, "STRIKENOVA_OWNER_ROLE", "")
    monkeypatch.setattr(
        db_module.settings, "STRIKENOVA_MIGRATOR_ROLE", "sn_test_migrator"
    )
    conn = _ScalarConnection("public.strategy_leg_exposures_id_seq", table_present=False)

    assert db_module.apply_migrator_privilege_restrictions(conn) == 0
    assert conn.executed == []


def _operational_error(message: str, sqlstate: str = "08006"):
    from sqlalchemy.exc import OperationalError

    original = Exception(message)
    original.sqlstate = sqlstate
    return OperationalError("SELECT 1", {}, original)


def test_cli_never_prints_a_connection_string_when_engine_setup_fails(
    monkeypatch, capsys
):
    """Engine construction failures must be sanitized at the CLI boundary.

    ``_bootstrap_engine()`` used to run outside the command's exception
    handling, so a bad or unreachable URL escaped as a traceback whose message
    could contain the DSN (``create_engine`` echoes the URL it cannot parse).
    The module promises no command ever prints a connection string.
    """
    from app import db as db_module
    from app import migrate

    secret = "s3cret-engine-pw"

    def failing_engine():
        raise _operational_error(
            "connection to server failed for "
            f"postgresql://postgres:{secret}@127.0.0.1:1/postgres"
        )

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)

    for argv in (["bootstrap-lease"], ["status"]):
        assert migrate.main(argv) == 1
        captured = capsys.readouterr()
        printed = captured.out + captured.err
        assert secret not in printed
        assert "postgresql://" not in printed
        # Useful, safe diagnostics survive: the type and the SQLSTATE.
        assert "OperationalError" in printed
        assert "SQLSTATE 08006" in printed


def test_cli_preserves_an_import_error_detail(monkeypatch, capsys):
    """A missing driver names the module it could not import.

    The setup failure used to discard every message, which made
    ``No module named 'psycopg'`` indistinguishable from a wrong password. An
    ``ImportError`` cannot hand a driver a DSN, so its message is kept.
    """
    from app import db as db_module
    from app import migrate

    def failing_engine():
        raise ImportError("No module named 'psycopg'")

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)
    assert migrate.main(["status"]) == 1
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "ImportError" in printed
    assert "No module named 'psycopg'" in printed


def test_cli_redacts_a_url_in_a_settings_error(monkeypatch, capsys):
    """A settings failure keeps the reason but never the value it rejected.

    Settings validation echoes the offending value, so the message is the only
    way to learn *which* field is wrong — and also the one thing that can carry
    credentials. The URL is replaced; the field and the reason survive.
    """
    from app import db as db_module
    from app import migrate

    secret = "s3cret-settings-pw"

    def failing_engine():
        raise ValueError(
            "STRIKENOVA_MIGRATION_DATABASE_URL: Input should be a valid string, "
            f"got postgresql://postgres:{secret}@127.0.0.1:1/postgres"
        )

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)
    assert migrate.main(["status"]) == 1
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "ValueError" in printed
    assert "STRIKENOVA_MIGRATION_DATABASE_URL" in printed
    assert "Input should be a valid string" in printed
    assert "<url redacted>" in printed
    assert secret not in printed
    assert "postgresql://" not in printed


@pytest.mark.parametrize(
    "password",
    [
        "prefix)suffix",
        "prefix'suffix",
        "prefix)suffix'and\"more",
        "p%40ss%3Aword%29",
        "value)",
    ],
    ids=[
        "closing-paren",
        "single-quote",
        "mixed-punctuation",
        "percent-encoded",
        "trailing-paren",
    ],
)
def test_cli_redacts_a_credential_whose_password_contains_punctuation(
    monkeypatch, capsys, password
):
    """A password may contain ``)`` or ``'``; neither character ends the URL.

    The original pattern stopped at ``'"<>`` and ``)``, which is exactly where
    a real password can continue: the prefix was redacted and the remainder —
    for example ``)suffix@host/db`` — was printed, keeping the secret suffix.
    The matched token now runs to the next whitespace, so no part of the value
    can survive, while the field name and the validation reason still do.
    """
    from app import db as db_module
    from app import migrate

    def failing_engine():
        raise ValueError(
            "STRIKENOVA_MIGRATION_DATABASE_URL: Input should be a valid string, "
            f"got postgresql://postgres:{password}@127.0.0.1:1/postgres"
        )

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)

    assert migrate.main(["status"]) == 1

    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert password not in printed
    # No recognisable part of the credential-bearing token survives either.
    assert "postgresql://" not in printed
    assert "@127.0.0.1" not in printed
    assert "/postgres" not in printed
    assert "<url redacted>" in printed
    # The actionable part of the failure is untouched.
    assert "ValueError" in printed
    assert "STRIKENOVA_MIGRATION_DATABASE_URL" in printed
    assert "Input should be a valid string" in printed


def test_cli_keeps_the_diagnostic_text_around_a_redacted_url(monkeypatch, capsys):
    """A URL embedded in prose is removed; the surrounding advice is not."""
    from app import db as db_module
    from app import migrate

    def failing_engine():
        raise ValueError(
            "could not parse STRIKENOVA_MIGRATION_DATABASE_URL "
            "(postgresql://postgres:embed-pw@db.internal:5432/postgres) - "
            "check the migration settings"
        )

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)

    assert migrate.main(["status"]) == 1

    printed = "".join(capsys.readouterr())
    assert "embed-pw" not in printed
    assert "db.internal" not in printed
    assert "postgresql://" not in printed
    # Both the leading reason and the trailing remedy survive.
    assert "could not parse" in printed
    assert "check the migration settings" in printed


def test_cli_redacts_every_url_in_one_message(monkeypatch, capsys):
    """One message can quote two DSNs (runtime and migration identity)."""
    from app import db as db_module
    from app import migrate

    def failing_engine():
        raise ValueError(
            "runtime postgresql://u1:first-pw@h1:5432/db1 "
            "vs migration postgresql://u2:second-pw@h2:5432/db2"
        )

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)

    assert migrate.main(["status"]) == 1

    printed = "".join(capsys.readouterr())
    assert printed.count("<url redacted>") == 2
    assert "first-pw" not in printed
    assert "second-pw" not in printed
    assert "h1:5432" not in printed
    assert "h2:5432" not in printed
    assert "vs migration" in printed


def test_cli_leaves_a_url_free_settings_error_intact(monkeypatch, capsys):
    """Redaction must not turn an actionable message into a blank one."""
    from app import db as db_module
    from app import migrate

    def failing_engine():
        raise ValueError(
            "STRIKENOVA_MIGRATION_DATABASE_URL is empty; set it to the "
            "migration login"
        )

    monkeypatch.setattr(db_module, "_migration_engine", failing_engine)

    assert migrate.main(["status"]) == 1

    printed = "".join(capsys.readouterr())
    assert "is empty; set it to the migration login" in printed
    assert "STRIKENOVA_MIGRATION_DATABASE_URL" in printed
    assert "<url redacted>" not in printed


def test_sanitizer_fails_closed_when_a_scheme_cannot_be_attributed():
    """A bare ``://``-shaped token is dropped, never partially kept.

    ``_URL_LIKE`` needs a scheme letter, so ``://user:pw@host/db`` (no scheme)
    does not match it. The residual guard is what keeps such a token from
    reaching the terminal; it fails closed by discarding the remainder.
    """
    from app.migrate import _sanitized_setup_message

    message = _sanitized_setup_message(
        ValueError("driver said ://postgres:guard-pw@host/db (unattributed)")
    )
    assert "guard-pw" not in message
    assert "@host" not in message
    assert "driver said <url redacted>" in message


class _StatusRow:
    def __init__(self, mapping):
        self._mapping = mapping


class _StatusResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _StatusConnection:
    def __init__(self, row):
        self._row = row

    def execute(self, *args, **kwargs):
        return _StatusResult(self._row)

    def commit(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _StatusEngine:
    def __init__(self, row):
        self._row = row

    def connect(self):
        return _StatusConnection(self._row)

    def dispose(self):
        return None


def test_status_prints_only_the_documented_public_surface(monkeypatch, capsys):
    """``status`` must never expose the lease token or its stored hash."""
    from types import SimpleNamespace

    from app import _migration_lease, migrate

    columns = (
        "owner_fingerprint",
        "owner_role",
        "acquired_at",
        "expires_at",
        "released_at",
        "generation",
        "protocol_version",
    )
    row = _StatusRow({column: f"value-{column}" for column in columns})

    monkeypatch.setattr(migrate, "_bootstrap_engine", lambda: _StatusEngine(row))
    monkeypatch.setattr(
        _migration_lease,
        "read_protocol_info",
        lambda engine: SimpleNamespace(
            installed_version=1,
            min_supported_version=1,
            max_supported_version=1,
            barrier_state="open",
            bootstrap_state="ready",
        ),
    )

    assert migrate.main(["status"]) == 0

    printed = capsys.readouterr().out
    report = json.loads(printed)
    assert set(report) == {
        "installed_version",
        "min_supported_version",
        "max_supported_version",
        "barrier_state",
        "bootstrap_state",
        "lease_row",
    }
    assert set(report["lease_row"]) == set(columns)
    assert "token" not in printed
    assert "hash" not in printed


class _ExplodingEngine:
    """An engine whose ``connect()`` raises the supplied error."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def connect(self):
        raise self._error

    def dispose(self) -> None:
        return None


class _QueryFailingConnection:
    """A connection whose first ``execute`` raises the supplied error."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, *args, **kwargs):
        raise self._error


class _QueryFailingEngine:
    def __init__(self, error: BaseException) -> None:
        self._error = error

    def connect(self):
        return _QueryFailingConnection(self._error)

    def dispose(self) -> None:
        return None


def test_read_protocol_info_translates_an_absent_protocol_function():
    """42883 on ``lease_protocol_info_v1`` is SQLSTATE_MISSING, not a raw error.

    ``preflight`` and ``_bootstrap_mode`` refuse on SQLSTATE_MISSING, so this
    reader is where a never-created or dropped protocol function has to be
    translated into the bootstrap remedy. The existing 42883 test covered
    ``_cluster_system_identifier``, not this reader. A revoked function (42501)
    is still refused, but with its own SQLSTATE so the remedy stays accurate.
    """
    from app import _migration_lease as lease

    engine = _QueryFailingEngine(
        _operational_error("no function", "42883")
    )
    with pytest.raises(lease.LeaseError) as exc:
        lease.read_protocol_info(engine)
    assert exc.value.sqlstate == lease.SQLSTATE_MISSING
    assert "bootstrap-lease" in str(exc.value)

    engine = _QueryFailingEngine(_operational_error("permission denied", "42501"))
    with pytest.raises(lease.LeaseError) as exc:
        lease.read_protocol_info(engine)
    assert exc.value.sqlstate == "42501"
    assert "bootstrap-lease" not in str(exc.value)


def _credential_bearing_error(secret: str):
    return _operational_error(
        "relation migration_internal.migration_lease does not exist; the "
        f"server was postgresql://postgres:{secret}@127.0.0.1:1/postgres",
        "42P01",
    )


def test_cli_sanitizes_a_raw_sqlalchemy_error_from_the_status_query(
    monkeypatch, capsys
):
    """``status``'s unguarded lease-row SELECT must not escape as a traceback.

    ``read_protocol_info`` tolerates a missing function/table, but the raw
    ``SELECT ... FROM migration_internal.migration_lease`` below it does not: a
    dropped table raised a raw ``DBAPIError`` that ``main()`` did not catch, so
    an unhandled traceback could quote the DSN. The command boundary now
    reports the type and SQLSTATE only.
    """
    from types import SimpleNamespace

    from app import _migration_lease, migrate

    secret = "s3cret-lease-row-pw"
    monkeypatch.setattr(
        migrate,
        "_bootstrap_engine",
        lambda: _ExplodingEngine(_credential_bearing_error(secret)),
    )
    monkeypatch.setattr(
        _migration_lease,
        "read_protocol_info",
        lambda engine: SimpleNamespace(
            installed_version=1,
            min_supported_version=1,
            max_supported_version=1,
            barrier_state="open",
            bootstrap_state="ready",
        ),
    )

    assert migrate.main(["status"]) == 1

    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert secret not in printed
    assert "postgresql://" not in printed
    assert "status failed: OperationalError" in printed
    assert "SQLSTATE 42P01" in printed


def test_cli_sanitizes_a_raw_sqlalchemy_error_from_the_upgrade_path(
    monkeypatch, capsys
):
    """``upgrade`` runs Alembic, so its driver errors need the boundary too."""
    from app import db as db_module
    from app import migrate

    secret = "s3cret-upgrade-pw"

    def failing_upgrade(**_kwargs):
        raise _credential_bearing_error(secret)

    monkeypatch.setattr(db_module, "_run_alembic_migrations", failing_upgrade)

    assert migrate.main(["upgrade", "head"]) == 1

    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert secret not in printed
    assert "postgresql://" not in printed
    assert "upgrade failed: OperationalError" in printed
    assert "SQLSTATE 42P01" in printed


class _SequenceLookupConnection:
    """A connection double for the catalog-resolved Topology B grant."""

    def __init__(self, sequence_row) -> None:
        self._row = sequence_row
        self.statements: list[str] = []

    def exec_driver_sql(self, statement: str):
        from types import SimpleNamespace

        if statement == "SELECT current_user":
            return SimpleNamespace(scalar=lambda: "sn145_owner")
        self.statements.append(statement)
        return SimpleNamespace(scalar=lambda: None)

    def execute(self, statement, params=None):
        from types import SimpleNamespace

        return SimpleNamespace(first=lambda: self._row)


def test_topology_b_grant_targets_the_catalog_sequence(monkeypatch):
    """The real Topology B grant must not assume the conventional name."""
    from app import db as db_module

    monkeypatch.setattr(db_module.settings, "STRIKENOVA_OWNER_ROLE", "sn145_owner")
    monkeypatch.setattr(db_module.settings, "STRIKENOVA_MIGRATOR_ROLE", "sn145_migrator")
    conn = _SequenceLookupConnection(("public", "renamed_exposure_seq"))

    assert db_module.apply_migrator_backfill_grants(conn) == 4

    assert conn.statements[-1] == (
        'GRANT USAGE ON SEQUENCE "public"."renamed_exposure_seq" '
        'TO "sn145_migrator"'
    )
    assert not any("strategy_leg_exposures_id_seq" in s for s in conn.statements)


def test_topology_b_grant_fails_loudly_without_a_sequence(monkeypatch):
    """A table without an ``id`` sequence is a contract failure, not a skip."""
    from app import db as db_module
    from app._migration_lease import LeaseError

    monkeypatch.setattr(db_module.settings, "STRIKENOVA_OWNER_ROLE", "sn145_owner")
    monkeypatch.setattr(db_module.settings, "STRIKENOVA_MIGRATOR_ROLE", "sn145_migrator")
    conn = _SequenceLookupConnection(None)

    with pytest.raises(LeaseError) as exc:
        db_module.apply_migrator_backfill_grants(conn)

    assert exc.value.sqlstate == "45004"
    assert "no id sequence" in str(exc.value)
    assert not [statement for statement in conn.statements if "SEQUENCE" in statement]

import app.db as db_module


# ---------------------------------------------------------------------------
# Review 4854721576 — SQLite uri=on/off must match SQLAlchemy
# ---------------------------------------------------------------------------

def test_sqlite_uri_on_is_accepted_for_file_target(tmp_path):
    target = tmp_path / "uri_on.db"
    url = f"sqlite:///file:{target}?uri=on"
    identity = db_module._sqlite_target_identity(url)
    assert identity[1] == "file"


def test_sqlite_uri_on_is_accepted_for_shared_memory():
    url = "sqlite:///file:sharedmem_on?mode=memory&cache=shared&uri=on"
    identity = db_module._sqlite_target_identity(url)
    assert identity[1] == "memory"
    assert identity[2] == "shared"
    assert db_module._sqlite_declares_inert_memory(url) is False


def test_sqlite_uri_on_memory_without_uri_flag_still_detected():
    # mode=memory declared but uri is off -> inert declaration.
    url = "sqlite:///file:sharedmem_off?mode=memory&cache=shared&uri=off"
    assert db_module._sqlite_declares_inert_memory(url) is True


def test_sqlite_uri_maybe_still_rejected(tmp_path):
    url = f"sqlite:///file:{tmp_path / 'x.db'}?uri=maybe"
    with pytest.raises(Exception) as excinfo:
        db_module._sqlite_target_identity(url)
    assert "uri" in str(excinfo.value).lower()
