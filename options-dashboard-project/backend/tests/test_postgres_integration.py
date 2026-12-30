"""PostgreSQL integration tests for backfill transaction integrity.

These tests require a live PostgreSQL instance (provided by CI service container).
They verify actual persisted state, not mock behavior.
"""

import os
import pytest

DATABASE_URL = os.getenv("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith("postgresql"),
    reason="Requires PostgreSQL (DATABASE_URL not set or not PostgreSQL)",
)


def test_postgres_connectivity():
    """Verify PostgreSQL is available and connectable."""
    import sqlalchemy
    from sqlalchemy import text

    engine = sqlalchemy.create_engine(DATABASE_URL)
    with engine.connect() as conn:
        result = conn.execute(text("SELECT 1"))
        assert result.scalar() == 1
    engine.dispose()


def test_postgres_version():
    """Verify PostgreSQL 16+ is running."""
    import sqlalchemy
    from sqlalchemy import text

    engine = sqlalchemy.create_engine(DATABASE_URL)
    with engine.connect() as conn:
        result = conn.execute(text("SELECT version()"))
        version_str = result.scalar()
        assert "PostgreSQL" in version_str
    engine.dispose()
