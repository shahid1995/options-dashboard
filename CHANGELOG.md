# Changelog

All notable changes to the StrikeNova control-document set at the repository
root. Application-level release history lives with the code and the status
tracker (`options-dashboard-project/docs/superpowers/STRIKENOVA_IMPLEMENTATION_STATUS.md`).

Format: date — change — reference.

---

## 2026-12-23 — Follow-up auth hardening: pending-verification registration + cookie-only staging smoke contract

Follow-up to the PR #202 staging auth acceptance report (observations #5/#6),
delivered as Draft PR #203
(`fix/auth-registration-verification-smoke-contract`) against
`feat/strikenova-day35-portfolio-intelligence`;
PR #202 is not modified. No merge, deployment, production access, migration,
provider, OAuth-configuration, or secret change.

- **Legacy `POST /auth/register` hardened.** Both `/auth/register` and
  `/auth/account/register` now delegate to a shared
  `_register_local_account()` contract: a new address creates a
  `pending_verification` account, a single-use hashed verification token, and
  a verification email, with no session issued; login before verification is
  rejected with the same generic 401 (`Invalid email or password`, no session
  cookie) as an unknown address or wrong password. Any pre-existing email
  (local or OAuth-linked) returns the
  identical generic response with no mutation — removing anonymous password
  linking onto Google/Upstox accounts, the `user_id` leak, and the
  new-vs-existing message difference.
- **Repository regression tests updated/added** in
  `backend/tests/test_auth_router.py`, `test_auth_account_flows.py`,
  `test_platform_session_no_broker.py`; frontend registration now uses
  `registerAccount()` (`frontend/lib/useAuth.js`) and the Settings/AuthModal
  messages reflect the verification step.
- **Staging smoke suite aligned to the real transport.** Login is asserted
  to return no `session_id` in the body and to set the `HttpOnly; Secure;
  SameSite=None; Path=/` `strikenova_session` cookie; all authenticated
  requests use the cookie jar. Registration tests assert the pending contract
  and the generic 401 before verification. Session-lifecycle/broker tests use
  operator-provided verified accounts (`STAGING_SMOKE_VERIFIED_EMAIL[_2]` /
  `_PASSWORD[_2]`) and skip when absent — no mailbox automation or
  verification bypass. `STAGING_SMOKE_TEST.md` updated.
- **PR #203 review remediation (registration delivery reliability, resend
  recovery, pending-login enumeration):** Registration and resend now route
  provider failures through `deliver_verification_email()` — the public
  response stays the same generic 200, the failure is recorded as a
  secret-free `verification_email_delivery_failed` event, and no unhandled 500
  escapes after commit. Resend creates a replacement verification hash with
  `invalidate_prior=False`, keeping earlier unexpired unused links usable;
  successful verification atomically consumes the winning token and retires
  all remaining unused hashes. Pending-account login now verifies the password
  first (dummy PBKDF2 for unknown accounts) and returns the generic 401
  `{"detail":"Invalid email or password"}` with no session, matching unknown
  email and wrong password. `AuthModal` keeps the resend control mounted and
  disabled while loading, blocks duplicate clicks, shows neutral conditional
  success copy, recovers after network/provider/429 failures, and preserves
  the pending email + panel across close/reopen. Regression coverage added in
  `backend/tests/test_auth_router.py`, `test_auth_account_flows.py`,
  `test_account_security.py`, and `frontend/components/public/AuthModal.resend.test.js`.
  Docs updated: `SECURITY.md` §5.1, `STAGING_SMOKE_TEST.md`, auth design/plan,
  and the status tracker. No merge, deployment, migration, provider change,
  or live email.
- **PR #203 follow-up (concurrency + documentation reconciliation):**
  `POST /auth/account/verify-email` now resolves the token owner without a row
  lock, locks the user row first, and only then performs the compare-and-set
  token claim and retirement of remaining hashes. Verification and resend
  therefore share one lock order (user row → token rows), eliminating the
  PostgreSQL deadlock that previously turned one of two concurrent verifiers
  into an unhandled `500` (`DeadlockDetected`); the loser now gets a clean
  `400`, activation happens exactly once, and rollback/retry leaves the link
  usable. Deterministic PostgreSQL regressions live in
  `backend/tests/test_verification_concurrency_pg.py` (skipped on SQLite; run
  locally when `TEST_DATABASE_URL` points at a disposable PostgreSQL database,
  and wired into the PostgreSQL compatibility workflow, where the module
  provisions its own disposable PostgreSQL 16.16 database through
  `ISSUE145_PG_ADMIN_URL`; the `compatibility` pytest floor rises 174 -> 178).
  `SessionRateLimiter.check` now serializes its read-filter-check-
  append sequence with a process-local lock so concurrent requests for the
  same key cannot exceed the configured limit (e.g. resend's 3/60s).
  `AuthModal` tracks the in-flight resend by unique request identity rather
  than email, so a late response from a superseded same-email
  re-registration cannot overwrite a newer request's state or release its
  guard; the Settings registration copy no longer promises a resend
  affordance that only exists in `AuthModal`. Stale `403` references for
  pending-account login were corrected to the generic `401` contract, the
  `SECURITY.md` §5.1 delivery-event caveat (best effort) and retirement
  wording were clarified, and password-reset/email-change post-commit
  unguarded sends are recorded as out-of-scope follow-ups
  (`acceptance/PR203_OUT_OF_SCOPE_EMAIL_DELIVERY_FOLLOWUPS.md`). No merge,
  deployment, migration, provider change, or live email.

---

## 2026-10-19 — ChatGPT Markdown-only engineering-supervisor boundary (Issue #131)

- Amended the Spec Kit constitution to version 1.1.0 and added a binding
  operating rule: ChatGPT may plan, research, review, verify, supervise coding
  agents, write prompts, prepare issues/PRs, and edit Markdown documentation,
  but must not create or modify non-Markdown repository files.
- Linked the rule from `AI.md` and recorded it in `INVARIANTS.md`; detailed
  enforcement lives in `AGENTS.md`. Code changes remain the responsibility
  of an authorised coding agent.
- Documentation-only governance amendment. No source, test, script, workflow,
  configuration, migration, dependency, or build files changed. Delivered in a
  separate Draft PR; no merge, deployment, or production data action authorised.

---

## 2026-09-26 — PR #106 production cutover: migration serialization + future-table privilege defaults (ADR-017/ADR-018)

- Merged PR #106 (`fix(db): serialize production migrations`, head `c5d2f7e`,
  merge `66e3b97`) and deployed the exact merge commit to production Render
  (`strikenova-api-production`, deploy `dep-darknq59fdbs73a0o2ag`; no-op
  redeploy `dep-darkpsojo6nc738cr3lg` used for live verification).
- Migration serialization is enabled and verified live: single-row lease
  table `_migration_lock` (ADR-017), acquired/released under the migration
  identity during startup; Alembic head `d46aa0000001` unchanged; lock
  observed free after startup. Runtime/migration identity separation is
  active per ADR-016 (`STRIKENOVA_MIGRATION_DATABASE_URL` →
  `strikenova_prod_migrator`), and production health was verified
  (`/health` 200, `/readiness` ready) with zero new regressions against the
  documented baseline.
- Future-table DML defaults are active per ADR-018: default privileges
  bound to `strikenova_prod_migrator` grant `strikenova_production_app`
  SELECT/INSERT/UPDATE/DELETE on future tables and USAGE on future
  sequences, closing verification finding V-3. Recorded as Invariant 6e and
  documented in `DATA.md` §5.

---

## 2026-09-19 — Phase 10.2 final release/security gate PASSED (Issue #69)

- Fresh post-merge verification against the integrated feature tip `798c6c2`
  (PR #70 merged): focused backend suites 228 passed; full backend suite
  5895/5/102 (identical to the documented baseline); frontend 1878 tests
  passed + production build; Alembic chain verified from a clean disposable
  PostgreSQL 17 database (head `c1d2e3f4a5b6`); 11/11 browser auth-boundary
  matrix; email-token landing routes exercised user-facing with single-use
  replay rejection on all three token types; security-material audit clean;
  broker OAuth/BYOB regression 141 passed. Evidence: ADR-013.
- Status effect: the final end-to-end Phase 10.2 release/security gate moves
  from Pending to **Complete (2026-09-19, Issue #69)**; Phase 10.2 account
  security is complete on this branch (ADR-011 updated).

---

## 2026-09-19 — Real Brevo delivery verified on staging (Issue #67)

- Configured the staging Render service (`strikenova-api-staging`) with
  `EMAIL_PROVIDER=brevo` and the Brevo transactional configuration (API key in
  the Render secret store only; never printed, committed, or logged) and
  deployed commit `546307d` (deploy `dep-damommnf3r2c73ap40jg`).
- Verified real mailbox delivery end-to-end on staging: registration
  verification, password reset (with full session revocation and a link-free
  security notification), and email-change confirmation to the NEW address
  (with link-free notification); all links resolved to
  `EMAIL_BASE_URL` verification pages and all single-use tokens rejected
  replay (400). Evidence: ADR-012.
- Status effect: real mailbox/email-delivery verification moves from Pending
  to **Verified (2026-09-19, staging)**. The final Phase 10.2
  release/security gate remains **pending** (ADR-011/ADR-012; *passed later
  the same day — Issue #69, ADR-013*).

---

## 2026-09-18 — Brevo transactional-email adapter (Issue #65)

- Added `BrevoEmailSender` behind the provider-neutral `EmailSender`
  boundary (`backend/app/services/email.py`): Brevo `smtp/email` endpoint,
  `api-key` header, `sender` object, `[{"email"}]` recipients,
  `htmlContent`/`textContent`. No vendor SDK in the auth flow; account
  security code remains Brevo-unaware.
- Provider selection is now explicit: `EMAIL_PROVIDER=inmemory|brevo`
  (default `inmemory`; the deterministic test sender never performs network
  calls). Selecting `brevo` without `BREVO_API_KEY` fails fast — never a
  silent fallback. `BREVO_API_URL` defaults to the Brevo endpoint.
- Hardened the transport: the deterministic capture mirror now runs only for
  the in-memory sender, so production provider message contents (which
  contain verification/reset links) are never persisted in memory or the
  database; credentials/tokens/URLs are never logged.
- Status effect: transactional email provider integration is **implemented
  in code**; real mailbox/email-delivery verification and the final Phase
  10.2 release/security gate remain **pending** (ADR-011; *both since
  completed — Issues #67 and #69, ADR-012/ADR-013*).

## 2026-09-18 — Introduced the canonical control-document set (Issue #63)

- Added the eleven canonical control documents at the repository root:
  `AI.md` (entry point + runtime topology), `PROJECT-CONTROL.md` (authority
  model, workflow, board, contracts), `AGENTS.md` (agent operating rules +
  anti-context-drift), `CONTEXT.md`, `INVARIANTS.md`, `DECISIONS.md`,
  `ARCHITECTURE.md`, `SECURITY.md`, `DATA.md`, `TESTING.md`, `CHANGELOG.md`.
- Synchronized from `main`'s project-control system (imported without merging
  `main` history) and reconciled against the active feature branch.
- Runtime topology recorded as current truth: **Vercel (frontend) → Render
  (backend) → CockroachDB (production database)**; Railway explicitly marked
  historical (ADR-004).
- Security model recorded to match the merged Issue #61 state: cookie-only
  HttpOnly `strikenova_session` browser transport; BYOB/platform separation;
  401/403 vs transient (5xx/network) auth-failure semantics (ADR-007).
- References: Issue #63; branch `fix/63-sync-control-docs`; base
  `aa70629a7969c309bbd4caaa6f97c05e561ecb81` (merge of PR #62).

## 2026-09-16 — Phase 10.2 auth/account-security design approved (context)

Approved design and execution plan for Phase 10.2 (auth & account security)
landed under `options-dashboard-project/docs/superpowers/` (spec + plan dated
2026-09-16). The phase is **not** uniformly complete — see
[`DECISIONS.md`](DECISIONS.md) ADR-011 for the standing status record:

- identity/session hardening — completed;
- token/OAuth-state work — completed;
- account-auth implementation — substantially implemented;
- secure browser session transport — completed by PR #62 (Issue #61),
  merged 2026-09-18 at `aa70629`;
- transactional email provider integration — implemented and live
  (**Brevo** adapter, Issue #65);
- real mailbox/email-delivery verification — **verified 2026-09-19 on
  staging (Issue #67, ADR-012)**;
- final end-to-end Phase 10.2 release/security gate — pending
  *(completed 2026-09-19, Issue #69; see ADR-013)*.

  *(2026-09-19 update, Issue #67: the two delivery-related items above were
  completed and verified on staging; see the 2026-09-19 entry.)*

PR #62 completed only the secure browser-session transport/reconciliation
work associated with Issue #61 — not the entire Phase 10.2 execution plan.
Recorded here 2026-09-18 with the control set.

---

Earlier governance (pre-2026-09-18): project-control conventions existed on
`main` only as `PROJECT-CONTROL.md` (not on this branch). The document set
above is their successor and single home; do not fork it.
