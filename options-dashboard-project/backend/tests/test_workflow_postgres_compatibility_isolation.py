"""Structural guard for PostgreSQL CI environment isolation.

The dedicated journal-close database URL must reach only the concurrency
integration step. Exporting it through ``GITHUB_ENV`` would leak it to every
later step, including the compatibility/migration and guard suites.
"""

from __future__ import annotations

import pathlib

import yaml

_WORKFLOW_PATH = (
    pathlib.Path(__file__).resolve().parents[3]
    / ".github"
    / "workflows"
    / "postgres-compatibility.yml"
)


def _load_workflow() -> dict:
    return yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    workflow = _load_workflow()
    return workflow["jobs"]["postgres-compatibility"]["steps"]


def _step(name_fragment: str) -> dict:
    matches = [
        step
        for step in _steps()
        if name_fragment in str(step.get("name", ""))
    ]
    assert len(matches) == 1, (
        f"expected exactly one step containing {name_fragment!r}, found {len(matches)}"
    )
    return matches[0]


def test_postgres_compatibility_workflow_isolates_journal_close_database_url():
    provision = _step("Provision dedicated journal-close")
    integration = _step("Run PostgreSQL journal-close concurrency integration test")
    compatibility = _step("Run PostgreSQL compatibility and migration safety tests")
    regression = _step("Run journal-close and paper regression tests")

    step_id = provision.get("id")
    assert step_id == "provision-journal-close-postgres"
    output_name = "test_database_url"
    output_ref = "${{ steps.%s.outputs.%s }}" % (step_id, output_name)

    provision_run = str(provision.get("run", ""))
    assert "GITHUB_OUTPUT" in provision_run
    assert f"{output_name}=" in provision_run
    assert "GITHUB_ENV" not in provision_run
    assert "TEST_DATABASE_URL" not in provision_run
    assert "CREATE ROLE journal_close_test" in provision_run
    assert "CREATE DATABASE test_journal_close_test" in provision_run

    assert integration.get("env", {}).get("TEST_DATABASE_URL") == output_ref
    assert (
        integration.get("env", {}).get("STRIKENOVA_ENABLE_LOCAL_POSTGRES_CONCURRENCY_TEST")
        == "1"
    )

    assert output_ref not in str(compatibility)
    assert "TEST_DATABASE_URL" not in (compatibility.get("env") or {})

    assert output_ref not in str(regression)
    assert regression.get("env", {}).get("TEST_DATABASE_URL") == ""

    workflow = _load_workflow()
    assert "TEST_DATABASE_URL" not in (workflow.get("env") or {})
    assert "TEST_DATABASE_URL" not in (
        workflow["jobs"]["postgres-compatibility"].get("env") or {}
    )


def test_postgres_compatibility_workflow_includes_exit_all_concurrency_module():
    integration = _step("Run PostgreSQL journal-close concurrency integration test")
    run = str(integration.get("run", ""))
    assert "tests/test_exit_all_pg_concurrency.py" in run
