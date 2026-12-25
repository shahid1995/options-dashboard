#!/usr/bin/env python3
"""Regression tests for credential handling in the npm publish workflow.

Parsing uses only the standard library so the test runs under the same
``python3 -m unittest discover -s .github/scripts`` command as the other
workflow-validator regression tests.
"""
from __future__ import annotations

import unittest
from pathlib import Path

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "npm-publish-github-packages.yml"
)


def _strip_comment(text: str) -> str:
    quote = ""
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index].rstrip()
    return text.rstrip()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _has_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _scalar(value: str) -> object:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    lowered = value.lower()
    if lowered == "false":
        return False
    if lowered == "true":
        return True
    return value


def _job_block(text: str, job_name: str) -> list[str]:
    lines = text.splitlines()
    jobs_start = next(
        (index for index, line in enumerate(lines) if line.rstrip() == "jobs:"),
        None,
    )
    if jobs_start is None:
        raise AssertionError("workflow has no top-level 'jobs:' block")
    block: list[str] = []
    in_job = False
    for line in lines[jobs_start + 1 :]:
        if _has_content(line):
            indent = _indent(line)
            if indent == 0:
                break
            if indent == 2 and not line.lstrip().startswith("-"):
                if in_job:
                    break
                key = _strip_comment(line.strip()).split(":", 1)[0].strip()
                in_job = key == job_name
                continue
        if in_job:
            block.append(line)
    if not in_job:
        raise AssertionError(f"workflow has no job named {job_name!r}")
    return block


def _steps(job_lines: list[str]) -> list[dict[str, object]]:
    steps_index = next(
        (
            index
            for index, line in enumerate(job_lines)
            if _has_content(line)
            and _indent(line) == 4
            and _strip_comment(line.strip()) == "steps:"
        ),
        None,
    )
    if steps_index is None:
        raise AssertionError("publish job has no 'steps:' block")
    raw_steps: list[list[str]] = []
    item_indent: int | None = None
    for line in job_lines[steps_index + 1 :]:
        if not _has_content(line):
            continue
        indent = _indent(line)
        if indent <= 4:
            break
        if line.lstrip().startswith("- "):
            if item_indent is None:
                item_indent = indent
            elif indent != item_indent:
                raise AssertionError(f"unexpected step indentation: {line!r}")
            raw_steps.append([line])
        elif raw_steps:
            raw_steps[-1].append(line)
    return [_parse_step(step_lines, item_indent or 6) for step_lines in raw_steps]


def _parse_step(step_lines: list[str], item_indent: int) -> dict[str, object]:
    first = step_lines[0].lstrip()[1:].lstrip()
    entries: list[tuple[int, str]] = [
        (item_indent + 2, _strip_comment(first))
    ]
    for line in step_lines[1:]:
        if _has_content(line):
            entries.append((_indent(line), _strip_comment(line.strip())))
    step: dict[str, object] = {}
    nested: dict[str, object] | None = None
    for indent, text in entries:
        if indent == item_indent + 2:
            key, separator, value = text.partition(":")
            if not separator:
                raise AssertionError(f"malformed step entry: {text!r}")
            value = value.strip()
            if value:
                nested = None
                step[key.strip()] = _scalar(value)
            else:
                nested = {}
                step[key.strip()] = nested
        elif indent == item_indent + 4 and nested is not None:
            key, separator, value = text.partition(":")
            if separator:
                nested[key.strip()] = _scalar(value.strip())
        elif indent > item_indent + 4:
            continue
        else:
            raise AssertionError(f"unexpected step indentation: {text!r}")
    return step


def _permissions(job_lines: list[str]) -> dict[str, object] | None:
    permissions_index = next(
        (
            index
            for index, line in enumerate(job_lines)
            if _has_content(line)
            and _indent(line) == 4
            and _strip_comment(line.strip()) == "permissions:"
        ),
        None,
    )
    if permissions_index is None:
        return None
    permissions: dict[str, object] = {}
    for line in job_lines[permissions_index + 1 :]:
        if not _has_content(line):
            continue
        if _indent(line) <= 4:
            break
        if _indent(line) == 6:
            text = _strip_comment(line.strip())
            key, separator, value = text.partition(":")
            if separator:
                permissions[key.strip()] = _scalar(value.strip())
    return permissions


class NpmPublishWorkflowHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        text = WORKFLOW_PATH.read_text(encoding="utf-8")
        cls.publish_job = _job_block(text, "publish-gpr")
        cls.publish_steps = _steps(cls.publish_job)

    def test_publish_checkout_does_not_persist_credentials(self) -> None:
        checkouts = [
            step
            for step in self.publish_steps
            if str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        self.assertEqual(
            len(checkouts), 1, "publish-gpr needs exactly one checkout step"
        )
        options = checkouts[0].get("with")
        self.assertIsInstance(options, dict)
        assert isinstance(options, dict)
        self.assertIn("persist-credentials", options)
        self.assertIs(options["persist-credentials"], False)

    def test_publish_job_retains_packages_write_permission(self) -> None:
        permissions = _permissions(self.publish_job)
        self.assertIsNotNone(permissions)
        assert permissions is not None
        self.assertEqual(permissions.get("packages"), "write")

    def test_npm_publish_receives_node_auth_token(self) -> None:
        publish_steps = [
            step
            for step in self.publish_steps
            if step.get("run") == "npm publish"
        ]
        self.assertEqual(
            len(publish_steps), 1, "publish-gpr needs one npm publish step"
        )
        env = publish_steps[0].get("env")
        self.assertIsInstance(env, dict)
        assert isinstance(env, dict)
        token = str(env.get("NODE_AUTH_TOKEN", "")).replace(" ", "")
        self.assertEqual(token, "${{secrets.GITHUB_TOKEN}}")


if __name__ == "__main__":
    unittest.main()
