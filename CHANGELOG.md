# StrikeNova — Changelog

> **Purpose:** Record meaningful product, architecture, security, data, and operational changes that future developers and AI agents need to understand.
>
> **Status:** Active
>
> This is a curated architectural/product changelog, not a replacement for Git history. Commit-level history remains in GitHub.

---

## How to use this file

Add an entry when a change materially affects:

- architecture or deployment topology;
- authentication, authorization, or security boundaries;
- database/data ownership or lifecycle;
- paper-trading behavior or financial-state invariants;
- broker integration/capabilities;
- GEX or other quantitative methodology;
- historical-data collection;
- major public product behavior;
- AI-agent operating contracts;
- a decision that future maintainers need to remember.

Do not add entries for:

- routine formatting;
- trivial refactors with no behavior or architectural effect;
- every individual commit;
- temporary debugging;
- generated files;
- ordinary dependency patch updates unless they materially change behavior or risk.

---

### 2026-10-30 — Primary independent engineering review

**Category:** Engineering governance / AI-agent operating contract

- The Founder designated ChatGPT as StrikeNova's primary independent engineering reviewer for substantive engineering work.
- The review role is separate from Hermes / FreeBuff implementation and evaluates scoped changes, repository contracts, tests, security, quantitative/data integrity, and material operational risks using direct evidence.
- Review verdicts must disclose coverage and limitations; automated review and CI are supporting evidence, not substitutes for independent review.
- The Founder retains final requirements, risk-acceptance, PR acceptance, merge, release, and deployment authority. Review is read-only by default; implementation changes require separate authorization.
- Detailed responsibilities, verdicts, finding dispositions, and authority limits are defined in `PROJECT-CONTROL.md`.

## Current baseline

### 2026-12 - P0 Account Security Remediation follow-up (OAuth state, TOTP replay, recovery/password, step-up, CSP)

- **Dedicated OAuth state schema:** anonymous platform login and authenticated
  BYO broker connect now use `platform_login_oauth_states` and
  `broker_connect_oauth_states` instead of signed generic state or a shared
  table. State and browser-binding nonce are stored only as SHA-256 hashes;
  raw state is CSPRNG, short-lived, atomically single-use, and never logged.
  Platform Upstox login is identity/session-only (no broker connection,
  credential, token, or market/trading capability; no email-based account
  linking). Broker connect is a separate authenticated step-up-protected flow
  using only the user's own stored API credentials, bound to user + session +
  owned connection, failing closed on missing/invalid credentials.
- **Migrations:** `e1f2a3b4c5d6_add_dedicated_oauth_state_and_step_up_tables`
  (down from `d5e6f7a8b9c0`) adds the OAuth state tables and `step_up_proofs`;
  `f2a3b4c5d6e7_add_totp_replay_counter_to_users` adds
  `users.last_totp_counter`. Downgrades conservatively refuse while state or
  counter data exists.
- **TOTP replay prevention:** matched codes are tracked by time-step counter;
  the last accepted counter is persisted per user and counters `<=` the stored
  value are rejected via atomic update. Failed checks do not consume state.
  Account-level rate limiting covers verify/enroll/enable/disable/recovery.
- **Recovery codes and passwords:** recovery codes now carry 128-bit CSPRNG
  entropy, stored as hashes, consumed atomically and shown once (legacy 8-hex
  codes still verify); regenerating/disabling invalidates old codes. Password
  policy is 15–128 chars with a local blocklist, no composition rules, no
  trimming/logging; legacy hashes remain usable and policy applies to new
  registration/reset/change only.
- **Step-up re-authentication:** `POST /auth/step-up` issues purpose/user/
  session-bound, hash-at-rest, single-use proofs (TTL <=5 minutes, header-only
  `X-Step-Up-Token`), requiring password and, for MFA-enabled accounts or MFA
  disable, a second factor. MFA enroll/enable/disable/regenerate, broker
  credential changes/reconnect, and Analytics Token changes require step-up.
  Frontend settings page implements in-memory step-up confirmation, MFA
  management, recovery-code display, and broker OAuth start.
- **Readiness and CSP:** email `not_configured`/`unavailable` degrades overall
  readiness; OAuth error redirects use safe internal codes only. Production
  CSP is emitted per-request from middleware with a script nonce, no
  `'unsafe-inline'` or `'unsafe-eval'` in `script-src`; development allows
  `'unsafe-eval'` only. Because Next.js attaches middleware nonces only during
  dynamic rendering, the root layout sets `dynamic = "force-dynamic"` and
  routes render per request; live checks confirmed the production header nonce
  matches all inline script nonces. `style-src` retains `'unsafe-inline'` for
  existing React inline styles (documented limitation).
- **Independent-review follow-ups:** middleware now passes the configured
  `NEXT_PUBLIC_API_URL` into the CSP builder (connect-src derivation covered by
  `middleware.test.js`); login no longer enforces the 15-character minimum so
  legacy passwords remain usable, while all password-setting flows
  (registration, reset, claim account, signup modal) consistently require 15;
  step-up cancel and failure always release the pending action and clear
  sensitive input; MFA status load failure shows an explicit warning and treats
  second-factor confirmation as required conservatively.
- Verification (local only): backend focused suites 231 passed; new focused
  remediation tests 36 and isolated SQLite migration tests 8 passed; CI
  account-security/auth/identity/OAuth/ownership subset 474 passed; Pylint
  gate 10.00/10; full
  backend suite 3338 passed / 25 failed (9 matched pre-existing failures on a
  pristine HEAD export; the other 16 depend on full-suite ordering and pass in
  isolation on pristine HEAD); frontend Vitest 1930 passed / 87 files and
  `next build` succeeded. No shared/staging/production/Neon database, live
  infrastructure, credentials, or deployment was touched.

### 2026-12 - Account Security Hardening (F-05..F-15)

- **F-05 (cookie-only browser sessions):** browser authentication now uses an
  `HttpOnly`, `Secure`, `SameSite=None` session cookie only; session IDs are
  never returned in response bodies, stored in localStorage/sessionStorage,
  placed in URL fragments, or sent as WebSocket subprotocols. Legacy
  `X-Session-Id` header transport is behind `SESSION_HEADER_TRANSPORT_ENABLED`
  (default `false`). Broker and Google OAuth binds state to the initiating
  browser with short-lived `HttpOnly` nonce cookies.
- **F-06 (password hashing/policy/recovery):** minimum password length is 12
  (max 128) with email-local-part, denylist, and distinct-character checks;
  new hashes use salted scrypt (`N=16384, r=8, p=1`), with legacy
  PBKDF2-HMAC-SHA256 verified and upgraded on sign-in. Added generic
  `POST /auth/forgot-password`, single-use hashed 30-minute
  `POST /auth/reset-password` (revokes all sessions, fail-safe delivery), and
  `POST /auth/change-password` (revokes other sessions). Added frontend
  `/reset-password` page and forgot-password flow.
- **F-07 (MFA):** TOTP (RFC 6238) enrollment/enable/disable/verify with
  encrypted TOTP secret and hashed single-use recovery codes. MFA-enabled
  logins return a short-lived single-use challenge token instead of a session;
  `POST /auth/mfa/verify` issues the session only after a valid TOTP or
  recovery code. Frontend AuthModal handles the MFA step for email and Google
  logins. Passkeys/WebAuthn are not implemented and are deferred.
- **F-09 (CSRF):** session-bound HMAC `X-CSRF-Token` synchronizer token
  enforced on cookie-authenticated unsafe requests (pre-auth endpoints exempt),
  exposed via `GET /auth/csrf`; frontend stores it only in memory, lazily
  fetches it, and retries once on CSRF rejection. OAuth state also validates a
  browser nonce cookie.
- **F-12/F-13 (session inventory):** `GET /auth/sessions` returns the caller's
  sessions with sanitized metadata (hashed IP, truncated user-agent,
  timestamps, current marker); `DELETE /auth/sessions/{id}` revokes an owned
  session; `POST /auth/logout-all` revokes all sessions. Migration
  `d5e6f7a8b9c0` (down from `c4d5e6f7a8b9`) adds MFA, password-changed, and
  session metadata columns. MFA secrets are encrypted; recovery codes and IP
  metadata are hashed.
- **F-15 (browser/API headers):** Next.js emits `nosniff`, `X-Frame-Options:
  DENY`, `Referrer-Policy`, `Permissions-Policy`, CSP (API/WS origins derived
  from `NEXT_PUBLIC_API_URL`), and production-only HSTS; the backend adds
  matching response headers.
- Verification: frontend Vitest **1906 passed / 84 files** and `next build`
  succeeded; backend hardening suite 46 tests passed; CI-scope backend
  **941 passed, 2 skipped**; Pylint **10.00/10**; workflow script tests 53 OK.
  Full-suite comparison and fresh-head CI results are recorded in PR #225.
  No shared/production/live database was migrated and no manual staging or
  production deployment was performed. Automatic Vercel PR previews may occur
  on push and are not production deployments.


### 2026-12 — P0 Account Security Remediation (F-01, F-02, F-03, F-04, F-16)

- **F-01 (pre-hijacking / account verification):** email registration now creates
  pending accounts verified through hashed, single-use, expiring tokens
  (`email_verification_tokens`); register/resend/claim return generic
  non-enumerating responses; resend revokes prior tokens; Google sign-in
  requires strict verified claims and never silently links to an existing
  account; authenticated `/auth/google/link` handles verified-email linking;
  legacy unverified password accounts and historical Google links require the
  owner-claim flow with a new password, session revocation, and untrusted link
  clearing. Email sends through a pluggable boundary with an explicit
  delivery-result contract: the default no-op sender reports `not_configured`
  and is never treated as success; failed delivery revokes the issued token
  (and removes a just-created pending registration); `/readiness` reports
  non-sensitive email status. Real provider configuration is a deployment
  follow-up.
- **F-02 (auth anti-automation):** progressive source-scoped per-account
  (keyed HMAC of endpoint + account + client IP) and per-IP rate limiting on
  auth entry points with trusted-proxy-aware IP resolution, `429` +
  `Retry-After`, and fail-closed `503` on limiter failure. Source scoping
  prevents third-party email-only lockout; successful auth clears that
  source's account failure state; idle pruning and a tracked-key cap bound
  memory. State is process-local in memory.
- **F-03/F-04 (DB-backed session validity):** platform identity is separated
  from broker tokens; `/chains/*` REST/WS, `/gex/live`, `/candles/*`,
  `/auth/status`, `/auth/me`, and `/auth/logout` resolve DB session/user status
  rather than trusting cache entries; broker-token lookup requires an active
  user, owned/connected `BrokerConnection`, unexpired token, and rejects
  platform markers; chains WebSocket revalidates every ≤5s and before polls;
  logout works after restart and is idempotent.
- **F-16 (tests/CI):** implemented missing
  `app/services/backfill_benchmark.py`; repaired stale backfill/rate-limiter
  tests and broker-token test fixtures; expanded
  `tests/test_auth_security_p0.py` with P0, email-delivery, readiness, and
  rate-limit regressions; moved CI to the discovered repository-root
  `.github/workflows/ci.yml` with auth/security/ownership/CORS coverage,
  hash-locked dependencies, and pinned actions; fixed Pylint warnings; updated
  frontend auth flows for pending/verify/claim, resend, and authenticated
  Google linking.
- Migration `c4d5e6f7a8b9` (down from `b2c3d4e5f6a7`) adds
  `email_verification_tokens` and Google-link provenance columns. No shared,
  production, or live database was migrated; no manual staging or production
  deployment was performed. Automatic Vercel preview builds occurred during
  PR review and are not production deployments.

### 2026-12 — Issue #211: historical option data and GEX Intelligence truthfulness

- Fixed expired option-candle ingestion to request a bounded, contiguous
  chunked contract lifetime (`candle_range.build_contract_candle_plan`,
  90-day default lookback via `CANDLE_CONTRACT_LOOKBACK_DAYS`, provider-sized
  windows) instead of the expiry date as both range ends.
- Added distinct entitlement classification (`UpstoxEntitlementError`,
  `UDAPI1149`) with fail-closed behaviour: no retry, run status `BLOCKED`,
  checkpoint `ENTITLEMENT_REQUIRED`, no partial writes.
- Restored the adaptive `GlobalRateLimiter` (pacing, 429 cooldown,
  concurrency reduction/recovery) that the orchestrator depends on; its stub
  had caused every option instrument to fail.
- Added the **Captured Snapshots** panel to GEX Intelligence: owner-scoped
  `GET /gex/snapshots` with `dataSource` provenance, symbol/expiry selection,
  loading/empty/error/stale states, explicitly labelled as discrete captures
  (never merged with reconstructed historical GEX or live GEX).
- Recorded ADR-020 and `docs/ISSUE_211_HISTORICAL_DATA_SOURCE_DECISION.md` /
  `docs/ISSUE_211_HISTORICAL_INGESTION_RUNBOOK.md` documenting entitlement,
  licensing, ownership boundaries, and the founder decisions still open.
- Historical collection flags remain disabled by default; no data was
  backfilled, migrated, deployed or merged as part of this change.

### 2026-09 — Runtime topology

- Frontend runtime/deployment: Vercel.
- Backend runtime/deployment: Render.
- Production database: CockroachDB.
- The application should not be described as currently hosted on Railway.

### 2026-09 — AI workspace documentation baseline

Established a root-level documentation system for AI-assisted engineering:

- AI.md — entry point and document map.
- AGENTS.md — AI coding/operating rules.
- CONTEXT.md — current repository context.
- ARCHITECTURE.md — system relationships and topology.
- INVARIANTS.md — non-negotiable correctness/security properties.
- DECISIONS.md — durable architectural decisions.
- SECURITY.md — security baseline.
- DATA.md — data ownership and lifecycle.
- TESTING.md — verification architecture.
- PROJECT-CONTROL.md — project governance and control.

These documents are complementary. They should not be treated as interchangeable copies of the same context.

### 2026-09 — Identity and broker boundary

- StrikeNova identity is distinct from broker identity.
- Broker connections and tokens are user-scoped.
- Authentication and authorization are backend responsibilities.
- Broker credentials/tokens require protected server-side handling.

### 2026-09 — Paper execution authority

- Paper execution is server-authoritative.
- Client input does not by itself establish fill success, financial state, or ownership.
- Market-status gating and transactional consistency are part of the execution boundary.
- Idempotency and concurrency behavior are treated as correctness requirements.

### 2026-09 — GEX methodology

The repository's current GEX convention is:

    raw_gex = gamma × open_interest × spot² × 0.01

Open interest is treated as contracts under this convention, and no lot-size multiplier is added to the formula.

Changes to this convention require an explicit decision and corresponding regression/quant verification.

### 2026-09 — Historical-data collection posture

Historical/capture behavior is configuration-controlled.

Current defaults observed in the application include:

- IV_HISTORY_ENABLED=false
- GEX_HISTORY_ENABLED=false
- GEX_CAPTURE_ENABLED=false
- CANDLE_BACKFILL_ENABLED=false

Historical collection should therefore not be enabled implicitly merely because the supporting code exists.

### 2026-09 — Database schema authority

- SQLAlchemy defines the ORM model.
- Alembic is the authoritative production schema migration mechanism.
- Production persistence is the configured CockroachDB environment.
- Local development may use SQLite when DATABASE_URL is absent.

Do not treat startup table creation or local SQLite behavior as the production schema authority.

### 2026-10-20 — Anonymous registration cannot link credentials

**Category:** Security

**Change**

`POST /auth/register` now fails closed for every pre-existing email address with one generic `409` response. It no longer attaches or replaces a local password on an existing account, including OAuth-created accounts that had no password, and it no longer returns the existing account's `user_id`.

**Why**

An unauthenticated caller could submit the email address of an existing Google/Upstox-created account and choose its local password, then sign in with it — account takeover without any ownership proof. The previous branch also distinguished OAuth accounts from local accounts in its response, which was an enumeration oracle.

**Impact**

Endpoints: `POST /auth/register`. No schema, session, verification, broker-authorization, or frontend contract change. Legitimate new registrations and OAuth sign-in are unchanged.

**Verification**

New regression tests in `backend/tests/test_auth_router.py` cover OAuth (Google and Upstox) and local pre-existing accounts, non-authentication of the attacker password, enumeration resistance, and continued Google sign-in. See the pull request for commands and results.

**Related decision/invariant**

SECURITY.md §12.1; INV-007 (credential ownership) and INV-024 (server-boundary authentication).

**Commit/PR**

See the `security/auth-register-no-password-linking` pull request.

---

### 2026-12-23 — Landing page audit remediation

- Public landing previews now draw from three named, internally consistent and clearly distinct illustrative scenarios (`components/public/landingScenarios.js`): hero (balanced regime, call-heavy positioning), Market State (bearish / elevated IV / negative GEX) and Strategy (bullish, supporting the defined-risk 25,450 / 25,550 bull call spread). The hero now carries its own `read`; optional scenario-only fields are documented and guarded, and the paper-execution figures plus the payoff/risk panels derive from the strategy scenario instead of duplicated literals.
- Each illustrative preview carries a single subtle "Illustrative data" pill; the qualifier "not live market data" is also exposed via a visually hidden text node (not hover-only), and the full disclaimer is consolidated into Evidence & Trust and the footer from one shared string.
- Hero and Evidence & Trust copy share one supported-index list and data-source note via `components/public/landingCopy.js`, derived from canonical `SYMBOLS` so the transparency claim cannot drift.
- Signup microcopy near the final call to action states only verified behaviour: email/password signup, or Google where Google Sign-In is configured, no payment details requested, paper-only execution with no real broker orders.
- Public nav hamburger is hidden at desktop widths and only shown below the 1024px (`lg`) breakpoint; muted text tokens were raised, and the semantic `negative` red lifted to `#E45A5A` (4.80:1 on `surfaceElevated`), so every text-level token meets WCAG AA contrast on all dark surfaces (guarded by `tokens.contrast.test.js`).
- Homepage paper-trading tab panels moved to `components/public/PaperWorkflowPanels.js` so DECIDE, EXECUTE (`SIMULATED EXECUTION · NO REAL BROKER ORDER`), MANAGE and REVIEW are directly covered by unit tests.
- Narrow-phone header fit (<= 479px): the brand subtitle is hidden and controls/padding tightened so the 375px/390px header no longer overflows (previously the page scrolled horizontally to 448px); below 360px the header Log in button hides (Log in remains in the mobile menu) and long CTA labels wrap instead of forcing horizontal scroll; below 600px the four-up strategy MARKET VIEW metrics collapse to two columns so values are never clipped. Desktop Product/Learn dropdown triggers get 6px vertical padding (~28px tall target). The gamma-scale legend uses decorative CSS rules instead of low-contrast dash glyphs.
- No routes, auth flows, backend behaviour, broker integration or deployment configuration changed.

## Change-entry template

Use this structure for future material changes:

### YYYY-MM-DD — Short change title

**Category:** Architecture | Security | Data | Quant | Product | Operations | AI Governance

**Change**

Describe what changed in one or two precise paragraphs.

**Why**

State the problem, requirement, or decision that caused the change.

**Impact**

Identify affected components, data, APIs, users, or operational behavior.

**Verification**

Record the relevant tests, builds, browser/runtime checks, migrations, or deployment verification.

**Related decision/invariant**

Link or name the relevant DECISIONS.md / INVARIANTS.md entry when applicable.

**Commit/PR**

Record the Git commit or pull request when the change has one.

---

## Maintenance rules

1. Keep entries factual and concise.
2. Describe the resulting contract, not an agent's internal reasoning.
3. Preserve historical entries; correct factual errors explicitly rather than silently rewriting history.
4. If an architectural decision is reversed, record the reversal as a new entry and update DECISIONS.md.
5. If an invariant changes, update INVARIANTS.md and record the change here.
6. Do not copy secrets, credentials, private user data, or production connection strings into this file.
7. Do not use this file as a substitute for tests, issue acceptance criteria, or Git history.
8. Every material entry should be traceable to a repository change, decision, or verified operational event.

---

## Historical record boundary

Older project notes, audits, screenshots, and issue comments may contain useful evidence about how StrikeNova evolved.

They are not automatically current truth.

When historical documentation conflicts with the current repository:

1. inspect the current implementation;
2. inspect current authoritative decisions/invariants;
3. determine the actual current behavior;
4. update the relevant living document if necessary;
5. preserve historical evidence rather than presenting it as current state.

---

## Changelog principle

**Record what future maintainers need to know — not everything that happened.**