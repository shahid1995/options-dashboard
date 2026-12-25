#!/usr/bin/env python3
"""Validate Codacy Analysis CLI JSON output and convert it to SARIF 2.1.0.

The pinned Codacy CLI exits 0 when analyzers report only warning-level errors
(for example PMD 7 parser warnings), so the workflow inspects this structured
result instead of relying on the action's exit code or log text.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

RESULT_PATH = Path("results.json")
REPORT_PATH = Path("results.sarif")
SARIF_SCHEMA = (
    "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/"
    "schemas/sarif-schema-2.1.0.json"
)
SARIF_VERSION = "2.1.0"
PLACEHOLDER_DRIVER = "codacy-analysis"
CLI_OUTCOME = os.environ.get("CODACY_ANALYSIS_OUTCOME", "").strip()
TOOL_STATUSES = {"success", "partial", "failed", "skipped"}
ERROR_LEVELS = {"info", "warning", "error"}
SEVERITIES = {"Info", "Warning", "High", "Error"}
SARIF_LEVELS = {"Error": "error", "High": "warning", "Warning": "warning", "Info": "note"}


class InvalidResult(Exception):
    """Raised when the structured Codacy result fails schema validation."""


def fail(message: str) -> int:
    print(f"::error::{message}")
    return 1


def require(condition: bool, message: str) -> None:
    if not condition:
        raise InvalidResult(message)


def is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def is_nonneg_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_positive_int(value: object) -> bool:
    return is_nonneg_int(value) and value >= 1


def load_result(path: Path) -> dict[str, Any]:
    require(path.is_file(), f"Codacy result {path} does not exist.")
    try:
        require(path.stat().st_size != 0, f"Codacy result {path} is empty.")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidResult(f"Codacy result {path} is not valid JSON: {exc}") from exc
    require(isinstance(data, dict), f"Codacy result {path} must be a JSON object.")
    return data


def validate_edit(edit: object, issue_index: int, edit_index: int) -> None:
    label = f"Codacy issue {issue_index} fix edit {edit_index}"
    require(isinstance(edit, dict), f"{label} must be a JSON object.")
    for field in ("startLine", "startColumn", "endLine", "endColumn"):
        require(is_positive_int(edit.get(field)), f"{label} has invalid {field}.")
    require(isinstance(edit.get("text"), str), f"{label} has invalid text.")


def validate_fix(fix: object, issue_index: int) -> None:
    label = f"Codacy issue {issue_index} fix"
    require(isinstance(fix, dict), f"{label} must be a JSON object.")
    require(is_text(fix.get("applicability")), f"{label} has invalid applicability.")
    edits = fix.get("edits")
    require(isinstance(edits, list) and bool(edits), f"{label} has no edits.")
    for edit_index, edit in enumerate(edits):
        validate_edit(edit, issue_index, edit_index)


def validate_issue(issue: object, index: int) -> None:
    label = f"Codacy issue {index}"
    require(isinstance(issue, dict), f"{label} must be a JSON object.")
    for field in ("filePath", "patternId", "toolId", "message"):
        require(is_text(issue.get(field)), f"{label} has invalid {field}.")
    for field in ("line", "column"):
        require(is_positive_int(issue.get(field)), f"{label} has invalid {field}.")
    require(issue.get("severity") in SEVERITIES, f"{label} has invalid severity.")
    validate_optional_issue_fields(issue, index)


def validate_optional_issue_fields(issue: dict[str, Any], issue_index: int) -> None:
    label = f"Codacy issue {issue_index}"
    for field in ("endLine", "endColumn"):
        if field in issue:
            require(is_positive_int(issue[field]), f"{label} has invalid {field}.")
    for field in ("sourceId", "hint"):
        if field in issue:
            require(is_text(issue[field]), f"{label} has invalid {field}.")
    if "fix" in issue:
        validate_fix(issue["fix"], issue_index)


def validate_error(error: object, index: int) -> None:
    label = f"Codacy error {index}"
    require(isinstance(error, dict), f"{label} must be a JSON object.")
    for field in ("toolId", "kind", "message"):
        require(is_text(error.get(field)), f"{label} has invalid {field}.")
    require(error.get("level") in ERROR_LEVELS, f"{label} has invalid level.")


def validate_capability_entry(entry: object, list_name: str, index: int) -> None:
    label = f"Codacy capability.{list_name} {index}"
    require(isinstance(entry, dict), f"{label} must be a JSON object.")
    require(is_text(entry.get("toolId")), f"{label} has invalid toolId.")
    if "availableVia" in entry:
        require(is_text(entry["availableVia"]), f"{label} has invalid availableVia.")


def validate_capability(capability: object) -> None:
    require(isinstance(capability, dict), "Codacy result has no capability object.")
    for list_name in ("ready", "unavailable"):
        entries = capability.get(list_name)
        require(isinstance(entries, list), f"Codacy result has no capability.{list_name} array.")
        for index, entry in enumerate(entries):
            validate_capability_entry(entry, list_name, index)


def validate_tool_result(item: object, index: int) -> None:
    label = f"Codacy toolResults {index}"
    require(isinstance(item, dict), f"{label} must be a JSON object.")
    require(is_text(item.get("toolId")), f"{label} has invalid toolId.")
    require(item.get("status") in TOOL_STATUSES, f"{label} has invalid status.")
    for field in ("issueCount", "errorCount", "filesAnalyzed"):
        require(is_nonneg_int(item.get(field)), f"{label} has invalid {field}.")


def validate_items(result: dict[str, Any], key: str, validator: Any) -> None:
    items = result.get(key)
    require(isinstance(items, list), f"Codacy result has no {key} array.")
    for index, item in enumerate(items):
        validator(item, index)


def validate_result(result: object) -> dict[str, Any]:
    require(isinstance(result, dict), "Codacy result must be a JSON object.")
    require(isinstance(result.get("metadata"), dict), "Codacy result has no metadata object.")
    validate_capability(result.get("capability"))
    validate_items(result, "issues", validate_issue)
    validate_items(result, "errors", validate_error)
    validate_items(result, "toolResults", validate_tool_result)
    return result


def tool_result_reasons(result: dict[str, Any]) -> list[str]:
    reasons = []
    for item in result["toolResults"]:
        if item["status"] != "success":
            reasons.append(
                f"analyzer {item['toolId']} finished with status {item['status']!r}."
            )
        if item["errorCount"] > 0:
            reasons.append(
                f"analyzer {item['toolId']} reported {item['errorCount']} error(s) "
                f"across {item['filesAnalyzed']} file(s) (incomplete analysis)."
            )
    return reasons


def error_reasons(result: dict[str, Any]) -> list[str]:
    groups: dict[tuple[str, str, str], list[str]] = {}
    for error in result["errors"]:
        if error["level"] != "error" and not error.get("fileNotAnalyzed"):
            continue
        key = (error["toolId"], error["kind"], error["level"])
        groups.setdefault(key, []).append(error["message"])
    reasons = []
    for (tool_id, kind, level), messages in groups.items():
        sample = messages[0].splitlines()[0][:240]
        reasons.append(
            f"{len(messages)} {level} error(s) from {tool_id} ({kind}): {sample}"
        )
    return reasons


def capability_reasons(result: dict[str, Any]) -> list[str]:
    reasons = []
    for entry in result["capability"]["unavailable"]:
        if entry.get("availableVia") == "cloud":
            continue
        reason = entry.get("reason") or "unavailable locally"
        reasons.append(f"required analyzer {entry['toolId']} is unavailable: {reason}")
    return reasons


def completion_reasons(result: dict[str, Any]) -> list[str]:
    reasons = []
    if CLI_OUTCOME and CLI_OUTCOME != "success":
        reasons.append(f"Codacy Analysis CLI step outcome was {CLI_OUTCOME!r}.")
    reasons.extend(tool_result_reasons(result))
    reasons.extend(error_reasons(result))
    reasons.extend(capability_reasons(result))
    return reasons


def sarif_properties(issue: dict[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    if issue.get("sourceId"):
        properties["sourceId"] = issue["sourceId"]
    if issue.get("hint"):
        properties["hint"] = issue["hint"]
    if issue.get("fix"):
        properties["fixApplicability"] = issue["fix"]["applicability"]
    return {"properties": properties} if properties else {}


def sarif_fix(issue: dict[str, Any]) -> dict[str, Any]:
    fix = issue["fix"]
    replacements = [
        {
            "deletedRegion": {
                "startLine": edit["startLine"],
                "startColumn": edit["startColumn"],
                "endLine": edit["endLine"],
                "endColumn": edit["endColumn"],
            },
            "insertedContent": {"text": edit["text"]},
        }
        for edit in fix["edits"]
    ]
    return {
        "description": {"text": fix.get("description") or f"Fix for {issue['patternId']}"},
        "artifactChanges": [
            {
                "artifactLocation": {"uri": issue["filePath"], "uriBaseId": "%SRCROOT%"},
                "replacements": replacements,
            }
        ],
    }


def sarif_result(issue: dict[str, Any], rule_indexes: dict[str, int]) -> dict[str, Any]:
    result = {
        "ruleId": issue["patternId"],
        "ruleIndex": rule_indexes[issue["patternId"]],
        "level": SARIF_LEVELS[issue["severity"]],
        "message": {"text": issue["message"]},
        **sarif_properties(issue),
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {
                        "uri": issue["filePath"],
                        "uriBaseId": "%SRCROOT%",
                    },
                    "region": sarif_region(issue),
                }
            }
        ],
    }
    if issue.get("fix"):
        result["fixes"] = [sarif_fix(issue)]
    return result


def sarif_region(issue: dict[str, Any]) -> dict[str, int]:
    region = {"startLine": issue["line"], "startColumn": issue["column"]}
    for field in ("endLine", "endColumn"):
        if issue.get(field):
            region[field] = issue[field]
    return region


def sarif_rules(issues: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    rules: list[dict[str, Any]] = []
    indexes: dict[str, int] = {}
    for issue in issues:
        pattern_id = issue["patternId"]
        if pattern_id in indexes:
            continue
        indexes[pattern_id] = len(rules)
        rules.append(
            {
                "id": pattern_id,
                "shortDescription": {"text": issue["message"]},
                "defaultConfiguration": {"level": SARIF_LEVELS[issue["severity"]]},
            }
        )
    return rules, indexes


def sarif_run(tool_id: str, issues: list[dict[str, Any]]) -> dict[str, Any]:
    rules, indexes = sarif_rules(issues)
    results = [sarif_result(issue, indexes) for issue in issues]
    return {
        "tool": {"driver": {"name": tool_id, "version": "0.0.1", "rules": rules}},
        "results": results,
    }


def placeholder_run() -> dict[str, Any]:
    return {
        "tool": {"driver": {"name": PLACEHOLDER_DRIVER, "version": "0.0.1", "rules": []}},
        "results": [],
    }


def group_issues(issues: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for issue in issues:
        grouped.setdefault(issue["toolId"], []).append(issue)
    return grouped


def convert_to_sarif(result: dict[str, Any]) -> dict[str, Any]:
    grouped = group_issues(result["issues"])
    runs = [sarif_run(tool_id, issues) for tool_id, issues in grouped.items()]
    return {
        "$schema": SARIF_SCHEMA,
        "version": SARIF_VERSION,
        "runs": runs or [placeholder_run()],
    }


def report_failure(path: Path, reasons: list[str]) -> int:
    print(f"::error::Codacy analysis {path} is incomplete; refusing to accept the run:")
    for reason in reasons:
        print(f"  - {reason}")
    return 1


def validate_file(result_path: Path, report_path: Path) -> int:
    try:
        result = validate_result(load_result(result_path))
    except InvalidResult as exc:
        return fail(str(exc))
    report = convert_to_sarif(result)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    reasons = completion_reasons(result)
    if reasons:
        return report_failure(result_path, reasons)
    cloud_only = [
        entry["toolId"]
        for entry in result["capability"]["unavailable"]
        if entry.get("availableVia") == "cloud"
    ]
    suffix = f" Cloud-only analyzers skipped: {', '.join(cloud_only)}." if cloud_only else ""
    print(
        f"Codacy result {result_path} is complete: {len(result['issues'])} issue(s) "
        f"from {len(result['toolResults'])} analyzer(s).{suffix}"
    )
    return 0


def cli(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: validate_codacy_result.py <results.json>", file=sys.stderr)
        return 2
    # Paths are fixed by the workflow; never derive filesystem access from input.
    if argv[1] != str(RESULT_PATH):
        return fail(
            f"Codacy result {argv[1]} is not allowed; expected {RESULT_PATH}."
        )
    return validate_file(RESULT_PATH, REPORT_PATH)


if __name__ == "__main__":
    sys.exit(cli(sys.argv))
