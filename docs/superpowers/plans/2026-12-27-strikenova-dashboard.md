# StrikeNova Dashboard — Workbook Analytics Implementation Plan

> **Date:** 2026-12-27
> **Status:** Draft for approval. Plan only; no application code has been changed.
> **Source:** `uploads/tick_data1_Nifty-Shahid.xlsm` → `Dashboard!A1:AI33`, the top scenario matrix (`Dashboard!G1:J2` and `Dashboard!O1:P2`), and its `ATM` helper sheet.
> **Target:** StrikeNova `/dashboard` in `options-dashboard-project/frontend`.

---

## 1. Goal and success criteria

Port the analytical view from the workbook Dashboard into StrikeNova as a **live, read-only analytics layer** on `/dashboard`, using the existing canonical option-chain feed plus a separately contracted data source for the workbook's top scenario matrix.

Success means a signed-in user can:

- See the **top scenario matrix** (`G1:J2` + `O1:P2` equivalent): two rows × six columns, rendered at the top of the analytics view with correct labels, values, and unavailable states.
- See a summary strip with spot, expiry, data freshness, Call/Put OI, PCR, max pain, and GEX where available.
- Switch between per-strike views: **OI & Change in OI**, **Volume**, **Greeks**, and **GEX**.
- See **Top 5** Call and Put blocks ranked by OI, Volume, and Change in OI, with totals.
- See per-strike GEX using StrikeNova's canonical GEX contract.
- See `—` for missing or invalid values; no zero-filling, no invented rows, no fabricated timestamps.
- Keep the existing Option Chain table, watchlist, price alerts, expiry selector, and GEX profile working unchanged.

The work is split into two increments because the top matrix cannot be derived from the current live chain payload:

- **Increment A — live chain analytics:** summary strip + OI/COI and Volume tabs + ranked Top 5 blocks. First usable milestone.
- **Increment B — top scenario matrix (required, priority):** needs a confirmed formula/label contract and historical input data (or a backend-computed values source) before frontend work can complete it.

---

## 2. Scope split

### 2.1 In scope for Increment A

- A `Dashboard Analytics` view on `/dashboard`; the existing chain experience remains the default.
- Pure client-side analytics derived from the existing chain payload.
- Summary strip.
- Per-strike analytics table with four views.
- Ranked Top 5 blocks for OI, Volume, and Change in OI, Call and Put, with subtotals.
- Per-strike GEX using `lib/calculations/gex.js`.
- Single Greek representation (no workbook duplication).
- Freshness/expiry identity and explicit unavailable states.
- Focused unit/component tests, full frontend test suite, production build, and browser verification where credentials/session permit.

### 2.2 Required Increment B — top scenario matrix

The workbook has a two-row matrix split across two Dashboard ranges:

| Range | Shape | Workbook source | Cached snapshot values |
|---|---|---|---|
| `Dashboard!G1:J2` | 2 rows × 4 columns | `ATM!AV4:AY4` (row 1), `ATM!AV5:AY5` (row 2) | row 1: `13, 1, 12, 1`; row 2: `15, 1, 13, 0` |
| `Dashboard!O1:P2` | 2 rows × 2 columns | `ATM!AZ4:BA4` (row 1), `ATM!AZ5:BA5` (row 2) | row 1: `-12, -11`; row 2: `-15, -12` |

Together they are a **2-row × 6-column matrix**, not six unrelated cells:

- `ATM!AV` — “vix down / ce down”
- `ATM!AW` — “vix up / ce up”
- `ATM!AX` — “vix down / pe up”
- `ATM!AY` — “Vix up / PE down”
- `ATM!AZ` — `AY − AV`
- `ATM!BA` — `AW − AX`

Key findings from the workbook:

1. **Rows are adjacent lookup rows, not automatically “previous day” and “today.”** `ATM!AV4:BA4` uses `MATCH($A$5, ATM!$A$7:$A$147, 0) − 1`; `ATM!AV5:BA5` uses `MATCH(...)` at the selected `A5` row. The product meaning of row 1 vs row 2 must be confirmed.
2. **The values are scenario counts/differences, not raw Greeks or option prices.** `ATM!AV:AY` are `COUNTIFS` counts over VIX/CE/PE directional history (VIX from `Close_PE`/`India VIX`, CE price from `Close_CE`, PE price from `Close_PE`); `AZ`/`BA` are derived differences. The Dashboard headers in row 3 read `Call Gm`, `Call Vega`, `Call Theta`, `Call Delta`, `Call ATP`, `Call LTP`, while rows 4–24 separately hold per-strike Greek values and ATP/LTP lookups. **This label/formula mismatch must be resolved before display.** Do not present scenario counts as Greeks or option prices.
3. **The current StrikeNova live chain does not contain the matrix inputs.** The canonical payload has current per-strike LTP/OI/volume/Greeks, not India VIX history, historical CE/PE closes, or the scenario-count lookup table. The frontend explicitly treats VIX as unavailable in the current data feed. No VIX ingestion was found in `backend/app`.
4. **The matrix needs a real data contract.** Either (a) add backend storage/ingestion for the required historical inputs and compute the counts server-side, or (b) consume an approved precomputed matrix source. Do not hardcode the workbook snapshot numbers or fabricate the missing series in the browser.

**Required decisions before Increment B coding:**

- Confirm the exact meaning and display labels for the two rows (what row 1 vs row 2 represents to the user).
- Confirm the six column labels: do they remain `Call Gm / Call Vega / Call Theta / Call Delta / Call ATP / Call LTP`, or should they use scenario labels such as `VIX down / CE down`, etc.? The current workbook mapping is inconsistent, so product/workbook-owner sign-off is mandatory.
- Confirm the exact lookup/universe definition (`$A$5`, `A7:A147`, row count/window, sort order) and how it is derived for each symbol and expiry in StrikeNova.
- Confirm the data source and refresh cadence for India VIX and CE/PE price history, and the timestamp/identity shown to the user.
- Define behavior when the selected spot/ATM lookup is missing or history is insufficient: show `—`/unavailable, never a default count.

**Do not ship Increment B without a written formula/contract decision.** If the data source is unavailable, the component may ship only as an explicitly unavailable panel (not with invented values), or the feature remains gated.

### 2.3 Other workbook-only or gated items

| Workbook feature | Gap / conflict | Default treatment |
|---|---|---|
| AD-column GEX (`OI_CE × Γ_CE − OI_PE × Γ_PE`) | Conflicts with **INV-015**: `raw_gex = gamma × OI × spot² × 0.01`, CE positive, PE negative | Use canonical `strikeGex` / `expiryGex`; changing the formula requires an approved decision record and invariant review |
| Futures price and futures–spot spread | Not present in the canonical chain payload | Defer to a separate data-contract issue; render nothing or omit the fields |
| ASK Diff | The workbook's `total_sell_quantity(PE) − total_sell_quantity(CE)` is not in the canonical leg shape | Defer; requires broker/data-contract work |
| Put `Gm` (workbook `AC2` formula) | Formula not confirmed | Defer until workbook owner confirms formula, units, and sign |
| Dev Q / Ext S levels and rolling-average helper rows | Workbook helpers (`VolOI_Dyn` rows 56–64) are undefined in StrikeNova | Defer until formula and units are documented |
| Levels columns L, G, H, K, M, N, O, P, Q | Several columns are unlabeled or not mapped to canonical fields | Implement only after each column's definition is confirmed; do not guess |
| `WTT` / `WTB` / `RSt` / `SSt` labels | Workbook heuristic is identifiable, but label meaning/status is product-defined and could be read as a trading signal | Implement numeric strength only in v1; labels require product sign-off and must be framed as workbook-derived context, not BUY/SELL signals |
| CopyGreek Δ chips and Greek snapshot/change rows | Need prior-snapshot state; not derivable from one chain response | Defer; if approved later, use bounded, user-scoped storage or an API contract, never shared/global state |
| Duplicate Greek blocks (`B:E` and `AF:AI`) | Workbook repeats the same block | Render once; do not replicate the duplication |
| Fixed 21 strikes (25,850 → 24,850, step 50) | Workbook snapshot is hardcoded | Render the fetched expiry's strikes; never hardcode a strike range |

If no decision is received, Increment A ships without the gated items above. No placeholder values or misleading labels are added.

---

## 3. Architecture and technology

### 3.1 Increment A data flow

```
getStatus / expiry selection (existing)
        ↓
useChainFeed(symbol, expiry, enabled)          ← unchanged, single source of live chain
        ↓
data = {
  symbol, expiry_date, underlying_spot_price,
  chain: [{ strike, call: { ltp, oi, chg_oi, volume, iv, delta, theta, gamma, vega, ... },
            put:  { ... } }]
}
        ↓
lib/dashboard/chainModel.js     ← pure normalization + summary + canonical GEX
lib/dashboard/rankings.js       ← pure Top 5 ranking/strength helpers
        ↓
components/dashboard/*          ← presentational components
        ↓
app/(app)/dashboard/page.js     ← tabs + passes existing data into the panel
```

- Do **not** call `useChainFeed` a second time inside the analytics panel.
- Do **not** introduce a new fetch for Increment A.
- Do **not** persist analytics state in Increment A.
- Use existing formatting (`fmtIN`, `fmtChg`, `fmtGex`) and design tokens/components (`C`, `AppPanel`, `SectionTitle`, `MetricCard`) rather than workbook colors.

### 3.2 Increment B matrix data flow (after contract approval)

```
approved historical inputs (India VIX + CE/PE price history)
        ↓
server-side matrix computation OR approved precomputed source
        ↓
read-only matrix payload: { as_of, row_meaning, columns[], rows: [2 × 6 values] }
        ↓
lib/dashboard/scenarioMatrix.js   ← pure display model/formatting, null-safe
        ↓
components/dashboard/TopScenarioMatrix.js
        ↓
DashboardAnalyticsPanel (rendered above summary strip)
```

- The exact endpoint/storage shape is **not invented here**; it requires a separate backend/data-contract decision.
- The browser must not substitute ATM IV, average IV, index IV, or the current live chain for India VIX.
- The matrix panel must display its own `as_of`/freshness and must not imply it is derived from the same snapshot as the live chain unless the contract confirms that.
- If no matrix payload is available, the component shows a compact unavailable state (or is hidden by approved product decision); it never shows hardcoded workbook values.

### 3.3 Stack

- Next.js 14.2.35, React 18.3.1, JavaScript/JSX `.js`.
- Vitest 4.1.10; existing component-test convention is `react-dom/server` `renderToStaticMarkup` with string assertions.
- Recharts 2.12.7 available if a visual GEX profile is added; reuse existing `GexProfileChart` where possible.
- **No new frontend dependency** for Increment A. Backend dependencies for Increment B require separate approval.

---

## 4. File map

| File | Action | Responsibility |
|---|---|---|
| `frontend/lib/dashboard/chainModel.js` | Create | Normalize canonical rows; summary totals; PCR; max pain; per-strike canonical GEX; preserve partial/unavailable statuses |
| `frontend/lib/dashboard/chainModel.test.js` | Create | Independently derived expected values; null/invalid/missing-field cases; GEX sign/unit checks |
| `frontend/lib/dashboard/rankings.js` | Create | Top 5 by OI/Volume/Change in OI, Call/Put, totals, strength helper |
| `frontend/lib/dashboard/rankings.test.js` | Create | Sorting, ties, null handling, empty states, subtotal checks |
| `frontend/lib/dashboard/scenarioMatrix.js` | Create after Increment B contract | Pure mapping/formatting of the approved 2×6 matrix payload; null-safe; no formula invention |
| `frontend/lib/dashboard/scenarioMatrix.test.js` | Create after Increment B contract | Row/column mapping, negative values, null/unavailable, no hardcoded snapshot |
| `frontend/components/dashboard/TopScenarioMatrix.js` | Create after Increment B contract | 2-row × 6-column matrix with approved labels, freshness, and unavailable state |
| `frontend/components/dashboard/TopScenarioMatrix.test.js` | Create after Increment B contract | Static markup for both rows, all six columns, `—` states, accessible labels |
| `frontend/components/dashboard/DashboardAnalyticsPanel.js` | Create | Tab state and composition; session/empty-state-safe |
| `frontend/components/dashboard/DashboardAnalyticsPanel.test.js` | Create | Renders tabs, empty state, passes model sections, renders matrix when supplied |
| `frontend/components/dashboard/DashboardSummaryStrip.js` | Create | Summary metrics and freshness/expiry display |
| `frontend/components/dashboard/DashboardSummaryStrip.test.js` | Create | Value formatting, `—` states, no NaN/undefined text |
| `frontend/components/dashboard/ChainAnalyticsTable.js` | Create | Per-strike OI/COI, Volume, Greeks, GEX views; sticky strike; horizontal scroll on mobile |
| `frontend/components/dashboard/ChainAnalyticsTable.test.js` | Create | All four views, missing values, row order, accessible tab controls |
| `frontend/components/dashboard/RankedBlocks.js` | Create | Top 5 Call/Put block for each metric with totals |
| `frontend/components/dashboard/RankedBlocks.test.js` | Create | Three metric blocks, empty states, totals, no labels by default |
| `frontend/lib/dashboard/levels.js` + `components/dashboard/LevelsPanel.js` + tests | Create only after decisions | Confirmed level columns and unavailable states |
| `frontend/app/(app)/dashboard/page.js` | Edit | Add accessible view switch (`Option Chain` default, `Dashboard Analytics`); pass existing data/lastUpdated/symbol and (when available) matrix payload; preserve watchlist, alerts, existing chain table and chart |
| Backend matrix service/client/route files | Create only after Increment B data-contract decision | Historical input access and/or precomputed matrix source; no guessed route/schema |
| `DECISIONS.md` | Edit after approvals | Include decision entries referenced by the plan; do not change invariants without approval |
| `CHANGELOG.md` | Edit on completion | Material user-visible change |
| `CONTEXT.md` | Edit if the new component boundary is material | Keep the system map accurate |
| `docs/superpowers/plans/2026-12-27-strikenova-dashboard.md` | This file | Implementation plan |

All paths above are under `options-dashboard-project/` unless noted as repository-root control docs.

---

## 5. Contracts and guardrails

1. **INV-015 GEX:** `raw_gex = gamma × OI × spot² × 0.01`; CE `+raw_gex`, PE `−raw_gex`. Per-strike net GEX comes from `strikeGex(row, spot)`. Do not reimplement an alternative formula in a component.
2. **INV-017 no fabrication:** Missing/invalid OI, gamma, spot, volume, change in OI, IV, or Greeks render as `—`. NaN/Infinity are never shown. Partial GEX status is preserved, not coerced to zero. The top matrix's missing/unavailable state is never filled with zeros, sample counts, or workbook snapshot values.
3. **INV-019 identity:** Show the selected `symbol`, `expiry_date`, and the relevant data timestamp/freshness for each block. The top matrix has its own as-of semantics and must not inherit the live chain timestamp unless the approved contract says they share a source. Do not substitute workbook dates.
4. **INV-018 / INV-004 / INV-029:** No user-scoped persistence is added in Increment A. No new localStorage key. No global/shared snapshot store. Increment B's data source/storage requires its own data and security review.
5. **Top matrix labels:** Never label scenario counts as Greeks or option prices unless the owner confirms that mapping. Keep the workbook row/column formula definitions and the display labels in one approved contract.
6. **Scope / architecture:** No backend or schema changes in Increment A. No trading signals. No automatic orders.
7. **Test values:** use independently derived expected values; do not copy workbook numbers as ground truth without checking units and formula.

---

## 6. Tasks

Follow each task in TDD order: write the failing test, run it, implement the smallest coherent code, rerun the focused test, then commit. Keep commits scoped per task.

### Task 0A — Core decision gate (no code)

- Confirm the gated items in §2.3 with the workbook owner/product owner.
- Record at least: canonical GEX retained for v1; futures/spread/ASK Diff deferred; labels deferred; snapshot state deferred.
- If a gated item is approved, attach its exact formula, units, sign convention, and an approved decision record before starting the corresponding conditional task.
- Default if unanswered: proceed with Increment A scope only.

### Task 0B — Top scenario matrix contract (required before Increment B coding)

**Output:** a short written contract in `DECISIONS.md` (or an approved linked design note) covering:

1. Exact user-facing meaning of row 1 and row 2 (`MATCH-1` vs `MATCH` on `ATM!A7:A147`).
2. Exact six column labels and whether the existing `Call Gm/Vega/Theta/Delta/ATP/LTP` headers are retained or corrected to scenario labels. Confirm the workbook label/formula mismatch observed in the source.
3. Exact formulas for all six columns, including the `COUNTIFS` windows, row ordering, `AZ = AY − AV`, `BA = AW − AX`, and how `$A$5`/the lookup row is determined for each symbol and expiry.
4. Data source for India VIX and CE/PE history (or the approved precomputed source), refresh cadence, and as-of timestamp.
5. Missing/short-history behavior and user-visible unavailable message.
6. Backend/API contract and security/ownership review if data is stored or served.

**Do not start Task 10–11 until this contract is approved.** If no source exists, the outcome may be an explicitly unavailable panel pending a separate data-ingestion issue; that is a product decision, not a frontend workaround.

### Task 1 — Pure chain model and canonical GEX

**Files:** `lib/dashboard/chainModel.js`, `lib/dashboard/chainModel.test.js`

1. Write tests for a small fixture chain with:
   - normal Call and Put rows;
   - a row with missing `gamma` or `oi`;
   - a row with null `volume`/`chg_oi`;
   - missing/invalid spot;
   - a missing leg.
2. Assert:
   - `buildDashboardModel({ chain, underlying_spot_price, expiry_date, symbol })` returns normalized rows and summary;
   - OI totals/PCR/max pain reuse `oiTotals`, `putCallRatio`, `maxPainStrike` from `lib/analytics.js` (no duplicate formulas);
   - GEX equals `strikeGex(row, spot)` and preserves availability status;
   - missing values remain `null`, not `0`;
   - no `NaN`/`Infinity` escapes.
3. Run the focused test (red), implement, rerun (green).

**Focus command:**

```powershell
cd options-dashboard-project/frontend
npx vitest run lib/dashboard/chainModel.test.js
```

### Task 2 — Rankings and strength helper

**Files:** `lib/dashboard/rankings.js`, `lib/dashboard/rankings.test.js`

1. Tests for `topBy(rows, metric, side, limit = 5)`:
   - ranks on `oi`, `volume`, or `chg_oi`;
   - excludes null/undefined from the ranking while retaining them in the chain;
   - negative `chg_oi` ranks numerically (e.g. `-10` above `-50`);
   - ties are deterministic (e.g. higher value first, then strike ascending);
   - all-null metric returns an empty ranking and `null` subtotal.
2. Tests for `totalKnown` and `strength(value, topValue)` using independently derived numbers.
3. Do not add label strings (`WTT` etc.) in this task; labels remain gated.
4. Implement and run focused tests.

### Task 3 — Summary strip

**Files:** `components/dashboard/DashboardSummaryStrip.js`, `.test.js`

1. Static-markup tests with `renderToStaticMarkup`:
   - all metrics present;
   - missing values show `—`;
   - long/large values do not emit `NaN` or `undefined`;
   - expiry and freshness are shown without inventing a timestamp.
2. Implement with existing `MetricCard`/tokens, responsive wrapping.
3. Run focused tests.

### Task 4 — Chain analytics table

**Files:** `components/dashboard/ChainAnalyticsTable.js`, `.test.js`

1. Make the view a prop (`"oi" | "volume" | "greeks" | "gex"` or equivalent) so each view is testable without client-side interactions.
2. Tests:
   - OI/COI view shows strike, Call/Put OI and change in OI;
   - Volume view shows Call/Put volume;
   - Greeks view shows IV, Delta, Gamma, Theta, Vega for both sides;
   - GEX view shows per-strike net GEX from the model and preserves partial/unavailable markers;
   - missing values render as `—`;
   - every input row is rendered in the fetched order; tests do not assume 21 strikes.
3. Implement a horizontally scrollable table with sticky strike column for mobile; use existing typography/design tokens.
4. Run focused tests.

### Task 5 — Ranked Top 5 blocks

**Files:** `components/dashboard/RankedBlocks.js`, `.test.js`

1. Tests:
   - renders three blocks: Open Interest, Volume, Change in OI;
   - each block shows Call and Put top 5 rows and a total;
   - fewer than 5 rows and empty rankings render cleanly;
   - no `WTT`/`WTB`/`RSt`/`SSt` labels appear in v1.
2. Implement with accessible headings and compact responsive layout.
3. Run focused tests.

### Task 6 — Single Greek representation

- The Greeks view in Task 4 is the v1 Greek representation. Do not build the workbook's duplicate blocks.
- A separate aggregate/snapshot Greek block is **not** in v1. It may be added only after the workbook range and aggregation formula are confirmed; the snapshot/chips portion remains deferred.

### Task 7 — Conditional levels panel (after Task 0A decisions only)

- Create `lib/dashboard/levels.js`, `components/dashboard/LevelsPanel.js`, and focused tests only for approved columns.
- Each level column needs a written definition, formula, units, and sign convention.
- Render unavailable columns as omitted, not as zero.

### Task 8 — Integrate Increment A into `/dashboard`

**Files:** `app/(app)/dashboard/page.js`, `components/dashboard/DashboardAnalyticsPanel.js`, `.test.js`

1. Build the panel to accept `{ data, lastUpdated, symbol }` and compute the model with `useMemo` from the already-fetched chain; it must not fetch.
2. Add an accessible view switch above the main content:
   - `Option Chain` — existing content, default;
   - `Dashboard Analytics` — new panel.
3. Preserve existing:
   - `MetricCard`s, chain table, watchlist sidebar, watchlist stars, alerts;
   - `GexProfileChart` and `useGexCapture`;
   - session-expired and no-broker-token handling;
   - expiry selection and symbol tabs.
4. When the chain is not loaded or lacks an expiry, show the existing empty/loading behavior; do not show stale analytics for another expiry.
5. Add panel tests for empty data, populated data, and tab switch markup; use existing `vi.mock` patterns where page-level tests are needed.
6. Run focused tests.

### Task 9 — Increment B backend matrix source (separate backend plan)

**Blocked by Task 0B.**

- If the approved contract requires backend computation/ingestion, create a separate backend plan covering ingestion/reuse of India VIX and CE/PE history, computation of the six columns and two lookup rows, ownership/timestamp rules, read-only endpoint, and backend tests.
- If an approved precomputed source already exists, document its payload contract instead; do not add a new backend route just for symmetry.
- Tests must use independent historical fixtures that exercise count windows, ties, insufficient history, and exact `AZ`/`BA` subtraction. Do not assert against hardcoded workbook values unless the inputs match the workbook snapshot exactly.
- Do not expose a half-computed payload; return explicit unavailable/insufficient-history status.

### Task 10 — Top scenario matrix pure model and component

**Blocked until Task 0B contract is approved and Task 9 payload exists (or an approved precomputed payload is available).**

**Files:** `lib/dashboard/scenarioMatrix.js`, `lib/dashboard/scenarioMatrix.test.js`, `components/dashboard/TopScenarioMatrix.js`, `components/dashboard/TopScenarioMatrix.test.js`

1. Pure model tests:
   - maps approved payload into two rows × six columns in the contract order;
   - preserves negative values (`-12`, `-11`, etc.);
   - turns missing/invalid values into `null` → `—`;
   - never introduces hardcoded workbook counts when payload is missing;
   - carries the matrix's own as-of timestamp/status.
2. Component tests with `renderToStaticMarkup`:
   - renders two rows and six columns with the approved labels;
   - shows both Dashboard ranges as one matrix, not two disconnected widgets;
   - renders row labels/column labels accessibly;
   - shows unavailable state when payload is null/empty;
   - responsive from phone to desktop; no `NaN`/`undefined` text.
3. Implement only the presentational component; no fetching in the component (the panel receives the payload or an explicit loader result).
4. Run focused tests.

### Task 11 — Integrate matrix into Dashboard analytics view

- Pass the matrix payload/status into `DashboardAnalyticsPanel`; do not call the live chain hook again or derive the matrix from `data.chain`.
- Render `TopScenarioMatrix` above the summary strip when data is available. If unavailable, show the approved compact unavailable state; do not hide the fact that the feature is unavailable unless product explicitly approves hiding.
- Preserve all Increment A tabs and existing Option Chain behavior.
- Test integration markup in `DashboardAnalyticsPanel.test.js`.

### Task 12 — Documentation and final verification

- Add a short entry to `CHANGELOG.md` after implementation.
- Update `CONTEXT.md` if the new dashboard component boundary is material.
- Record decisions in `DECISIONS.md` for: canonical GEX retained, deferred workbook fields, label deferral, and the approved top matrix contract (rows, columns, data source, refresh).
- Do not edit `INVARIANTS.md` unless a new approved decision changes an invariant.
- Run full verification below; report evidence and remaining limitations.

---

## 7. Verification and completion report

Run and record evidence:

```powershell
cd options-dashboard-project/frontend
npx vitest run
npx next build
```

If Increment B includes backend work, also run the backend plan's targeted tests and the repository Python test suite as appropriate; do not run or claim them when no backend files change.

Then, if a valid signed-in session and broker token are available:

1. Open `/dashboard`, select a symbol and expiry, switch between both top-level views.
2. Verify the **top scenario matrix** at the top of the Analytics view: both rows, all six columns, row/column labels, negative signs, as-of time, and unavailable state for missing history.
3. Verify summary, all four per-strike views, ranked blocks, empty/missing-data behavior, mobile width, and that existing watchlist/alerts/chart still work.
4. Check browser console for runtime errors.

If browser verification is blocked by missing credentials, missing matrix history, or no live expiry, report that limitation explicitly; do not claim runtime verification occurred. No deployment is part of this plan.

Completion report must state: what changed, files affected, tests/build/browser checks run, material limitations or gated items, and that no deployment was performed.

---

## 8. Verification matrix

| Layer | Check | Evidence required |
|---|---|---|
| Pure analytics | `chainModel.test.js`, `rankings.test.js` | Formula/null/sign/unit assertions; independent expected values |
| Matrix model | `scenarioMatrix.test.js` | 2×6 mapping, negatives, null/unavailable, no hardcoded snapshot |
| Components | dashboard component tests | `renderToStaticMarkup` output includes values, `—`, accessibility labels; no NaN/undefined |
| Matrix component | `TopScenarioMatrix.test.js` | Two rows, six approved column labels, freshness, unavailable state |
| Integration | panel/page tests | Existing default view, tab switch, data passed without refetch, matrix above summary when supplied |
| Full frontend | `npx vitest run` | Exact pass/fail summary |
| Production build | `npx next build` | Successful build output |
| Browser/runtime | `/dashboard` with live or fixture-capable session | Screenshots/observations; if unavailable, state the blocker |
| Backend (Increment B only) | Approved backend plan tests | Count/window/insufficient-history/subtraction tests; ownership/timestamp checks |
| Docs | Diff review | `CHANGELOG.md`, `CONTEXT.md` if needed, `DECISIONS.md` entries |

Backend tests are not required for Increment A because no backend files change. Increment B requires its own approved backend/data plan before implementation.
