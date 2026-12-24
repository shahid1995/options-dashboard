#!/usr/bin/env python3
"""Regression tests for the Codacy SARIF validator."""
from __future__ import annotations

import contextlib
import io
import json
import os
# Bandit B404: subprocess is used only by the fixed-path CLI tests below.
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_sarif  # noqa: E402


def make_run(name: str = "Ruff", results: list[object] | None = None) -> dict:
    return {
        "tool": {"driver": {"name": name}},
        "results": [] if results is None else results,
    }


def make_report(runs: object = None, version: object = "2.1.0") -> dict:
    if runs is None:
        runs = [make_run(results=[{}])]
    return {"version": version, "runs": runs}


def write_report(directory: str, report: object) -> Path:
    path = Path(directory) / "results.sarif"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def run_main(path: Path, outcome: str = "success") -> tuple[int, str]:
    output = io.StringIO()
    with mock.patch.object(validate_sarif, "ANALYSIS_STEP_OUTCOME", outcome):
        with contextlib.redirect_stdout(output):
            code = validate_sarif.main(str(path))
    return code, output.getvalue()


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        code = validate_sarif.cli(argv)
    return code, output.getvalue(), errors.getvalue()


def run_validator_script(
    directory: str, report_arg: str, outcome: str
) -> subprocess.CompletedProcess[str]:
    script = Path(__file__).resolve().parent / "validate_sarif.py"
    if script.resolve() != script or not script.is_file():
        raise RuntimeError("validator script path must resolve beside this test module")
    env = dict(os.environ, ANALYSIS_STEP_OUTCOME=outcome)
    # Bandit B603: interpreter and script are fixed by the test module path;
    # no shell is used and report_arg is rejected unless it is results.sarif.
    return subprocess.run(  # nosec B603
        [sys.executable, str(script), report_arg],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )


class ValidateSarifFileTests(unittest.TestCase):
    def assert_error(self, report: object, expected_suffix: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_report(directory, report)
            code, output = run_main(path)
        self.assertEqual(code, 1)
        if expected_suffix.startswith("SARIF run "):
            expected = f"::error::{expected_suffix}\n"
        else:
            expected = f"::error::SARIF report {path} {expected_suffix}\n"
        self.assertEqual(output, expected)

    def test_missing_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.sarif"
            code, output = run_main(path)
        self.assertEqual(code, 1)
        self.assertEqual(output, f"::error::SARIF report {path} does not exist.\n")

    def test_empty_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty.sarif"
            path.touch()
            code, output = run_main(path)
        self.assertEqual(code, 1)
        self.assertEqual(output, f"::error::SARIF report {path} is empty.\n")

    def test_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.sarif"
            path.write_text("{", encoding="utf-8")
            code, output = run_main(path)
        self.assertEqual(code, 1)
        self.assertTrue(
            output.startswith(f"::error::SARIF report {path} is not valid JSON: ")
        )

    def test_non_object_report(self) -> None:
        self.assert_error([], "must be a JSON object.")

    def test_unsupported_version(self) -> None:
        self.assert_error(
            make_report(version="2.0.0"),
            "has unsupported version '2.0.0'; expected 2.1.0.",
        )
        self.assert_error(
            make_report(version=None),
            "has unsupported version None; expected 2.1.0.",
        )

    def test_missing_or_empty_runs(self) -> None:
        self.assert_error({"version": "2.1.0"}, "has no SARIF runs.")
        self.assert_error(make_report(runs=[]), "has no SARIF runs.")
        self.assert_error(make_report(runs="nope"), "has no SARIF runs.")

    def test_invalid_run_structures(self) -> None:
        cases = [
            ([1], "SARIF run 0 must be a JSON object."),
            ([{"results": []}], "SARIF run 0 has no tool object."),
            ([{"tool": [], "results": []}], "SARIF run 0 has no tool object."),
            ([{"tool": {}, "results": []}], "SARIF run 0 has no tool.driver object."),
            (
                [{"tool": {"driver": {}}, "results": []}],
                "SARIF run 0 has no tool.driver.name.",
            ),
            (
                [{"tool": {"driver": {"name": "   "}}, "results": []}],
                "SARIF run 0 has no tool.driver.name.",
            ),
            (
                [{"tool": {"driver": {"name": 7}}, "results": []}],
                "SARIF run 0 has no tool.driver.name.",
            ),
            ([{"tool": {"driver": {"name": "Ruff"}}}], "SARIF run 0 has no results array."),
            (
                [{"tool": {"driver": {"name": "Ruff"}}, "results": {}}],
                "SARIF run 0 has no results array.",
            ),
            (
                [make_run(results=[1])],
                "SARIF run 0 result 0 must be a JSON object.",
            ),
        ]
        for runs, suffix in cases:
            with self.subTest(suffix=suffix):
                self.assert_error(make_report(runs=runs), suffix)

    def test_valid_multi_run_report(self) -> None:
        report = make_report(
            runs=[
                make_run(" Ruff ", results=[{}, {}]),
                make_run("PMD7", results=[{}]),
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            path = write_report(directory, report)
            code, output = run_main(path)
        self.assertEqual(code, 0)
        self.assertEqual(
            output,
            f"SARIF report {path} is valid: 2 run(s), 3 result(s).\n",
        )

    def test_real_analyzer_empty_results_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_report(directory, make_report(runs=[make_run("Ruff", [])]))
            code, output = run_main(path, outcome="")
        self.assertEqual(code, 0)
        self.assertEqual(output, f"SARIF report {path} is valid: 1 run(s), 0 result(s).\n")


class ValidateSarifPlaceholderTests(unittest.TestCase):
    def assert_placeholder_result(
        self, runs: list[dict], outcome: str, expected_code: int
    ) -> str:
        with tempfile.TemporaryDirectory() as directory:
            path = write_report(directory, make_report(runs=runs))
            code, output = run_main(path, outcome=outcome)
        self.assertEqual(code, expected_code)
        return output

    def test_sole_empty_placeholder_accepted_after_success(self) -> None:
        output = self.assert_placeholder_result(
            [make_run(validate_sarif.PLACEHOLDER_DRIVER, [])], "success", 0
        )
        self.assertIn("valid: 0 findings from the completed codacy-analysis", output)

    def test_placeholder_rejected_for_non_success_outcomes(self) -> None:
        for outcome in ("failure", "cancelled", "skipped", ""):
            with self.subTest(outcome=outcome):
                output = self.assert_placeholder_result(
                    [make_run(validate_sarif.PLACEHOLDER_DRIVER, [])], outcome, 1
                )
                self.assertIn(
                    "contains the empty codacy-analysis placeholder "
                    "for a non-successful analysis.",
                    output,
                )

    def test_placeholder_rejected_when_mixed_with_real_analyzer(self) -> None:
        output = self.assert_placeholder_result(
            [
                make_run(validate_sarif.PLACEHOLDER_DRIVER, []),
                make_run("Ruff", []),
            ],
            "success",
            1,
        )
        self.assertIn("empty codacy-analysis placeholder", output)

    def test_placeholder_rejected_when_it_has_results(self) -> None:
        output = self.assert_placeholder_result(
            [make_run(validate_sarif.PLACEHOLDER_DRIVER, [{}])], "success", 1
        )
        self.assertIn("empty codacy-analysis placeholder", output)

    def test_structural_error_wins_before_placeholder_check(self) -> None:
        output = self.assert_placeholder_result(
            [
                make_run(validate_sarif.PLACEHOLDER_DRIVER, []),
                {"tool": {"driver": {"name": "Ruff"}}},
            ],
            "success",
            1,
        )
        self.assertIn("SARIF run 1 has no results array.", output)
        self.assertNotIn("placeholder", output)


class ValidateSarifCliTests(unittest.TestCase):
    def test_usage_requires_exactly_one_argument(self) -> None:
        for argv in (["validate_sarif.py"], ["validate_sarif.py", "a", "b"]):
            with self.subTest(argv=argv):
                code, output, errors = run_cli(argv)
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                self.assertIn("usage: validate_sarif.py <report.sarif>", errors)

    def test_cli_rejects_non_fixed_report_path(self) -> None:
        code, output, errors = run_cli(["validate_sarif.py", "../results.sarif"])
        self.assertEqual(code, 1)
        self.assertIn("is not allowed; expected results.sarif.", output)
        self.assertEqual(errors, "")

    def test_cli_reads_fixed_report_in_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            write_report(directory, make_report())
            previous = os.getcwd()
            try:
                os.chdir(directory)
                with mock.patch.object(validate_sarif, "ANALYSIS_STEP_OUTCOME", "success"):
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        code = validate_sarif.cli(["validate_sarif.py", "results.sarif"])
            finally:
                os.chdir(previous)
        self.assertEqual(code, 0)
        self.assertIn("valid: 1 run(s), 1 result(s).", output.getvalue())

    def test_subprocess_entrypoint_honors_outcome_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            write_report(
                directory,
                make_report(runs=[make_run(validate_sarif.PLACEHOLDER_DRIVER, [])]),
            )
            failed = run_validator_script(directory, "results.sarif", " failure ")
            passed = run_validator_script(directory, "results.sarif", " success ")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("placeholder for a non-successful analysis.", failed.stdout)
        self.assertEqual(passed.returncode, 0)
        self.assertIn("0 findings from the completed codacy-analysis", passed.stdout)

    def test_subprocess_entrypoint_rejects_untrusted_report_argument(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            rejected = run_validator_script(directory, "../results.sarif", " success ")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("is not allowed; expected results.sarif.", rejected.stdout)


if __name__ == "__main__":
    unittest.main()
