"""The CI gate must fail closed on an exit-code artifact it cannot read.

``scripts/pytest_gate.py`` reads the side file that holds pytest's exit status
after checking that it is a file. That check and the read are two operations, so
the read can still fail: a runner that changed permissions, a path replaced by
something else, or a file unlinked in between. Before this module, such an
``OSError`` escaped ``check()`` and crashed the whole gate with a traceback
instead of failing that one suite — which also hid every later suite.

Each test here drives the gate's own functions against artifacts in ``tmp_path``;
no CI log or database is involved.
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

GATE_PATH = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "pytest_gate.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("pytest_gate_under_test", GATE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


def _write_report(
    path: pathlib.Path,
    *,
    passed: int = 3,
    failed: int = 0,
    errored: int = 0,
    skipped: int = 0,
) -> pathlib.Path:
    """Write a JUnit report the gate accepts, with the requested case counts."""
    cases = [f'<testcase name="pass_{index}"/>' for index in range(passed)]
    cases += [
        f'<testcase name="fail_{index}"><failure message="x"/></testcase>'
        for index in range(failed)
    ]
    cases += [
        f'<testcase name="error_{index}"><error message="x"/></testcase>'
        for index in range(errored)
    ]
    cases += [
        f'<testcase name="skip_{index}"><skipped/></testcase>'
        for index in range(skipped)
    ]
    declared = pathlib.Path(path)
    declared.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuite name="pytest" tests="{passed + failed + errored + skipped}" '
        f'failures="{failed}" errors="{errored}" skipped="{skipped}">'
        + "".join(cases)
        + "</testsuite>",
        encoding="utf-8",
    )
    return declared


def test_missing_exit_code_file_fails_once_without_a_duplicate_message(tmp_path):
    report = _write_report(tmp_path / "suite.xml")
    errors: list[str] = []
    suite = gate.Suite(f"unit|3|{report}|{tmp_path / 'missing.rc'}")

    # The report itself is valid, so only the exit status fails the suite.
    assert gate.check(suite, errors) is None
    assert len(errors) == 1, errors
    assert "no recorded pytest exit code" in errors[0]


def test_unreadable_exit_code_file_fails_the_suite_instead_of_crashing(
    tmp_path, monkeypatch
):
    report = _write_report(tmp_path / "suite.xml")
    rc = tmp_path / "suite.rc"
    rc.write_text("0\n", encoding="utf-8")
    original = pathlib.Path.read_text

    def _deny(self, *args, **kwargs):
        if self == rc:
            raise PermissionError(13, "Permission denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", _deny)

    errors: list[str] = []
    suite = gate.Suite(f"unit|3|{report}|{rc}")

    assert gate.check(suite, errors) is None
    assert len(errors) == 1, errors
    assert "cannot read pytest exit code" in errors[0]
    assert "PermissionError" in errors[0]


def test_exit_code_five_names_no_collection_and_fails_the_suite(tmp_path):
    """pytest exits 5 when it collected nothing, and writes no report.

    The report beside it here is valid but left over from an earlier run, so
    reading it would report another run's passing tests as this run's result.
    """
    stale = _write_report(tmp_path / "stale.xml", passed=3)
    rc = tmp_path / "suite.rc"
    rc.write_text("5\n", encoding="utf-8")

    errors: list[str] = []
    suite = gate.Suite(f"unit|3|{stale}|{rc}")

    assert gate.check(suite, errors) is None
    assert errors == [
        "::error::unit: pytest collected no tests (exit 5); nothing was verified"
    ]


def test_exit_code_five_reports_no_count_and_still_evaluates_later_suites(
    tmp_path, capsys
):
    empty = _write_report(tmp_path / "empty.xml", passed=3)
    empty_rc = tmp_path / "empty.rc"
    empty_rc.write_text("5\n", encoding="utf-8")
    healthy = _write_report(tmp_path / "healthy.xml", passed=2)
    healthy_rc = tmp_path / "healthy.rc"
    healthy_rc.write_text("0\n", encoding="utf-8")

    status = gate.main(
        [
            "--suite",
            f"empty|3|{empty}|{empty_rc}",
            "--suite",
            f"healthy|2|{healthy}|{healthy_rc}",
        ]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert "::error::empty: pytest collected no tests (exit 5)" in captured.out
    # The stale report's count must never be printed as this suite's result.
    assert "empty: 3 passed" not in captured.out
    assert "healthy: 2 passed (minimum 2)" in captured.out
    assert "all suites passed the gate" not in captured.out


def test_non_integer_exit_code_fails_the_suite(tmp_path):
    report = _write_report(tmp_path / "suite.xml")
    rc = tmp_path / "suite.rc"
    rc.write_text("not-a-number\n", encoding="utf-8")

    errors: list[str] = []
    suite = gate.Suite(f"unit|3|{report}|{rc}")

    assert gate.check(suite, errors) is None
    assert len(errors) == 1, errors
    assert "unreadable pytest exit code" in errors[0]


def test_recorded_non_zero_exit_code_fails_the_suite(tmp_path):
    report = _write_report(tmp_path / "suite.xml")
    rc = tmp_path / "suite.rc"
    rc.write_text("7\n", encoding="utf-8")

    errors: list[str] = []
    suite = gate.Suite(f"unit|3|{report}|{rc}")

    # The report itself is valid, so only the exit status fails the suite.
    assert gate.check(suite, errors) is None
    assert errors == [f"::error::unit: pytest exited 7"]


def test_a_failing_suite_does_not_stop_the_next_one(tmp_path, capsys):
    first = _write_report(tmp_path / "first.xml")
    second = _write_report(tmp_path / "second.xml", passed=4)
    first_rc = tmp_path / "first.rc"
    first_rc.write_text("1\n", encoding="utf-8")
    second_rc = tmp_path / "second.rc"
    second_rc.write_text("0\n", encoding="utf-8")

    status = gate.main(
        [
            "--suite",
            f"first|3|{first}|{first_rc}",
            "--suite",
            f"second|4|{second}|{second_rc}",
        ]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert "::error::first: pytest exited 1" in captured.out
    # A suite that failed its exit-status check must not also print a
    # success-style line for the count its report happens to contain.
    assert "first: 3 passed" not in captured.out
    assert "second: 4 passed (minimum 4)" in captured.out


def test_a_suite_without_a_usable_exit_status_prints_no_pass_line(tmp_path, capsys):
    """A missing exit status fails the suite and never reports its count.

    The report here is perfectly valid, so the old gate returned its passed
    count and ``main()`` printed ``broken: 3 passed (minimum 3)`` beside the
    error. The job still exited 1, but the summary line claimed a pass for a
    suite whose recorded status was never readable.
    """
    broken = _write_report(tmp_path / "broken.xml")
    healthy = _write_report(tmp_path / "healthy.xml", passed=2)
    healthy_rc = tmp_path / "healthy.rc"
    healthy_rc.write_text("0\n", encoding="utf-8")

    status = gate.main(
        [
            "--suite",
            f"broken|3|{broken}|{tmp_path / 'absent.rc'}",
            "--suite",
            f"healthy|2|{healthy}|{healthy_rc}",
        ]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert "::error::broken: no recorded pytest exit code" in captured.out
    assert "broken: 3 passed" not in captured.out
    # The later suite is still evaluated, so one broken artifact does not hide
    # the rest of the job.
    assert "healthy: 2 passed (minimum 2)" in captured.out
    assert "all suites passed the gate" not in captured.out


def test_a_report_with_a_failure_fails_even_above_the_minimum(tmp_path, capsys):
    """Enough passing cases never excuse a recorded failure.

    This report has more passing cases than the declared minimum, so the old
    gate returned that count and ``main()`` printed a success-style line beside
    the failure error. The job still exited 1, but the summary claimed a pass
    for a report that recorded a failing test.
    """
    broken = _write_report(tmp_path / "broken.xml", passed=6, failed=1)
    broken_rc = tmp_path / "broken.rc"
    # Exit status 0 isolates the defect: only the report's own failure count
    # can fail this suite, and the count must not also be reported as a pass.
    broken_rc.write_text("0\n", encoding="utf-8")
    healthy = _write_report(tmp_path / "healthy.xml", passed=2)
    healthy_rc = tmp_path / "healthy.rc"
    healthy_rc.write_text("0\n", encoding="utf-8")

    status = gate.main(
        [
            "--suite",
            f"broken|3|{broken}|{broken_rc}",
            "--suite",
            f"healthy|2|{healthy}|{healthy_rc}",
        ]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert "::error::broken: 1 failed/errored test(s) in the JUnit report" in captured.out
    assert "broken: 6 passed" not in captured.out
    # The later suite is still evaluated and can still report its own count.
    assert "healthy: 2 passed (minimum 2)" in captured.out
    assert "all suites passed the gate" not in captured.out


def test_a_report_with_a_skip_fails_even_above_the_minimum(tmp_path, capsys):
    """A skipped test is a missing result, not a passing one.

    An environment-dependent skip used to be invisible whenever enough other
    tests passed: the gate reported the full passing count and the job went
    green with a test that never ran.
    """
    skipped = _write_report(tmp_path / "skipped.xml", passed=6, skipped=1)
    skipped_rc = tmp_path / "skipped.rc"
    skipped_rc.write_text("0\n", encoding="utf-8")
    healthy = _write_report(tmp_path / "healthy.xml", passed=2)
    healthy_rc = tmp_path / "healthy.rc"
    healthy_rc.write_text("0\n", encoding="utf-8")

    status = gate.main(
        [
            "--suite",
            f"skipped|3|{skipped}|{skipped_rc}",
            "--suite",
            f"healthy|2|{healthy}|{healthy_rc}",
        ]
    )

    captured = capsys.readouterr()
    assert status == 1
    assert "::error::skipped: 1 skipped test(s) in the JUnit report" in captured.out
    assert "skipped: 6 passed" not in captured.out
    assert "healthy: 2 passed (minimum 2)" in captured.out
    assert "all suites passed the gate" not in captured.out


def test_a_report_below_the_minimum_prints_no_pass_line(tmp_path, capsys):
    """Too few passing cases is a failure, not a short summary line."""
    short = _write_report(tmp_path / "short.xml", passed=2)
    short_rc = tmp_path / "short.rc"
    short_rc.write_text("0\n", encoding="utf-8")

    status = gate.main(["--suite", f"short|3|{short}|{short_rc}"])

    captured = capsys.readouterr()
    assert status == 1
    assert "::error::short: only 2 test(s) passed, expected at least 3" in captured.out
    assert "short: 2 passed" not in captured.out


def test_a_malformed_minimum_names_the_offending_spec_and_value(tmp_path, capsys):
    """A bad minimum must say which ``--suite`` spec to fix.

    ``int()``'s own message names the value but not the spec, so an operator
    pasting four specs had to work out which one was malformed from a bare
    ``invalid literal for int()`` traceback.
    """
    report = _write_report(tmp_path / "suite.xml")
    rc = tmp_path / "suite.rc"
    rc.write_text("0\n", encoding="utf-8")

    try:
        gate.Suite(f"support|many|{report}|{rc}")
    except ValueError as exc:
        message = str(exc)
    else:  # pragma: no cover - the constructor must raise
        raise AssertionError("Suite() accepted a non-integer minimum")

    assert "support|many|" in message
    assert "'many'" in message
    assert "not an integer minimum" in message

    status = gate.main(["--suite", f"support|many|{report}|{rc}"])
    captured = capsys.readouterr()
    assert status == 2
    assert "support|many|" in captured.err
    assert "'many'" in captured.err


def test_a_report_with_an_unknown_encoding_fails_the_suite_instead_of_crashing(
    tmp_path,
):
    """A declaration expat cannot honour is a gate failure, not a traceback.

    ``ET.fromstring`` raises ``LookupError`` (``unknown encoding: ...``) for an
    XML declaration naming an encoding the parser does not know, and
    ``ValueError`` on runtimes where a conflicting multi-byte declaration is
    rejected before parsing. Neither is an ``ET.ParseError``, so before the fix
    they escaped ``check()`` — which only catches ``GateError`` — and crashed
    the gate with a traceback that also skipped every later suite. This test
    drives the same path and asserts the report is refused and the next suite
    is still evaluated.
    """
    broken = tmp_path / "broken.xml"
    broken.write_text(
        '<?xml version="1.0" encoding="bogus"?>'
        '<testsuite name="pytest" tests="1" failures="0" errors="0" skipped="0">'
        '<testcase name="a"/></testsuite>',
        encoding="utf-8",
    )
    broken_rc = tmp_path / "broken.rc"
    broken_rc.write_text("0\n", encoding="utf-8")
    healthy = _write_report(tmp_path / "healthy.xml")
    healthy_rc = tmp_path / "healthy.rc"
    healthy_rc.write_text("0\n", encoding="utf-8")

    errors: list[str] = []
    broken_suite = gate.Suite(f"broken|1|{broken}|{broken_rc}")

    # Refused through the gate's own error path: no exception escapes.
    assert gate.check(broken_suite, errors) is None
    assert any("not well-formed XML" in message for message in errors)
    assert any(message.startswith("::error::broken:") for message in errors)

    # Processing continued: the following suite is still evaluated and passes.
    assert gate.check(gate.Suite(f"healthy|3|{healthy}|{healthy_rc}"), errors) == 3


# ---------------------------------------------------------------------------
# One authoritative floor configuration
#
# The floors are no longer repeated in each workflow's ``--suite`` spec: the
# workflow names a suite label and its artifacts, and the gate reads the
# minimum from ``scripts/pytest_floors.json``. These tests pin that contract:
# every required suite has exactly one positive floor, a three-part spec uses
# it, and anything ambiguous about the file fails closed.
# ---------------------------------------------------------------------------

import json  # noqa: E402 - grouped with the tests that use it

REQUIRED_SUITES = {
    "integration",
    "regression",
    "support",
    "restart",
    "compatibility",
    "credentials",
    # Issue #176: the dedicated PostgreSQL 16.16 gate over the two repaired
    # migration fixtures (``test_day41_1_migration_reality.py`` and the
    # Alembic-chain test in ``test_background_jobs_integration.py``). It is a
    # required suite like the rest: exactly one positive floor, no duplicate.
    "migration-fixtures",
}


def _floors(tmp_path, document):
    path = tmp_path / "floors.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _spec_files(tmp_path, passed=5):
    report = _write_report(tmp_path / "report.xml", passed=passed)
    rc = tmp_path / "report.rc"
    rc.write_text("0", encoding="utf-8")
    return report, rc


def test_the_committed_floors_cover_every_required_suite():
    floors = gate.load_floors(gate._FLOORS_PATH)
    assert set(floors) == REQUIRED_SUITES
    for label, value in floors.items():
        assert isinstance(value, int) and not isinstance(value, bool), label
        assert value > 0, label


def _use_floors(monkeypatch, path):
    """Point the gate at a floors file without a CLI path argument.

    The floors path is a module constant on purpose (a cli-supplied path let an
    invocation choose any readable file on the runner, and let a caller replace
    the committed floors with one of its own). The pathological-file behaviour
    is still pinned by pointing the constant at a fixture.
    """
    monkeypatch.setattr(gate, "_FLOORS_PATH", path)


def test_a_three_part_spec_uses_the_configured_floor(tmp_path, monkeypatch):
    report, rc = _spec_files(tmp_path, passed=5)
    _use_floors(monkeypatch, _floors(tmp_path, {"support": 5}))
    assert gate.main(["--suite", f"support|{report}|{rc}"]) == 0


def test_a_three_part_spec_below_the_configured_floor_fails(tmp_path, monkeypatch, capsys):
    report, rc = _spec_files(tmp_path, passed=5)
    _use_floors(monkeypatch, _floors(tmp_path, {"support": 6}))
    status = gate.main(["--suite", f"support|{report}|{rc}"])
    assert status == 1
    output = capsys.readouterr().out
    assert "only 5 test(s) passed, expected at least 6" in output


def test_a_three_part_spec_without_a_configured_floor_is_rejected(
    tmp_path, monkeypatch, capsys
):
    report, rc = _spec_files(tmp_path)
    _use_floors(monkeypatch, _floors(tmp_path, {"support": 1}))
    status = gate.main(["--suite", f"integration|{report}|{rc}"])
    assert status == 2
    assert "has no floor in the floors file" in capsys.readouterr().err


def test_a_malformed_floors_file_fails_closed(tmp_path, monkeypatch, capsys):
    path = tmp_path / "floors.json"
    path.write_text("{not json", encoding="utf-8")
    _use_floors(monkeypatch, path)
    report, rc = _spec_files(tmp_path)
    status = gate.main(["--suite", f"support|{report}|{rc}"])
    assert status == 2
    assert "not valid JSON" in capsys.readouterr().err


def test_a_non_positive_floor_is_rejected(tmp_path, monkeypatch, capsys):
    _use_floors(monkeypatch, _floors(tmp_path, {"support": 0}))
    report, rc = _spec_files(tmp_path)
    status = gate.main(["--suite", f"support|{report}|{rc}"])
    assert status == 2
    assert "non-positive floor" in capsys.readouterr().err


def test_an_empty_floors_file_is_rejected(tmp_path, monkeypatch, capsys):
    _use_floors(monkeypatch, _floors(tmp_path, {}))
    report, rc = _spec_files(tmp_path)
    status = gate.main(["--suite", f"support|{report}|{rc}"])
    assert status == 2
    assert "declares no suites" in capsys.readouterr().err


def test_a_missing_floors_file_is_rejected(tmp_path, monkeypatch, capsys):
    report, rc = _spec_files(tmp_path)
    _use_floors(monkeypatch, tmp_path / "absent.json")
    status = gate.main(["--suite", f"support|{report}|{rc}"])
    assert status == 2
    assert "cannot read the floors file" in capsys.readouterr().err


def test_the_floors_path_cannot_be_supplied_on_the_command_line(tmp_path):
    """The floor configuration is not caller-selectable (path traversal).

    An invocation must not be able to name the file that supplies the floors:
    otherwise an arbitrary readable path on the runner decides whether the CI
    gate passes, and a caller can substitute a weaker floor file.
    """
    report, rc = _spec_files(tmp_path)
    with pytest.raises(SystemExit):
        gate.main(["--floors", str(tmp_path / "floors.json"), "--suite", f"support|{report}|{rc}"])


# ---------------------------------------------------------------------------
# PR #178 review remediation: floor-file robustness
# ---------------------------------------------------------------------------


def test_non_utf8_floors_file_is_a_gate_error(tmp_path):
    gate = _load_gate()
    path = tmp_path / "floors.json"
    path.write_bytes(b"\xff\xfe{not json")
    with pytest.raises(gate.GateError, match="UTF-8"):
        gate.load_floors(path)


def test_exact_duplicate_floor_label_is_rejected(tmp_path):
    gate = _load_gate()
    path = tmp_path / "floors.json"
    path.write_text('{"integration": 10, "integration": 1}', encoding="utf-8")
    with pytest.raises(gate.GateError, match="repeats suite label"):
        gate.load_floors(path)


def test_labels_that_collide_after_normalisation_are_rejected(tmp_path):
    gate = _load_gate()
    path = tmp_path / "floors.json"
    path.write_text('{"integration": 10, " integration ": 1}', encoding="utf-8")
    with pytest.raises(gate.GateError, match="more than once"):
        gate.load_floors(path)


def test_a_single_valid_label_is_still_accepted(tmp_path):
    gate = _load_gate()
    path = tmp_path / "floors.json"
    path.write_text('{"integration": 115}', encoding="utf-8")
    assert gate.load_floors(path) == {"integration": 115}
