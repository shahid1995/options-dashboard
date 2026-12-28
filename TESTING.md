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
- full frontend Vitest suite;
- frontend Next.js production build.

The workflow is defined at repository-root `.github/workflows/ci.yml` (GitHub Actions does not discover workflows nested under `options-dashboard-project/`).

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

As verified during the PR #225 investigation, this repository does not
currently generate/upload coverage reports to SonarCloud and SonarCloud PR
automatic analysis imports no coverage report. SonarCloud therefore reports no
executable lines to cover (`new_lines_to_cover = 0`), and a displayed `0.0%`
coverage on new code or a green quality gate (whose conditions do not include
coverage) is not evidence of test coverage or of zero tested behavior. Do not
fabricate coverage reports or change SonarCloud organization/project settings
without explicit authorization.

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

Account security (F-01–F-04) verification additionally covers:

- pending account cannot sign in before verification; verification token is hashed, single-use, expiring, purpose-bound, and atomically consumed; resend revokes prior tokens;
- generic non-enumerating register/resend/claim responses and safe `IntegrityError` handling;
- legacy unverified password account / historical Google link must complete owner-claim with a new password, session revocation, and untrusted Google link clearing;
- Google login/link strict claims (`email_verified`, `sub`, `iss`, `aud`, `exp`, `nonce`) and no silent link to an existing account;
- explicit/fail-safe email delivery: no-op/unconfigured/rejected/exception results are never success, failed delivery leaves no usable token (and no stranded pending registration), logs never contain raw tokens/recipients, and `/readiness` reports non-sensitive email status;
- progressive source-scoped per-account/keyed and per-IP rate limiting with `429` + `Retry-After`, third-party lockout resistance, success reset for the source, bounded/pruned memory, trusted-proxy XFF handling, and fail-closed `503` on limiter failure;
- DB-backed session validity even with a populated cache, platform markers rejected as broker tokens, cross-user token denial, suspended/expired/revoked session rejection, and chains WebSocket handshake + periodic revalidation;
- `/auth/status`, `/auth/me`, `/auth/logout` working after process restart/cache loss, with idempotent logout.

Regression suite: `options-dashboard-project/backend/tests/test_auth_security_p0.py`.

Account security hardening (F-05..F-15) verification additionally covers:

- cookie-only browser transport: `HttpOnly`/`Secure`/`SameSite=None` session cookie, no session ID in JSON bodies, URL fragments, browser storage, or WebSocket subprotocols; legacy `X-Session-Id` disabled by default; OAuth browser nonce-cookie binding rejects missing/mismatched nonces;
- CSRF: session-bound HMAC token verified in constant time, `403` on missing/invalid token for unsafe cookie-auth requests, pre-auth endpoints exempt, `GET /auth/csrf` returns the current token, frontend stores it only in memory and retries once;
- password policy (min 12, max 128, email-local-part/denylist/distinct-character checks), scrypt hash format, legacy PBKDF2 verify + rehash on login, password reset generic responses/single-use hashed expiring token/all-session revocation/fail-safe delivery, change-password current-password check and other-session revocation;
- TOTP RFC 6238 vectors/window handling, encrypted TOTP secret, hashed single-use recovery codes, MFA challenge token single-use/expiry, login responses with `mfa_required` issuing no session cookie, disable requiring password + second factor, passkeys explicitly not implemented;
- session inventory ownership isolation (list/revoke/logout-all), sanitized metadata (hashed IP, truncated UA, timestamps), current-session marker, no raw session IDs/IPs;
- browser/API security headers: `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`, API/WS-origin CSP, production-only HSTS, CSRF header allowed in CORS;
- migration `d5e6f7a8b9c0` upgrade/downgrade on an isolated local SQLite database (no shared/production database), plus existing migration tests.

Regression suite: `options-dashboard-project/backend/tests/test_account_security_hardening.py` (plus frontend `lib/session.test.js` and expanded `lib/api.test.js`/`components/public/AuthModal.test.js`).

P0 account security remediation follow-up verification additionally covers:

- dedicated `platform_login_oauth_states` / `broker_connect_oauth_states` tables: CSPRNG state stored as hash only, protected browser nonce cookie, short expiry, atomic single-use consumption, replay/expiry/browser-mismatch rejection. Single-use consumption is enforced by an atomic conditional update and verified both sequentially and with two-connection threaded race tests on isolated file-backed SQLite for the platform-login and broker-connect paths separately (both consumers pause after the initial SELECT; exactly one wins, the loser returns no consumed state and causes no session/connection/token side effects). SQLite file-locking behavior does not by itself prove PostgreSQL row-level locking semantics. Also covered: safe relative return paths, no raw state/code/token logging; migration chain `e1f2a3b4c5d6` → `f2a3b4c5d6e7` on an isolated local SQLite database with conservative downgrade refusal when state rows or TOTP counters exist;
- anonymous platform Upstox login is identity/session-only (no broker connection, credential, token store entry, or market-data/trading capability; no email-based account linking); authenticated BYO broker connect uses only the user's own stored credentials, fails closed when missing/invalid, and binds callback completion to the initiating user/session/connection;
- TOTP replay prevention via persisted `users.last_totp_counter`, rejection of counters `<=` the stored value, atomic updates, and no consumption on failure; account-level rate limiting on login verification, enrollment, enablement, disablement, and recovery-code use;
- recovery codes with 128-bit CSPRNG entropy, hash-only storage, atomic single-use consumption, one-time display, legacy 8-hex verification compatibility, and invalidation on regeneration/disable; password minimum 15 / maximum 128, local blocklist, no composition rules, no trimming/logging, legacy hashes still valid, policy enforced on registration/reset/change (including `/auth/reset-password` and `/auth/change-password`) while login accepts legacy shorter passwords; all password-setting UI flows (registration, reset, claim account, signup modal) display and enforce 15;
- step-up proofs bound to user/session/purpose with `<=5` minute expiry, hash-only storage, atomic single-use consumption, header-only transport, primary + second factor for MFA-enabled accounts and required combined confirmation for disable, plus missing/invalid/expired/replayed/wrong-purpose/wrong-user/wrong-session rejection (including analytics-token store/delete and recovery-code regeneration) and frontend settings flows (cancel and failure both unlock the action and clear sensitive input; MFA status load failure falls back conservatively to requiring second factor);
- email readiness reporting `not_configured`/`unavailable` with overall readiness degraded, sanitized OAuth callback error codes, and production CSP using a per-request script nonce with no `'unsafe-inline'`/`'unsafe-eval'` for scripts (development retains `'unsafe-eval'` only; inline styles remain documented). Middleware derives `connect-src` from `NEXT_PUBLIC_API_URL`, covered by `middleware.test.js`. Live checks against the built production server confirm the CSP header nonce matches all inline script nonces; the dev server CSP includes `'unsafe-eval'` and still omits `'unsafe-inline'` from `script-src`.

Regression suites: `options-dashboard-project/backend/tests/test_p0_account_security_remediation.py`, `options-dashboard-project/backend/tests/test_p0_migrations.py`, plus frontend `lib/csp.test.js`, `middleware.test.js`, `lib/api.test.js`, `app/(app)/settings/page.test.js`, and `app/(app)/settings/stepUpFlow.test.js`.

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

---

## 6. Security verification

Security-sensitive changes require negative-path testing.

| Area | Positive test | Negative test |
|---|---|---|
| Session | valid session succeeds | expired/revoked session rejected |
| Session transport | cookie-only auth succeeds | session ID absent from body/URL/storage/WS; legacy header rejected by default |
| CSRF | valid session-bound token accepted | missing/invalid token rejected with 403 |
| Password recovery | valid single-use reset token works | invalid/expired/replayed token rejected; all sessions revoked |
| MFA | valid TOTP or recovery code completes login | missing/invalid/replayed challenge or code rejected |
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

For single-use OAuth state consumption, `test_p0_account_security_remediation.py`
runs two independent consumers on separate file-backed SQLite connections for
both the platform-login and broker-connect paths, synchronizing after the
initial SELECT so the competing conditional UPDATEs overlap. This verifies the
single-winner behavior on SQLite but is not a substitute for a local PostgreSQL
16 concurrency test when PostgreSQL locking semantics are the behavior under
review.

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
- dependency installation;
- application import verification;
- selected GEX tests;
- selected candle tests;
- selected account security, auth, identity, session, OAuth, ownership, migration, and CORS tests (including `tests/test_account_security_hardening.py` and `tests/test_auth_security_p0.py`), plus hash-locked `requirements-dev.txt` installation and pinned actions.

The workflow is registered from repository-root `.github/workflows/ci.yml`.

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