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
