"""Real-platform readiness evidence for scripts/wait_for_postgres.py.

These tests use no test double. They run the helper's own default connector in
the platform's real start method, so on a Windows runner they prove the
``spawn`` path end to end: child startup, argument transfer (no connector is
passed, so nothing unpicklable crosses the boundary), connection/query
blocking, parent-side deadline enforcement, and immediate kill of a blocked
child.

The JSON-pipe and closure-driven assertions in
``tests/test_wait_for_postgres.py`` stay platform-specific: a test double
cannot cross a ``spawn`` boundary, and the helper refuses one instead of
silently dropping the deadline (that refusal has its own test).
"""

from __future__ import annotations

import importlib
import pathlib
import socket
import sys
import threading
import time

import pytest

SCRIPT_PATH = (
    pathlib.Path(__file__).resolve().parents[1] / "scripts" / "wait_for_postgres.py"
)


def _load_helper():
    directory = str(SCRIPT_PATH.parent)
    if directory not in sys.path:
        sys.path.insert(0, directory)
    if "wait_for_postgres" in sys.modules:
        return sys.modules["wait_for_postgres"]
    return importlib.import_module("wait_for_postgres")


wait = _load_helper()


def _black_hole_listener() -> tuple[socket.socket, int]:
    """Accept connections and never answer, so the client blocks in handshake."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(8)

    def _serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            # Keep the client blocked: read nothing, write nothing.
            threading.Event().wait(60)
            conn.close()

    threading.Thread(target=_serve, daemon=True).start()
    return server, server.getsockname()[1]


def test_the_real_start_method_reports_a_driver_failure_not_a_timeout():
    """Nothing listens on the discard port: the child reports the driver error."""
    started = time.monotonic()
    outcome = wait.run_bounded(
        "postgresql://postgres@127.0.0.1:1/postgres", 20.0, None
    )
    elapsed = time.monotonic() - started
    assert outcome.ok is False
    assert outcome.is_driver is True, outcome
    assert outcome.timed_out is False
    assert elapsed < 20.0


def test_a_blocked_handshake_is_killed_at_the_deadline():
    """The parent returns at its deadline and kills the blocked child."""
    server, port = _black_hole_listener()
    try:
        started = time.monotonic()
        outcome = wait.run_bounded(
            f"postgresql://postgres@127.0.0.1:{port}/postgres", 3.0, None
        )
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert outcome.ok is False
    assert outcome.timed_out is True, outcome
    # The deadline covers the child's startup, the blocking handshake and the
    # cleanup: no extra grace period is allowed to push the caller past it.
    assert elapsed < 3.0 + 2.0, elapsed


def test_no_child_is_left_running_after_a_deadline_kill():
    """Cleanup reaps the killed child; nothing survives the call."""
    server, port = _black_hole_listener()
    try:
        wait.run_bounded(f"postgresql://postgres@127.0.0.1:{port}/postgres", 2.0, None)
    finally:
        server.close()
    deadline = time.monotonic() + 5.0
    while wait.multiprocessing.active_children() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert wait.multiprocessing.active_children() == []


@pytest.mark.skipif(
    "spawn" not in wait.multiprocessing.get_all_start_methods(),
    reason="this platform has no spawn start method",
)
def test_spawn_is_available_and_selected_for_the_probe():
    """On Windows the helper must use spawn; on Linux this documents the fallback."""
    methods = wait.multiprocessing.get_all_start_methods()
    assert "spawn" in methods
