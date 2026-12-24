# CI Workflow Troubleshooting Runbook

> **Scope:** repository-root GitHub Actions workflows `APIsec`, `Codacy Security Scan` and `Pylint`.
> See `TESTING.md` for the verification contract and issue #206 / PR #207 for the repair record.

## APIsec (`.github/workflows/apisec-scan.yml`)

- Required repository secrets: `apisec_username`, `apisec_password`.
- Required repository variable: `APISEC_PROJECT` — the name of the API registered in the APIsec tenant (the starter value `VAmPI` is only a sample project and is not used).
- The workflow fails before invoking the scanner when any of these is missing, and reports the exact missing name. A missing credential is an owner configuration blocker, not a scanner result.
- External fork pull requests are skipped at the job level because GitHub does not provide repository secrets to them; the configuration guard would otherwise fail for an expected reason. A skipped job is **not** a successful security scan and must not be reported as scan evidence. Pushes to `main`, same-repository pull requests, the weekly schedule and manual `workflow_dispatch` runs still execute the configuration guard and scanner, and missing configuration remains a visible failure.
- Do not place credentials in workflow files, variables (use secrets), logs or chat.

## Codacy Security Scan (`.github/workflows/codacy.yml`)

- Uses `codacy/analysis-cli-action` v1.0.0 pinned to commit `5232ed30dc14ee9c2ebce29ebf47b60836b878a8`. This composite action installs npm `@codacy/analysis-cli` (pinned here to `0.37.0`) and needs Node.js 20+ but no Docker daemon. It replaces legacy `codacy/codacy-analysis-cli-action` v4.4.7 (Docker-based CLI 7.9.25), whose hosted job could stall indefinitely on the GitHub runner.
- The job has `timeout-minutes: 25`, and each analyzer gets a 300000 ms (5 minute) per-tool timeout. There is no automatic cancellation of stale runs; cancel a genuinely stalled run manually in the Actions UI.
- Configuration uses `config-source: auto`: a committed `.codacy/codacy.config.json` if present, otherwise the remote Codacy configuration when `CODACY_PROJECT_TOKEN` is set, otherwise local repository-stack discovery. No `.codacy` config is committed on `main` today, so without the optional token the run discovers the stack and installs required tool dependencies.
- Optional repository secret: `CODACY_PROJECT_TOKEN` (enables remote Codacy configuration; analysis runs without it). Platform upload is explicitly disabled with `upload: false`; SARIF is uploaded to GitHub code scanning only.
- Codacy CLI exit behavior: issues found (exit 1) do not fail the analysis step; an analysis failure or incomplete run (exit 2 or higher) fails the step and emits an error. The legacy `fail-if-incomplete`, `max-allowed-issues` and `gh-code-scanning-compat` inputs do not exist in v1.0.0; the legacy non-security severity lowering is intentionally dropped.
- Validation runs even after an analysis failure (`if: always()`): `python3 .github/scripts/validate_sarif.py results.sarif` rejects a missing, empty, malformed or non-SARIF 2.1.0 report, an empty `runs` list, malformed run or result structures, and a run without tool-driver metadata or a `results` array. CLI 0.37.0 emits the same empty `codacy-analysis` placeholder both when an analysis fails and when a completed analysis finds zero issues. The workflow therefore passes `ANALYSIS_STEP_OUTCOME`: a placeholder is rejected after any non-success analysis (including failure, cancellation or a missing outcome), and accepted only when it is the sole run and the analysis step succeeded, representing a genuine zero-finding run. Any report containing a real analyzer driver with an empty `results` array is also accepted. A standalone placeholder with no successful analysis outcome is rejected.
- SARIF is uploaded with `github/codeql-action/upload-sarif` v4.39.7 (commit `536ab0cf61cdc964bbc218ac93b5274e7c297b2c`) only when validation succeeds. Upload requires `security-events: write` and is not `continue-on-error`: an upload failure fails the job. If analysis failed, the job stays failed even when a valid partial report is uploaded for visibility.
- Repository-local checks (actionlint, validator fixtures and a controlled CLI run) do not prove hosted workflow execution or GitHub SARIF acceptance. Confirm the Codacy analysis step, validation step and GitHub upload step separately in the hosted run logs.

## Pylint (`.github/workflows/pylint.yml`)

- Documented backend runtime is Python 3.13 (`CONTEXT.md`, `TESTING.md`, `ARCHITECTURE.md`). The single-entry matrix is removed and `actions/setup-python` is given the literal `python-version: "3.13"`.
- Setup actions are pinned to verified immutable release commits: `actions/checkout` v7.0.1 and `actions/setup-python` v7.1.0.
- This workflow is a runtime-only repair and intentionally still fails on the stock `pylint $(git ls-files '*.py')` command. Issue #172 approves the Option B lint contract, implemented separately in open PR #171: Python 3.13, backend scope from `options-dashboard-project/backend`, `requirements-dev.txt` with `pylint==4.1.5`, a checked-in `.pylintrc` errors/warnings gate, the scoped command and backend findings remediation. Until PR #171 lands, do not copy that work here, suppress/exclude findings, or mask the failure.
- No `pip` dependency cache is configured: this workflow still runs `python -m pip install --upgrade pip` followed by a floating `pip install pylint`. Caching belongs with the pinned dependency and lint-contract work in issue #172 / PR #171.
