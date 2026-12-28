# StrikeNova — Architectural Decisions

> **Purpose:** This is the living registry of durable architectural decisions that materially constrain implementation.
>
> **Status:** Active
>
> **Authority:** A decision recorded here represents an intentional architectural direction. Historical phase documents are supporting evidence; they do not automatically override the current decision registry.
>
> **Relationship to other control documents:**
> - `AI.md` — how agents find and use the project knowledge.
> - `AGENTS.md` — how agents must operate.
> - `CONTEXT.md` — current repository and system map.
> - `INVARIANTS.md` — properties that must remain true.
> - `DECISIONS.md` — why important architectural choices were made.
> - `PROJECT-CONTROL.md` — how implementation work is planned, reviewed, verified, and closed.

---

## 1. Decision lifecycle

A decision moves through these states:

| State | Meaning |
|---|---|
| **Proposed** | Under consideration; not an implementation authority. |
| **Approved** | Intentionally selected by the project's decision authority. |
| **Active** | Approved and currently governing implementation. |
| **Superseded** | Replaced by a newer decision. |
| **Rejected** | Considered and explicitly not selected. |
| **Historical** | Useful evidence from an earlier phase, but not current authority by itself. |

A new decision should include:

- decision ID;
- title;
- status;
- date;
- context/problem;
- decision;
- consequences/trade-offs;
- affected boundaries;
- evidence/source references;
- superseded/superseding decision when applicable.

Do not rewrite historical decisions to make the history look cleaner. When direction changes, add a new decision and explicitly supersede the old one.

---

## 2. Current decision registry

| ID | Decision | Status |
|---|---|---|
| ADR-001 | Separate StrikeNova platform identity from broker identity | Active |
| ADR-002 | Use BYOB broker connectivity with per-user broker credentials | Active |
| ADR-003 | Keep broker integrations behind provider-specific adapters/gateway boundaries | Active |
| ADR-004 | Treat the backend as the authoritative paper-execution engine | Active |
| ADR-005 | Require execution-time market-status gating | Active |
| ADR-006 | Use idempotency keys for user-facing paper execution operations | Active |
| ADR-007 | Treat Alembic as the authoritative production schema mechanism | Active |
| ADR-008 | Preserve the established GEX methodology and sign convention as a controlled quant contract | Active |
| ADR-009 | Keep historical market-data collection disabled by default and operationally bounded | Active |
| ADR-010 | Keep the public website and authenticated application as separate application/deployment concerns | Active |
| ADR-011 | Preserve GitHub as implementation/project authority and keep durable knowledge outside implementation state | Active |
| ADR-020 | Historical market data is entitlement-gated, bounded and owner-scoped; captured snapshots are not reconstructed history | Active |
| ADR-021 | P0 account security remediation: verified accounts, non-enumerating registration, authenticated Google linking, auth rate limiting, DB-backed session/token validity | Active |
| ADR-022 | Account security hardening (F-05..F-15): HttpOnly cookie-only browser sessions, session-bound CSRF tokens, scrypt password hashing, reset/change flows, TOTP MFA, session inventory, browser/API security headers; passkeys deferred | Active |
| ADR-017 | PostgreSQL migration-lease protocol, versioned bootstrap/barrier and guarded operator migration path (see `docs/ADR-017-018-POSTGRES-LEASE-DESIGN.md`) | Approved |
| ADR-018 | Dedicated migration identity and zero runtime privilege on migration infrastructure (see `docs/ADR-017-018-POSTGRES-LEASE-DESIGN.md`) | Approved |
| ADR-019 | Clean-slate Neon PostgreSQL target; CockroachDB retired (`docs/ADR-019-NEON-CLEAN-SLATE.md`) | Active |

**Founder approval note (2026-11-21):** ADR-017/018 decisions D-2 through D-7 are approved for implementation. This does not authorize Neon production provisioning, live role/grant changes, production migrations, deployment or cutover. The application implementation and integration verification remain incomplete.

The entries below capture the decision intent and implementation consequences.

---

## ADR-001 — Separate StrikeNova Identity from Broker Identity

**Status:** Active  
**Date:** 2026-08-28  
**Category:** Identity / Authentication / Architecture

### Context

Broker authentication and StrikeNova account identity solve different problems.

The application needs a durable StrikeNova user identity that can exist independently of any particular broker connection. Broker accounts may be connected, disconnected, replaced, or expanded without redefining the platform user.

The repository's identity layer contains distinct models for:

- `User`;
- `UserSession`;
- `BrokerConnection`;
- `BrokerToken`.

### Decision

StrikeNova platform identity is canonical at the `User` level.

Broker authentication creates or manages a relationship to that identity. Broker authentication must not be used as the long-term definition of the StrikeNova account.

A user may have zero, one, or multiple broker connections without changing the identity itself.

### Consequences

**Positive:**

- broker disconnection does not destroy platform identity;
- future multi-broker support can attach to the same user;
- platform authentication can evolve independently from broker OAuth;
- user-owned data can consistently key to StrikeNova identity.

**Constraints:**

- APIs must resolve the authenticated StrikeNova user before accessing owned resources;
- broker connection records must belong to a user;
- migration code must not fall back to broker account identity as the platform identity without a new decision.

### Evidence

- `options-dashboard-project/backend/app/identity.py`
- `options-dashboard-project/docs/PHASE_10_2B_CONNECTION_ARCHITECTURE.md`
- Current project identity hardening work and session ownership implementation.

---

## ADR-002 — BYOB Broker Connectivity with Per-User Credentials

**Status:** Active  
**Date:** 2026-08-28  
**Category:** Broker / Security / Compliance

### Context

The product is designed around user-owned broker connectivity rather than a single platform broker credential shared across customers.

The connection architecture explicitly defines per-user broker credentials and rejects shared platform credentials as the multi-user model.

### Decision

StrikeNova uses **Bring Your Own Broker (BYOB)**.

Each customer connects using their own broker developer application/credentials. Broker credentials are associated with the corresponding StrikeNova user and are not shared as a universal platform credential.

### Consequences

**Positive:**

- broker authorization remains attributable to the customer;
- credentials are isolated by user;
- broker-specific limits and token lifecycles remain manageable;
- the architecture is compatible with multiple broker providers.

**Constraints:**

- credential handling must preserve encryption/protection and ownership boundaries;
- new broker integrations must preserve the gateway/adapter architecture;
- shared platform broker keys must not be reintroduced for convenience;
- operational flows that require customer-specific broker authorization must remain explicitly user-bound.

### Evidence

- `options-dashboard-project/docs/PHASE_10_2B_CONNECTION_ARCHITECTURE.md`
- `options-dashboard-project/backend/app/identity.py`
- `options-dashboard-project/backend/app/routers/auth.py`
- `options-dashboard-project/backend/app/brokers/`

---

## ADR-003 — Provider-Specific Broker Adapters Behind a Common Boundary

**Status:** Active  
**Date:** 2026-08-28  
**Category:** Broker / Architecture

### Context

Broker APIs differ in:

- authorization flows;
- credential formats;
- token lifecycles;
- request headers;
- available capabilities;
- error models.

A shared domain boundary is still valuable, but provider-specific behavior should not leak throughout the application.

### Decision

Broker integrations use the established abstraction layers:

```text
Application
    ↓
Broker Gateway
    ↓
Broker Registry
    ↓
Provider Adapter
    ↓
Broker API
```

Provider-specific authentication and transport behavior belongs inside the provider adapter/domain boundary.

The application must not spread provider-specific conditionals through unrelated business logic.

### Consequences

**Positive:**

- new brokers can be added without rewriting unrelated application logic;
- broker-specific protocol details remain localized;
- tests can target domain contracts and provider behavior separately.

**Constraints:**

- new provider features must enter through the broker boundary;
- business services should consume broker capabilities rather than provider implementation details;
- provider-specific exceptions must not become generic application assumptions.

### Evidence

- `options-dashboard-project/backend/app/brokers/gateway.py`
- `options-dashboard-project/backend/app/brokers/registry.py`
- `options-dashboard-project/backend/app/brokers/domain/`
- `options-dashboard-project/backend/app/brokers/adapters/upstox/`

---

## ADR-004 — Backend-Authoritative Paper Execution

**Status:** Active  
**Date:** 2026-08-28  
**Category:** Trading / Domain Architecture / Correctness

### Context

Paper trading contains state that must remain internally consistent:

- orders;
- fills;
- positions;
- cash;
- realized P&L;
- executions;
- journal records.

Allowing the browser to decide authoritative fills or state creates stale-data, retry, concurrency, and reconciliation risks.

### Decision

The backend is the single authoritative execution engine for paper trading.

The frontend may request execution, provide user intent, render previews, and perform presentation-level calculations, but authoritative execution state is determined and persisted by the backend.

The current domain is implemented around:

- `StrategyExecution`;
- `PaperOrder`;
- `Position`;
- `PaperTransaction`;
- related exposure and journal linkage.

### Consequences

- server-side validation is mandatory;
- authoritative fill prices come from the backend execution path;
- all entry/exit paths must preserve transaction consistency;
- UI shortcuts must not create parallel execution sources of truth.

### Evidence

- `options-dashboard-project/backend/app/models.py`
- `options-dashboard-project/backend/app/services/paper_execution.py`
- `options-dashboard-project/backend/app/services/execution_intent.py`
- `options-dashboard-project/docs/COMPREHENSIVE_ARCHITECTURE_AUDIT.md`

---

## ADR-005 — Execution-Time Market Gate

**Status:** Active  
**Date:** 2026-08-28  
**Category:** Trading / Safety / Domain Rules

### Context

The UI may display a market as open while the market state changes or cannot be verified by the time an execution request reaches the backend.

A check performed only in the browser is therefore insufficient.

### Decision

Every paper execution path must perform the backend market-status check at the execution boundary.

A market that is:

- closed;
- halted;
- suspended; or
- otherwise unverifiable

must not be treated as open for execution.

### Consequences

- the gate belongs server-side;
- entry and exit operations must use the same principle;
- future automation must not bypass the centralized execution gate;
- the frontend's market-status display remains informational rather than authoritative.

### Evidence

- `options-dashboard-project/backend/app/routers/paper.py`
- `options-dashboard-project/backend/app/services/market_status.py`
- `options-dashboard-project/frontend/lib/marketStatus.js`

---

## ADR-006 — Idempotent User-Facing Execution Operations

**Status:** Active  
**Date:** 2026-08-28  
**Category:** Trading / Reliability / Concurrency

### Context

Browsers and networks can retry requests because of double clicks, timeouts, reconnects, or ambiguous responses.

A retry of one logical execution must not create duplicate trades or duplicate financial state.

### Decision

`client_order_id` is the idempotency key at the paper-execution boundary.

The implementation must ensure that a repeated logical request returns/reuses the existing execution outcome rather than creating a second financial effect.

The same discipline applies to exits and other state-changing execution operations where the existing contract requires it.

### Consequences

- idempotency must be enforced server-side;
- uniqueness constraints are part of correctness;
- client-generated identifiers must be treated as request identity, not as proof of authorization;
- retries must remain user-scoped.

### Evidence

- `options-dashboard-project/backend/app/models.py`
- `options-dashboard-project/backend/app/services/paper_execution.py`
- `options-dashboard-project/backend/app/routers/paper.py`
- `options-dashboard-project/backend/app/schemas.py`
- `options-dashboard-project/frontend/lib/portfolio.js`

---

## ADR-007 — Alembic as the Authoritative Schema Mechanism

**Status:** Active  
**Date:** 2026-08-27 and subsequent hardening phases  
**Category:** Database / Persistence

### Context

Earlier iterations used runtime schema creation and additive column checks. That approach does not provide reliable versioned schema evolution.

The project introduced Alembic and subsequently removed transitional runtime DDL from production startup.

### Decision

Alembic is the sole authoritative mechanism for production schema evolution.

Database schema changes must be represented as versioned migrations.

ORM model changes alone are insufficient.

Production code must not reintroduce:

- `Base.metadata.create_all()` as schema authority;
- request-path DDL;
- ad-hoc runtime column creation;
- replacement migration logic hidden inside business services.

### Consequences

- every schema change requires a migration;
- migration tests are part of the database change contract;
- existing production data must be considered when changing schema;
- startup may run versioned migrations, but the migration history remains the authority.

### Evidence

- `options-dashboard-project/backend/app/db.py`
- `options-dashboard-project/backend/alembic/`
- `options-dashboard-project/backend/tests/test_alembic_migrations.py`
- `options-dashboard-project/docs/PHASE_10_1A_DATABASE_MIGRATIONS.md`
- `options-dashboard-project/docs/PROJECT_STATUS.md`

---

## ADR-008 — GEX Methodology is a Controlled Quant Contract

**Status:** Active  
**Date:** 2026-08 / Phase 7 series  
**Category:** Quant / Analytics

### Context

GEX is not merely a UI calculation. It is a methodology with persisted values, downstream analytics, tests, quality checks, and research dependencies.

Changing a formula silently would make historical and current analytics incomparable.

### Decision

The current raw GEX convention is:

```
raw_gex = gamma × open_interest × spot² × 0.01
```

The repository convention does not apply a lot-size multiplier to this raw-GEX calculation.

Signed GEX follows the repository's established call/put sign convention.

### Consequences

A methodology change requires coordinated treatment of:

- production calculations;
- historical calculations;
- persisted GEX data;
- quality checks;
- tests;
- downstream analytics;
- documentation;
- research comparisons.

The formula must not be casually altered during an unrelated refactor.

### Evidence

- `options-dashboard-project/backend/app/models.py`
- `options-dashboard-project/backend/app/services/historical_gex.py`
- `options-dashboard-project/backend/tests/test_historical_gex.py`
- `options-dashboard-project/docs/GEX_PHASE_7_4_DESIGN.md`
- `options-dashboard-project/docs/GEX_DATA_QUALITY_CONTRACT.md`

---

## ADR-009 — Historical Data Collection is Controlled and Disabled by Default

**Status:** Active  
**Date:** 2026-08 / Phase 7 history work  
**Category:** Data / Operations / Cost

### Context

Historical IV, GEX, candles, backfills, and periodic capture can materially increase:

- storage;
- upstream API usage;
- processing time;
- operational complexity;
- maintenance burden.

The repository already exposes explicit feature flags for historical collection behavior.

### Decision

Historical collection features remain opt-in and operationally bounded.

Current defaults include:

- `IV_HISTORY_ENABLED=false`;
- `GEX_HISTORY_ENABLED=false`;
- `GEX_CAPTURE_ENABLED=false`;
- `CANDLE_BACKFILL_ENABLED=false`.

A collector must not become globally active merely because its implementation exists.

### Consequences

Enabling collection requires deliberate consideration of:

- retention;
- volume;
- source limits;
- data ownership;
- provenance;
- operational scheduling;
- cleanup;
- cost.

### Evidence

- `options-dashboard-project/backend/app/config.py`
- historical-data services and operational documentation under `options-dashboard-project/docs/`.

---

## ADR-010 — Public and Authenticated Applications Remain Separate Concerns

**Status:** Active  
**Date:** 2026-09  
**Category:** Frontend / Deployment / Security Boundary

### Context

StrikeNova has a public marketing/site experience and a separate authenticated application experience.

The current repository and deployment history preserve that boundary rather than treating the public website as the authenticated product shell.

### Decision

The public site and authenticated application remain intentionally separate application/deployment concerns.

Changes may share design-system primitives where appropriate, but a public-site change must not implicitly rewrite authenticated routing, authentication boundaries, or backend business logic.

### Consequences

- public-site work should preserve the authenticated application boundary;
- cross-origin authentication handoff must be treated as a deliberate contract;
- deployment verification must distinguish the public Vercel project from the authenticated application;
- public UX work must not silently modify authenticated product behavior.

### Evidence

- `options-dashboard-project/frontend/app/(public)/`
- `options-dashboard-project/frontend/app/(app)/`
- `options-dashboard-project/docs/PROJECT_STATUS_CURRENT.md`
- public-site and authentication handoff acceptance records under `options-dashboard-project/docs/superpowers/`.

---

## ADR-011 — GitHub is Implementation Authority; Durable Knowledge is Separate

**Status:** Active  
**Date:** 2026-09  
**Category:** Governance / AI Workflow

### Context

StrikeNova uses multiple knowledge surfaces:

- GitHub for implementation/project state;
- long-lived knowledge and reasoning outside implementation state;
- historical engineering records under `docs/`.

Without an explicit boundary, AI agents can confuse a historical plan, a copied prompt, an old audit, or a current implementation state.

### Decision

GitHub is the implementation and project authority.

Durable reasoning, research context, and long-lived decision knowledge remain outside the executable implementation state.

Within GitHub:

- `PROJECT-CONTROL.md` governs execution workflow;
- `AI.md` is the entry map for agent-accessible project knowledge;
- `AGENTS.md` governs agent operating rules;
- `CONTEXT.md` describes current structure;
- `INVARIANTS.md` protects non-negotiable properties;
- `DECISIONS.md` records architectural intent.

Historical phase documents remain evidence unless they are explicitly promoted as current authority.

### Consequences

AI agents must inspect the current repository and current control documents before implementation.

Old documents must not be treated as automatically current.

A change to an accepted architectural decision requires an explicit decision transition rather than silent drift.

### Evidence

- `PROJECT-CONTROL.md`
- `options-dashboard-project/docs/PROJECT_STATUS_CURRENT.md`
- current AI workspace control documents.

---

## ADR-020 — Historical Market Data is Entitlement-Gated, Bounded and Owner-Scoped

**Status:** Active
**Date:** 2026-12 (Issue #211)
**Category:** Data / Licensing / Operations

### Context

Issue #211 investigated why historical option candles, historical Greeks and
historical GEX were empty. Two code defects were found (the expired-candle
request used the expiry as both range ends; the adaptive `GlobalRateLimiter`
had been reduced to a stub missing methods the orchestrator calls). In
addition, expired Upstox candles require an Upstox Plus entitlement
(`UDAPI1149`), and Upstox data is private-use only — it cannot be displayed
to other StrikeNova users. The inspected `gex_snapshots` table held 52
discrete uploaded captures, not reconstructed history.

### Decision

1. Historical candle acquisition uses a bounded, contiguous range plan
   (`candle_range.build_contract_candle_plan`): start no earlier than
   `expiry − CANDLE_CONTRACT_LOOKBACK_DAYS` (default 90), end at expiry, and
   split into provider-sized chunks (28d minute, 84d hourly, 365d daily).
2. Entitlement failures are classified distinctly (`UpstoxEntitlementError`,
   `UDAPI1149`) and fail closed: no retry, run status `BLOCKED`, checkpoint
   `ENTITLEMENT_REQUIRED`, no partial writes.
3. The founder's broker data is private personal data. It may only back a
   single-owner (founder) dataset and must never be shown to other users.
   Any shared multi-user historical dataset requires a licensed,
   exchange-authorised vendor agreement with founder approval.
4. Captured GEX snapshots (`gex_snapshots`, owner-scoped) are displayed as
   discrete captures and are never merged into `historical_gex`, live GEX,
   or a continuous time series.
5. Historical collection stays opt-in and disabled by default (ADR-009);
   no backfill runs on server startup.

### Consequences

- When the source is unavailable or unentitled, the product reports
  `BLOCKED` / empty states honestly instead of fabricating data.
- Founder decisions remain for: Upstox Plus subscription, licensed vendor
  selection, and verifying the Neon target of Render staging.
- Range window limits and lookback are configurable and must be revisited
  if provider limits change.

### Evidence

- `options-dashboard-project/docs/ISSUE_211_HISTORICAL_DATA_SOURCE_DECISION.md`
- `options-dashboard-project/docs/ISSUE_211_HISTORICAL_INGESTION_RUNBOOK.md`
- `options-dashboard-project/backend/app/services/candle_range.py`
- `options-dashboard-project/backend/app/services/backfill_orchestrator.py`
- `options-dashboard-project/backend/app/services/upstox_client.py`
- `options-dashboard-project/backend/app/services/rate_limiter.py`
- `options-dashboard-project/backend/tests/test_issue211_historical_range_and_entitlement.py`

---

## ADR-021 — P0 Account Security Remediation

**Status:** Active
**Date:** 2026-12
**Category:** Security / Identity / Sessions

### Context

A read-only account security audit found pre-hijacking and silent-linking weaknesses in registration/Google auth (F-01), missing anti-automation controls on auth endpoints (F-02), in-memory/platform-marker session paths that bypassed DB revocation and ownership (F-03), `/auth/status`/`/auth/me`/`/auth/logout` depending on the token cache (F-04), and a missing `backfill_benchmark` module plus stale tests/CI gaps (F-16).

### Decision

1. Email/password accounts remain `pending` until email verification; verification/claim tokens are hashed, single-use, expiring, atomically consumed, and reissuing revokes prior tokens. Register/resend/claim return generic non-enumerating responses (this supersedes the generic `409` registration response described in earlier `SECURITY.md` §12.1).
2. Legacy unverified password accounts and historical Google links are untrusted and must use the owner-claim flow with a new password; claiming verifies the account, revokes sessions, and clears untrusted legacy Google links. Legacy accounts are never backfilled as verified.
3. Google sign-in requires strict claims (`email_verified === true`, `sub`, `iss`, `aud`, `exp`, `nonce` state binding). Existing accounts are not silently linked; authenticated `POST /auth/google/link` handles linking for verified matching emails.
4. Auth entry points use a process-local progressive rate limiter with source-scoped keyed HMAC account identifiers (endpoint + account + client IP), trusted-proxy-aware IP resolution, `429` + `Retry-After`, and fail-closed `503` on limiter failure. Pre-auth IP throttling is retained; successful auth clears that source's account failure state; idle pruning and a tracked-key cap bound memory. Account buckets are source-scoped specifically to prevent third-party email-only lockout DoS.
5. Platform identity stays separate from broker tokens. DB-backed `UserSession` + active `User` + owned/connected `BrokerConnection` + unexpired broker token checks govern `/chains/*` (REST/WS), `/gex/live`, `/candles/*`, and `/auth/status|me|logout`; platform markers are rejected as broker tokens. WebSocket sessions revalidate every `WS_AUTH_REVALIDATE_SECONDS` (5 s) and before polling fetches.
6. Email delivery goes through `services/email_delivery.py` with an explicit `EmailDeliveryResult` contract; exceptions, missing results, and rejected results are failures. The default sender is a no-op that reports `not_configured` and is never treated as success. Failed delivery revokes the issued token (and deletes a just-created pending account on registration); readiness reports only non-sensitive configuration/status. Configuring a real provider remains a deployment follow-up. No new infrastructure (Redis/CAPTCHA) is introduced.

### Consequences

- Unverified or legacy accounts cannot sign in until ownership is verified; verification emails require a configured sender in real deployments. Unconfigured or failing delivery never leaves a usable token behind.
- Rate limiting is not durable across restarts and not shared across workers; a shared store is a future operational decision. Source scoping prevents third-party email-only lockout at the cost of not globally throttling distributed attempts against one account (per-IP throttling still applies).

### CI correction

The CI workflow lives at repository-root `.github/workflows/ci.yml` (the earlier nested `options-dashboard-project/.github/workflows/ci.yml` was not discovered by GitHub Actions). It retains the backend GEX/candle jobs and frontend Vitest/Next build, adds account security/auth/identity/session/OAuth/ownership/migration/CORS tests, uses hash-locked `requirements-dev.txt`, and pins actions consistently.
- Existing tests that fabricated broker tokens without an owned `BrokerConnection` were updated to match the ownership invariant.
- Migration `c4d5e6f7a8b9` adds `email_verification_tokens` and Google-link provenance columns; no shared/production database was migrated as part of this change.

### Evidence

- `options-dashboard-project/backend/app/identity.py`
- `options-dashboard-project/backend/app/routers/auth.py`
- `options-dashboard-project/backend/app/services/rate_limiter.py`
- `options-dashboard-project/backend/app/services/email_delivery.py`
- `options-dashboard-project/backend/app/services/token_store.py`
- `options-dashboard-project/backend/app/routers/chains.py`, `live_gex.py`, `candles.py`, `deps.py`
- `options-dashboard-project/backend/alembic/versions/c4d5e6f7a8b9_add_email_verification_and_google_link_provenance.py`
- `options-dashboard-project/backend/tests/test_auth_security_p0.py`

---

## ADR-022 - Account Security Hardening (F-05..F-15)

**Status:** Active
**Date:** 2026-12
**Category:** Security / Identity / Sessions / Browser boundary

### Context

The P0 remediation (ADR-021) closed pre-hijacking, rate limiting, and DB-backed session/token validity gaps. The subsequent hardening audit (F-05..F-15) identified remaining account-security weaknesses: browser JavaScript-readable session transport (localStorage/header/URL fragment), no CSRF protection, weak password policy and legacy hashing, no password reset/change flow, no MFA, no session inventory/revocation UI/API, and missing browser security headers.

### Decision

1. **Cookie-only browser session transport (F-05).** Browser sessions are carried only in an `HttpOnly`, `Secure`, `SameSite=None` cookie. Session identifiers are never returned in response bodies, stored in browser storage, placed in URLs, or sent as WebSocket subprotocols. The legacy `X-Session-Id` header remains behind `SESSION_HEADER_TRANSPORT_ENABLED=false` for non-browser legacy clients.
2. **Session-bound CSRF tokens (F-09).** Cookie-authenticated unsafe requests require an `X-CSRF-Token` header derived by HMAC from the session identifier and verified in constant time. Pre-auth endpoints are exempt. `GET /auth/csrf` exposes the token for the current session. The frontend keeps it only in memory and retries once after a CSRF rejection.
3. **OAuth browser-state binding.** Broker and Google OAuth initiation set a short-lived `HttpOnly` browser-binding cookie (`REQUIRE_BROWSER_STATE_BINDING=true`) that the callback validates, binding the flow to the initiating browser. The Google binding value is independent from the Google JWT nonce sent through the redirect URL and is embedded in the signed state.
4. **Password hashing and policy (F-06 partial).** Passwords are 12–128 characters, reject the account email local part (4+ chars), common denylist entries, and <4 distinct characters; new hashes use scrypt (`N=16384, r=8, p=1`) with a 16-byte random salt in a self-describing format. Legacy PBKDF2-HMAC-SHA256 hashes remain verifiable and are rehashed on successful sign-in.
5. **Password reset and change.** `forgot-password` returns a generic non-enumerating response and issues a hashed single-use 30-minute reset token only for eligible accounts; failed delivery revokes the token. `reset-password` consumes the token, applies the policy, and revokes all sessions. `change-password` requires the current password and revokes other sessions while keeping the current one. New endpoints are rate-limited.
6. **MFA (F-07).** TOTP (RFC 6238) + single-use recovery codes with encrypted TOTP secrets and hashed recovery codes; MFA-enabled logins return a short-lived single-use challenge token, and `POST /auth/mfa/verify` issues the session only after a valid TOTP or recovery code. Passkeys/WebAuthn are **not implemented** in this baseline and are deferred to a separately approved change (no new dependency is introduced).
7. **Session inventory (F-12/F-13).** `GET /auth/sessions` lists only the caller's sessions with sanitized metadata (hashed IP, truncated user-agent, timestamps) and marks the current session; `DELETE /auth/sessions/{id}` revokes one owned session; `POST /auth/logout-all` revokes all.
8. **Security headers (F-15).** The Next.js app emits `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`, `Permissions-Policy`, a Content-Security-Policy derived from `NEXT_PUBLIC_API_URL`, and HSTS only in production. The backend adds matching headers to API responses.
9. **Migration.** `d5e6f7a8b9c0` (down from `c4d5e6f7a8b9`) adds `users.mfa_enabled`, `mfa_secret_encrypted`, `mfa_recovery_codes_hashed`, `password_changed_at`, and `user_sessions.user_agent`, `ip_hash`, `last_seen_at`. No shared/production/live database was migrated.

### Consequences

- Third-party cookie blocking affects `SameSite=None` cross-site deployments; the frontend-backend deployment must be same-site or accept that operational constraint. This is documented as an operational limitation, not solved in code.
- CSRF middleware applies to cookie transport; the legacy header transport (disabled by default) is not a browser CSRF vector.
- Rate limiting and MFA challenge state remain process-local in memory (as ADR-021).
- Email reset MFA portal enrollment UI is provided at the API level; full account-settings UI for MFA enrollment and session management is a frontend follow-up beyond the auth modals.
- Passkeys/WebAuthn remain unimplemented.

### Evidence

- `options-dashboard-project/backend/app/services/account_security.py`
- `options-dashboard-project/backend/app/identity.py`
- `options-dashboard-project/backend/app/routers/auth.py`
- `options-dashboard-project/backend/app/main.py`
- `options-dashboard-project/backend/app/config.py`
- `options-dashboard-project/backend/alembic/versions/d5e6f7a8b9c0_add_account_security_hardening_columns.py`
- `options-dashboard-project/backend/tests/test_account_security_hardening.py`
- `options-dashboard-project/frontend/lib/session.js`, `lib/api.js`, `lib/useAuth.js`
- `options-dashboard-project/frontend/components/public/AuthModal.js`, `next.config.js`

---

## 3. Historical decision material

The repository contains many phase-specific specifications, audits, and plans.

These documents are valuable evidence but have a different role from this registry.

Examples include:

- `docs/PHASE_10_1A_DATABASE_MIGRATIONS.md`;
- `docs/PHASE_10_2B_CONNECTION_ARCHITECTURE.md`;
- `docs/GEX_PHASE_7_4_DESIGN.md`;
- `docs/GEX_DATA_QUALITY_CONTRACT.md`;
- `docs/COMPREHENSIVE_ARCHITECTURE_AUDIT.md`;
- `docs/superpowers/specs/*`;
- `docs/superpowers/plans/*`;
- `docs/superpowers/audits/*`.

When an older document conflicts with this registry, do not assume the older document is current.

Instead:

1. inspect the current implementation;
2. inspect the relevant active decision;
3. determine whether a newer decision already superseded the historical material;
4. create a new decision if the architecture has intentionally changed.

---

## 4. Decision-change protocol

An architectural decision should be changed only when the change is explicit enough to preserve the project's reasoning history.

### Required sequence

```text
Problem / new evidence
        ↓
Impact analysis
        ↓
Proposed decision
        ↓
Founder / authorized architecture approval
        ↓
New ADR entry
        ↓
Supersede affected ADR(s)
        ↓
Implementation issue
        ↓
Implementation + verification
```

### Do not do this

- silently change a frozen architectural boundary;
- edit a historical ADR to hide the old decision;
- implement a conflicting design and document it afterwards;
- treat passing tests as approval for an architectural change;
- broaden scope because the new architecture seems cleaner.

---

## 5. When an ADR is required

Create or update a decision record when a change materially affects:

- platform identity;
- user/tenant ownership;
- broker credential architecture;
- authentication/session binding;
- execution authority;
- order/exposure state semantics;
- idempotency;
- transaction/concurrency boundaries;
- database migration authority;
- GEX methodology;
- historical data collection policy;
- public/authenticated application boundaries;
- deployment authority;
- another invariant protected by `INVARIANTS.md`.

Routine bug fixes, styling changes, test additions, and implementation refactors do not automatically require a new ADR unless they alter one of these durable architectural choices.

---

## 6. Decision quality standard

A good decision record answers:

**Why is this the architecture?**

It should make it possible for a future engineer or AI agent to understand:

- what problem existed;
- what was chosen;
- what alternatives were intentionally not chosen when material;
- which constraints drove the decision;
- what consequences must be preserved;
- what evidence supports the decision;
- what would justify revisiting it.

The goal is not to record every technical choice. The goal is to prevent architectural drift by preserving the decisions that future implementations must continue to respect.
