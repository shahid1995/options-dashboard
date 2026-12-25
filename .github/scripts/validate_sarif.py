#!/usr/bin/env python3
"""Validate a Codacy SARIF report before GitHub code scanning upload."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SUPPORTED_VERSION = "2.1.0"
PLACEHOLDER_DRIVER = "codacy-analysis"
ANALYSIS_STEP_OUTCOME = os.environ.get("ANALYSIS_STEP_OUTCOME", "").strip()
REPORT_PATH = Path("results.sarif")


class InvalidReport(Exception):
    """Raised when a SARIF report fails validation."""


def fail(message: str) -> int:
    print(f"::error::{message}")
    return 1


def require(condition: bool, message: str) -> None:
    if not condition:
        raise InvalidReport(message)


def load_report(path: Path) -> object:
    require(path.is_file(), f"SARIF report {path} does not exist.")
    try:
        require(path.stat().st_size != 0, f"SARIF report {path} is empty.")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidReport(f"SARIF report {path} is not valid JSON: {exc}") from exc


def validate_results(results: list[object], run_index: int) -> None:
    for result_index, result in enumerate(results):
        require(
            isinstance(result, dict),
            f"SARIF run {run_index} result {result_index} must be a JSON object.",
        )


def validate_run(run: object, run_index: int) -> tuple[str, int]:
    require(isinstance(run, dict), f"SARIF run {run_index} must be a JSON object.")
    tool = run.get("tool")
    require(isinstance(tool, dict), f"SARIF run {run_index} has no tool object.")
    driver = tool.get("driver")
    require(isinstance(driver, dict), f"SARIF run {run_index} has no tool.driver object.")
    name = driver.get("name")
    require(
        isinstance(name, str) and bool(name.strip()),
        f"SARIF run {run_index} has no tool.driver.name.",
    )
    results = run.get("results")
    require(isinstance(results, list), f"SARIF run {run_index} has no results array.")
    validate_results(results, run_index)
    return name.strip(), len(results)


def validate_runs(runs: object, path: Path) -> list[tuple[str, int]]:
    require(isinstance(runs, list) and bool(runs), f"SARIF report {path} has no SARIF runs.")
    return [validate_run(run, index) for index, run in enumerate(runs)]


def validate_document(report: object, path: Path) -> list[tuple[str, int]]:
    require(isinstance(report, dict), f"SARIF report {path} must be a JSON object.")
    version = report.get("version")
    require(
        version == SUPPORTED_VERSION,
        f"SARIF report {path} has unsupported version {version!r}; "
        f"expected {SUPPORTED_VERSION}.",
    )
    return validate_runs(report.get("runs"), path)


def validate_placeholder(path: Path, analyzed_runs: list[tuple[str, int]]) -> bool:
    if not any(name == PLACEHOLDER_DRIVER for name, _ in analyzed_runs):
        return False
    sole_empty_placeholder = analyzed_runs == [(PLACEHOLDER_DRIVER, 0)]
    require(
        sole_empty_placeholder and ANALYSIS_STEP_OUTCOME == "success",
        f"SARIF report {path} contains the empty {PLACEHOLDER_DRIVER} "
        "placeholder for a non-successful analysis.",
    )
    return True


def validate_file(path: Path) -> int:
    try:
        report = load_report(path)
        analyzed_runs = validate_document(report, path)
        if validate_placeholder(path, analyzed_runs):
            print(
                f"SARIF report {path} is valid: 0 findings from the completed "
                f"{PLACEHOLDER_DRIVER} CLI run (analysis step succeeded)."
            )
            return 0
    except InvalidReport as exc:
        return fail(str(exc))
    total = sum(count for _, count in analyzed_runs)
    print(f"SARIF report {path} is valid: {len(analyzed_runs)} run(s), {total} result(s).")
    return 0


def cli(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: validate_sarif.py <report.sarif>", file=sys.stderr)
        return 2
    # The report name is fixed by the workflow. Never derive a filesystem path
    # from an argument value, so untrusted input cannot traverse directories.
    if argv[1] != str(REPORT_PATH):
        return fail(f"SARIF report {argv[1]} is not allowed; expected {REPORT_PATH}.")
    return validate_file(REPORT_PATH)


def main(path_str: str) -> int:
    return validate_file(Path(path_str))


if __name__ == "__main__":
    sys.exit(cli(sys.argv))
