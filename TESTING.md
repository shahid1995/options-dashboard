# StrikeNova — Testing and Verification

> **Purpose:** Define the verification system for StrikeNova: which checks exist, what each layer proves, when to run them, and what evidence is required before work is considered complete.
>
> **Status:** Active
>
> **Core principle:** A test passing is evidence for the behavior it exercises. It is not evidence for unrelated behavior.

---

## 1. Verification model

StrikeNova uses layered verification:

    Focused regression test
            ↓
    Affected domain/API tests
            ↓
    Security / ownership / migration checks
            ↓
    Full frontend/backend suites as appropriate
            ↓
    Production build
            ↓
    Browser/runtime verification where applicable
            ↓
    CI
            ↓
    Acceptance

The required layer depends on the risk and scope of the change.

---

## 2. Test environments

### Backend

- Python 3.13
- pytest
- pytest-asyncio with asyncio_mode = auto
- SQLAlchemy test databases where appropriate
- SQLite/in-memory test setups for isolated tests
- Persistence-sensitive integration tests must exercise PostgreSQL 16 behavior, which is the accepted production database compatibility target (ADR-019). CockroachDB is not an active production testing target; historical CockroachDB test evidence may be kept for traceability but must not be presented as a current production requirement.
- Neon-specific operational behavior must be qualified in the appropriate environment when required. A disposable PostgreSQL 16 instance may be used to rehearse migrations, roles, ownership, privileges and application integration, but a successful disposable rehearsal does not certify hosted Neon production. Do not imply that hosted Neon testing has already been completed.

### Lint gate (Pylint)

The Pylint gate is a check on production Python, not on tests or migrations. Its contract is documented here and expressed in the checked-in configuration; the two must stay in sync.

**Runtime and tooling**

- Python 3.13
- Pylint, pinned in `options-dashboard-project/backend/requirements-dev.txt` so local runs and CI resolve the same version
- Configuration: `options-dashboard-project/backend/.pylintrc`

**Checked scope**

| Path (from `options-dashboard-project/backend`) | Included |
|---|---|
| `app/` (including `app/tools/`) | Yes — production code |
| `tools/*.py` | Yes — repository tooling |
| `run_daily.py`, `run_backfill.py`, `run_greeks_pilot.py` | Yes — operator entrypoints |
| `tests/` | No — see below |
| `alembic/` | No — see below |

**Command**

    cd options-dashboard-project/backend
    python -m pylint app tools/*.py run_daily.py run_backfill.py run_greeks_pilot.py

Two details of that command are deliberate:

- It runs from `backend/`. `app/` is a PEP 420 namespace package, so `.pylintrc` carries an `init-hook` that puts the current directory on `sys.path`. Running from the repository root changes which package Pylint analyses.
- It passes `tools/*.py` rather than `tools`. Because `tools/` has no `__init__.py`, passing the directory makes Pylint report `tools/__init__.py` as missing and then silently analyse nothing in it.

**Enabled messages**

`.pylintrc` sets `disable=all` and `enable=E,W`: errors and warnings only. Convention (`C`), refactoring (`R`) and import-order (`I`) messages are out of this gate's initial scope; they are tracked as follow-up work rather than suppressed.

**Suppression policy**

- No message category is disabled globally; `broad-exception-caught` (`W0718`) must never be disabled globally.
- A finding is fixed by changing the code: narrowing an `except` to the exception the failing call actually raises, removing the dead import or variable, adding the missing encoding, and so on.
- A `` `# pylint: disable=<message>` `` is acceptable only at a boundary that genuinely cannot enumerate its failures (a per-record or per-chunk loop, a websocket teardown, a readiness probe, a fail-closed verification path) and must carry a one-line reason on the same line describing why the boundary must catch broadly.
- The gate must not be weakened: no `--errors-only`, no `continue-on-error`, no `|| true`, no exit-code masking.

**Excluded paths**

- `tests/`: the suite deliberately exercises internals — monkeypatching `app.crypto._fernet_instance`, asserting on protected members, reusing fixtures that shadow imported names. Rewriting tests to satisfy `E`/`W` would alter the evidence the suite produces, so it stays out of this first gate and gets its own follow-up.
- `alembic/`: revisions are historical snapshots of already-applied schema migrations and must not be rewritten for style. They get their own follow-up if a check is ever wanted there.

Both exclusions and their follow-up plan are recorded on issue #172; this document is the contract, not the backlog.

### Frontend

- Node.js 20 in CI
- Vitest 4.1.10
- JSX parsing for .js/.jsx
- @ alias mapped to the frontend root
- Next.js production build

### CI

GitHub Actions currently verifies:

- backend imports;
- selected backend GEX tests;
- selected backend candle tests;
- historical-data governance tests, including disposable PostgreSQL 16 migration rehearsal and owner-scoped GEX retention-isolation tests (`GOVERNANCE_POSTGRES_URL`, `postgres:16` service; never hosted Neon);
- full frontend Vitest suite;
- frontend Next.js production build.

The governance PostgreSQL job only certifies the disposable CI database. It does not certify hosted Neon production.

The main CI workflow is defined in `.github/workflows/ci.yml`; the disposable PostgreSQL 16 governance checks are defined in `.github/workflows/governance-postgres16.yml` (disposable CI-only trust-auth service, 20-minute job timeout, concurrency cancellation, pip caching and checkout `persist-credentials: false`).

Backend CI installs the hash-locked `options-dashboard-project/backend/requirements-dev.txt` set, which includes the test runner and its plugins.

---

## 3. Frontend verification

### 3.1 Unit/component tests

Primary command:

    cd options-dashboard-project/frontend
    npx vitest run

Package-script equivalent:

    npm test

These tests are appropriate for:

- component behavior;
- rendering contracts;
- utility functions;
- calculation helpers;
- state transformations;
- UI interaction behavior.

### 3.2 Coverage

    cd options-dashboard-project/frontend
    npm run test:coverage

Coverage helps identify untested areas. Coverage percentage is not, by itself, a correctness criterion.

### 3.3 Build

    cd options-dashboard-project/frontend
    npx next build

The build verifies route compilation, module resolution, production bundling, and build-time integration.

---

## 4. Backend verification

### 4.1 Full backend suite

    cd options-dashboard-project/backend
    python -m pytest -q

This is the broad regression check for backend work.

### 4.2 Focused backend tests

    python -m pytest tests/<relevant_test_file>.py -q

Use the smallest relevant subset first for fast feedback.

### 4.3 Import/startup smoke test

The current CI performs:

    python -c "from app.main import app; print('App starts OK, routes:', len(list(app.openapi()['paths'].keys())))"

This catches import, startup wiring, and route-registration failures. It does not replace behavioral tests.

---

## 5. Domain-specific verification

### Authentication and identity

Verify, where applicable:

- valid session;
- missing session;
- expired session;
- revoked session;
- inactive/suspended user;
- correct user resolution;
- cross-user rejection.

OAuth changes should additionally verify valid, tampered, expired, replayed, and incorrectly bound state.

### Broker integration

Verify provider registration, adapter creation, capability mapping, provider error mapping, authentication failure behavior, token isolation, and unsupported capability behavior.

### Paper execution

Where applicable, verify:

- market-open execution;
- market-closed rejection;
- unknown market-state rejection;
- authoritative server pricing;
- quantity and exposure validation;
- atomic success;
- failure without partial-write residue;
- idempotent replay;
- cross-user rejection;
- concurrency;
- exit behavior;
- journal/portfolio reconciliation.

An HTTP 200 response alone is insufficient evidence for a financial-state mutation.

### Database and migration

Verify:

- migration applies;
- migration is safe to rerun where expected;
- existing data remains compatible;
- constraints/indexes are present;
- startup schema behavior is correct;
- no request-path DDL is introduced.

Relevant areas include test_alembic_migrations.py and test_db_migration.py.

### GEX and quant calculations

The current GEX contract is:

    raw_gex = gamma × open_interest × spot² × 0.01

Verify formula, sign convention, invalid-input behavior, data-quality exclusions, expiry/instrument identity, and historical consistency where applicable.

Expected values should be independently derived where practical.

### Historical-data pipelines

Verify normalization, validation, retry behavior, idempotent persistence, checkpoints, completeness reporting, raw/derived separation, and source-specific failures.

Historical-data governance verification additionally covers ownership enforcement (explicit owner required, verified mechanism required, catalog boolean alone rejected, cross-owner isolation, owner never inferred/fabricated, fail-closed read routes), direct ownerless rejection before any DB/calculation/deletion work for `gex_snapshots` reads/counts/writes/captures/retention pruning, owner-scoped cleanup isolation (owner A deletes only expired owner-A rows, preserving non-expired A, all owner-B rows including expired, and ownerless legacy rows), wrapper/background-loop owner identity pass-through, structural verifier proof of the canonical mapped `GexSnapshot.__table__` and its real owner column (real mapped DELETE accepted; separate same-named tables in an unrelated metadata or wrong schema rejected), mandatory owner parameters, owner-filtered queries, owner-persisting writes, and mandatory owner enforcement in the complete DELETE predicate (AND-conjunction proof, OR branches must all require the owner; `OR 1=1`, other-owner OR branches, nested non-mandatory owner equality, missing/mismatched/hardcoded owners, unfiltered deletes, and probe/inspection exceptions rejected), fail-closed verification errors, real disposable PostgreSQL 16 owner-isolated pruning and wrapper validation/pass-through (owner A deletes only expired rows, owner B and ownerless legacy rows are preserved, blank owners are rejected), terminal run-evidence immutability including a serialized finalization/write race on disposable PostgreSQL 16, locking reads refreshing stale identity-map state before rejecting late evidence or terminal rewrites, failed-flush recovery verified through a fresh session, partial contract progress on mid-batch failure with honest expected/actual/missing counts, standalone candle/contract-metadata/option-candle tools failing closed before token/provider/write and recording manifests/items, daily CLI exit-code mapping (`SUCCESS`/weekend `SKIPPED` -> 0; `BLOCKED`/`PARTIAL`/`FAILED` -> non-zero), governance migration downgrade failing closed when rows exist with explicit `GOVERNANCE_ALLOW_DESTRUCTIVE_DOWNGRADE=1` opt-in (SQLite and disposable PostgreSQL 16), and observation-based completeness semantics (unknown/empty/skipped/partial/complete, stage counts not mixed, derived counts do not imply raw completeness, prior-run evidence ignored).

---

## 6. Security verification

Security-sensitive changes require negative-path testing.

| Area | Positive test | Negative test |
|---|---|---|
| Session | valid session succeeds | expired/revoked session rejected |
| Ownership | owner can access | another user rejected |
| OAuth | valid state accepted | tampered/replayed state rejected |
| Broker credential | correct connection resolves | another user's credential cannot resolve |
| Paper execution | authorized execution succeeds | cross-user execution rejected |
| CORS | configured origin works | unauthorized origin rejected |

Security tests must not rely on frontend hiding or disabling UI controls.

---

## 7. Concurrency verification

Concurrency is a correctness concern for order execution, exits, position updates, idempotency, journal attribution, cash ledger updates, session/token state, and database writes.

When a change touches concurrent state:

1. identify the race;
2. reproduce it where practical;
3. verify locking, constraints, and transactions;
4. test duplicate and competing requests;
5. inspect final persisted state.

---

## 8. Browser and runtime verification

Unit tests cannot prove browser rendering, responsive behavior, routing, focus/keyboard behavior, cross-origin auth handoff, runtime API integration, or actual deployment behavior.

For user-visible or route-sensitive changes, browser verification should check:

- route loads;
- no blocking console/runtime errors;
- primary content renders;
- relevant interaction works;
- responsive behavior remains acceptable when changed;
- public/authenticated boundaries behave correctly.

Use the project's established Playwright/agent-browser workflow where available.

Do not claim browser verification because a build passed.

---

## 9. API verification

For backend endpoint changes, verify request validation, authentication, authorization, response shape, error status, domain side effects, persistence, and idempotency where applicable.

For state-changing endpoints, inspect persisted state after the request.

---

## 10. CI verification

GitHub Actions is the repository's automated verification layer.

### Backend CI

- Python 3.13 setup;
- hash-locked dependency installation from `requirements-dev.txt` (including pytest and its plugins);
- application import verification;
- selected GEX tests;
- selected candle tests;
- historical-data governance tests, including disposable PostgreSQL 16 migration rehearsal and owner-scoped GEX retention-isolation tests, in the `governance-postgres16` job (`.github/workflows/governance-postgres16.yml`, `GOVERNANCE_POSTGRES_URL`).

### Pylint CI

- Python 3.13 setup;
- dependency installation from `options-dashboard-project/backend/requirements-dev.txt` (which pins Pylint);
- the scoped command from §2 run with `working-directory: options-dashboard-project/backend`.

Workflow: `.github/workflows/pylint.yml`. A non-zero Pylint exit fails the job; there is no `continue-on-error`.

### Frontend CI

- Node 20 setup;
- npm ci;
- full Vitest suite;
- Next.js production build.

CI passing means the configured checks passed. It does not mean browser behavior, production deployment, live broker behavior, or every backend test was verified.

---

## 11. Test selection by change type

| Change | Minimum appropriate verification |
|---|---|
| Documentation only | Read-back / consistency check |
| UI component | Focused Vitest + affected route/build |
| Public page | Focused tests + Next build + browser verification |
| Auth/session | Focused auth/security tests + backend suite + browser flow where applicable |
| Broker adapter | Adapter/domain + security/error-path tests |
| API endpoint | Focused API/domain + ownership/security tests |
| Paper execution | Focused execution + concurrency/idempotency + broader backend suite |
| Database schema | Migration tests + affected domain tests + broader backend verification |
| GEX formula | Quant tests + historical/data-quality regression tests |
| Historical ingestion | Pipeline + persistence/data-quality checks |
| Deployment/config | Startup/import + build + environment/runtime verification |

This table is guidance. Issue-specific acceptance and risk requirements still control.

---

## 12. Fresh evidence requirement

Verification evidence must be fresh enough to prove the current change.

Do not report an old test run, previous CI result, another agent's unverified claim, or a build as proof of unrelated behavioral correctness.

Completion reports should record:

- exact command;
- relevant scope;
- exit status;
- material result;
- known limitations.

---

## 13. Failure classification

Classify failures before deciding what to do:

- **Product defect** — changed behavior is incorrect.
- **Test defect** — test does not represent the intended contract.
- **Environment failure** — required tooling/service/configuration is unavailable.
- **Flaky/intermittent failure** — result is nondeterministic and needs investigation.
- **Pre-existing unrelated failure** — demonstrably outside the change scope.

Do not relabel product failures as environment noise without evidence.

---

## 14. Regression-test strategy

When fixing a defect:

1. reproduce it;
2. create or identify a regression test;
3. confirm the test fails for the intended reason where practical;
4. implement the smallest correction;
5. confirm the regression test passes;
6. run broader affected verification.

Regression tests should protect the contract rather than incidental implementation details.

---

## 15. Test-data rules

Test data should be deterministic where practical, minimal, synthetic unless real data is necessary, isolated from production data, and free of secrets.

Never copy live broker credentials, tokens, passwords, encryption keys, or production session identifiers into fixtures.

Multi-user security tests should use at least two distinct users.

---

## 16. Database-test rules

Use isolated test databases for service logic and appropriate integration databases for dialect-specific behavior, migrations, constraints, locking, and transaction semantics.

The closer a change is to database correctness or concurrency, the less acceptable it is to rely only on mocks.

---

## 17. Quant-test rules

Quant tests should use independently calculated expected values, reference cases, tolerance-aware comparisons, edge cases, and invalid-data tests.

A test should not derive the expected result from the same implementation branch it is supposed to validate.

---

## 18. Production verification boundary

Source verification and production verification are different.

Production verification may include deployed URL availability, backend health, API behavior, authentication handoff, database connectivity, broker integration behavior, and runtime error monitoring.

Deployment is separately authorized. Do not deploy merely to make a test pass, and do not report production verification unless the production environment was actually exercised.

---

## 19. Completion standard

A task is verification-complete when:

1. acceptance criteria are mapped to evidence;
2. affected code paths have appropriate tests;
3. required builds pass;
4. security/ownership checks pass where relevant;
5. browser/runtime checks pass where relevant;
6. failures are classified and disclosed;
7. the integrated state has been independently inspected.

Final reports should distinguish:

- **Verified** — freshly demonstrated;
- **Not run** — not executed;
- **Blocked** — required evidence could not be obtained;
- **Known failure** — a real failure remains.

Do not collapse these categories into a generic done state.

---

## 20. What should trigger broader verification

Expand verification beyond the narrow test when a change touches:

- authentication or sessions;
- user ownership;
- broker connections/tokens;
- paper execution;
- positions/orders/cash/P&L;
- migrations;
- concurrency;
- GEX methodology;
- historical-data ingestion;
- shared UI primitives;
- public/authenticated route boundaries;
- deployment/runtime configuration.

Shared infrastructure requires broader regression confidence because small local changes can affect many routes.

---

## 21. Verification command reference

### Frontend

    cd options-dashboard-project/frontend
    npm ci
    npm test
    npm run test:coverage
    npx next build

### Backend

    cd options-dashboard-project/backend
    pip install -r requirements.txt
    python -m pytest -q
    python -c "from app.main import app; print('App starts OK, routes:', len(list(app.openapi()['paths'].keys())))"

### Focused backend test

    python -m pytest tests/<test_file>.py -q

Use the repository's current Python/Node versions and environment configuration when reproducing CI locally.

---

## 22. Testing principle

StrikeNova verification should remain:

**Focused first → broad enough for the risk → independent where correctness matters → fresh → evidence-based.**

The objective is not to maximize the number of tests. The objective is to make it difficult for an implementation, especially an AI-generated implementation, to claim correctness without actually demonstrating it.

---

## 23. Release promotion and tested/deployed SHA recording

A staging-verified release is identified by the full 40-character commit SHA (`T`) tested on the staging website. Promotion to production uses a separate `develop` → `main` release pull request. Record `T` and the staging verification evidence in the release PR, and freeze `develop` and `main` during acceptance.

GitHub's standard pull-request merge methods create new commit SHAs on `main`:

- **Merge commit** preserves the branch commits and adds a merge commit (created with `--no-ff`); the new head of `main` is the merge commit SHA.
- **Squash and merge** creates one new commit containing the squashed changes.
- **Rebase and merge** replays commits onto the base branch with new committer information and always creates new commit SHAs.

Vercel creates a production deployment when a commit is pushed to the production branch and builds that pushed commit (`VERCEL_GIT_COMMIT_SHA`). Therefore, after a normal release-PR merge, production builds the new `main` head `D`, not necessarily `T`.

### Normal promotion procedure (default)

1. Confirm the founder accepted the release PR and authorized the production deployment.
2. Merge the release PR with the normal GitHub merge button (merge commit recommended) so review and branch gates remain in force.
3. Fetch and record the deployed `main` SHA `D`:

       git fetch origin
       git rev-parse origin/main

4. Verify source-tree equivalence between `T` and `D`:

       git diff --exit-code T D
       git rev-parse "T^{tree}" "D^{tree}"

   An empty diff (exit code 0) and identical tree IDs mean the source content is equivalent. This is not commit-SHA identity; commit metadata, parents, or committer differ.
5. Confirm the Vercel production deployment for `D` and record its deployment ID/URL and `VERCEL_GIT_COMMIT_SHA` (`D`).
6. If the diff is non-empty, or the deployment built a different SHA, stop: do not treat the release as accepted, repeat staging verification for the resulting candidate, and follow the emergency/rollback process if production was already affected.

Record in the release PR: tested SHA `T`, staging verification evidence, merge method, deployed `main` SHA `D`, source-tree equivalence command/result, Vercel production deployment ID/URL, and founder acceptance/deployment authorization.

### Exact-SHA promotion (exception)

Exact-SHA promotion puts `T` itself at the head of `main` and requires explicit founder authorization. It is possible only when:

- `main` is an ancestor of `T` (`git merge-base --is-ancestor origin/main T` succeeds); and
- both branches are frozen during acceptance.

GitHub's pull-request merge button does not offer a fast-forward merge. Exact-SHA promotion requires a fast-forward update/direct push of `main` to `T`. If `main` is protected, this requires an approved bypass; GitHub may mark the release PR merged indirectly even though the PR merge button was not used. Record the bypass and founder authorization, then record the Vercel deployment ID and confirm `VERCEL_GIT_COMMIT_SHA` equals `T`. Do not use this exception by default.

References: GitHub Docs, "Pull request merges" (https://docs.github.com/en/pull-requests/reference/pull-request-merges); Vercel Docs, "Deploying Git Repositories with Vercel" (https://vercel.com/docs/git).
