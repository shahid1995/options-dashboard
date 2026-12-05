"""Real PostgreSQL restart proof for the ADR-017/018 target identity.

The identity a guarded migration proves must survive a PostgreSQL process
restart (and a Neon compute suspend/wake) while still rejecting another
cluster or another database. This module proves that against a cluster it
creates and restarts itself.

Requirements and safety:

* Set ``ISSUE145_PG_BINDIR`` to a PostgreSQL **16.16** binary directory
  (``initdb``, ``pg_ctl``, ``postgres``). The module refuses any other
  ``server_version_num`` instead of quietly testing a different build.
* The module runs ``initdb`` in a pytest ``tmp_path`` and starts/restarts that
  scratch server only. It never restarts, writes to, or even connects to the
  cluster ``ISSUE145_PG_ADMIN_URL`` names, and never touches Neon, staging,
  production or Render.

Why a separate CI job rather than part of the shared suites: the integration,
regression and compatibility jobs use a PostgreSQL service container, which
they cannot restart (and must not, because the suites share it).
``.github/workflows/issue145-application-pg16.yml`` therefore runs this module
as its own isolated job with on-runner PostgreSQL 16.16 binaries, and the
runbook records it separately from the three service-container gates.

The module proves two lifecycles: a fresh preflight after the restart (the
migration path) and, more importantly, an **already-running runtime engine**
whose pooled connection the restart terminated and whose ``pool_pre_ping``
reconnection must be accepted against the identity the engine already held.
"""

from __future__ import annotations

import contextlib
import enum
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import psycopg
import pytest

from app import db as db_module
from app._migration_lease import LeaseError
from app.config import settings

BINDIR_ENV = "ISSUE145_PG_BINDIR"
REQUIRED_SERVER_VERSION_NUM = 160016

#: The pool configuration ``app.db._engine()`` gives the application runtime
#: engine. The reconnection proof uses the same values so the pool behaviour
#: under test (``pool_pre_ping`` recycling a connection the restarted server
#: terminated) is the behaviour the application actually has.
_RUNTIME_POOL_OPTIONS = dict(
    pool_size=5,
    max_overflow=10,
    pool_timeout=30,
    pool_recycle=1800,
    pool_pre_ping=True,
)

MIGRATOR_ROLE = "issue145_restart_migrator"
APP_ROLE = "issue145_restart_app"
TARGET_DATABASE = "issue145_restart_target"
OTHER_DATABASE = "issue145_restart_other"


def _configured_bindir() -> pathlib.Path:
    value = os.environ.get(BINDIR_ENV, "").strip()
    if not value:
        pytest.skip(
            f"{BINDIR_ENV} is not set; no restartable PostgreSQL 16.16 build",
            allow_module_level=True,
        )
    bindir = pathlib.Path(value)
    missing = [
        name for name in ("initdb", "pg_ctl", "postgres") if not (bindir / name).exists()
    ]
    if missing:
        pytest.skip(
            f"{BINDIR_ENV} does not contain {missing}",
            allow_module_level=True,
        )
    return bindir


BINDIR = _configured_bindir()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=180
    )


def _run_status(command: list[str]) -> subprocess.CompletedProcess:
    """Run a non-failing probe such as ``pg_ctl status``.

    Kept separate from :func:`_run` so the cleanup tests can inject a server
    state without also faking the commands that start and stop it.
    """
    return subprocess.run(command, capture_output=True, text=True, timeout=120)


#: ``pg_ctl status`` exit codes documented for PostgreSQL 16
#: (https://www.postgresql.org/docs/16/app-pg-ctl.html): 0 means the server is
#: running and 3 means it is not. 4 covers an unreadable data directory, and
#: any other result is a failure to report the state at all.
PG_CTL_NOT_RUNNING = 3
PG_CTL_UNREADABLE = 4


class _ClusterState(enum.Enum):
    """What the fixture proved about its own data directory, and no more.

    Only the two documented ``pg_ctl status`` exit codes classify a cluster.
    A probe that failed, timed out or answered anything else is
    :attr:`UNKNOWN`: it proves nothing about whether a postmaster still owns
    this data directory, so it must never be read as "not running".
    """

    RUNNING = "running"
    STOPPED = "stopped"
    UNKNOWN = "unknown"
    #: No ``PG_VERSION``: ``initdb`` never completed here, so no postmaster can
    #: have started from this directory.
    UNINITIALIZED = "uninitialized"


class _ClusterCleanupError(RuntimeError):
    """Cleanup could not establish that this fixture's own server stopped."""


#: How long cleanup keeps watching a ``pg_ctl`` launch that may still produce a
#: postmaster. ``pg_ctl status`` answers "not running" both when no server
#: exists and when the postmaster has not written ``postmaster.pid`` yet, so a
#: single probe after a launch whose waiter went away proves nothing.
_PENDING_LAUNCH_SECONDS = 10.0
_PENDING_LAUNCH_POLL_SECONDS = 0.05


#: The process table this module reads. A module-level seam so the cleanup
#: regressions can drive the real discovery code against a controlled tree
#: instead of only replacing the discovery function itself.
PROC_ROOT = pathlib.Path("/proc")


class _PidfdUnavailable(RuntimeError):
    """The mechanism needed to signal a process without a PID-reuse race."""


def _owned_postmaster_pids(datadir: pathlib.Path) -> set[int] | None:
    """The pids of postmasters started with exactly this data directory.

    ``pg_ctl start`` forks the postmaster and only then waits for it, so a
    launch that timed out can leave a child that has not written
    ``postmaster.pid`` yet: ``pg_ctl status`` cannot see it, but its command
    line still names this fixture's own ``-D`` directory. Matching that exact
    argument ties the process to this fixture, so a sibling test cluster or the
    shared CI service container is never included (and their backends, whose
    command line is ``postgres: ...``, never match ``postgres`` itself).

    Returns ``None`` where that question cannot be answered, so "unknown" is
    never read as "no postmaster". Unknown covers a missing or unreadable
    ``/proc``, a table with no process entries at all, and any process entry
    that cannot be read (an access failure says nothing about the rest of the
    table). A process that disappears mid-enumeration is not unknown: a
    process that no longer exists cannot be this fixture's postmaster.
    """
    proc = PROC_ROOT
    try:
        if not proc.is_dir():
            return None
        entries = list(proc.iterdir())
    except OSError:
        return None
    wanted = os.path.realpath(datadir)
    found: set[int] = set()
    process_entries = 0
    for entry in entries:
        if not entry.name.isdigit():
            continue
        process_entries += 1
        try:
            raw = (entry / "cmdline").read_bytes()
        except FileNotFoundError:
            # The process exited while the table was being read.
            continue
        except OSError:
            # Permission denied, or any other access failure: the answer is
            # unknown, never an empty set.
            return None
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not argv or pathlib.Path(argv[0]).name != "postgres":
            continue
        for index, argument in enumerate(argv[:-1]):
            if argument == "-D" and os.path.realpath(argv[index + 1]) == wanted:
                found.add(int(entry.name))
                break
    if process_entries == 0:
        # No process table was actually read, so nothing was proven.
        return None
    return found


def _open_pidfd(pid: int) -> int:
    """Pin *pid* so a recycled number can never be signalled instead.

    A pidfd refers to the process that existed when it was opened, not to the
    number it was given, so the signal that follows cannot reach a different
    process even if this one exits and its pid is reused.

    Raises :class:`ProcessLookupError` when the process is already gone and
    :class:`_PidfdUnavailable` when the platform cannot provide the safe
    mechanism, which makes the caller fail closed instead of falling back to
    ``os.kill`` on a bare pid.
    """
    opener = getattr(os, "pidfd_open", None)
    if opener is None or getattr(signal, "pidfd_send_signal", None) is None:
        raise _PidfdUnavailable(
            "this platform has no pidfd support (os.pidfd_open and "
            "signal.pidfd_send_signal are required)"
        )
    try:
        return opener(pid)
    except ProcessLookupError:
        raise
    except OSError as exc:
        raise _PidfdUnavailable(
            f"pidfd_open({pid}) is unavailable: {type(exc).__name__}: {exc}"
        ) from exc


def _send_signal_via_pidfd(fd: int, sig: int) -> None:
    """Signal the process the pidfd refers to, never a bare pid."""
    signal.pidfd_send_signal(fd, sig)


def _close_pidfd(fd: int) -> None:
    os.close(fd)


class _ScratchCluster:
    """A disposable PostgreSQL cluster this module may start and restart."""

    def __init__(self, root: pathlib.Path):
        self.root = root
        self.data = root / "data"
        self.log = root / "server.log"
        #: Set while a ``pg_ctl`` launch may still be producing a postmaster, so
        #: cleanup never reads one early "not running" answer as proof.
        self._launch_pending = False
        # Every step that can fail runs before the temporary socket directory
        # exists, so a construction failure cannot leak one: the fixture is
        # built before ``_running_cluster`` opens its cleanup scope, so nothing
        # else would ever remove that directory.
        self.port = _free_port()
        # The Unix-domain socket path has a hard length limit (107 bytes) and a
        # pytest ``tmp_path`` is already long, so the socket lives in its own
        # short temporary directory. Connections still use TCP on 127.0.0.1.
        self.socket_dir = pathlib.Path(tempfile.mkdtemp(prefix="i145pg"))

    # -- process control ---------------------------------------------------
    def _options(self) -> str:
        return (
            f"-p {self.port} -k {self.socket_dir} "
            "-c listen_addresses=127.0.0.1 -c fsync=off"
        )

    def initdb(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _run(
            [
                str(BINDIR / "initdb"),
                "-D",
                str(self.data),
                "-A",
                "trust",
                "-U",
                "postgres",
                "--no-sync",
                "--no-locale",
                "-E",
                "UTF8",
            ]
        )

    def _launch(self, command: list[str]) -> None:
        """Run a ``pg_ctl`` command that may start a postmaster.

        The postmaster is forked before ``pg_ctl`` waits for it, so a launch
        that times out or fails can still leave a child starting. That is what
        ``_launch_pending`` records: only once the launch reported success, or
        once it is proven that no process was spawned, may cleanup treat this
        data directory as stopped without checking further. ``OSError`` means
        the command never ran at all, so no child can exist.
        """
        self._launch_pending = True
        try:
            _run(command)
        except OSError:
            self._launch_pending = False
            raise
        else:
            self._launch_pending = False

    def start(self) -> None:
        self._launch(
            [
                str(BINDIR / "pg_ctl"),
                "-D",
                str(self.data),
                "-l",
                str(self.log),
                "-o",
                self._options(),
                "-w",
                "-t",
                "120",
                "start",
            ]
        )

    def restart(self) -> None:
        """Restart the server process, keeping the same data directory."""
        self._launch(
            [
                str(BINDIR / "pg_ctl"),
                "-D",
                str(self.data),
                "-l",
                str(self.log),
                "-o",
                self._options(),
                "-w",
                "-t",
                "120",
                "restart",
            ]
        )

    def _status(self) -> _ClusterState:
        """Classify *this* data directory's postmaster.

        ``pg_ctl status`` reads ``<data>/postmaster.pid`` for this data
        directory alone, so teardown can never stop a server the fixture does
        not own. Only the two documented exit codes are a classification: a
        probe that could not run, timed out or answered something else is
        :attr:`_ClusterState.UNKNOWN`, never "stopped", because it says
        nothing about whether a postmaster still owns this directory.
        """
        if not (self.data / "PG_VERSION").is_file():
            return _ClusterState.UNINITIALIZED
        try:
            result = _run_status(
                [str(BINDIR / "pg_ctl"), "-D", str(self.data), "status"]
            )
        except (OSError, subprocess.SubprocessError):
            return _ClusterState.UNKNOWN
        if result.returncode == 0:
            return _ClusterState.RUNNING
        if result.returncode == PG_CTL_NOT_RUNNING:
            return _ClusterState.STOPPED
        return _ClusterState.UNKNOWN

    def _settle_pending_launch(self) -> _ClusterState:
        """Classify a launch that may still be starting a postmaster.

        ``pg_ctl status`` answers "not running" for a data directory whose
        postmaster has not written ``postmaster.pid`` yet, so after a timed-out
        ``pg_ctl start`` one probe is not evidence. The launch is watched for a
        bounded time instead: a status that stops answering "not running" ends
        the wait immediately (the normal case, because the pid file appears as
        soon as the postmaster is up), and a postmaster that already exists but
        never publishes its pid file is asked to stop by pid. When neither the
        pid file nor any process for this data directory appears, no postmaster
        can exist and the answer is conclusive; when that cannot be
        established, the launch is reported as unproven rather than as stopped.
        """
        deadline = time.monotonic() + _PENDING_LAUNCH_SECONDS
        pids: set[int] | None = None
        while True:
            state = self._status()
            if state in (_ClusterState.RUNNING, _ClusterState.UNINITIALIZED):
                return state
            # A launch that cannot be classified from ``pg_ctl status`` 
            # (STOPPED because no pid file exists yet, or UNKNOWN because the
            # probe failed) is classified from process ownership instead: the
            # exact ``-D`` argument ties a postmaster to this fixture.
            pids = _owned_postmaster_pids(self.data)
            if pids is not None and not pids:
                return _ClusterState.STOPPED
            if time.monotonic() >= deadline:
                break
            time.sleep(_PENDING_LAUNCH_POLL_SECONDS)
        if pids is None:
            # No pid file and no way to look for the process itself.
            return _ClusterState.UNKNOWN
        if self._stop_owned_postmasters(pids):
            return _ClusterState.STOPPED
        return _ClusterState.UNKNOWN

    def _stop_owned_postmasters(self, pids: set[int]) -> bool:
        """Stop postmasters whose ``-D`` is this fixture's own directory.

        Fail closed. A pid is signalled only when all of the following hold:

        1. a pidfd can be opened for it, which pins *that* process, so a pid
           reused after the process exits can never be signalled instead;
        2. the process the pidfd refers to is still discovered with exactly
           this fixture's ``-D`` argument (re-read after the pidfd was opened);
        3. ``SIGINT`` can be delivered through the pidfd.

        Where any of those cannot be established — no pidfd support, an
        unreadable ``/proc``, a process whose ownership no longer matches —
        nothing is signalled and ``False`` is returned, so the caller reports
        cleanup failure and keeps the socket directory. ``SIGINT`` is the
        *fast* shutdown request (``pg_ctl stop -m fast``); ``SIGTERM`` asks for
        *smart* shutdown, which waits for connected clients and can therefore
        outlive this bounded wait. Nothing here uses ``SIGKILL`` or a
        process-name lookup.
        """
        for pid in sorted(pids):
            try:
                fd = _open_pidfd(pid)
            except _PidfdUnavailable:
                return False
            except ProcessLookupError:
                # The process already exited: never signal it.
                continue
            try:
                current = _owned_postmaster_pids(self.data)
                if current is None:
                    # Ownership cannot be re-established: do not signal.
                    return False
                if pid not in current:
                    # It exited (or was never this fixture's): nothing to send.
                    continue
                try:
                    _send_signal_via_pidfd(fd, signal.SIGINT)
                except ProcessLookupError:
                    # It exited between the check and the signal.
                    continue
                except OSError:
                    return False
            finally:
                _close_pidfd(fd)
        deadline = time.monotonic() + _PENDING_LAUNCH_SECONDS
        while True:
            remaining = _owned_postmaster_pids(self.data)
            if remaining is None:
                return False
            if not remaining:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_PENDING_LAUNCH_POLL_SECONDS)

    def _shutdown(self) -> str | None:
        """Ask this data directory's server to stop; describe a failure.

        Scoped to this fixture's own ``-D`` data directory, so it can only
        reach the postmaster this fixture started. It never uses ``SIGKILL``.
        The returned diagnostic is reported only when the shutdown cannot be
        verified afterwards: a stop command that errored while the server did
        stop is not a cleanup failure.
        """
        try:
            _run(
                [
                    str(BINDIR / "pg_ctl"),
                    "-D",
                    str(self.data),
                    "-m",
                    "fast",
                    "-w",
                    "-t",
                    "60",
                    "stop",
                ]
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"pg_ctl stop raised {type(exc).__name__}: {exc}"
        return None

    def stop(self) -> None:
        """Stop this fixture's own server, then drop its socket directory.

        The state is the server's own, not a flag set after ``start``
        returned: a ``pg_ctl start`` that failed or timed out may still have
        left a postmaster running, and a flag would leak that process.

        A running server is stopped; a server whose state cannot be read gets
        the same bounded, fixture-scoped shutdown as a best effort. The
        shutdown is then verified, and cleanup fails with
        :class:`_ClusterCleanupError` while the server is still running or its
        state is still unknown, so a test cannot appear green with its server
        alive. A stop command that reported an error but left the server
        stopped is a success.

        Idempotent: a second call finds a stopped server and runs nothing. The
        socket directory is removed only after the shutdown attempt and its
        verification, and always, including on failure — except when a launch
        that could not be ruled out may still own it.

        A pending launch is protected whatever the first probe answers. One
        "not running" answer is not proof after a launch whose waiter went
        away (the postmaster may not have written ``postmaster.pid`` yet), and
        neither is an UNKNOWN probe. ``pg_ctl stop`` reaches a server only
        through that pid file, so a launch that cannot be classified is
        resolved through exact process ownership instead.

        The pending flag is cleared only when the cluster is conclusively
        stopped or was proven never to have started. When cleanup fails closed
        it stays set, so a second attempt cannot mistake an unproven launch for
        a settled one and remove sockets a live postmaster may still use.

        That protection covers an exception as well as a problem the cleanup
        recorded itself: a failing pidfd close or any other error inside the
        cleanup proves no more about a pending launch than an UNKNOWN probe
        does, so the sockets are kept and the flag stays set for a retry.
        """
        problems: list[str] = []
        keep_sockets = False
        settled = False
        try:
            state = self._status()
            reported = None
            if self._launch_pending:
                state = self._settle_pending_launch()
                if state is _ClusterState.UNKNOWN:
                    # ``pg_ctl stop`` finds a server through
                    # ``postmaster.pid``, so it cannot address this case, and
                    # its "not running" answer would be the same non-proof
                    # again. The launch is reported as unproven and the socket
                    # directory is kept rather than removed while a postmaster
                    # may still be using it.
                    keep_sockets = True
                    problems.append(
                        f"the scratch cluster at {self.data} could not be "
                        "confirmed stopped: a launch may still be starting a "
                        "postmaster that cannot be tied to this fixture"
                    )
            if not problems and state in (
                _ClusterState.RUNNING,
                _ClusterState.UNKNOWN,
            ):
                reported = self._shutdown()
                state = self._status()
            if not problems and state not in (
                _ClusterState.STOPPED,
                _ClusterState.UNINITIALIZED,
            ):
                detail = f"state after the shutdown attempt is {state.value}"
                if reported is not None:
                    detail += f" ({reported})"
                problems.append(
                    f"the scratch cluster at {self.data} could not be confirmed "
                    f"stopped: {detail}"
                )
            settled = not problems and state in (
                _ClusterState.STOPPED,
                _ClusterState.UNINITIALIZED,
            )
        except Exception as exc:  # keep the caller's exception authoritative
            problems.append(
                "the scratch cluster cleanup itself failed: "
                f"{type(exc).__name__}: {exc}"
            )
        finally:
            if settled:
                self._launch_pending = False
            elif self._launch_pending:
                # An unsettled launch keeps its socket directory whatever
                # interrupted the cleanup. An exception raised while stopping
                # the postmaster (a failing pidfd close included) is not
                # evidence that it stopped, and the sockets it may still be
                # using must survive for the next attempt to settle.
                keep_sockets = True
            if not keep_sockets:
                shutil.rmtree(self.socket_dir, ignore_errors=True)
        if problems:
            raise _ClusterCleanupError("; ".join(problems))

    # -- SQL helpers -------------------------------------------------------
    @property
    def admin_url(self) -> str:
        return f"postgresql://postgres@127.0.0.1:{self.port}/postgres"

    def admin_url_for(self, database: str = "postgres") -> str:
        return f"postgresql://postgres@127.0.0.1:{self.port}/{database}"

    def admin_exec(self, statement: str, *, database: str = "postgres") -> None:
        """Run an admin statement in ``database``.

        Function ACLs live in each database's own ``pg_proc``, so a grant or
        revoke must name the database the guarded connections actually use.
        """
        with psycopg.connect(self.admin_url_for(database), autocommit=True) as conn:
            conn.execute(statement)

    def scalar(self, statement: str):
        with psycopg.connect(self.admin_url) as conn:
            return conn.execute(statement).fetchone()[0]

    def provision_target(self) -> None:
        """Create the two logins and the target database this module proves."""
        version = int(self.scalar("SHOW server_version_num"))
        if version != REQUIRED_SERVER_VERSION_NUM:
            raise AssertionError(
                "the restart proof requires PostgreSQL 16.16 "
                f"(server_version_num {REQUIRED_SERVER_VERSION_NUM}), got {version}"
            )
        self.admin_exec(f"CREATE ROLE {MIGRATOR_ROLE} LOGIN")
        self.admin_exec(f"CREATE ROLE {APP_ROLE} LOGIN")
        self.admin_exec(f"CREATE DATABASE {TARGET_DATABASE} OWNER postgres")

    def role_url(self, role: str, database: str = TARGET_DATABASE) -> str:
        return (
            f"postgresql+psycopg://{role}@127.0.0.1:{self.port}/{database}"
        )

    @property
    def migrator_url(self) -> str:
        return self.role_url(MIGRATOR_ROLE)

    @property
    def app_url(self) -> str:
        return self.role_url(APP_ROLE)

    def postmaster_start_epoch_us(self) -> int:
        return int(
            self.scalar(
                "SELECT (extract(epoch from pg_postmaster_start_time()) "
                "* 1000000)::bigint"
            )
        )


def _configure(monkeypatch, cluster: _ScratchCluster) -> None:
    """Point the guarded configuration at this scratch cluster only."""
    monkeypatch.setattr(settings, "DATABASE_URL", cluster.app_url)
    monkeypatch.setattr(
        settings, "STRIKENOVA_MIGRATION_DATABASE_URL", cluster.migrator_url
    )
    monkeypatch.setattr(settings, "STRIKENOVA_OWNER_ROLE", "")
    monkeypatch.setattr(settings, "STRIKENOVA_MIGRATOR_ROLE", MIGRATOR_ROLE)
    monkeypatch.setattr(settings, "STRIKENOVA_RUNTIME_ROLE", APP_ROLE)
    monkeypatch.setattr(settings, "MIGRATION_LEASE_TTL_SECONDS", 300.0)
    monkeypatch.setattr(settings, "MIGRATION_LEASE_WAIT_SECONDS", 180.0)
    monkeypatch.setattr(settings, "MIGRATION_LEASE_LOCK_TIMEOUT_MS", 5000)


@pytest.fixture(autouse=True)
def _reset_runtime_reference():
    """Never let one test's proven target authorize the next test."""
    saved = db_module._RUNTIME_TARGET_SIGNATURE[0]
    db_module._RUNTIME_TARGET_SIGNATURE[0] = None
    yield
    db_module._RUNTIME_TARGET_SIGNATURE[0] = saved


def _note_cleanup_failure(exc: BaseException, cleanup: BaseException) -> None:
    """Attach a cleanup failure to the exception that caused the cleanup.

    The original exception stays the raised exception; the cleanup failure is
    visible as an exception note instead of being silently dropped.
    """
    note = f"scratch cluster cleanup also failed: {type(cleanup).__name__}: {cleanup}"
    add_note = getattr(exc, "add_note", None)
    if add_note is not None:
        add_note(note)
        return
    # Supported Python versions before ``BaseException.add_note``.
    notes = getattr(exc, "cleanup_failures", None)
    if notes is None:
        notes = []
        setattr(exc, "cleanup_failures", notes)
    notes.append(note)


@contextlib.contextmanager
def _running_cluster(root: pathlib.Path):
    """Initialize, start, and always tear down one scratch cluster.

    The cleanup scope opens *before* ``initdb``: a failed initialization, a
    ``pg_ctl start`` that fails or times out after the postmaster began, a
    provisioning failure and a failing test all run the same teardown.

    A cleanup failure never replaces the test or setup exception: the original
    exception is re-raised with the cleanup failure attached as an exception
    note. When the body succeeded but cleanup cannot confirm that the server
    stopped, the cleanup failure is raised, so the test cannot appear green.
    """
    scratch = _ScratchCluster(root)
    try:
        scratch.initdb()
        scratch.start()
        yield scratch
    except BaseException as exc:
        try:
            scratch.stop()
        except BaseException as cleanup_exc:
            _note_cleanup_failure(exc, cleanup_exc)
        raise
    else:
        scratch.stop()


@pytest.fixture
def cluster(tmp_path):
    with _running_cluster(tmp_path / "cluster") as scratch:
        scratch.provision_target()
        yield scratch


def _assert_sqlstate(exc: pytest.ExceptionInfo, state: str) -> None:
    if not isinstance(exc.value, LeaseError):
        raise AssertionError(f"expected LeaseError, got {type(exc.value)!r}")
    if exc.value.sqlstate != state:
        raise AssertionError(
            f"expected SQLSTATE {state}, got {exc.value.sqlstate}: {exc.value}"
        )


def test_target_identity_survives_a_real_postmaster_restart(cluster, monkeypatch):
    """A restart changes the start time but not the proven target identity."""
    _configure(monkeypatch, cluster)

    engine = db_module._migration_engine()
    try:
        with engine.connect() as conn:
            before = db_module._logical_target_identity(conn)
            conn.rollback()
    finally:
        engine.dispose()

    started_before = cluster.postmaster_start_epoch_us()
    cluster.restart()
    started_after = cluster.postmaster_start_epoch_us()
    if started_after <= started_before:
        raise AssertionError(
            "the restarted server did not publish a later postmaster start time: "
            f"{started_after} <= {started_before}"
        )

    # A brand-new migration engine re-runs the full preflight after the
    # restart: the migration connection must be accepted for the same target.
    engine = db_module._migration_engine()
    try:
        published = db_module._RUNTIME_TARGET_SIGNATURE[0]
        with engine.connect() as conn:
            after = db_module._logical_target_identity(conn)
            # The per-connection guard on an already-proven engine accepts it.
            if conn.exec_driver_sql("SELECT 1").scalar() != 1:
                raise AssertionError("the migration connection did not work")
    finally:
        engine.dispose()

    if after != before:
        raise AssertionError(
            "the target identity changed across a restart: "
            f"{before!r} != {after!r}"
        )
    if published != before:
        raise AssertionError(
            "preflight published a different runtime identity after the restart: "
            f"{published!r} != {before!r}"
        )
    if started_after in published:
        raise AssertionError(
            "the postmaster start time leaked into the identity: "
            f"{published!r} contains {started_after}"
        )

    # A new runtime connection against the re-proven target is accepted.
    runtime = db_module._create_runtime_engine(cluster.app_url)
    try:
        with runtime.connect() as conn:
            if conn.exec_driver_sql("SELECT 1").scalar() != 1:
                raise AssertionError("the runtime connection did not work")
            conn.rollback()
    finally:
        runtime.dispose()


def test_running_runtime_engine_reconnects_after_a_real_restart(cluster, monkeypatch):
    """An engine that already holds the proof reconnects after a restart.

    This is the application's real lifecycle: the runtime engine exists from
    import time, startup preflight publishes ``_RUNTIME_TARGET_SIGNATURE`` once,
    and the connection SQLAlchemy opens after a restart terminated the pooled
    one is checked against that same reference. The test therefore refuses to
    re-run ``_migration_engine()``, ``_verify_logical_target()`` or any
    application startup after the restart (both helpers are replaced by
    fail-fast stubs), so a reconnection that silently depended on a fresh
    startup proof fails instead of passing.
    """
    from sqlalchemy import event

    _configure(monkeypatch, cluster)

    # 1. The runtime engine exactly as the application builds it at import
    #    time: before startup preflight publishes the proof, with the real
    #    pool options and identity listener, and with no connection checked
    #    out yet.
    runtime = db_module._create_runtime_engine(
        cluster.app_url, **_RUNTIME_POOL_OPTIONS
    )
    connected_pids: list[int] = []

    @event.listens_for(runtime, "connect")
    def _record_new_dbapi_connection(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SELECT pg_backend_pid()")
            connected_pids.append(int(cursor.fetchone()[0]))
        finally:
            cursor.close()
            dbapi_connection.rollback()

    # Observe the identity the runtime guard itself computes on each new
    # connection, so the test reads the comparison input instead of assuming it.
    guard_identities: list[tuple[str, int, str]] = []
    original_dbapi_identity = db_module._dbapi_logical_identity

    def _record_guard_identity(cursor):
        value = original_dbapi_identity(cursor)
        guard_identities.append(tuple(value))
        return value

    monkeypatch.setattr(db_module, "_dbapi_logical_identity", _record_guard_identity)

    try:
        # 2. The single startup preflight the application performs, now that
        #    the runtime engine already exists. Nothing may be published
        #    before it runs, or the ordering being proven is not the real one.
        if db_module._RUNTIME_TARGET_SIGNATURE[0] is not None:
            raise AssertionError(
                "the runtime identity reference must not be published before "
                "startup preflight runs"
            )
        preflight = db_module._migration_engine()
        try:
            proven = db_module._RUNTIME_TARGET_SIGNATURE[0]
        finally:
            preflight.dispose()
        if proven is None:
            raise AssertionError("startup preflight did not publish a runtime identity")
        # Keep the exact object, not a copy: a republished identity is a different
        # object, so this proves the reconnection was accepted against the
        # pre-restart reference rather than a freshly published one.
        proven_reference = db_module._RUNTIME_TARGET_SIGNATURE[0]
        proven_identity = tuple(proven_reference)

        # 3. The runtime engine's first connection, made only after the proof
        #    was published.
        with runtime.connect() as conn:
            before_pid = int(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar())
            before_started = db_module._postmaster_start_epoch_us(conn)
            before_identity = db_module._logical_target_identity(conn)
            conn.rollback()
        if before_identity != proven_identity:
            raise AssertionError(
                "the runtime engine did not connect to the proven target: "
                f"{before_identity!r} != {proven_identity!r}"
            )
        # ``connect()`` returned the connection to the pool, so exactly one
        # pooled DBAPI connection exists and there is no second connect event.
        if connected_pids != [before_pid]:
            raise AssertionError(
                f"expected one pooled connection, saw {connected_pids!r}"
            )

        # 3. Restart under the live engine. Nothing may re-prove the target.
        def _forbidden(*_args, **_kwargs):
            raise AssertionError(
                "the reconnection must not re-run preflight or application startup"
            )

        monkeypatch.setattr(db_module, "_verify_logical_target", _forbidden)
        monkeypatch.setattr(db_module, "_migration_engine", _forbidden)

        cluster.restart()

        # 4. Same engine object, no dispose and no republish: pool_pre_ping has
        #    to detect the terminated pooled connection and open a new DBAPI
        #    connection, which the runtime listener then accepts against the
        #    identity proven before the restart.
        with runtime.connect() as conn:
            after_pid = int(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar())
            if conn.exec_driver_sql("SELECT 1").scalar() != 1:
                raise AssertionError("the reconnected runtime session did not work")
            after_started = db_module._postmaster_start_epoch_us(conn)
            after_identity = db_module._logical_target_identity(conn)
            conn.rollback()

        if db_module._RUNTIME_TARGET_SIGNATURE[0] is not proven_reference:
            raise AssertionError(
                "the runtime identity reference was republished after the restart; "
                "the reconnection must be accepted against the pre-restart proof"
            )
        if db_module._RUNTIME_TARGET_SIGNATURE[0] != proven_identity:
            raise AssertionError(
                "the runtime identity reference changed across the restart: "
                f"{db_module._RUNTIME_TARGET_SIGNATURE[0]!r} != {proven_identity!r}"
            )
        if len(connected_pids) != 2:
            raise AssertionError(
                "expected exactly one new DBAPI connection after the restart, "
                f"saw {connected_pids!r}"
            )
        if connected_pids[0] == connected_pids[1]:
            raise AssertionError(
                "the stale pooled connection was reused instead of replaced: "
                f"backend pid {connected_pids[0]} survived the restart"
            )
        if after_pid != connected_pids[1]:
            raise AssertionError(
                "the checked-out connection is not the newly opened DBAPI "
                f"connection ({after_pid} != {connected_pids[1]})"
            )
        # The listener ran on both connections and computed the pre-restart
        # identity each time; the second entry is the reconnection's check.
        if guard_identities != [proven_identity, proven_identity]:
            raise AssertionError(
                "the runtime listener did not check the reconnection against "
                f"the pre-restart identity: {guard_identities!r}"
            )
        if after_identity != proven_identity:
            raise AssertionError(
                "the reconnected target identity differs from the proven one: "
                f"{after_identity!r} != {proven_identity!r}"
            )
        if after_started <= before_started:
            raise AssertionError(
                "the restart did not publish a later postmaster start time: "
                f"{after_started} <= {before_started}"
            )
    finally:
        runtime.dispose()


def test_construction_time_capture_mutation_is_detected(cluster, monkeypatch):
    """A guard that freezes the proof when the engine is built must fail here.

    The application builds its runtime engine at import time, before startup
    preflight publishes ``_RUNTIME_TARGET_SIGNATURE``, so a listener that
    snapshots the reference at construction holds ``None`` for its lifetime —
    and ``app.db`` only *computes* an identity when it has an expected value.
    This control installs exactly that mutation and runs the lifecycle the real
    test runs: the engine is created before preflight, connects after the proof
    is published, survives a restart and reconnects. The mutation performs no
    comparison at all, so the real test's requirement that both connections be
    checked against the pre-restart proof fails.

    With the previous ordering (engine created *after* preflight) the same
    mutation captured a valid proof and looked correct, which is why the
    reconnection test now builds the engine first.
    """
    from sqlalchemy import event

    _configure(monkeypatch, cluster)
    captured_at_construction: list = []
    compared: list[tuple[str, int, str]] = []

    def _install_capturing_guard(
        engine_, _runtime_role, _migrator_role, *, target_proof_connection=False
    ):
        # The mutation is the construction-time capture, not the proof bypass:
        # the flag is accepted to mirror the production hook and deliberately
        # ignored, so this guard never gets the target-proof path either.
        captured = db_module._RUNTIME_TARGET_SIGNATURE[0]
        captured_at_construction.append(captured)

        @event.listens_for(engine_, "connect")
        def _guard(dbapi_connection, _record):
            if captured is None:
                # The defect: nothing to compare against, so no identity is read.
                return
            cursor = dbapi_connection.cursor()
            try:
                observed = db_module._dbapi_logical_identity(cursor)
            finally:
                cursor.close()
                dbapi_connection.rollback()
            compared.append(tuple(observed))
            if observed != captured:
                db_module._raise_config_error(
                    "the construction-time capture refused the connection"
                )

    monkeypatch.setattr(
        db_module, "_install_runtime_identity_guard", _install_capturing_guard
    )

    runtime = db_module._create_runtime_engine(
        cluster.app_url, **_RUNTIME_POOL_OPTIONS
    )
    try:
        if captured_at_construction != [None]:
            raise AssertionError(
                "the mutation must capture the unproven reference at "
                f"construction, captured {captured_at_construction!r}"
            )
        preflight = db_module._migration_engine()
        try:
            proven = db_module._RUNTIME_TARGET_SIGNATURE[0]
        finally:
            preflight.dispose()
        if proven is None:
            raise AssertionError("startup preflight did not publish a runtime identity")

        with runtime.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        cluster.restart()
        with runtime.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
    finally:
        runtime.dispose()

    if compared:
        raise AssertionError(
            "the mutation compared identities, so it does not reproduce the "
            f"defect: {compared!r}"
        )


def test_other_database_in_the_same_cluster_is_still_refused(cluster, monkeypatch):
    """Restart stability must not blur two databases of one cluster."""
    _configure(monkeypatch, cluster)
    engine = db_module._migration_engine()
    engine.dispose()
    published = db_module._RUNTIME_TARGET_SIGNATURE[0]
    if published is None:
        raise AssertionError("preflight did not publish a runtime identity")

    cluster.admin_exec(f"CREATE DATABASE {OTHER_DATABASE} OWNER postgres")
    runtime = db_module._create_runtime_engine(
        cluster.role_url(APP_ROLE, OTHER_DATABASE)
    )
    try:
        with pytest.raises(LeaseError) as exc:
            with runtime.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
    finally:
        runtime.dispose()
    _assert_sqlstate(exc, "45004")
    message = str(exc.value)
    if "unproven target" not in message:
        raise AssertionError(f"unexpected refusal: {message}")


def test_other_cluster_with_the_same_database_is_still_refused(
    cluster, monkeypatch, tmp_path
):
    """A second cluster with identical names is rejected by system_identifier."""
    _configure(monkeypatch, cluster)
    engine = db_module._migration_engine()
    engine.dispose()

    with _running_cluster(tmp_path / "other-cluster") as other:
        other.admin_exec(f"CREATE ROLE {MIGRATOR_ROLE} LOGIN")
        other.admin_exec(f"CREATE ROLE {APP_ROLE} LOGIN")
        other.admin_exec(f"CREATE DATABASE {TARGET_DATABASE} OWNER postgres")

        # Same database name and OID pattern, different cluster: the guard on a
        # proven runtime engine must refuse it.
        runtime = db_module._create_runtime_engine(other.app_url)
        try:
            with pytest.raises(LeaseError) as exc:
                with runtime.connect() as conn:
                    conn.exec_driver_sql("SELECT 1")
        finally:
            runtime.dispose()
        _assert_sqlstate(exc, "45004")
        if "unproven target" not in str(exc.value):
            raise AssertionError(f"unexpected refusal: {exc.value}")

        # Preflight itself compares the two clusters' identifiers.
        from sqlalchemy import create_engine

        monkeypatch.setattr(settings, "DATABASE_URL", cluster.app_url)
        cross = create_engine(other.migrator_url)
        try:
            with pytest.raises(LeaseError) as exc:
                db_module._verify_logical_target(cross)
        finally:
            cross.dispose()
        _assert_sqlstate(exc, "45004")
        if "cluster identifiers" not in str(exc.value):
            raise AssertionError(f"unexpected refusal: {exc.value}")


def test_unreadable_identifier_fails_closed_after_a_restart(cluster, monkeypatch):
    """A revoked pg_control_system() is refused, never accepted weakly."""
    _configure(monkeypatch, cluster)
    engine = db_module._migration_engine()
    engine.dispose()
    # The first proof published a reference. A failed re-proof must leave that
    # proven reference armed (it is restart-stable, so it is still this
    # target) instead of emptying the holder, which would disable the
    # per-connection target check for every later connection.
    proven = db_module._RUNTIME_TARGET_SIGNATURE[0]
    if proven is None:
        raise AssertionError("the first preflight did not publish a reference")
    cluster.restart()
    cluster.admin_exec(
        "REVOKE EXECUTE ON FUNCTION pg_control_system() FROM PUBLIC",
        database=TARGET_DATABASE,
    )
    try:
        with pytest.raises(LeaseError) as exc:
            db_module._migration_engine()
        _assert_sqlstate(exc, "45004")
        message = str(exc.value)
        if "grant EXECUTE on pg_control_system()" not in message:
            raise AssertionError(f"the refusal must name the remedy: {message}")
        if db_module._RUNTIME_TARGET_SIGNATURE[0] is not proven:
            raise AssertionError(
                "a failed re-proof must keep the previously proven reference "
                "armed, not publish an unproven target or disable the check: "
                f"{db_module._RUNTIME_TARGET_SIGNATURE[0]!r}"
            )
    finally:
        cluster.admin_exec(
            "GRANT EXECUTE ON FUNCTION pg_control_system() TO PUBLIC",
            database=TARGET_DATABASE,
        )


# ---------------------------------------------------------------------------
# Deterministic cleanup fault injection
# ---------------------------------------------------------------------------
#
# The process calls are replaced by a recorder, so the teardown path is proven
# for every failure the fixture can meet — a failed ``initdb``, a failed start,
# a start that timed out after the postmaster began, a failed provisioning, a
# normal run and a failed shutdown — without a real cluster and without ever
# naming a server the fixture does not own.


def _track_socket_dirs(monkeypatch, tmp_path):
    """Record the temporary socket directories the fixture creates."""
    created: list[pathlib.Path] = []

    def _mkdtemp(prefix: str = "", **_kwargs):
        path = tmp_path / f"{prefix}{len(created)}"
        path.mkdir()
        created.append(path)
        return str(path)

    monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp)
    return created


def _reap_started_children(processes) -> list[str]:
    """Kill and reap every child this fixture actually started.

    ``None`` entries are children whose spawn never returned; they are skipped
    rather than treated as failures. Every other child is attempted even when
    an earlier one cannot be cleaned, because one unreapable process must not
    leave the rest of the fixture running. Returns one short description per
    child that could not be cleaned, and never raises: the caller decides how
    to report a failure that happens while it is already handling another one.
    """
    problems: list[str] = []
    for proc in processes:
        if proc is None:
            continue
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        except BaseException as exc:  # noqa: BLE001 - every child is attempted
            problems.append(
                f"pid {getattr(proc, 'pid', 'unknown')} ({type(exc).__name__})"
            )
    return problems


def _run_with_children(spawn_first, spawn_second, body):
    """Run ``body`` with two child processes and always reap what was started.

    The spawns happen inside the ``try`` and every later setup step belongs to
    ``body``, so a failure after the first child exists — including the second
    spawn itself — still reaches the cleanup. Before this, the spawns ran ahead
    of the ``try/finally`` and a failure there left the first child running for
    the rest of the session.
    """
    first = None
    second = None
    try:
        first = spawn_first()
        second = spawn_second()
        return body(first, second)
    finally:
        problems = _reap_started_children((first, second))
        if problems:
            message = (
                "fixture child-process cleanup failed for "
                + ", ".join(problems)
                + "; a process may still be running"
            )
            active = sys.exc_info()[1]
            if active is None:
                raise RuntimeError(message)
            # A test failure is already propagating: keep it primary and attach
            # the cleanup problem, exactly as ``drop()`` reports its own.
            active.add_note(message)


class _StatusProbeFailure:
    """A scripted ``pg_ctl status`` probe that raises instead of answering."""

    def __init__(self, error: BaseException):
        self.error = error


class _RecordedCommands(list):
    """The commands the fake processes ran, plus every status probe outcome."""

    def __init__(self) -> None:
        super().__init__()
        self.probes: list[str] = []


def _install_fake_processes(
    monkeypatch,
    *,
    initdb_error: BaseException | None = None,
    start_error: BaseException | None = None,
    stop_error: BaseException | None = None,
    server_starts_anyway: bool = False,
    server_stops_anyway: bool = False,
    status_script: list | None = None,
):
    """Replace ``initdb``/``pg_ctl`` execution with a deterministic recorder.

    ``status_script`` scripts the next ``pg_ctl status`` probes in order: an
    ``int`` is the exit code the probe answers with, and a
    :class:`_StatusProbeFailure` raises instead of answering. Probes beyond the
    script (and every probe without one) report the recorder's own view of the
    server, so a scripted "unknown" is followed by what the shutdown did.
    """
    commands = _RecordedCommands()
    state = {"running": False}
    script = list(status_script or [])

    def _probe() -> int:
        if script:
            entry = script.pop(0)
            if isinstance(entry, _StatusProbeFailure):
                commands.probes.append(f"raised {type(entry.error).__name__}")
                raise entry.error
            commands.probes.append(f"exit {entry}")
            return int(entry)
        code = 0 if state["running"] else PG_CTL_NOT_RUNNING
        commands.probes.append(f"exit {code}")
        return code

    def _run(command):
        command = [str(part) for part in command]
        commands.append(command)
        name = pathlib.Path(command[0]).name
        action = command[-1]
        if name == "initdb":
            if initdb_error is not None:
                raise initdb_error
            data = pathlib.Path(command[command.index("-D") + 1])
            data.mkdir(parents=True, exist_ok=True)
            (data / "PG_VERSION").write_text("16\n", encoding="utf-8")
        elif name == "pg_ctl" and action == "start":
            if start_error is not None:
                state["running"] = server_starts_anyway
                raise start_error
            state["running"] = True
        elif name == "pg_ctl" and action == "stop":
            if stop_error is not None:
                # The command failed; the server may or may not have stopped.
                state["running"] = not server_stops_anyway
                raise stop_error
            state["running"] = False
        return subprocess.CompletedProcess(command, 0, "", "")

    def _status(command):
        commands.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, _probe(), "", "")

    monkeypatch.setattr(sys.modules[__name__], "_run", _run)
    monkeypatch.setattr(sys.modules[__name__], "_run_status", _status)
    return commands


def _data_dirs(commands, action: str) -> list[str]:
    """The ``-D`` data directories of every pg_ctl ``action`` invocation."""
    return [
        command[command.index("-D") + 1]
        for command in commands
        if pathlib.Path(command[0]).name == "pg_ctl" and command[-1] == action
    ]


def _assert_only_scratch_cluster_touched(commands, tmp_path) -> None:
    """Every data directory named is a descendant of this test's scratch root.

    Containment is by resolved path components, not by string prefix: with
    ``/tmp/test-1`` as the root, ``/tmp/test-10/data`` shares that prefix but
    belongs to a sibling fixture. ``resolve()`` also normalizes ``..`` and
    follows symlinks, so a link inside the root that points outside it is
    refused instead of being accepted on the strength of its textual path.
    """
    root = pathlib.Path(tmp_path).resolve()
    roots = {
        command[command.index("-D") + 1] for command in commands if "-D" in command
    }
    stray = {
        path for path in roots if not pathlib.Path(path).resolve().is_relative_to(root)
    }
    if stray:
        raise AssertionError(
            f"cleanup touched a data directory outside the fixture: {stray}"
        )


def test_scratch_directory_assertion_compares_path_components(tmp_path):
    """A sibling that merely shares the root's text prefix is still outside."""
    root = tmp_path / "test-1"
    root.mkdir()
    _assert_only_scratch_cluster_touched(
        [["pg_ctl", "-D", str(root / "cluster" / "data"), "stop"]], root
    )

    sibling = tmp_path / "test-10" / "data"
    with pytest.raises(AssertionError) as exc:
        _assert_only_scratch_cluster_touched(
            [["pg_ctl", "-D", str(sibling), "stop"]], root
        )
    assert "outside the fixture" in str(exc.value)
    assert str(sibling) in str(exc.value)


def test_scratch_directory_assertion_refuses_a_symlink_escape(tmp_path):
    """A link under the root that resolves outside it is not containment."""
    root = tmp_path / "test-1"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    escape = root / "linked"
    escape.symlink_to(outside, target_is_directory=True)

    with pytest.raises(AssertionError) as exc:
        _assert_only_scratch_cluster_touched(
            [["pg_ctl", "-D", str(escape / "data"), "stop"]], root
        )
    assert "outside the fixture" in str(exc.value)


def test_initdb_failure_cleans_up_and_preserves_the_error(tmp_path, monkeypatch):
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "initdb")
    commands = _install_fake_processes(monkeypatch, initdb_error=failure)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a failed initdb")

    if exc.value is not failure:
        raise AssertionError("the initdb failure was replaced or re-raised")
    if len(sockets) != 1:
        raise AssertionError(f"expected one socket directory, saw {sockets!r}")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    if _data_dirs(commands, "stop"):
        raise AssertionError("cleanup tried to stop a server that never existed")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_start_failure_before_a_server_exists_cleans_up(tmp_path, monkeypatch):
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(monkeypatch, start_error=failure)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a failed start")

    if exc.value is not failure:
        raise AssertionError("the start failure was replaced or re-raised")
    if _data_dirs(commands, "stop"):
        raise AssertionError("cleanup stopped a server that was never running")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_start_timeout_after_the_postmaster_began_stops_that_cluster(
    tmp_path, monkeypatch
):
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.TimeoutExpired("pg_ctl", 120)
    commands = _install_fake_processes(
        monkeypatch, start_error=failure, server_starts_anyway=True
    )

    with pytest.raises(subprocess.TimeoutExpired) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a start timeout")

    if exc.value is not failure:
        raise AssertionError("the start timeout was replaced or re-raised")
    expected_data = str(tmp_path / "cluster" / "data")
    stopped = _data_dirs(commands, "stop")
    if stopped != [expected_data]:
        raise AssertionError(
            f"cleanup did not stop the fixture's own data directory: {stopped!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_delayed_start_after_a_timed_out_launch_is_still_stopped(tmp_path, monkeypatch):
    """One early "not running" probe does not end cleanup of a timed-out start.

    The launch timed out before the postmaster wrote ``postmaster.pid``, so the
    first ``pg_ctl status`` answers 3 while that postmaster exists. The pid file
    appears a moment later; cleanup must see that server, stop this fixture's
    own data directory, and only then remove the socket directory.
    """
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.TimeoutExpired("pg_ctl", 120)
    commands = _install_fake_processes(
        monkeypatch,
        start_error=failure,
        server_starts_anyway=True,
        status_script=[PG_CTL_NOT_RUNNING, PG_CTL_NOT_RUNNING, 0],
    )

    def _owned(_datadir):
        return {4321}

    def _signal(_fd, _sig):
        raise AssertionError(
            "the postmaster publishes its pid file before cleanup gives up on it"
        )

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)

    with pytest.raises(subprocess.TimeoutExpired) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a start timeout")

    if exc.value is not failure:
        raise AssertionError("the start timeout was replaced or re-raised")
    # The first two probes answered "not running"; the third saw the server.
    if commands.probes[:3] != ["exit 3", "exit 3", "exit 0"]:
        raise AssertionError(f"unexpected status probes: {commands.probes!r}")
    expected_data = str(tmp_path / "cluster" / "data")
    if _data_dirs(commands, "stop") != [expected_data]:
        raise AssertionError(
            f"cleanup did not stop the delayed cluster: {_data_dirs(commands, 'stop')!r}"
        )
    if commands.probes[-1] != "exit 3":
        raise AssertionError(
            f"cleanup did not verify the shutdown: {commands.probes!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_timed_out_launch_without_a_pid_file_is_stopped_by_its_own_pid(
    tmp_path, monkeypatch
):
    """A postmaster too early for ``postmaster.pid`` is still this fixture's.

    ``pg_ctl status`` keeps answering 3 because the pid file never appears, but
    the postmaster exists with exactly this fixture's ``-D`` argument, so it is
    asked to stop by that pid and its exit is verified. No ``pg_ctl stop`` is
    run, because ``pg_ctl`` cannot address a cluster without a pid file.
    """
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.TimeoutExpired("pg_ctl", 120)
    commands = _install_fake_processes(monkeypatch, start_error=failure)
    alive = {4321}
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []

    def _owned(_datadir):
        return set(alive)

    def _open(pid):
        opened.append(pid)
        return 900 + pid

    def _signal(fd, sig):
        signalled.append((fd, sig))
        alive.discard(fd - 900)

    def _close(fd):
        closed.append(fd)

    def _kill(*_args):
        raise AssertionError("a bare pid must never be signalled")

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)
    monkeypatch.setattr(os, "kill", _kill)
    monkeypatch.setattr(
        sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.2
    )

    with pytest.raises(subprocess.TimeoutExpired) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a start timeout")

    if exc.value is not failure:
        raise AssertionError("the start timeout was replaced or re-raised")
    if opened != [4321]:
        raise AssertionError(f"unexpected pidfd opens: {opened!r}")
    if signalled != [(900 + 4321, signal.SIGINT)]:
        raise AssertionError(f"unexpected signals: {signalled!r}")
    if closed != [900 + 4321]:
        raise AssertionError(f"the pidfd was not closed: {closed!r}")
    if _data_dirs(commands, "stop"):
        raise AssertionError(
            "a cluster without a pid file must not be stopped through pg_ctl: "
            f"{_data_dirs(commands, 'stop')!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_unprovable_launch_fails_closed_and_keeps_the_socket_directory(
    tmp_path, monkeypatch
):
    """A launch that cannot be ruled out never reports the cluster as stopped.

    Without a pid file and without any way to look for the process itself, one
    "not running" answer proves nothing: the cleanup failure is attached to the
    original error, and the socket directory is left alone rather than removed
    while a postmaster may still be using it.
    """
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(monkeypatch, start_error=failure)

    def _owned(_datadir):
        return None

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(
        sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.2
    )

    with pytest.raises(subprocess.CalledProcessError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a failed start")

    if exc.value is not failure:
        raise AssertionError("the start failure was replaced or re-raised")
    notes = "\n".join(getattr(exc.value, "__notes__", []))
    if "could not be confirmed stopped" not in notes:
        raise AssertionError(f"an unproven launch was reported as stopped: {notes!r}")
    if _data_dirs(commands, "stop"):
        raise AssertionError("cleanup stopped a server it could not identify")
    if len(sockets) != 1 or not sockets[0].exists():
        raise AssertionError(
            "the socket directory was removed while a postmaster might still use it"
        )
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_provisioning_failure_after_a_start_still_stops_and_cleans(
    tmp_path, monkeypatch
):
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(monkeypatch)

    with pytest.raises(RuntimeError) as exc:
        with _running_cluster(tmp_path / "cluster") as scratch:
            # Exactly where the fixture calls ``provision_target()``.
            raise RuntimeError(f"provisioning failed for {TARGET_DATABASE}")

    if str(exc.value) != "provisioning failed for issue145_restart_target":
        raise AssertionError(f"the provisioning error changed: {exc.value}")
    expected_data = str(tmp_path / "cluster" / "data")
    if _data_dirs(commands, "stop") != [expected_data]:
        raise AssertionError(
            f"the started cluster was not stopped: {_data_dirs(commands, 'stop')!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_normal_completion_stops_once_and_is_idempotent(tmp_path, monkeypatch):
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(monkeypatch)

    with _running_cluster(tmp_path / "cluster") as scratch:
        scratch.stop()
        scratch.stop()
        if any(path.exists() for path in sockets):
            raise AssertionError("stop() did not remove the socket directory itself")

    if _data_dirs(commands, "stop") != [str(tmp_path / "cluster" / "data")]:
        raise AssertionError(
            f"expected exactly one stop, saw {_data_dirs(commands, 'stop')!r}"
        )
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_stop_failure_still_removes_the_socket_directory(tmp_path, monkeypatch):
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    stop_failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(monkeypatch, stop_error=stop_failure)
    original = RuntimeError("the test itself failed")

    with pytest.raises(RuntimeError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise original

    if exc.value is not original:
        raise AssertionError("the shutdown failure masked the original exception")
    if not _data_dirs(commands, "stop"):
        raise AssertionError("cleanup did not attempt the shutdown")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_free_port_failure_creates_no_socket_directory(tmp_path, monkeypatch):
    """A construction failure cannot leak the temporary socket directory."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = OSError("no ephemeral port available")

    def _no_free_port():
        raise failure

    monkeypatch.setattr(sys.modules[__name__], "_free_port", _no_free_port)

    with pytest.raises(OSError) as exc:
        _ScratchCluster(tmp_path / "cluster")
    if exc.value is not failure:
        raise AssertionError("the port allocation failure was replaced")

    # ``_running_cluster`` constructs the cluster before opening its cleanup
    # scope, so that path must not leak either.
    with pytest.raises(OSError):
        with _running_cluster(tmp_path / "other-cluster"):
            raise AssertionError("the body must not run without a port")

    if sockets:
        raise AssertionError(f"construction created socket directories: {sockets!r}")
    left = sorted(path.name for path in tmp_path.iterdir())
    if left:
        raise AssertionError(f"the failed construction left state behind: {left!r}")


def test_confirmed_stopped_cluster_is_not_stopped_again(tmp_path, monkeypatch):
    """The documented exit code 3 is proof: cleanup issues no stop."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(
        monkeypatch, status_script=[PG_CTL_NOT_RUNNING]
    )

    with _running_cluster(tmp_path / "cluster"):
        pass

    if commands.probes != ["exit 3"]:
        raise AssertionError(f"expected one status probe, saw {commands.probes!r}")
    stopped = _data_dirs(commands, "stop")
    if stopped:
        raise AssertionError(
            f"a documented 'not running' status still issued a stop: {stopped!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_confirmed_running_cluster_is_stopped_and_verified(tmp_path, monkeypatch):
    """The documented exit code 0 stops this data directory and verifies it."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(monkeypatch, status_script=[0])

    with _running_cluster(tmp_path / "cluster"):
        pass

    expected = str(tmp_path / "cluster" / "data")
    if _data_dirs(commands, "stop") != [expected]:
        raise AssertionError(
            f"the running cluster was not stopped: {_data_dirs(commands, 'stop')!r}"
        )
    if commands.probes != ["exit 0", "exit 3"]:
        raise AssertionError(
            f"the shutdown was not verified against the server: {commands.probes!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_status_probe_failure_is_never_read_as_stopped(tmp_path, monkeypatch):
    """A status probe that times out is unknown, so cleanup still tries."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    timeout = subprocess.TimeoutExpired("pg_ctl", 120)
    commands = _install_fake_processes(
        monkeypatch, status_script=[_StatusProbeFailure(timeout)]
    )

    with _running_cluster(tmp_path / "cluster"):
        pass

    expected = str(tmp_path / "cluster" / "data")
    if _data_dirs(commands, "stop") != [expected]:
        raise AssertionError(
            "an unreadable status was treated as proof the server was gone "
            f"({commands.probes!r})"
        )
    if commands.probes != ["raised TimeoutExpired", "exit 3"]:
        raise AssertionError(f"unexpected probe sequence: {commands.probes!r}")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_unexpected_status_exit_is_unknown_and_still_stops(tmp_path, monkeypatch):
    """An exit code outside 0 and 3 is unknown, never 'stopped'."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(
        monkeypatch, status_script=[PG_CTL_UNREADABLE]
    )

    with _running_cluster(tmp_path / "cluster"):
        pass

    expected = str(tmp_path / "cluster" / "data")
    if _data_dirs(commands, "stop") != [expected]:
        raise AssertionError(
            f"an unreadable status skipped the shutdown: {commands.probes!r}"
        )
    if commands.probes != ["exit 4", "exit 3"]:
        raise AssertionError(f"unexpected probe sequence: {commands.probes!r}")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_stop_error_with_a_stopped_server_is_success(tmp_path, monkeypatch):
    """A stop command that errored but stopped the server is not a failure."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(
        monkeypatch,
        status_script=[0],
        stop_error=subprocess.CalledProcessError(1, "pg_ctl"),
        server_stops_anyway=True,
    )

    with _running_cluster(tmp_path / "cluster"):
        pass

    if _data_dirs(commands, "stop") != [str(tmp_path / "cluster" / "data")]:
        raise AssertionError("cleanup did not attempt the shutdown")
    if commands.probes != ["exit 0", "exit 3"]:
        raise AssertionError(
            f"cleanup did not verify the shutdown: {commands.probes!r}"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_stop_failure_with_a_live_server_fails_cleanup(tmp_path, monkeypatch):
    """A passing body cannot stay green while its server is still running."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(
        monkeypatch,
        status_script=[0],
        stop_error=subprocess.CalledProcessError(1, "pg_ctl"),
    )

    with pytest.raises(_ClusterCleanupError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            pass

    message = str(exc.value)
    if "could not be confirmed stopped" not in message:
        raise AssertionError(f"the cleanup failure was not reported: {message}")
    if "state after the shutdown attempt is running" not in message:
        raise AssertionError(f"the still-running state was not named: {message}")
    if "pg_ctl stop raised CalledProcessError" not in message:
        raise AssertionError(f"the stop failure was discarded: {message}")
    if commands.probes != ["exit 0", "exit 0"]:
        raise AssertionError(f"the shutdown was not verified: {commands.probes!r}")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_unknown_status_after_shutdown_fails_cleanup(tmp_path, monkeypatch):
    """Cleanup fails when it cannot establish that the server stopped."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(
        monkeypatch, status_script=[0, PG_CTL_UNREADABLE]
    )

    with pytest.raises(_ClusterCleanupError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            pass

    message = str(exc.value)
    if "state after the shutdown attempt is unknown" not in message:
        raise AssertionError(f"the unknown state was not named: {message}")
    if _data_dirs(commands, "stop") != [str(tmp_path / "cluster" / "data")]:
        raise AssertionError("cleanup did not attempt the shutdown")
    if commands.probes != ["exit 0", "exit 4"]:
        raise AssertionError(f"unexpected probe sequence: {commands.probes!r}")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


def test_cleanup_failure_never_replaces_the_test_exception(tmp_path, monkeypatch):
    """The test's own exception survives, with the cleanup failure attached."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    commands = _install_fake_processes(
        monkeypatch,
        status_script=[PG_CTL_UNREADABLE, PG_CTL_UNREADABLE],
        stop_error=subprocess.CalledProcessError(1, "pg_ctl"),
    )
    original = RuntimeError("the test itself failed")

    with pytest.raises(RuntimeError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise original

    if exc.value is not original:
        raise AssertionError("the cleanup failure replaced the test exception")
    notes = list(getattr(exc.value, "__notes__", []))
    if len(notes) != 1:
        raise AssertionError(f"expected one cleanup note, saw {notes!r}")
    if "cleanup also failed" not in notes[0]:
        raise AssertionError(f"the cleanup note is unclear: {notes[0]!r}")
    if "could not be confirmed stopped" not in notes[0]:
        raise AssertionError(f"the cleanup note hides the cause: {notes[0]!r}")
    if _data_dirs(commands, "stop") != [str(tmp_path / "cluster" / "data")]:
        raise AssertionError("cleanup did not attempt the shutdown")
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")
    _assert_only_scratch_cluster_touched(commands, tmp_path)


# ---------------------------------------------------------------------------
# Process ownership: discovery, pidfd signalling and fail-closed cleanup
# ---------------------------------------------------------------------------
#
# Cleanup must never signal a number it cannot tie to this fixture's own
# postmaster. The discovery code runs against a controlled ``/proc`` tree, so
# "unknown" is proven to stay unknown rather than becoming "no process", and
# the signalling code runs against a controlled pidfd seam, so every signal is
# proven to travel through a descriptor that pins one specific process.


def _fake_proc(monkeypatch, root: pathlib.Path, *, processes, unreadable=()):
    """Install a controlled process table and point discovery at it.

    ``processes`` maps a pid to its argv, so a test can describe exactly the
    postmaster it expects discovery to find. A pid in ``unreadable`` gets a
    ``cmdline`` directory instead of a file, which makes the read fail with an
    ``OSError`` the way a permission denial does.
    """
    proc = root / "proc"
    proc.mkdir(parents=True, exist_ok=True)
    for pid, argv in processes.items():
        entry = proc / str(pid)
        entry.mkdir()
        payload = b"\0".join(part.encode("utf-8") for part in argv)
        (entry / "cmdline").write_bytes(payload + b"\0")
    for pid in unreadable:
        entry = proc / str(pid)
        entry.mkdir()
        (entry / "cmdline").mkdir()
    monkeypatch.setattr(sys.modules[__name__], "PROC_ROOT", proc)
    return proc


def _forbid_bare_pid_signal(monkeypatch) -> None:
    """Fail the test if anything signals a bare pid instead of a pidfd."""

    def _kill(*_args, **_kwargs):
        raise AssertionError("a bare pid must never be signalled")

    monkeypatch.setattr(os, "kill", _kill)


def _install_pidfd_seams(monkeypatch, *, opened, signalled, closed):
    """Record pidfd opens, signals and closes through the real call sites."""

    def _open(pid):
        opened.append(pid)
        return 900 + pid

    def _signal(fd, sig):
        signalled.append((fd, sig))

    def _close(fd):
        closed.append(fd)

    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)


def test_discovery_matches_only_the_exact_postgres_and_data_directory(
    tmp_path, monkeypatch
):
    """Only ``postgres`` itself with exactly this ``-D`` is this fixture's."""
    datadir = tmp_path / "data"
    datadir.mkdir()
    other = tmp_path / "other-data"
    other.mkdir()
    _fake_proc(
        monkeypatch,
        tmp_path,
        processes={
            11: ["/usr/lib/postgresql/16/bin/postgres", "-D", str(datadir)],
            12: ["postgres", "-D", str(other)],
            13: ["postgres", "-D", str(datadir), "-p", "1"],
            14: ["postgres: checkpointer", "-D", str(datadir)],
            15: ["python3", "-c", "pass", "-D", str(datadir)],
        },
    )

    found = _owned_postmaster_pids(datadir)
    if found != {11, 13}:
        raise AssertionError(
            f"discovery did not match exactly the fixture's postmasters: {found!r}"
        )


def test_unreadable_process_entry_leaves_ownership_unknown(tmp_path, monkeypatch):
    """A permission failure is unknown ownership, never an empty process set."""
    datadir = tmp_path / "data"
    datadir.mkdir()
    _fake_proc(
        monkeypatch,
        tmp_path,
        processes={11: ["postgres", "-D", str(datadir)]},
        unreadable=(12,),
    )

    if _owned_postmaster_pids(datadir) is not None:
        raise AssertionError(
            "an unreadable process entry was reported as a complete process set"
        )


def test_missing_or_empty_ownership_scan_is_unknown(tmp_path, monkeypatch):
    """An unavailable or empty process table proves nothing about ownership."""
    datadir = tmp_path / "data"
    datadir.mkdir()

    monkeypatch.setattr(sys.modules[__name__], "PROC_ROOT", tmp_path / "absent")
    if _owned_postmaster_pids(datadir) is not None:
        raise AssertionError("a missing /proc was reported as an empty process set")

    empty = tmp_path / "proc"
    empty.mkdir()
    monkeypatch.setattr(sys.modules[__name__], "PROC_ROOT", empty)
    if _owned_postmaster_pids(datadir) is not None:
        raise AssertionError("an empty /proc was reported as an empty process set")


def test_a_process_that_disappears_mid_enumeration_is_not_unknown(
    tmp_path, monkeypatch
):
    """A process that exited during the scan is gone, not unknown."""
    datadir = tmp_path / "data"
    datadir.mkdir()
    proc = _fake_proc(
        monkeypatch, tmp_path, processes={11: ["python3", "-c", "pass"]}
    )
    # A pid whose entry exists but whose cmdline can no longer be read: this is
    # exactly what a process that exited during enumeration looks like.
    (proc / "12").mkdir()

    found = _owned_postmaster_pids(datadir)
    if found != set():
        raise AssertionError(
            "a process that exited during enumeration must not make the scan "
            f"unknown: {found!r}"
        )


def test_unknown_ownership_never_signals_and_keeps_the_sockets(
    tmp_path, monkeypatch
):
    """An unprovable ownership scan must not signal the previously seen pid."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(monkeypatch, start_error=failure)
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []

    def _owned(_datadir):
        return None

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    _install_pidfd_seams(
        monkeypatch, opened=opened, signalled=signalled, closed=closed
    )
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a failed start")

    if exc.value is not failure:
        raise AssertionError("the start failure was replaced or re-raised")
    notes = "\n".join(getattr(exc.value, "__notes__", []))
    if "could not be confirmed stopped" not in notes:
        raise AssertionError(f"an unproven launch was reported as stopped: {notes!r}")
    if opened or signalled:
        raise AssertionError(
            "unknown ownership still opened a pidfd or signalled a pid: "
            f"opened={opened!r} signalled={signalled!r}"
        )
    if _data_dirs(commands, "stop"):
        raise AssertionError("cleanup stopped a server it could not identify")
    if len(sockets) != 1 or not sockets[0].exists():
        raise AssertionError(
            "the socket directory was removed while ownership was unknown"
        )


def test_a_pid_that_is_no_longer_owned_is_never_signalled(tmp_path, monkeypatch):
    """A pid observed earlier but no longer owned receives no signal."""
    cluster = _ScratchCluster(tmp_path / "cluster")
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []

    def _owned(_datadir):
        return set()

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    _install_pidfd_seams(
        monkeypatch, opened=opened, signalled=signalled, closed=closed
    )
    _forbid_bare_pid_signal(monkeypatch)
    try:
        if cluster._stop_owned_postmasters({4321}) is not True:
            raise AssertionError("an already-empty ownership scan is a settled stop")
        # The pidfd is opened first (that is what pins one process), but the
        # process it pins is no longer owned, so nothing is signalled.
        if opened != [4321] or signalled:
            raise AssertionError(
                "a pid that is no longer owned was signalled: "
                f"opened={opened!r} signalled={signalled!r}"
            )
        if closed != [900 + 4321]:
            raise AssertionError(f"the pidfd was not closed: {closed!r}")
    finally:
        cluster.stop()


def test_a_signal_uses_the_pidfd_not_the_numeric_pid(tmp_path, monkeypatch):
    """The signal follows the descriptor, so a reused pid cannot be hit."""
    cluster = _ScratchCluster(tmp_path / "cluster")
    order: list[str] = []
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []

    def _open(pid):
        opened.append(pid)
        order.append("pidfd")
        return 777

    def _signal(fd, sig):
        signalled.append((fd, sig))
        order.append("signal")

    def _close(fd):
        closed.append(fd)

    def _owned_until_gone(_datadir):
        # Still owned until the signal is sent, empty afterwards, so the stop
        # is verified empty by the same call that revalidates ownership.
        order.append("revalidate")
        return {4321} if not signalled else set()

    monkeypatch.setattr(
        sys.modules[__name__], "_owned_postmaster_pids", _owned_until_gone
    )
    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)
    try:
        if cluster._stop_owned_postmasters({4321}) is not True:
            raise AssertionError("the owned postmaster was not reported stopped")
    finally:
        monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", lambda _d: set())
        cluster.stop()

    if order[:3] != ["pidfd", "revalidate", "signal"]:
        raise AssertionError(
            "ownership must be revalidated between the pidfd open and the "
            f"signal: {order!r}"
        )
    if opened != [4321]:
        raise AssertionError(f"unexpected pidfd opens: {opened!r}")
    if signalled != [(777, signal.SIGINT)]:
        raise AssertionError(
            f"the signal did not travel through the pidfd: {signalled!r}"
        )
    if closed != [777]:
        raise AssertionError(f"the pidfd was not closed exactly once: {closed!r}")


@pytest.mark.parametrize(
    ("script", "send_error", "expected"),
    [
        # stopped: revalidated, signalled, verified empty
        ([{4321}, set()], None, True),
        # ownership lost before the signal: nothing is sent
        ([set(), set()], None, True),
        # ownership cannot be re-established: fail closed
        ([None], None, False),
        # the signal itself cannot be delivered: fail closed
        ([{4321}], OSError("the pidfd cannot be signalled"), False),
    ],
    ids=["stopped", "gone-before-signal", "unknown", "send-error"],
)
def test_pidfd_is_closed_on_every_path(
    tmp_path, monkeypatch, script, send_error, expected
):
    """Every path that opens a pidfd closes it, whatever the outcome."""
    cluster = _ScratchCluster(tmp_path / "cluster")
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []
    owned_script = list(script)

    def _owned(_datadir):
        return owned_script.pop(0) if owned_script else set()

    def _open(pid):
        opened.append(pid)
        return 4242

    def _signal(fd, sig):
        if send_error is not None:
            raise send_error
        signalled.append((fd, sig))

    def _close(fd):
        closed.append(fd)

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)
    try:
        outcome = cluster._stop_owned_postmasters({4321})
        if outcome is not expected:
            raise AssertionError(
                f"unexpected stop outcome {outcome!r}, expected {expected!r}"
            )
        if opened != [4321]:
            raise AssertionError(f"unexpected pidfd opens: {opened!r}")
        if closed != [4242]:
            raise AssertionError(
                f"the pidfd was not closed on this path: {closed!r}"
            )
        if send_error is not None and signalled:
            raise AssertionError("a failed signal was recorded as delivered")
    finally:
        monkeypatch.setattr(
            sys.modules[__name__], "_owned_postmaster_pids", lambda _d: set()
        )
        cluster.stop()


def test_missing_pidfd_support_fails_closed_without_signalling(
    tmp_path, monkeypatch
):
    """Without pidfds nothing is signalled: the numeric-pid race is refused."""
    cluster = _ScratchCluster(tmp_path / "cluster")
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    monkeypatch.delattr(signal, "pidfd_send_signal", raising=False)
    _forbid_bare_pid_signal(monkeypatch)

    def _owned(_datadir):
        raise AssertionError("ownership must not be consulted without pidfds")

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    try:
        if cluster._stop_owned_postmasters({4321}) is not False:
            raise AssertionError("missing pidfd support did not fail closed")
    finally:
        monkeypatch.setattr(
            sys.modules[__name__], "_owned_postmaster_pids", lambda _d: set()
        )
        cluster.stop()


def test_pending_launch_with_unknown_status_uses_ownership_discovery(
    tmp_path, monkeypatch
):
    """An UNKNOWN probe after a launch is resolved, not read as stopped."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(
        monkeypatch, start_error=failure, status_script=[PG_CTL_UNREADABLE]
    )
    alive = {4321}
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []

    def _owned(_datadir):
        return set(alive)

    def _signal(fd, sig):
        signalled.append((fd, sig))
        alive.discard(fd - 900)

    def _open(pid):
        opened.append(pid)
        return 900 + pid

    def _close(fd):
        closed.append(fd)

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a failed start")

    if exc.value is not failure:
        raise AssertionError("the start failure was replaced or re-raised")
    if getattr(exc.value, "__notes__", []):
        raise AssertionError(
            f"a resolvable launch was reported unproven: {exc.value.__notes__!r}"
        )
    if signalled != [(900 + 4321, signal.SIGINT)]:
        raise AssertionError(
            f"the pending postmaster was not stopped by its own pid: {signalled!r}"
        )
    if closed != [900 + 4321]:
        raise AssertionError(f"the pidfd was not closed: {closed!r}")
    if _data_dirs(commands, "stop"):
        raise AssertionError(
            "a postmaster without a pid file must not be stopped through pg_ctl"
        )
    if any(path.exists() for path in sockets):
        raise AssertionError(f"the socket directory survived: {sockets!r}")


def test_pending_state_survives_an_unproven_cleanup(tmp_path, monkeypatch):
    """Cleanup that cannot prove the launch is over keeps it pending.

    A second attempt must not treat the launch as settled and remove the socket
    directory a possibly live postmaster still uses.
    """
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(monkeypatch, start_error=failure)

    def _owned(_datadir):
        return None

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)

    cluster = _ScratchCluster(tmp_path / "cluster")
    cluster.socket_dir = sockets[0] if sockets else cluster.socket_dir
    cluster.initdb()
    with pytest.raises(subprocess.CalledProcessError):
        cluster.start()
    if cluster._launch_pending is not True:
        raise AssertionError("a failed launch must be recorded as pending")

    with pytest.raises(_ClusterCleanupError):
        cluster.stop()
    if cluster._launch_pending is not True:
        raise AssertionError(
            "an unproven cleanup cleared the pending launch, so a second "
            "attempt would treat it as settled"
        )
    if not cluster.socket_dir.exists():
        raise AssertionError(
            "the socket directory was removed while the launch was unproven"
        )

    with pytest.raises(_ClusterCleanupError):
        cluster.stop()
    if not cluster.socket_dir.exists():
        raise AssertionError(
            "a repeated cleanup removed the sockets while ownership was unknown"
        )
    if _data_dirs(commands, "stop"):
        raise AssertionError("cleanup stopped a server it could not identify")


def test_a_pidfd_close_failure_keeps_the_sockets_for_an_unproven_launch(
    tmp_path, monkeypatch
):
    """A cleanup exception is not proof that a pending launch stopped.

    ``_close_pidfd`` runs in a ``finally`` after the signal was attempted, so
    its failure escapes ``stop()`` after a postmaster may already have been
    signalled and while the launch is still unproven. The socket directory must
    survive that exception, and a second attempt must not remove it either
    while ownership is still unsettled. Once the process is really gone the
    same cleanup settles the launch normally.
    """
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    commands = _install_fake_processes(monkeypatch, start_error=failure)
    alive = {4321}
    opened: list[int] = []
    signalled: list[tuple[int, int]] = []
    closed: list[int] = []

    def _owned(_datadir):
        return set(alive)

    def _open(pid):
        opened.append(pid)
        return 900 + pid

    def _signal(fd, sig):
        signalled.append((fd, sig))

    def _close(fd):
        closed.append(fd)
        raise OSError(9, "Bad file descriptor")

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)

    cluster = _ScratchCluster(tmp_path / "cluster")
    cluster.socket_dir = sockets[0] if sockets else cluster.socket_dir
    cluster.initdb()
    with pytest.raises(subprocess.CalledProcessError):
        cluster.start()
    if cluster._launch_pending is not True:
        raise AssertionError("a failed launch must be recorded as pending")

    with pytest.raises(_ClusterCleanupError) as exc:
        cluster.stop()

    message = str(exc.value)
    if "cleanup itself failed" not in message or "OSError" not in message:
        raise AssertionError(f"the raised cleanup failure was not reported: {message}")
    if opened != [4321]:
        raise AssertionError(f"the pending postmaster was never pinned: {opened!r}")
    if signalled != [(900 + 4321, signal.SIGINT)]:
        raise AssertionError(f"the pending postmaster was not signalled: {signalled!r}")
    if closed != [900 + 4321]:
        raise AssertionError(f"the pidfd close was not attempted: {closed!r}")
    if cluster._launch_pending is not True:
        raise AssertionError(
            "a cleanup that raised cleared the pending launch, so a second "
            "attempt would treat it as settled"
        )
    if not cluster.socket_dir.exists():
        raise AssertionError(
            "the socket directory was removed after the cleanup raised while "
            "the launch was still unproven"
        )

    # A second attempt is still safe: ownership has not been proven over, so it
    # must neither stop anything nor remove the sockets.
    with pytest.raises(_ClusterCleanupError):
        cluster.stop()
    if not cluster.socket_dir.exists():
        raise AssertionError(
            "a repeated cleanup removed the sockets while the launch was unproven"
        )
    if cluster._launch_pending is not True:
        raise AssertionError("a repeated cleanup cleared the pending launch")

    # The process is now really gone, so the same cleanup settles the launch,
    # clears the flag and may remove the socket directory.
    alive.clear()
    cluster.stop()
    if cluster._launch_pending is not False:
        raise AssertionError("a settled launch must clear the pending flag")
    if cluster.socket_dir.exists():
        raise AssertionError("a settled launch must remove the socket directory")
    if _data_dirs(commands, "stop"):
        raise AssertionError("cleanup stopped a server it could not identify")


def test_a_cleanup_exception_keeps_the_sockets_and_the_original_error(
    tmp_path, monkeypatch
):
    """The startup error stays primary while the sockets are kept."""
    sockets = _track_socket_dirs(monkeypatch, tmp_path)
    failure = subprocess.CalledProcessError(1, "pg_ctl")
    _install_fake_processes(monkeypatch, start_error=failure)

    def _owned(_datadir):
        return {4321}

    def _open(pid):
        return 900 + pid

    def _signal(_fd, _sig):
        return None

    def _close(_fd):
        raise OSError(9, "Bad file descriptor")

    monkeypatch.setattr(sys.modules[__name__], "_owned_postmaster_pids", _owned)
    monkeypatch.setattr(sys.modules[__name__], "_open_pidfd", _open)
    monkeypatch.setattr(sys.modules[__name__], "_send_signal_via_pidfd", _signal)
    monkeypatch.setattr(sys.modules[__name__], "_close_pidfd", _close)
    _forbid_bare_pid_signal(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "_PENDING_LAUNCH_SECONDS", 0.05)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        with _running_cluster(tmp_path / "cluster"):
            raise AssertionError("the body must not run after a failed start")

    if exc.value is not failure:
        raise AssertionError("the cleanup failure replaced the startup error")
    notes = "\n".join(getattr(exc.value, "__notes__", []))
    if "cleanup also failed" not in notes:
        raise AssertionError(f"the cleanup failure was dropped: {notes!r}")
    if len(sockets) != 1 or not sockets[0].exists():
        raise AssertionError(
            "the socket directory was removed although the launch was unproven"
        )


@pytest.mark.skipif(
    not pathlib.Path("/proc").is_dir()
    or not hasattr(os, "pidfd_open")
    or not hasattr(signal, "pidfd_send_signal"),
    reason="real /proc discovery and pidfd signalling need Linux pidfds",
)
class _RecordedChild:
    """A child-process double that records the cleanup calls made on it."""

    def __init__(self, pid: int, *, kill_fails: bool = False) -> None:
        self.pid = pid
        self.killed = 0
        self.waited: list[float | None] = []
        self.running = True
        self._kill_fails = kill_fails

    def poll(self):
        return None if self.running else 0

    def kill(self) -> None:
        self.killed += 1
        if self._kill_fails:
            raise ProcessLookupError("simulated kill failure")
        self.running = False

    def wait(self, timeout=None):
        self.waited.append(timeout)
        return 0


def test_a_failed_second_spawn_still_cleans_up_the_first_child():
    """The first child is reaped even when the second spawn never starts.

    Setup used to run ahead of the ``try/finally``, so an exception here left
    the process started moments earlier running for the rest of the session.
    """
    first = _RecordedChild(pid=4242)
    attempts: list[str] = []

    def spawn_first():
        attempts.append("first")
        return first

    def spawn_second():
        attempts.append("second")
        raise OSError("simulated spawn failure")

    with pytest.raises(OSError, match="simulated spawn failure"):
        _run_with_children(
            spawn_first, spawn_second, lambda _a, _b: pytest.fail("body ran")
        )

    assert attempts == ["first", "second"]
    assert first.killed == 1
    assert first.waited == [10]


def test_cleanup_attempts_every_child_when_one_cannot_be_killed():
    """A child that refuses to die must not strand the other one."""
    stuck = _RecordedChild(pid=1, kill_fails=True)
    healthy = _RecordedChild(pid=2)

    problems = _reap_started_children((None, stuck, healthy))

    assert stuck.killed == 1
    assert healthy.killed == 1
    assert healthy.waited == [10]
    assert len(problems) == 1
    assert problems[0].startswith("pid 1 ")


def test_real_proc_discovery_and_pidfd_signal_only_the_fixture(tmp_path, monkeypatch):
    """The real ``/proc`` and the real pidfd stop exactly one process.

    Two child processes carry the ``postgres`` executable name with a
    controlled ``-D`` argument. Discovery must find only the one whose ``-D``
    is this fixture's directory, and the signal sent through the real pidfd
    must terminate that process alone — no name matching, no broad kill.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_postgres = bindir / "postgres"
    fake_postgres.symlink_to(sys.executable)
    datadir = tmp_path / "data"
    datadir.mkdir()
    other = tmp_path / "other-data"
    other.mkdir()

    def _spawn(data: pathlib.Path, ready: pathlib.Path) -> subprocess.Popen:
        return subprocess.Popen(
            [
                str(fake_postgres),
                "-c",
                # Restore the default SIGINT handler so the fast-shutdown
                # signal really terminates the process by the signal (Python
                # would otherwise turn it into KeyboardInterrupt and exit 1).
                # The marker is written only after the handler is installed: a
                # process is discoverable through ``/proc`` from the instant it
                # is exec'd, so signalling as soon as discovery answers raced
                # this child's interpreter startup and could deliver SIGINT
                # while ``site`` was still importing (exit 1 instead of
                # ``-SIGINT``). Waiting for the marker makes the signal land on
                # a process that is actually ready for it, which is what this
                # test is about — not how fast the interpreter boots.
                "import pathlib, signal, time; "
                "signal.signal(signal.SIGINT, signal.SIG_DFL); "
                f"pathlib.Path({str(ready)!r}).write_text('ready'); "
                "time.sleep(120)",
                "-D",
                str(data),
            ]
        )

    ours_ready = bindir / "ours.ready"
    theirs_ready = bindir / "theirs.ready"

    def body(ours: subprocess.Popen, theirs: subprocess.Popen) -> None:
        # Setup after the spawns lives here, inside the cleanup scope: a
        # failure in it must still reap the children that already exist.
        sockets = _track_socket_dirs(monkeypatch, tmp_path)
        cluster = _ScratchCluster(tmp_path / "cluster")
        cluster.data = datadir
        if sockets:
            cluster.socket_dir = sockets[0]
        # Both children must have installed the SIGINT handler before anything
        # is discovered or signalled; see ``_spawn``.
        ready_deadline = time.monotonic() + 30.0
        for marker in (ours_ready, theirs_ready):
            while not marker.exists():
                if time.monotonic() >= ready_deadline:
                    raise AssertionError(
                        f"a launched child never became ready: {marker.name}"
                    )
                time.sleep(0.02)
        deadline = time.monotonic() + 10.0
        found: set[int] | None = None
        while time.monotonic() < deadline:
            found = _owned_postmaster_pids(datadir)
            if found:
                break
            time.sleep(0.05)
        if not found or ours.pid not in found:
            raise AssertionError(
                f"real /proc discovery did not find the fixture's postmaster: {found!r}"
            )
        if theirs.pid in found:
            raise AssertionError(
                "discovery matched a process with a different -D directory: "
                f"{found!r}"
            )
        if not cluster._stop_owned_postmasters({ours.pid}):
            raise AssertionError("the fixture's own postmaster was not stopped")
        if ours.wait(timeout=10) != -signal.SIGINT:
            raise AssertionError(
                f"the fixture's postmaster did not receive SIGINT: {ours.returncode}"
            )
        if theirs.poll() is not None:
            raise AssertionError(
                "a process with a different -D directory was terminated too"
            )

    _run_with_children(
        lambda: _spawn(datadir, ours_ready),
        lambda: _spawn(other, theirs_ready),
        body,
    )
