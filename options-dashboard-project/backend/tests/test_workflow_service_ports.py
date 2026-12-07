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
