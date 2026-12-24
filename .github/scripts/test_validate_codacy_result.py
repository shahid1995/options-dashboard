#!/usr/bin/env python3
"""Regression tests for structured Codacy result validation and SARIF conversion."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_codacy_result  # noqa: E402
import validate_sarif  # noqa: E402

import validate_codacy_result as helper


def make_issue(**overrides: object) -> dict:
    issue = {
        "filePath": "src/app.py",
        "patternId": "Ruff_S105_hardcoded-password-string",
        "toolId": "Ruff",
        "line": 28,
        "column": 21,
        "endColumn": 36,
        "message": "Possible hardcoded password assigned",
        "lineContent": "TOKEN = 'TOKEN'",
        "category": "Security",
        "severity": "Error",
    }
    issue.update(overrides)
    return issue


def make_tool_result(**overrides: object) -> dict:
    result = {
        "toolId": "Ruff",
        "status": "success",
        "issueCount": 0,
        "errorCount": 0,
        "durationMs": 12,
        "filesAnalyzed": 10,
    }
    result.update(overrides)
    return result


def make_error(**overrides: object) -> dict:
    error = {
        "toolId": "PMD7",
        "phase": "outputParse",
        "kind": "ParseWarning",
        "message": "Parser warning",
        "level": "warning",
    }
    error.update(overrides)
    return error


def make_capability(**overrides: object) -> dict:
    capability = {
        "ready": [{"toolId": "Ruff", "version": "0.16.8", "runner": "local"}],
        "unavailable": [],
        "checkedAt": "2026-12-24T08:00:00.000Z",
    }
    capability.update(overrides)
    return capability


def make_result(**overrides: object) -> dict:
    result = {
        "metadata": {
            "startedAt": "2026-12-24T08:00:00.000Z",
            "completedAt": "2026-12-24T08:00:01.000Z",
            "durationMs": 1000,
        },
        "capability": make_capability(),
        "issues": [],
        "errors": [],
        "toolResults": [make_tool_result()],
    }
    result.update(overrides)
    return result


def write_result(directory: str, payload: object) -> tuple[Path, Path]:
    result_path = Path(directory) / "results.json"
    report_path = Path(directory) / "results.sarif"
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    return result_path, report_path


def run_validate(
    payload: object, cli_outcome: str = "success"
) -> tuple[int, str, dict | None, Path]:
    directory = tempfile.mkdtemp()
    result_path, report_path = write_result(directory, payload)
    output = io.StringIO()
    with mock.patch.object(validate_codacy_result, "CLI_OUTCOME", cli_outcome):
        with contextlib.redirect_stdout(output):
            code = validate_codacy_result.validate_file(result_path, report_path)
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
    return code, output.getvalue(), report, report_path


def run_cli(argv: list[str], cli_outcome: str = "success") -> tuple[int, str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    with mock.patch.object(validate_codacy_result, "CLI_OUTCOME", cli_outcome):
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = validate_codacy_result.cli(argv)
    return code, output.getvalue(), errors.getvalue()


class CompletionContractTests(unittest.TestCase):
    def assert_failure(self, payload: object, *fragments: str) -> tuple[str, dict | None, Path]:
        code, output, report, report_path = run_validate(payload)
        self.assertEqual(code, 1)
        for fragment in fragments:
            self.assertIn(fragment, output)
        return output, report, report_path

    def test_successful_findings_run_is_accepted(self) -> None:
        payload = make_result(
            issues=[make_issue()],
            toolResults=[make_tool_result(issueCount=1)],
        )
        code, output, report, _ = run_validate(payload)
        self.assertEqual(code, 0)
        self.assertIn("is complete: 1 issue(s) from 1 analyzer(s).", output)
        self.assertIsNotNone(report)

    def test_zero_findings_success_produces_placeholder_sarif(self) -> None:
        code, output, report, _ = run_validate(make_result())
        self.assertEqual(code, 0)
        self.assertIn("is complete: 0 issue(s) from 1 analyzer(s).", output)
        self.assertEqual(report["runs"], [helper.placeholder_run()])

    def test_cloud_only_unavailable_analyzer_is_tolerated(self) -> None:
        payload = make_result(
            capability=make_capability(
                unavailable=[
                    {"toolId": "Semgrep", "reason": "cloud only", "availableVia": "cloud"}
                ]
            )
        )
        code, output, report, _ = run_validate(payload)
        self.assertEqual(code, 0)
        self.assertIn("Cloud-only analyzers skipped: Semgrep.", output)
        self.assertEqual(report["runs"], [helper.placeholder_run()])

    def test_non_cloud_unavailable_analyzer_fails_but_keeps_findings(self) -> None:
        payload = make_result(
            issues=[make_issue()],
            toolResults=[make_tool_result(issueCount=1)],
            capability=make_capability(
                unavailable=[
                    {
                        "toolId": "shellcheck",
                        "reason": "shellcheck binary not found",
                        "availableVia": "manual-install",
                    }
                ]
            ),
        )
        output, report, _ = self.assert_failure(
            payload,
            "required analyzer shellcheck is unavailable: shellcheck binary not found",
        )
        self.assertIn("incomplete; refusing to accept the run", output)
        self.assertEqual(report["runs"][0]["results"][0]["ruleId"], make_issue()["patternId"])

    def test_tool_result_non_success_status_fails(self) -> None:
        for status in ("partial", "failed", "skipped"):
            with self.subTest(status=status):
                payload = make_result(
                    toolResults=[make_tool_result(toolId="Ruff", status=status)]
                )
                self.assert_failure(
                    payload, f"analyzer Ruff finished with status '{status}'."
                )

    def test_pmd7_warning_level_errors_still_fail_via_error_count(self) -> None:
        payload = make_result(
            capability=make_capability(
                ready=[{"toolId": "PMD7", "version": "7.27.0", "runner": "local"}]
            ),
            errors=[
                make_error(
                    toolId="PMD7",
                    phase="toolInvoke",
                    kind="FileError",
                    level="warning",
                    message="analyticalCapital.js: NullPointerException",
                    fileNotAnalyzed=True,
                    filePath="analyticalCapital.js",
                ),
                make_error(toolId="PMD7", level="warning", kind="ParseWarning"),
            ],
            toolResults=[
                make_tool_result(
                    toolId="PMD7",
                    status="success",
                    issueCount=0,
                    errorCount=1358,
                    filesAnalyzed=198,
                )
            ],
        )
        output, report, _ = self.assert_failure(
            payload,
            "analyzer PMD7 reported 1358 error(s) across 198 file(s) (incomplete analysis).",
            "1 warning error(s) from PMD7 (FileError): analyticalCapital.js: NullPointerException",
        )
        self.assertEqual(report["runs"], [helper.placeholder_run()])

    def test_pmd7_error_level_failure_fails_even_with_success_tool_result(self) -> None:
        payload = make_result(
            capability=make_capability(
                ready=[{"toolId": "PMD7", "version": "7.27.0", "runner": "local"}]
            ),
            errors=[
                make_error(
                    toolId="PMD7",
                    phase="toolInvoke",
                    kind="FileError",
                    level="error",
                    message="PMD runtime failure",
                )
            ],
            toolResults=[
                make_tool_result(toolId="PMD7", status="success", filesAnalyzed=198)
            ],
        )
        self.assert_failure(
            payload,
            "1 error error(s) from PMD7 (FileError): PMD runtime failure",
        )

    def test_pmd7_positive_error_count_fails_without_error_entries(self) -> None:
        payload = make_result(
            toolResults=[
                make_tool_result(
                    toolId="PMD7",
                    status="success",
                    issueCount=0,
                    errorCount=1358,
                    filesAnalyzed=198,
                )
            ]
        )
        self.assert_failure(
            payload,
            "analyzer PMD7 reported 1358 error(s) across 198 file(s) (incomplete analysis).",
        )

    def test_pmd7_success_with_zero_findings_and_no_routed_files_is_accepted(self) -> None:
        payload = make_result(
            capability=make_capability(
                ready=[
                    {
                        "toolId": "PMD7",
                        "version": "7.27.0",
                        "runner": "local",
                        "filesRouted": 0,
                    },
                    {
                        "toolId": "ESLint9",
                        "version": "9.39.5",
                        "runner": "local",
                        "filesRouted": 198,
                    },
                ]
            ),
            toolResults=[
                make_tool_result(
                    toolId="PMD7",
                    status="success",
                    issueCount=0,
                    errorCount=0,
                    filesAnalyzed=0,
                ),
                make_tool_result(
                    toolId="ESLint9",
                    status="success",
                    issueCount=0,
                    errorCount=0,
                    filesAnalyzed=198,
                ),
            ],
        )
        code, output, report, _ = run_validate(payload)
        self.assertEqual(code, 0)
        self.assertIn("is complete: 0 issue(s) from 2 analyzer(s).", output)
        self.assertEqual(report["runs"], [helper.placeholder_run()])

    def test_error_level_error_fails_even_with_success_tool_results(self) -> None:
        payload = make_result(
            errors=[make_error(toolId="runner", kind="FileDiscoveryFailed", level="error")]
        )
        self.assert_failure(
            payload,
            "1 error error(s) from runner (FileDiscoveryFailed): Parser warning",
        )

    def test_file_not_analyzed_warning_fails(self) -> None:
        payload = make_result(
            errors=[make_error(toolId="Ruff", fileNotAnalyzed=True, level="warning")]
        )
        self.assert_failure(payload, "1 warning error(s) from Ruff (ParseWarning)")

    def test_normal_warning_without_flagged_conditions_is_tolerated(self) -> None:
        payload = make_result(
            errors=[
                make_error(
                    toolId="Trivy",
                    kind="LineNumbersNotSupported",
                    level="warning",
                    fileNotAnalyzed=False,
                )
            ]
        )
        code, output, _, _ = run_validate(payload)
        self.assertEqual(code, 0)
        self.assertIn("is complete: 0 issue(s)", output)

    def test_non_success_cli_step_outcome_fails_even_when_json_is_clean(self) -> None:
        code, output, _, _ = run_validate(make_result(), cli_outcome="failure")
        self.assertEqual(code, 1)
        self.assertIn("Codacy Analysis CLI step outcome was 'failure'.", output)

    def test_failed_analysis_with_findings_writes_sarif_that_validator_accepts(self) -> None:
        payload = make_result(
            issues=[make_issue()],
            toolResults=[make_tool_result(issueCount=1, errorCount=3)],
        )
        code, output, report, report_path = run_validate(payload)
        self.assertEqual(code, 1)
        self.assertIn("reported 3 error(s)", output)
        self.assertIsNotNone(report)
        validation = io.StringIO()
        with mock.patch.object(validate_sarif, "ANALYSIS_STEP_OUTCOME", "failure"):
            with contextlib.redirect_stdout(validation):
                sarif_code = validate_sarif.validate_file(report_path)
        self.assertEqual(sarif_code, 0)
        self.assertIn("1 run(s), 1 result(s).", validation.getvalue())

    def test_failed_analysis_with_zero_findings_placeholder_is_rejected_by_validator(self) -> None:
        payload = make_result(toolResults=[make_tool_result(errorCount=1)])
        code, _, report, report_path = run_validate(payload)
        self.assertEqual(code, 1)
        self.assertEqual(report["runs"], [helper.placeholder_run()])
        validation = io.StringIO()
        with mock.patch.object(validate_sarif, "ANALYSIS_STEP_OUTCOME", "failure"):
            with contextlib.redirect_stdout(validation):
                sarif_code = validate_sarif.validate_file(report_path)
        self.assertEqual(sarif_code, 1)
        self.assertIn("placeholder for a non-successful analysis.", validation.getvalue())


REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_TOOL_PATTERN_COUNTS = {
    "jackson": 2,
    "shellcheck": 15,
    "Ruff": 91,
    "Trivy": 6,
    "Semgrep": 110,
    "spectral": 54,
    "ESLint9": 130,
    "Bandit": 0,
    "PyLintPython3": 78,
    "Checkov": 74,
    "Lizard": 1,
    "PMD7": 1,
    "Prospector": 2,
}
EXPECTED_LIZARD_EXCLUDES = [
    "options-dashboard-project/backend/tests/**",
    "options-dashboard-project/docs/superpowers/specs/**",
    "*.test.js",
    "test_*.py",
]


class CodacyConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        path = REPO_ROOT / ".codacy" / "codacy.config.json"
        cls.config = json.loads(path.read_text(encoding="utf-8"))
        cls.tools = {tool["toolId"]: tool for tool in cls.config["tools"]}

    def test_config_preserves_auto_discovered_tools_and_patterns(self) -> None:
        counts = {
            tool_id: len(tool["patterns"]) for tool_id, tool in self.tools.items()
        }
        self.assertEqual(counts, EXPECTED_TOOL_PATTERN_COUNTS)
        self.assertEqual(sum(counts.values()), 564)
        self.assertEqual(self.config.get("version"), 1)
        self.assertEqual(self.config.get("exclude", []), [])
        self.assertEqual(self.tools["Lizard"].get("exclude"), EXPECTED_LIZARD_EXCLUDES)

    def test_pmd7_stays_enabled_with_javascript_only_exclusion(self) -> None:
        pmd7 = self.tools["PMD7"]
        self.assertEqual(
            [pattern["patternId"] for pattern in pmd7["patterns"]],
            ["PMD7_category_ecmascript_errorprone_EqualComparison"],
        )
        self.assertEqual(pmd7.get("exclude"), ["**/*.js"])
        self.assertEqual(self.config.get("exclude", []), [])
        for tool_id, tool in self.tools.items():
            if tool_id != "PMD7":
                self.assertNotIn("**/*.js", tool.get("exclude", []))

    def test_pmd7_keeps_non_javascript_eligibility(self) -> None:
        pmd7 = self.tools["PMD7"]
        self.assertEqual(pmd7.get("exclude"), ["**/*.js"])
        for language_glob in ("**/*.java", "**/*.apex", "**/*.cls", "**/*.py"):
            self.assertNotIn(language_glob, pmd7.get("exclude", []))
        self.assertTrue(pmd7["patterns"])

    def test_eslint9_eqeqeq_replaces_pmd7_javascript_equality_coverage(self) -> None:
        eslint9 = self.tools["ESLint9"]
        pattern_ids = [pattern["patternId"] for pattern in eslint9["patterns"]]
        self.assertIn("ESLint9_eqeqeq", pattern_ids)
        self.assertEqual(pattern_ids.count("ESLint9_eqeqeq"), 1)
        self.assertEqual(len(pattern_ids), 130)
        self.assertFalse(eslint9.get("exclude"))

    def test_representative_previously_failing_file_is_routed_to_eslint9(self) -> None:
        source = (
            REPO_ROOT
            / "options-dashboard-project/frontend/app/(app)/activity/page.js"
        )
        text = source.read_text(encoding="utf-8")
        self.assertIn('import { C } from "@/lib/ui";', text)
        self.assertIn("export default function ActivityPage()", text)
        self.assertIn("**/*.js", self.tools["PMD7"]["exclude"])
        self.assertIn(
            "ESLint9_eqeqeq",
            [pattern["patternId"] for pattern in self.tools["ESLint9"]["patterns"]],
        )


class StructuredResultValidationTests(unittest.TestCase):
    def assert_invalid(self, payload: object, fragment: str) -> None:
        code, output, report, _ = run_validate(payload)
        self.assertEqual(code, 1)
        self.assertIn("::error::", output)
        self.assertIn(fragment, output)
        self.assertIsNone(report)

    def test_missing_empty_and_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result_path = Path(directory) / "missing.json"
            report_path = Path(directory) / "results.sarif"
            with mock.patch.object(validate_codacy_result, "CLI_OUTCOME", "success"):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = validate_codacy_result.validate_file(result_path, report_path)
            self.assertEqual(code, 1)
            self.assertIn("does not exist.", output.getvalue())
            result_path.write_text("", encoding="utf-8")
            with mock.patch.object(validate_codacy_result, "CLI_OUTCOME", "success"):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = validate_codacy_result.validate_file(result_path, report_path)
            self.assertEqual(code, 1)
            self.assertIn("is empty.", output.getvalue())
            result_path.write_text("{", encoding="utf-8")
            with mock.patch.object(validate_codacy_result, "CLI_OUTCOME", "success"):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    code = validate_codacy_result.validate_file(result_path, report_path)
            self.assertEqual(code, 1)
            self.assertIn("is not valid JSON:", output.getvalue())
            self.assertFalse(report_path.exists())

    def test_non_object_and_missing_sections_are_rejected(self) -> None:
        self.assert_invalid([], "must be a JSON object.")
        for key, fragment in (
            ("metadata", "has no metadata object."),
            ("capability", "has no capability object."),
            ("issues", "has no issues array."),
            ("errors", "has no errors array."),
            ("toolResults", "has no toolResults array."),
        ):
            with self.subTest(key=key):
                payload = make_result()
                del payload[key]
                self.assert_invalid(payload, fragment)

    def test_invalid_capability_entries_are_rejected(self) -> None:
        cases = [
            (make_capability(ready="nope"), "has no capability.ready array."),
            (make_capability(unavailable={}), "has no capability.unavailable array."),
            (make_capability(ready=[1]), "capability.ready 0 must be a JSON object."),
            (make_capability(ready=[{}]), "capability.ready 0 has invalid toolId."),
            (
                make_capability(unavailable=[{"toolId": "x", "availableVia": 3}]),
                "capability.unavailable 0 has invalid availableVia.",
            ),
        ]
        for capability, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_invalid(make_result(capability=capability), fragment)

    def test_invalid_issue_shapes_are_rejected(self) -> None:
        cases = [
            ([1], "Codacy issue 0 must be a JSON object."),
            ([make_issue(filePath="")], "Codacy issue 0 has invalid filePath."),
            ([make_issue(patternId=None)], "Codacy issue 0 has invalid patternId."),
            ([make_issue(toolId=3)], "Codacy issue 0 has invalid toolId."),
            ([make_issue(message=" ")], "Codacy issue 0 has invalid message."),
            ([make_issue(line=0)], "Codacy issue 0 has invalid line."),
            ([make_issue(column=True)], "Codacy issue 0 has invalid column."),
            ([make_issue(endLine=0)], "Codacy issue 0 has invalid endLine."),
            ([make_issue(sourceId="")], "Codacy issue 0 has invalid sourceId."),
            ([make_issue(severity="Critical")], "Codacy issue 0 has invalid severity."),
        ]
        for issues, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_invalid(make_result(issues=issues), fragment)

    def test_invalid_fix_shapes_are_rejected(self) -> None:
        bad_edits = [{"startLine": 1, "startColumn": 1, "endLine": 1, "endColumn": 2, "text": "x"}]
        cases = [
            ("not-a-dict", "Codacy issue 0 fix must be a JSON object."),
            ({"edits": bad_edits}, "Codacy issue 0 fix has invalid applicability."),
            ({"applicability": "safe"}, "Codacy issue 0 fix has no edits."),
            (
                {"applicability": "safe", "edits": []},
                "Codacy issue 0 fix has no edits.",
            ),
            (
                {"applicability": "safe", "edits": [1]},
                "Codacy issue 0 fix edit 0 must be a JSON object.",
            ),
            (
                {"applicability": "safe", "edits": [{**bad_edits[0], "text": 7}]},
                "Codacy issue 0 fix edit 0 has invalid text.",
            ),
            (
                {"applicability": "safe", "edits": [{**bad_edits[0], "startLine": 0}]},
                "Codacy issue 0 fix edit 0 has invalid startLine.",
            ),
        ]
        for fix, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_invalid(make_result(issues=[make_issue(fix=fix)]), fragment)

    def test_invalid_error_and_tool_result_shapes_are_rejected(self) -> None:
        cases = [
            ("errors", [1], "Codacy error 0 must be a JSON object."),
            ("errors", [make_error(toolId="")], "Codacy error 0 has invalid toolId."),
            ("errors", [make_error(kind=None)], "Codacy error 0 has invalid kind."),
            ("errors", [make_error(message="")], "Codacy error 0 has invalid message."),
            ("errors", [make_error(level="fatal")], "Codacy error 0 has invalid level."),
            ("toolResults", [1], "Codacy toolResults 0 must be a JSON object."),
            (
                "toolResults",
                [make_tool_result(toolId="")],
                "Codacy toolResults 0 has invalid toolId.",
            ),
            (
                "toolResults",
                [make_tool_result(status="running")],
                "Codacy toolResults 0 has invalid status.",
            ),
            (
                "toolResults",
                [make_tool_result(errorCount=-1)],
                "Codacy toolResults 0 has invalid errorCount.",
            ),
            (
                "toolResults",
                [make_tool_result(filesAnalyzed="many")],
                "Codacy toolResults 0 has invalid filesAnalyzed.",
            ),
        ]
        for key, items, fragment in cases:
            with self.subTest(fragment=fragment):
                self.assert_invalid(make_result(**{key: items}), fragment)


class SarifConversionTests(unittest.TestCase):
    def test_conversion_mirrors_cli_driver_rules_results_and_fixes(self) -> None:
        issues = [
            make_issue(
                sourceId="source-1",
                hint="use a secret",
                endLine=29,
                fix={
                    "applicability": "safe",
                    "description": "Replace literal",
                    "edits": [
                        {
                            "startLine": 28,
                            "startColumn": 13,
                            "endLine": 28,
                            "endColumn": 29,
                            "text": "settings.token",
                        }
                    ],
                },
            ),
            make_issue(
                patternId="Ruff_B023_function-uses-loop-variable",
                severity="High",
                line=10,
                column=5,
                endColumn=9,
            ),
            make_issue(toolId="PMD7", patternId="PMD7_Rule", severity="Warning"),
            make_issue(toolId="PMD7", patternId="PMD7_Info", severity="Info"),
        ]
        payload = make_result(
            issues=issues,
            toolResults=[
                make_tool_result(toolId="Ruff", issueCount=2),
                make_tool_result(toolId="PMD7", issueCount=2),
            ],
        )
        code, _, report, _ = run_validate(payload)
        self.assertEqual(code, 0)
        self.assertEqual(report["$schema"], helper.SARIF_SCHEMA)
        self.assertEqual(report["version"], "2.1.0")
        self.assertEqual([run["tool"]["driver"]["name"] for run in report["runs"]], ["Ruff", "PMD7"])
        ruff = report["runs"][0]
        self.assertEqual(ruff["tool"]["driver"]["version"], "0.0.1")
        self.assertEqual([rule["id"] for rule in ruff["tool"]["driver"]["rules"]], [
            make_issue()["patternId"],
            "Ruff_B023_function-uses-loop-variable",
        ])
        self.assertEqual(
            ruff["tool"]["driver"]["rules"][0]["shortDescription"]["text"],
            make_issue()["message"],
        )
        first, second = ruff["results"]
        self.assertEqual(first["ruleIndex"], 0)
        self.assertEqual(first["level"], "error")
        self.assertEqual(
            first["properties"],
            {"sourceId": "source-1", "hint": "use a secret", "fixApplicability": "safe"},
        )
        self.assertEqual(
            first["fixes"][0],
            {
                "description": {"text": "Replace literal"},
                "artifactChanges": [
                    {
                        "artifactLocation": {
                            "uri": "src/app.py",
                            "uriBaseId": "%SRCROOT%",
                        },
                        "replacements": [
                            {
                                "deletedRegion": {
                                    "startLine": 28,
                                    "startColumn": 13,
                                    "endLine": 28,
                                    "endColumn": 29,
                                },
                                "insertedContent": {"text": "settings.token"},
                            }
                        ],
                    }
                ],
            },
        )
        location = first["locations"][0]["physicalLocation"]
        self.assertEqual(
            location,
            {
                "artifactLocation": {"uri": "src/app.py", "uriBaseId": "%SRCROOT%"},
                "region": {
                    "startLine": 28,
                    "startColumn": 21,
                    "endLine": 29,
                    "endColumn": 36,
                },
            },
        )
        self.assertEqual(second["level"], "warning")
        self.assertNotIn("fixes", second)
        self.assertEqual(list(second["locations"][0]["physicalLocation"]["region"]), [
            "startLine",
            "startColumn",
            "endColumn",
        ])
        pmd = report["runs"][1]
        self.assertEqual([result["level"] for result in pmd["results"]], ["warning", "note"])

    def test_fix_description_defaults_to_pattern_id(self) -> None:
        issue = make_issue(
            fix={
                "applicability": "unsafe",
                "edits": [
                    {
                        "startLine": 1,
                        "startColumn": 1,
                        "endLine": 1,
                        "endColumn": 2,
                        "text": "",
                    }
                ],
            }
        )
        issue.pop("endColumn")
        code, _, report, _ = run_validate(
            make_result(issues=[issue], toolResults=[make_tool_result(issueCount=1)])
        )
        self.assertEqual(code, 0)
        result = report["runs"][0]["results"][0]
        self.assertEqual(
            result["fixes"][0]["description"]["text"],
            f"Fix for {issue['patternId']}",
        )
        self.assertEqual(result["properties"], {"fixApplicability": "unsafe"})
        self.assertEqual(
            result["locations"][0]["physicalLocation"]["region"],
            {"startLine": 28, "startColumn": 21},
        )


class CliTests(unittest.TestCase):
    def test_usage_requires_exactly_one_argument(self) -> None:
        for argv in (["validate_codacy_result.py"], ["a", "b", "c"]):
            with self.subTest(argv=argv):
                code, output, errors = run_cli(argv)
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                self.assertIn("usage: validate_codacy_result.py <results.json>", errors)

    def test_disallowed_path_is_rejected(self) -> None:
        code, output, errors = run_cli(["validate_codacy_result.py", "../results.json"])
        self.assertEqual(code, 1)
        self.assertIn("is not allowed; expected results.json.", output)
        self.assertEqual(errors, "")

    def test_cli_reads_and_writes_fixed_files_in_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            write_result(directory, make_result())
            previous = os.getcwd()
            try:
                os.chdir(directory)
                with mock.patch.object(validate_codacy_result, "CLI_OUTCOME", "success"):
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        code = validate_codacy_result.cli(
                            ["validate_codacy_result.py", "results.json"]
                        )
            finally:
                os.chdir(previous)
            report = json.loads((Path(directory) / "results.sarif").read_text())
        self.assertEqual(code, 0)
        self.assertIn("is complete: 0 issue(s)", output.getvalue())
        self.assertEqual(report["runs"], [helper.placeholder_run()])


if __name__ == "__main__":
    unittest.main()
