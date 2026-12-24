# CI Workflow Troubleshooting Runbook

> **Scope:** repository-root GitHub Actions workflows `APIsec`, `Codacy Security Scan` and `Pylint`.
> See `TESTING.md` for the verification contract and issue #206 for the repair record.

## APIsec (`.github/workflows/apisec-scan.yml`)

- Required repository secrets: `apisec_username`, `apisec_password`.
- Required repository variable: `APISEC_PROJECT` — the name of the API registered in the APIsec tenant (the starter value `VAmPI` is only a sample project and is not used).
- The workflow now fails before invoking the scanner when any of these is missing, and reports the exact missing name. A missing credential is an owner configuration blocker, not a scanner result.
- Do not place credentials in workflow files, variables (use secrets), logs or chat.

## Codacy Security Scan (`.github/workflows/codacy.yml`)

- Uses `codacy/codacy-analysis-cli-action` v4.4.7 (Codacy Analysis CLI 7.9.25, Docker API 1.47). The previously pinned action ran CLI 4.0.0 whose Docker client (API 1.39) is rejected by current GitHub-hosted runners (minimum 1.40), leaving an empty SARIF file.
- `fail-if-incomplete: true` makes an incomplete analysis fail instead of producing an empty SARIF.
- SARIF is uploaded with `github/codeql-action/upload-sarif` v4.39.7 and requires `security-events: write`; the upload step is not optional.
- Optional repository secret: `CODACY_PROJECT_TOKEN` (enables Codacy client-side configuration/upload; analysis can run without it).

## Pylint (`.github/workflows/pylint.yml`)

- Documented backend runtime is Python 3.13 (`CONTEXT.md`, `TESTING.md`, `ARCHITECTURE.md`); the matrix now provisions Python 3.13 only.
- Setup actions are pinned to verified immutable release commits: `actions/checkout` v7.0.1 and `actions/setup-python` v7.1.0.
- Lint scope, configuration and the remaining Pylint findings are governed by the open Pylint contract decision (issues #169 and #172). This workflow does not suppress or exclude findings.
