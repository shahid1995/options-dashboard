"""Regression checks for dependencies required by configured runtime backends."""

import re
from pathlib import Path

from sqlalchemy import create_engine


BACKEND_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_REQUIREMENTS = BACKEND_ROOT / "requirements.txt"
LOCKED_REQUIREMENTS = BACKEND_ROOT / "requirements-dev.txt"


def test_runtime_manifest_and_development_lock_pin_matching_binary_psycopg():
    """Runtime and hash-locked CI installs must include the same Psycopg pair."""
    runtime_text = RUNTIME_REQUIREMENTS.read_text(encoding="utf-8")
    lock_lines = LOCKED_REQUIREMENTS.read_text(encoding="utf-8").splitlines()

    match = re.search(
        r"(?m)^psycopg\[binary\]==([0-9]+(?:\.[0-9]+)*)$",
        runtime_text,
    )
    assert match is not None, "requirements.txt must declare psycopg[binary]"
    version = match.group(1)

    for pkg in ("psycopg", "psycopg-binary"):
        prefix = f"{pkg}=={version} "
        entry_start = next(
            (i for i, line in enumerate(lock_lines) if line.startswith(prefix)),
            None,
        )
        assert entry_start is not None, (
            f"requirements-dev.txt must pin {pkg} to runtime version {version}"
        )
        assert lock_lines[entry_start].endswith(chr(92)), (
            f"{pkg} lock entry must continue into its hash list"
        )
        assert lock_lines[entry_start + 1].startswith("    --hash=sha256:"), (
            f"{pkg} must have a hash-locked distribution"
        )


def test_sqlalchemy_postgresql_psycopg_dialect_loads_without_connecting():
    """Loading the production PostgreSQL dialect must not require a DB connection."""
    engine = create_engine("postgresql+psycopg://localhost/strikenova_test")
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "psycopg"
    finally:
        engine.dispose()
