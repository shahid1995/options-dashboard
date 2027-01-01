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

## Current baseline

### 2026-12-28 — Restore PostgreSQL runtime driver

- Restored the previously deployed \`psycopg[binary]==3.3.9\` runtime dependency required by SQLAlchemy's \`postgresql+psycopg\` dialect. The driver loads when the PostgreSQL engine is created; the new regression test does not open a database connection.
- Added hash-locked CI distributions and a focused regression check for the runtime manifest and dialect import. No database URL, schema, migration, credential or live database state is changed.

### 2026-12-27 — Dashboard Analytics view on `/dashboard`

- Added a `Dashboard Analytics` view alongside the existing `Option Chain`
  view, driven by the same single `useChainFeed` payload (no new endpoint,
  schema, persistence, or polling loop).
- Added a summary strip (spot, expiry/freshness, Call/Put OI, PCR, max pain,
  canonical net GEX), per-strike views for OI & Change in OI, Volume, Greeks
  and GEX, and Top 5 Call/Put blocks for OI, Volume and Change in OI with
  totals.
- Missing/invalid values render as `—`; per-strike GEX uses canonical
  `strikeGex`/`expiryGex` (INV-015).
- The workbook's top 2×6 scenario matrix was initially gated on an approved
  label/formula/data-source contract; no India VIX history is present in the
  live feed and no workbook snapshot counts were hardcoded. (Implemented
  separately under ADR-023 — see the Increment B entry below.)
- Recorded ADR-022; no deployment performed.

### 2026-12-27 — Dashboard top scenario matrix (Increment B, ADR-023)

- Added read-only, on-demand backend route `GET
  /chains/{symbol}/scenario-matrix?expiry_date=YYYY-MM-DD` using only the
  caller's broker token, rate-limited to 6 requests/minute per session. It
  fetches Upstox V3 3-minute candles (India VIX, Nifty spot, and option
  contracts resolved to the requested expiry via live `/option/contract`);
  `NIFTY` only initially, other symbols return `unavailable` with
  `unsupported_symbol`. The route requires an active platform session and
  active user before broker access, so suspended accounts are denied. Platform-
  only `email:`/`google:` session identity markers are rejected with 403 before
  matrix rate limiting, service, Upstox, or budget work, without clearing the
  platform session.
- Implements the approved two-row (`previous`, `reference` — last two aligned
  bars) × six-column scenario-count contract: VIX-vs-summed-CE/PE comparisons
  use decimal arithmetic; CE/PE use strict `>`/`<` (equal CE/PE values do not
  match), while VIX uses inclusive `>=`/`<=` (equal VIX values match both
  comparisons). Window = last aligned bar of the prior session plus all prior
  bars of the evaluated session, and a universe of ATM (nearest listed strike)
  plus next four higher CE / four lower PE strikes fixed for both rows.
- Adds no schema, migration, persistence, snapshot store, or shared
  collection. Missing, zero, negative, or non-finite (NaN/Infinity) closes are
  excluded; entitlement failures (`UDAPI1149`) fail closed as
  `entitlement_required`, and unavailable
  responses return an explicit `reason`/`message` with no half-computed rows.
- Added `getScenarioMatrix` API client, a one-shot `useScenarioMatrix` hook
  (fetches only while Dashboard Analytics is active, keyed by symbol+expiry,
  manual refresh only, no polling, never derived from `useChainFeed`), and
  `TopScenarioMatrix` rendered above the Increment A summary strip with
  explicit loading/unavailable/refresh-error states and `—` for missing cells.
- Outbound matrix attempts are guarded by a process-local, bounded
  per-token (SHA-256 fingerprinted) per-category rolling-window budget that
  counts retries and stays below Upstox's per-user request limits; exhaustion
  fails closed as `upstream_budget_exhausted` with no partial rows. A full
  tracker prunes expired buckets and denies new buckets rather than evicting
  live windows, async retry waits default to a non-blocking sleep, a zero or
  absent `Retry-After` uses normal backoff, and the client's own retry wait is
  clamped to `RetryPolicy.max_delay` while the raised rate-limit error retains
  the provider value for callers such as the backfill limiter. Matrix
  auth failures stay scoped to the analytics panel, and failed sibling
  fetches are cancelled and drained without swallowing cancellation.
- Dashboard summary aggregates (Call/Put OI, PCR, max pain) require complete
  per-side OI rather than zero-filling missing legs (ADR-022 clause 3);
  changing symbol clears the previous expiry in the same update, the matrix
  hook keys payloads and loading/error/auth flags to the requested
  symbol/expiry during transition renders, and returning to the chain view
  re-centers the ATM strike.
- Recorded ADR-023, superseding ADR-022 clause 6 gating only. No deployment;
  live Upstox and browser verification were not performed in this change.

### 2027-01-01 — Dashboard opening-to-live Greek block (ADR-024)

**Category:** Product | Architecture | Data

**Change**

- Added authenticated on-demand `GET /chains/{symbol}/opening-greeks` using the
  caller's Upstox token to fetch the exact 09:15 IST first 3-minute candle open
  for NIFTY spot and each required option contract. Opening Greeks are
  reconstructed with the existing StrikeNova model (`calculate_greeks_for_candle`)
  and normalised to theta per calendar day (`1/365`) and vega per 1% IV point
  (`0.01`), with no lot multiplier and no database writes or shared cache.
- Added a Dashboard Analytics block showing Delta, Theta, D Vega and S Vega for
  Call, Put and Diff on the current and next expiry pair returned with opening
  data. Dynamic metrics use live-ATM +/-150 thresholds; S Vega uses
  opening-ATM +/-300 thresholds. Current-expiry Put Delta is absolute live sum
  minus absolute opening sum; next-expiry Put Delta is signed; Diff is Call
  minus Put. Missing inputs make only affected cells unavailable, never zero.
- The block reuses the selected chain feed when its expiry matches the pair and
  opens at most two additional `useChainFeed` subscriptions; the pair is fixed
  from the opening response so rollover cannot relabel rows. The opening fetch
  runs once when the view mounts, with one scheduled retry if the 09:15 candle
  is not ready yet and a manual retry control.

**Why**

The workbook `Dashboard!B22:E25` and `S22:V25` compare live Greeks with 09:15
opening Greeks for two expiries; ADR-022's single-feed limit could not provide
two expiries or the opening baseline.

**Impact**

Adds one route, a dedicated outbound budget and route rate limit, process-local
per-user opening cache, a pure frontend Greek-change model, and a presentational
panel. No migration, collector, persisted snapshot, GEX change or existing chain
Greek change. Restart or multiple workers can repeat broker fetches.

**Verification**

Backend focused tests (opening helper/service plus chains router) and frontend
Vitest suite plus `next build` run locally; no live Upstox or browser
verification was performed.

**Related decision/invariant**

ADR-024 (supersedes ADR-022 clause 1 for this block only); ADR-002, ADR-016,
ADR-017, ADR-018, ADR-019 and INV-004 preserved.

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