#!/usr/bin/env python3
"""Regression tests for credential handling in the npm publish workflow."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / "workflows"
    / "npm-publish-github-packages.yml"
)


def _is_github_false(value: object) -> bool:
    """Accept YAML false and the equivalent quoted action input."""
    return value is False or (
        isinstance(value, str) and value.strip().lower() == "false"
    )


def _normalized_expression(value: object) -> str:
    return "".join(value.split()) if isinstance(value, str) else ""


class NpmPublishWorkflowHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        text = WORKFLOW_PATH.read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(text)

    def _publish_job(self) -> dict[str, Any]:
        self.assertIsInstance(self.workflow, dict)
        jobs = self.workflow.get("jobs")
        self.assertIsInstance(jobs, dict)
        self.assertIn("publish-gpr", jobs)
        job = jobs["publish-gpr"]
        self.assertIsInstance(job, dict)
        return job

    def _publish_steps(self) -> list[Any]:
        steps = self._publish_job().get("steps")
        self.assertIsInstance(steps, list)
        return steps

    def test_publish_checkout_does_not_persist_credentials(self) -> None:
        checkouts = [
            step
            for step in self._publish_steps()
            if isinstance(step, dict)
            and str(step.get("uses", "")).startswith("actions/checkout@")
        ]
        self.assertEqual(
            len(checkouts), 1, "publish-gpr needs exactly one checkout step"
        )
        options = checkouts[0].get("with")
        self.assertIsInstance(options, dict)
        self.assertIn("persist-credentials", options)
        self.assertTrue(
            _is_github_false(options["persist-credentials"]),
            "publish checkout must set persist-credentials to false",
        )

    def test_publish_job_retains_packages_write_permission(self) -> None:
        permissions = self._publish_job().get("permissions")
        self.assertIsInstance(permissions, dict)
        self.assertEqual(permissions.get("packages"), "write")

    def test_npm_publish_receives_node_auth_token(self) -> None:
        publish_steps = [
            step
            for step in self._publish_steps()
            if isinstance(step, dict)
            and isinstance(step.get("run"), str)
            and step["run"].strip() == "npm publish"
        ]
        self.assertEqual(
            len(publish_steps), 1, "publish-gpr needs one npm publish step"
        )
        env = publish_steps[0].get("env")
        self.assertIsInstance(env, dict)
        self.assertEqual(
            _normalized_expression(env.get("NODE_AUTH_TOKEN")),
            "${{secrets.GITHUB_TOKEN}}",
        )


if __name__ == "__main__":
    unittest.main()
