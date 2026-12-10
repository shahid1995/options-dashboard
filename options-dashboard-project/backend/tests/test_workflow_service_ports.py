"""Service containers must never publish on a runner-wide interface.

Reviews 4810262908 and 4810262911: both PostgreSQL service definitions
published ``5432:5432``. A bare ``HOST:CONTAINER`` mapping with no host address
binds the container port on ``0.0.0.0`` of the runner for the life of the job,
so anything else on that runner (another container, a leftover process) can
reach the disposable database. Every workflow step connects over
``127.0.0.1`` and the health check runs ``pg_isready`` inside the container, so
the host side only ever needs the loopback address.

This module parses the workflow YAML and asserts that each published port is
pinned to a loopback host address, so a bare ``PORT:PORT`` binding cannot be
reintroduced silently. It reads files only: no runner, container, database or
credential is involved.
"""

from __future__ import annotations

import pathlib
import re

import yaml

#: ``tests/`` -> ``backend/`` -> ``options-dashboard-project/`` -> repository root.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]

#: GitHub only executes the repository-root ``.github/workflows``; the nested
#: copy is kept in step so one rule covers the whole tree.
WORKFLOW_DIRS = (
    REPO_ROOT / ".github" / "workflows",
    REPO_ROOT / "options-dashboard-project" / ".github" / "workflows",
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def _workflow_files() -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for directory in WORKFLOW_DIRS:
        files.extend(sorted(directory.glob("*.yml")))
        files.extend(sorted(directory.glob("*.yaml")))
    return files


def _published_ports():
    """Yield ``(path, job, service, mapping)`` for every published container port."""
    for path in _workflow_files():
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            continue
        for job_name, job in (document.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            for service_name, service in (job.get("services") or {}).items():
                if not isinstance(service, dict):
                    continue
                for mapping in service.get("ports") or []:
                    yield path, job_name, service_name, str(mapping).strip()


def test_workflow_files_are_discoverable():
    files = _workflow_files()
    assert files, "no workflow files found; the repository layout changed"
    names = {path.name for path in files}
    assert "postgres-compatibility.yml" in names
    assert "issue145-application-pg16.yml" in names


def test_both_postgres_service_definitions_publish_a_port():
    postgres = [
        (path, job, service, mapping)
        for path, job, service, mapping in _published_ports()
        if service == "postgres"
    ]
    # One live definition per PostgreSQL workflow, plus the kept-in-step copy.
    assert len(postgres) >= 3, postgres


def _non_loopback_mappings(ports) -> list[str]:
    offenders = []
    for path, job, service, mapping in ports:
        host = mapping.split(":", 1)[0]
        if host not in LOOPBACK_HOSTS:
            offenders.append(
                f"{path.name}: job {job!r} service {service!r} publishes "
                f"{mapping!r} on a non-loopback host"
            )
    return offenders


def test_published_container_ports_are_loopback_only():
    offenders = _non_loopback_mappings(_published_ports())
    assert not offenders, (
        "service ports must bind the host side to a loopback address "
        "(e.g. 127.0.0.1:5432:5432), not 0.0.0.0:\n" + "\n".join(offenders)
    )


def test_the_guard_detects_a_bare_port_binding(tmp_path):
    """A guard that cannot fail is not a guard.

    Write the pre-fix mapping into a throwaway workflow and prove the same
    extraction/rejection path that runs over the real files flags it.
    """
    workflow = tmp_path / "regression.yml"
    workflow.write_text(
        "jobs:\n"
        "  build:\n"
        "    services:\n"
        "      postgres:\n"
        "        image: postgres:16\n"
        "        ports:\n"
        "          - 5432:5432\n",
        encoding="utf-8",
    )

    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    service = document["jobs"]["build"]["services"]["postgres"]
    ports = [
        (workflow, "build", "postgres", str(mapping).strip())
        for mapping in service["ports"]
    ]

    offenders = _non_loopback_mappings(ports)
    assert len(offenders) == 1, offenders
    assert "5432:5432" in offenders[0]


def test_a_loopback_binding_is_accepted(tmp_path):
    workflow = tmp_path / "fixed.yml"
    workflow.write_text(
        "jobs:\n"
        "  build:\n"
        "    services:\n"
        "      postgres:\n"
        "        image: postgres:16\n"
        "        ports:\n"
        "          - 127.0.0.1:5432:5432\n",
        encoding="utf-8",
    )

    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    service = document["jobs"]["build"]["services"]["postgres"]
    ports = [
        (workflow, "build", "postgres", str(mapping).strip())
        for mapping in service["ports"]
    ]

    assert _non_loopback_mappings(ports) == []


# --- Windows readiness workflow (reviews 4867522850/72/78/88/95, 4867522841) ---
WIN_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
WORKFLOW = WIN_REPO_ROOT / ".github" / "workflows" / "windows-readiness.yml"
COMPAT_WORKFLOW = WIN_REPO_ROOT / ".github" / "workflows" / "postgres-compatibility.yml"
BACKEND = WIN_REPO_ROOT / "options-dashboard-project" / "backend"

HELPER = "options-dashboard-project/backend/scripts/wait_for_postgres.py"
TESTS_PORTABLE = "options-dashboard-project/backend/tests/test_wait_for_postgres.py"
TESTS_WINDOWS = "options-dashboard-project/backend/tests/test_wait_for_postgres_windows.py"
REQUIREMENTS = "options-dashboard-project/backend/requirements.txt"
REQUIREMENTS_DEV = "options-dashboard-project/backend/requirements-dev.txt"
WORKFLOW_REL = ".github/workflows/windows-readiness.yml"


def _win_document():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _win_on(document):
    # YAML 1.1 parses a bare ``on:`` key as boolean True.
    return document.get("on", document.get(True))


def _win_job(document):
    return document["jobs"]["readiness-windows"]


def _win_step_runs(document):
    return "\n".join(str(step.get("run", "")) for step in _win_job(document)["steps"])


# --- Trigger scope (4867522850) -------------------------------------------


def test_pull_request_trigger_is_scoped_to_helper_and_its_tests():
    triggers = _win_on(_win_document())["pull_request"]
    paths = triggers.get("paths") or []
    for expected in (HELPER, TESTS_PORTABLE, TESTS_WINDOWS, WORKFLOW_REL):
        assert expected in paths, expected
    # The dependency files the job installs are included, so an install
    # change re-proves the job instead of silently changing it.
    assert REQUIREMENTS in paths
    assert REQUIREMENTS_DEV in paths


def test_push_trigger_stays_on_release_branches_with_same_paths():
    """4867522872: release-only push is deliberate; PRs cover other branches.

    No repository policy names a feature/integration branch for this job's
    push trigger, and the pull_request trigger already runs it for changes
    proposed from any head branch. Widening push branches without that
    evidence would be guesswork, so the current design is kept and locked.
    """
    triggers = _win_on(_win_document())["push"]
    assert triggers.get("branches") == ["release/**"]
    paths = triggers.get("paths") or []
    assert HELPER in paths
    assert TESTS_WINDOWS in paths


# --- Bounded runner use (4867522878) ----------------------------------------


def test_job_has_timeout_and_concurrency():
    document = _win_document()
    timeout = _win_job(document).get("timeout-minutes")
    assert isinstance(timeout, int) and 0 < timeout <= 60, timeout
    concurrency = document.get("concurrency") or {}
    assert "group" in concurrency
    # A superseded revision's run may be cancelled; siblings use the same
    # group scheme (workflow + ref).
    assert concurrency.get("cancel-in-progress") is True
    assert "${{" in str(concurrency["group"])


# --- Pinned installs (4867522888) -------------------------------------------


def test_installs_use_exact_pins_not_bare_package_names():
    runs = _win_step_runs(_win_document())
    assert "psycopg[binary]" not in runs.replace("==3.3.9", "")
    assert '"psycopg[binary]"' not in runs
    assert "'psycopg[binary]'" not in runs
    assert "requirements.txt" in runs
    assert "requirements-dev.txt" in runs
    for line in runs.splitlines():
        stripped = line.strip()
        if "pip install" in stripped and "pytest" in stripped:
            # Any explicit pytest install must be an exact pin.
            assert "pytest==" in stripped, stripped


def test_pinned_versions_match_the_requirements_files():
    runs = _win_step_runs(_win_document())
    assert 'psycopg[binary]==3.3.9' not in runs  # the exact pin lives in requirements.txt
    requirements = (BACKEND / "requirements.txt").read_text(encoding="utf-8")
    assert "psycopg[binary]==3.3.9" in requirements
    dev = (BACKEND / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "pytest==9.1.1" in dev


# --- Collection-count guard (4867522895) --------------------------------------


def test_workflow_asserts_exact_collection_counts():
    runs = _win_step_runs(_win_document())
    assert "--collect-only" in runs
    assert "test_wait_for_postgres_windows.py" in runs
    assert "without_fork or without_any_process" in runs
    # The intended counts: 4 real-spawn tests, 3 portable cases.
    assert re.search(r"test_wait_for_postgres_windows\.py.{0,80}\b4\b", runs, re.S)
    assert re.search(r"without_fork or without_any_process.{0,80}\b3\b", runs, re.S)


def test_intended_groups_collect_the_asserted_counts():
    """Mirror the workflow guard against the real files (any platform)."""
    import subprocess
    import sys

    cases = (
        (["tests/test_wait_for_postgres_windows.py"], 4),
        (
            ["tests/test_wait_for_postgres.py", "-k", "without_fork or without_any_process"],
            3,
        ),
    )
    for args, expected in cases:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", *args],
            cwd=BACKEND,
            capture_output=True,
            text=True,
            check=False,
        )
        match = re.search(r"(\d+)(?:/\d+)? tests? collected", done.stdout)
        found = int(match.group(1)) if match else -1
        assert found == expected, (args, done.stdout[-500:], done.stderr[-500:])


def test_workflow_still_runs_both_suites():
    runs = _win_step_runs(_win_document())
    assert "tests/test_wait_for_postgres_windows.py" in runs
    assert "tests/test_wait_for_postgres.py" in runs
    assert "without_fork or without_any_process" in runs
    assert "windows-latest" in str(_win_job(_win_document()).get("runs-on"))


# --- Compatibility floor comment (4867522841) ---------------------------------

COMPAT_SELECTION = (
    "tests/test_postgres_compatibility.py",
    "tests/test_sqlite_postgres_migration.py",
    "tests/test_migrate_sqlite_to_postgres.py",
    "tests/test_rehearsal_ci_database.py",
    "tests/test_migration_hardening.py",
    "tests/test_migration_failure_injection.py",
    "tests/test_migration_large_rehearsal.py",
    "tests/test_day5_alembic_authority.py",
    "tests/test_day6_performance_baseline.py",
)


def test_compatibility_comment_counts_nine_files_and_floor_is_123():
    """4867522841: verify, do not assume.

    The workflow lists nine test files, its gate comment says nine, and the
    floor for the ``compatibility`` suite is 123 -- the exact ``--collect-only``
    population of those nine files (verified by collection in the review;
    the floor itself is a founder-protected value and is not changed here).
    """
    import json

    text = COMPAT_WORKFLOW.read_text(encoding="utf-8")
    for name in COMPAT_SELECTION:
        assert name in text, name
    assert len(COMPAT_SELECTION) == 9
    assert "nine files" in text
    floors = json.loads((BACKEND / "scripts" / "pytest_floors.json").read_text())
    assert floors["compatibility"] == 123



# --- Release-line triggers and pinned libpq5 (decisions 4810401153, 4809714510, 4810123859) ---

PG16_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "issue145-application-pg16.yml"


def _pg16_document():
    return yaml.safe_load(PG16_WORKFLOW.read_text(encoding="utf-8"))


def _pg16_on(document):
    on = document.get("on") or document.get(True) or {}
    return on


def test_pg16_push_covers_every_release_line():
    """4810401153: push runs on release/**, not only named integration branches."""
    branches = (_pg16_on(_pg16_document()).get("push") or {}).get("branches") or []
    assert "release/**" in branches, branches
    for required in ("main", "feat/strikenova-day35-portfolio-intelligence"):
        assert required in branches, branches


def test_pg16_pull_request_covers_every_release_base():
    """4809714510: PR bases are main, the feature base, and every release/**."""
    branches = (_pg16_on(_pg16_document()).get("pull_request") or {}).get("branches") or []
    assert "release/**" in branches, branches
    assert "release/production-paper-exit-hotfix-2026-11-25" not in branches, branches
    for required in ("main", "feat/strikenova-day35-portfolio-intelligence"):
        assert required in branches, branches


def test_pg16_libpq5_is_pinned_from_the_archive_not_apt():
    """4810123859: libpq5 comes from the pinned archive file, never floating apt."""
    text = PG16_WORKFLOW.read_text(encoding="utf-8")
    assert "LIBPQ5_DEB_SHA256" in text
    assert "libpq5_18.7-1.pgdg24.04+2_amd64.deb" in text
    assert "apt-get install -y --no-install-recommends libpq5" not in text
    assert "sudo dpkg -i \"$libpq_deb\"" in text


def test_regression_floor_equals_the_collected_eight_file_population():
    """The floor is the exact eight-file collection (312), never a guess."""
    import json
    import subprocess
    import sys

    selection = (
        "tests/test_migration_serialization.py",
        "tests/test_db_migration.py",
        "tests/test_migration_identity_separation.py",
        "tests/test_alembic_migrations.py",
        "tests/test_alembic_single_head.py",
        "tests/test_alembic_env_resolution.py",
        "tests/test_day5_alembic_authority.py",
        "tests/test_leg_exposure.py",
    )
    floors = json.loads((BACKEND / "scripts" / "pytest_floors.json").read_text())
    # 313 = the 312 pre-existing cases plus the one empty-table d49 case this
    # decision added to test_alembic_migrations.py; the floor follows the
    # collection, never the other way round.
    assert floors["regression"] == 313
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *selection],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )
    match = re.search(r"(\d+) tests collected", done.stdout)
    assert match and int(match.group(1)) == floors["regression"], done.stdout[-500:]
