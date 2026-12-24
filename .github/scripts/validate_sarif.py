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


def fail(message: str) -> int:
    print(f"::error::{message}")
    return 1


def main(path_str: str) -> int:
    path = Path(path_str)
    if not path.is_file():
        return fail(f"SARIF report {path} does not exist.")
    try:
        if path.stat().st_size == 0:
            return fail(f"SARIF report {path} is empty.")
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return fail(f"SARIF report {path} is not valid JSON: {exc}")

    if not isinstance(report, dict):
        return fail(f"SARIF report {path} must be a JSON object.")
    version = report.get("version")
    if version != SUPPORTED_VERSION:
        return fail(
            f"SARIF report {path} has unsupported version {version!r}; "
            f"expected {SUPPORTED_VERSION}."
        )
    runs = report.get("runs")
    if not isinstance(runs, list) or not runs:
        return fail(f"SARIF report {path} has no SARIF runs.")

    analyzed_runs: list[tuple[str, int]] = []
    for run_index, run in enumerate(runs):
        if not isinstance(run, dict):
            return fail(f"SARIF run {run_index} must be a JSON object.")
        tool = run.get("tool")
        if not isinstance(tool, dict):
            return fail(f"SARIF run {run_index} has no tool object.")
        driver = tool.get("driver")
        if not isinstance(driver, dict):
            return fail(f"SARIF run {run_index} has no tool.driver object.")
        name = driver.get("name")
        if not isinstance(name, str) or not name.strip():
            return fail(f"SARIF run {run_index} has no tool.driver.name.")
        results = run.get("results")
        if not isinstance(results, list):
            return fail(f"SARIF run {run_index} has no results array.")
        for result_index, result in enumerate(results):
            if not isinstance(result, dict):
                return fail(
                    f"SARIF run {run_index} result {result_index} must be a JSON object."
                )
        analyzed_runs.append((name.strip(), len(results)))

    # The pinned CLI emits a single empty codacy-analysis placeholder both when
    # an analysis fails and when a completed analysis finds zero issues. The
    # workflow passes the analysis step outcome so the placeholder is rejected
    # after any non-success analysis, while a genuine zero-finding CLI report
    # is accepted only when the analysis step itself succeeded.
    placeholder_present = any(name == PLACEHOLDER_DRIVER for name, _ in analyzed_runs)
    if placeholder_present:
        sole_empty_placeholder = analyzed_runs == [(PLACEHOLDER_DRIVER, 0)]
        if not (sole_empty_placeholder and ANALYSIS_STEP_OUTCOME == "success"):
            return fail(
                f"SARIF report {path} contains the empty {PLACEHOLDER_DRIVER} "
                "placeholder for a non-successful analysis."
            )
        print(
            f"SARIF report {path} is valid: 0 findings from the completed "
            f"{PLACEHOLDER_DRIVER} CLI run (analysis step succeeded)."
        )
        return 0

    total = sum(count for _, count in analyzed_runs)
    print(f"SARIF report {path} is valid: {len(runs)} run(s), {total} result(s).")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: validate_sarif.py <report.sarif>", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
