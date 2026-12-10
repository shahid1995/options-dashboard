"""Remove leftover restart-test scratch roots without signalling processes.

The restart module (``tests/test_issue145_pg_restart.py``) creates one
``i145pg*`` temporary root per scratch cluster and stops its own server in
fixture teardown. A failed or cancelled test can leave the root -- and, in the
worst case, a postmaster -- behind.

This cleanup deliberately does **not** enumerate or signal processes. The
previous step terminated every process whose command line merely contained a
scratch-root substring; that is not ownership evidence, and such a match can
be unrelated runner tooling that only references the path (review
4867522829). The test module itself already owns stopping its server through
``pg_ctl`` scoped to its exact data directory, plus pidfd-guarded signalling
of postmasters identified by an exact ``-D`` argument; nothing here may
duplicate that with a weaker rule.

What this script may safely do is ask PostgreSQL itself, per scratch root,
whether a server is running for that exact data directory (``pg_ctl status``
scoped to ``<root>/data``). A root is removed only when PostgreSQL proves it
is stopped (exit code 3) or was never initialised (no ``PG_VERSION``). Any
other answer -- running, unreadable, a missing ``pg_ctl``, a probe error --
keeps the root and reports why. It never signals a process, never scans
the process table, and always exits 0 so cleanup cannot mask the test result.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import tempfile

SCRATCH_PREFIX = "i145pg"

#: ``pg_ctl status`` exit codes documented for PostgreSQL 16: 0 means the
#: server is running and 3 means it is not. Anything else proves nothing.
PG_CTL_RUNNING = 0
PG_CTL_NOT_RUNNING = 3

#: Bound a single ``pg_ctl status`` probe so cleanup itself cannot hang.
PROBE_TIMEOUT_SECONDS = 30


def find_scratch_roots(temp_dir: pathlib.Path) -> list[pathlib.Path]:
    """Every ``i145pg*`` directory directly under ``temp_dir``."""
    return sorted(
        path
        for path in temp_dir.glob(f"{SCRATCH_PREFIX}*")
        if path.is_dir() and not path.is_symlink()
    )


def pg_ctl_status(pg_ctl: str, datadir: pathlib.Path) -> int | None:
    """Exit code of ``pg_ctl -D <datadir> status``, or ``None`` if unprovable.

    ``None`` covers every case where the question cannot be answered: no
    binary, an ``OSError`` launching it, or a timeout. Callers must treat
    ``None`` as "unknown", never as "stopped".
    """
    try:
        result = subprocess.run(
            [pg_ctl, "-D", str(datadir), "status"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.returncode


def root_is_removable(root: pathlib.Path, pg_ctl: str) -> bool:
    """True only when PostgreSQL proves no server owns this exact root.

    A root with no ``PG_VERSION`` was never initialised, so no postmaster can
    have started from it. Otherwise the proof is ``pg_ctl status`` exit code
    3 for that exact data directory -- the same scoped classification the
    restart fixture itself uses -- and nothing else.

    Race guard: a cancelled job can leave an ``initdb`` still writing the
    data directory while its ``PG_VERSION`` file already exists but the
    postmaster has not started, so ``pg_ctl status`` reports "not running"
    for a directory that is still in use. The caller therefore proves the
    root idle twice (see :func:`clean_scratch_roots`): a second probe plus
    an unchanged ``PG_VERSION`` modification time between probes. Any
    change keeps the root.
    """
    datadir = root / "data"
    if not (datadir / "PG_VERSION").is_file():
        return True
    return pg_ctl_status(pg_ctl, datadir) == PG_CTL_NOT_RUNNING


def _pg_version_stamp(root: pathlib.Path) -> float | None:
    """Modification time of ``<root>/data/PG_VERSION``, or ``None`` if absent."""
    try:
        return (root / "data" / "PG_VERSION").stat().st_mtime_ns
    except OSError:
        return None


def _root_still_idle(root: pathlib.Path, pg_ctl: str) -> bool:
    """Second idle proof for one root (see :func:`root_is_removable`)."""
    before = _pg_version_stamp(root)
    if not root_is_removable(root, pg_ctl):
        return False
    return _pg_version_stamp(root) == before


def clean_scratch_roots(
    temp_dir: pathlib.Path,
    pg_ctl: str,
    *,
    remove_tree=shutil.rmtree,
) -> tuple[list[pathlib.Path], list[pathlib.Path]]:
    """Remove every provably-stopped scratch root; keep the rest.

    Returns ``(removed, kept)``. A removal failure keeps the root in the
    ``kept`` list rather than propagating: cleanup must report, never fail
    the step that runs it.
    """
    removed: list[pathlib.Path] = []
    kept: list[pathlib.Path] = []
    for root in find_scratch_roots(temp_dir):
        if not _root_still_idle(root, pg_ctl):
            kept.append(root)
            continue
        try:
            remove_tree(root, ignore_errors=True)
        except OSError:
            kept.append(root)
            continue
        if root.exists():
            kept.append(root)
        else:
            removed.append(root)
    return removed, kept


def main() -> int:
    """Clean up and always exit 0: this step must not mask a test result."""
    bindir = (os.environ.get("ISSUE145_PG_BINDIR") or "").strip()
    pg_ctl = str(pathlib.Path(bindir) / "pg_ctl") if bindir else "pg_ctl"
    removed, kept = clean_scratch_roots(pathlib.Path(tempfile.gettempdir()), pg_ctl)
    print(f"removed {len(removed)} scratch root(s); kept {len(kept)}")
    for root in kept:
        print(f"kept (server state unproven or still running): {root}")
    return 0


if __name__ == "__main__":  # pragma: no cover - script entry point
    raise SystemExit(main())
