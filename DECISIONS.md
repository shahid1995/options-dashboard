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
| ADR-017 | PostgreSQL migration-lease protocol, versioned bootstrap/barrier and guarded operator migration path (see `docs/ADR-017-018-POSTGRES-LEASE-DESIGN.md`) | Approved |
| ADR-018 | Dedicated migration identity and zero runtime privilege on migration infrastructure (see `docs/ADR-017-018-POSTGRES-LEASE-DESIGN.md`) | Approved |
| ADR-019 | Clean-slate Neon PostgreSQL target; CockroachDB retired (`docs/ADR-019-NEON-CLEAN-SLATE.md`) | Active |
| ADR-021 | Staging-first develop-to-main release workflow and SHA policy | Active |
| ADR-022 | Dashboard analytics derive from the canonical chain and canonical GEX; workbook top scenario matrix is gated on an approved contract | Active |
| ADR-023 | Top scenario matrix contract: two aligned 3-minute rows, six India VIX/CE/PE scenario-count columns, on-demand owner-token Upstox history, no persistence | Active |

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

## ADR-021 — Staging-First Develop-to-Main Release Workflow and SHA Policy

**Status:** Active  
**Date:** 2026-12-25  
**Category:** Release / Deployment / Governance

### Context

The two Vercel projects are linked to the same GitHub repository. Both initially built from `main`, so the dedicated staging website did not independently test changes before the primary website received them. The repository also has a substantial open-PR backlog and a temporary one-shot staging database migration workflow that assumes `main` remains the default branch.

### Decision

1. Use `develop` as the normal integration branch. Feature and fix branches should be created from `develop` and reviewed through pull requests targeting `develop`.
2. Use the dedicated `strikenova-frontend-staging` Vercel project as the staging channel, with its Production Branch configured to `develop` only after its API endpoint, OAuth registration, and access protections have been verified.
3. Keep the primary `options-dashboard` Vercel project on `main`.
4. Keep `main` as GitHub's default branch during the initial rollout. Reconsider the default only after the temporary staging-lease workflow and all automations that assume the current default branch have been audited and safely retired.
5. Promote the staging-tested commit through a separate `develop` → `main` release pull request. Record the full staging-tested commit SHA (`T`) and its staging verification evidence in the release PR. Freeze `develop` and avoid direct pushes to `main` during acceptance; if either head changes, repeat staging verification before release consideration.
6. The founder explicitly accepts the release pull request and separately authorizes the production deployment. Emergency fixes may bypass the staging sequence only as explicit founder-approved exceptions and must be brought back into `develop`.
7. Do not mass-retarget existing open pull requests. Triage each one individually, preserving dependency chains and explicit do-not-merge/do-not-deploy instructions.
8. Configure GitHub required checks only after the real workflows have run successfully and their exact check names have been observed. Do not impose a second-person approval requirement while the founder is the sole maintainer.
9. This release workflow does not authorize changes to Render, Neon, database state, broker/provider configuration, or production cutover.
10. Standard GitHub pull-request merge methods (merge commit, squash and merge, rebase and merge) create new commit SHAs on `main`; none places `T` itself at the head of `main`. The default promotion method is a normal GitHub pull-request merge (merge commit recommended) that preserves the review and acceptance gates. After merge, record the deployed `main` commit SHA (`D`) and the Vercel production deployment identifier, verify that Vercel built `D`, and verify source-tree equivalence between `T` and `D` with `git diff --exit-code T D`. Source-tree equivalence is not commit-SHA identity; if the diff is non-empty, stop, repeat staging verification and do not treat the release as accepted.
11. Exact-SHA promotion (`main` head equals `T`) is an exception requiring explicit founder authorization. It is only possible by fast-forwarding `main` to `T` when `main` is an ancestor of `T` and both branches are frozen; GitHub's pull-request merge button does not provide fast-forward merging, so it requires a direct fast-forward push/update to `main` (subject to branch-protection bypass rules) and may cause GitHub to mark the release PR merged indirectly. It is not the default promotion path.

### Consequences

- New normal work must explicitly target `develop` while GitHub's default remains `main`.
- The CI workflow must live in the repository-root `.github/workflows/` directory so GitHub Actions discovers it.
- Branch protection and Vercel Production Branch tracking remain separate rollout tasks and require their own access and safety verification.
- Staging API/OAuth/domain configuration must be verified before changing the staging project's Git branch tracking.
- Standard GitHub release-PR merge methods produce a new commit SHA on `main`; verification evidence must therefore record both the tested SHA and the deployed `main` SHA and confirm source-tree equivalence rather than claiming identical commit SHAs.
- Exact-SHA promotion requires explicit founder authorization, a frozen unchanged `main` that is an ancestor of the candidate, and a fast-forward update outside the standard PR merge button; do not treat it as the default.
- A release is not complete merely because code was merged or a deployment became Ready; the relevant environment and product acceptance evidence must be recorded.

### Evidence

- Issue #216 — staging-first release workflow implementation.
- `PROJECT-CONTROL.md` — canonical branch and release process.
- `TESTING.md` section 23 — tested/deployed SHA recording and source-tree equivalence procedure.
- `CONTEXT.md` — current GitHub Actions location.
- GitHub Docs, "Pull request merges" (https://docs.github.com/en/pull-requests/reference/pull-request-merges).
- Vercel Docs, "Deploying Git Repositories with Vercel" (https://vercel.com/docs/git).

---

## ADR-022 — Dashboard Analytics Derive from the Canonical Chain and Canonical GEX

**Status:** Active  
**Date:** 2026-12-27  
**Category:** Frontend Analytics / Quant Boundaries

### Context

The workbook `Dashboard!A1:AI33` analytics were requested on `/dashboard`.
The workbook contains a summary, per-strike OI/COI/volume/Greeks blocks, a
GEX column using a non-canonical formula, and a top two-row scenario matrix
backed by historical India VIX and CE/PE scenario counts in the `ATM` sheet.
The live chain payload does not contain India VIX history or historical CE/PE
closes, and the workbook's Dashboard matrix headers do not match the
scenario-count formulas behind those cells.

### Decision

1. The `/dashboard` **Dashboard Analytics** view is a read-only client-side
   layer over the existing single `useChainFeed` payload. It adds no new
   endpoint, schema, persistence, or polling loop.
2. Per-strike GEX in the view uses the canonical `strikeGex`/`expiryGex`
   contract (ADR-008 / INV-015). The workbook's AD-column formula is not used.
3. Missing or invalid inputs retain `null`/`—`; they are not zero-filled or
   replaced with workbook snapshot values (INV-017).
4. Greeks are rendered once per side; the workbook's duplicate Greek blocks
   are not replicated.
5. Numeric strength only is shown for ranked blocks; `WTT/WTB/RSt/SSt`
   labels are deferred pending product sign-off.
6. The workbook top scenario matrix is **gated** on a written contract: row
   semantics, six column labels, exact lookup/formula window, data source for
   India VIX and CE/PE history, as-of timestamp, and missing-history behaviour.
   Until approved, it is not derived from `useChainFeed` and no workbook
   snapshot counts are hardcoded.
7. Workbook futures/spread, ASK Diff, unlabelled level columns, Put Gm and
   rolling helper rows remain deferred with no invented values.

### Consequences

- `/dashboard` gains live chain analytics without changing backend or data
  ownership boundaries.
- The gated matrix requires a separate approved backend/data contract before
  implementation.
- Any future workbook-derived fields must document formula, units, sign and
  data source before display.

### Evidence

- `docs/superpowers/plans/2026-12-27-strikenova-dashboard.md`
- `options-dashboard-project/frontend/lib/dashboard/`
- `options-dashboard-project/frontend/components/dashboard/`
- `options-dashboard-project/frontend/app/(app)/dashboard/page.js`

---

## ADR-023 — Top Scenario Matrix Contract (Supersedes ADR-022 Clause 6 Gating)

**Status:** Active  
**Date:** 2026-12-27  
**Category:** Backend Data / Frontend Analytics / Security

### Context

The workbook `Dashboard!G1:P5` top matrix mirrors `ATM!AV4:BA5`. The
workbook lookup is `MATCH($A$5,$A$7:$A$147,0)-1` for row 1 and `MATCH(...)`
for row 2, so row 1 is the previous 3-minute row and row 2 is the latest
row. The six cells are `COUNTIFS` scenario counts over India VIX, summed CE
closes and summed PE closes, with the last two columns being differences.
The Dashboard headers (`Call Gm`, `Call Vega`, `Call Theta`, `Call Delta`,
`Call ATP`, `Call LTP`) do not describe those formulas and are not used.

The workbook rows 7-21 contain copy artifacts that look ahead to row 21;
rows 22+ use the intended window: the last prior-session bar plus all bars
of the evaluated bar's session before it. The workbook's universe is fixed
columns: five CE strikes at ATM and four higher, five PE strikes at ATM and
four lower, with ATM nearest the reference spot. Missing-quote rows in the
workbook can contain zero VIX/spot; this contract excludes invalid rows
rather than treating zeros as market data (INV-017).

The live chain (`useChainFeed`, `gex_snapshots`) has no India VIX or option
close history and cannot back this matrix. Upstox V3 candles are available
on demand from the caller's own broker token; expired-option history is
entitlement-gated (ADR-020) and fails closed.

### Decision

1. **Rows.** Row 1 = `previous` (immediately preceding aligned 3-minute bar).
   Row 2 = `reference` (latest aligned 3-minute bar). Each row carries its
   own explicit as-of timestamp. The pair is the last two aligned bars in
   the fetched timeline. If fewer than two exist, the matrix is unavailable.
2. **Columns (scenario counts, not Greeks/option prices).** For the
   evaluated bar E:
   - `VIX down / CE down` (AV): window bars with `VIX >= E.VIX` and
     `CE > E.CE`.
   - `VIX up / CE up` (AW): window bars with `VIX <= E.VIX` and
     `CE < E.CE`.
   - `VIX down / PE up` (AX): window bars with `PE < E.PE` and
     `VIX >= E.VIX`.
   - `VIX up / PE down` (AY): window bars with `PE > E.PE` and
     `VIX <= E.VIX`.
   - `PE down − CE down` (AZ): `AY − AV`.
   - `CE up − PE up` (BA): `AW − AX`.
   `CE` and `PE` are per-bar sums of the five selected CE closes and five
   selected PE closes. Comparisons use decimal arithmetic to avoid binary
   float tie noise. Equal CE/PE values do not match strict `<`/`>`;
   equal VIX matches both `>=` and `<=` exactly as in `COUNTIFS`.
3. **Window.** For evaluated bar E, the comparison window is the last
   aligned bar of the most recent session before E's IST trading date (if
   any) plus every aligned bar of E's session strictly before E. Bars
   earlier in the prior session are excluded, as are E and later bars. An
   empty window makes the matrix unavailable (`insufficient_history`).
4. **Universe.** Reference spot is the close of the latest bar with valid
   India VIX and NIFTY spot. ATM is the listed strike nearest that spot
   (tie → lower). CE = ATM plus the next four higher listed strikes; PE =
   ATM plus the next four lower listed strikes. Both sides must be complete
   (5 each) or the matrix is unavailable (`insufficient_strikes`). The
   universe is fixed for both rows.
5. **Aligned bar.** A timestamp is aligned only when India VIX, spot, all
   five CE closes and all five PE closes are present, finite and strictly
   positive. Invalid/missing/zero closes are excluded, never zero-filled,
   interpolated or forward-filled. Historical and intraday candles are
   deduplicated by timestamp (intraday wins), sorted, and never persisted.
6. **Data source and ownership.** Backend `GET
   /chains/{symbol}/scenario-matrix?expiry_date=YYYY-MM-DD` calls Upstox V3
   3-minute candles (`minutes/3`) using the caller's broker token only:
   India VIX `NSE_INDEX|India VIX`, spot `NSE_INDEX|Nifty 50`, and option
   instrument keys resolved from current `/option/contract` filtered to the
   requested expiry. Fetch = historical ending yesterday (7-calendar-day
   lookback) plus today's intraday. Supported symbol initially: `NIFTY` only;
   other symbols return unavailable `unsupported_symbol`. No shared
   collection, no database writes, no snapshots, no caching of user data.
   Per-session rate limit: 6 requests/minute at `/chains/scenario-matrix`.
   Outbound matrix fetches are additionally guarded by a process-local
   per-token, per-category attempt budget that counts retries and stays
   below Upstox's per-user limits (50/sec, 500/min, 2,000/30min). Buckets
   are keyed by a SHA-256 token fingerprint; raw tokens are never logged or
   stored as keys. The budget is bounded in memory and shared across matrix
   services in one backend process only: when the tracker is full it prunes
   expired buckets and otherwise denies new buckets (fail closed) rather
   than evicting live windows. Retry waits suspend the coroutine by default
   instead of blocking the event loop, a zero or absent `Retry-After` uses
   normal backoff, and a server-supplied `Retry-After` is clamped to
   `RetryPolicy.max_delay`.
7. **Payload and failures.** Auth/session failures remain 401/403; unknown
   symbol/expiry format remain 404/422. Otherwise HTTP 200 payload:
   `status = ok | unavailable`, `reason` (`unsupported_symbol`,
   `no_data`, `insufficient_strikes`, `insufficient_history`,
   `entitlement_required`, `upstream_error`, `invalid_data`,
   `upstream_budget_exhausted`), `message`,
   `symbol`, `expiry_date`, `interval`, `as_of`, `universe`, `rows` with
   `key`, `label`, `as_of`, `values` keyed by the six column keys, and
   `columns` metadata. Entitlement failures (`UDAPI1149`) fail closed as
   `entitlement_required`. Local budget exhaustion stops the fetch before
   further HTTP attempts and fails closed as `upstream_budget_exhausted`.
   No half-computed rows are returned.
8. **Frontend boundary.** The matrix is fetched only when Dashboard
   Analytics is active, keyed by symbol+expiry, with explicit manual
   refresh; no polling and no derivation from `useChainFeed`. The
   presentational component renders its own as-of/status and an explicit
   unavailable state; missing cells render `—`, never workbook snapshot
   values. This supersedes ADR-022 clause 6 gating while preserving all
   other ADR-022 decisions.

### Consequences

- Adds one read-only authenticated backend route and service; no schema,
  migration, persistence or frontend dependency.
- Matrix availability depends on the user's Upstox plan/data for the
  requested current expiry; limitations are shown explicitly.
- The outbound request budget is an in-process safety guard; separate
  backend processes do not share windows and no quota state is persisted.
  When its bounded tracker is full, new token/category buckets are denied
  rather than evicting live windows.
- Workbook formulas remain reference evidence, not runtime inputs.

### Evidence

- `docs/superpowers/plans/2026-12-27-scenario-matrix-backend.md`
- `docs/superpowers/plans/2026-12-27-strikenova-dashboard.md`
- `uploads/tick_data1_Nifty-Shahid.xlsm` (`ATM!AV4:BA5`, `AV7:BA68`)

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

---

## ADR-024 — Opening-to-Live Dashboard Greek Block

**Status:** Active  
**Date:** 2027-01-01  
**Category:** Dashboard Analytics / Backend Data / Security

### Context

The workbook `Dashboard!B22:E25` and `S22:V25` compare live Greeks with
morning opening Greeks for the current and next NIFTY expiry. ADR-022 clause 1
limited Dashboard Analytics to one selected chain and no new endpoint. Two
expiries cannot both be derived from that one feed, and the opening side needs
the 09:15 first 3-minute candle open. Upstox exposes no bulk intraday candle
call and the live chain drops option instrument keys.

### Decision

1. This block is the only exception to ADR-022 clause 1. It adds the
   authenticated on-demand route `GET /chains/{symbol}/opening-greeks`, which
   returns per-contract opening inputs, never Call/Put/Diff aggregates.
2. Opening data uses the caller's broker token only. It fetches the exact
   09:15 candle open for NIFTY spot and for required option contracts, computes
   opening Greeks with the existing `calculate_greeks_for_candle` and expiry
   logic, and normalises model annual theta to per-day (`1/365`) and vega per
   1.00 volatility to per point (`0.01`). No lot multiplier is applied.
3. Opening Greeks are explicitly model-derived from candle opens; live Greeks
   remain broker-provided. The UI and payload preserve that provenance. The
   close-based `OptionGreeks` table is not an opening source.
4. No database table, migration, background collector, or persisted snapshot
   is added. Successful opening values are cached only in process memory, keyed
   by authenticated user, trade date and symbol. Missing results are never
   cached as complete and cached data is never shared across users.
5. The backend fetches only the union of the opening-anchored S Vega universe
   and the live-ATM dynamic universe. Requests are bounded by a fixed universe
   limit, bounded concurrency, a dedicated outbound budget whose combination
   with the matrix budget stays under broker limits, and an authenticated
   route rate limit.
6. The block may use at most two additional `useChainFeed` subscriptions for
   the current/next pair. A pair expiry matching the selected feed reuses that
   feed; all additional feeds close when Dashboard Analytics unmounts. The pair
   comes from the opening payload and is not relabelled from a changed expiry
   list.
7. The frontend computes the two expiry blocks and preserves the workbook
   asymmetry: current-expiry Put Delta is absolute live sum minus absolute
   opening sum; next-expiry Put Delta is signed. Diff is Call minus Put.
   Missing inputs make only the affected metric unavailable.
8. Existing Dashboard Analytics, canonical chain GEX, and `OptionGreeks`
   semantics are unchanged. Scheduler/GEX background loops are not extended.

### Consequences

- A user's first view after 09:18 can fan out to many per-instrument intraday
  calls when most of the chain is in range. The cache prevents repeat fetch fan
  out in the same process; multiple backend workers or a restart can repeat it.
- The universe limit or budget can make a large request incomplete. Metrics
  with missing inputs are unavailable, never truncated or zero-filled.
- Cross-worker cache sharing and durable opening snapshots remain out of scope.

### Evidence

- `options-dashboard-project/backend/app/services/opening_greeks.py`
- `options-dashboard-project/backend/app/services/opening_greeks_service.py`
- `options-dashboard-project/frontend/lib/dashboard/greekChange.js`
- `options-dashboard-project/frontend/components/dashboard/GreekChangePanel.js`
