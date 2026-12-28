# StrikeNova Authenticated Application — Product & UI Redesign Specification

**Version:** 1.0  
**Prepared:** 28 December 2026  
**Status:** Founder-approved product direction; implementation specification  
**Repository:** `shahid1995/options-dashboard`  
**Scope:** Authenticated Next.js application only; frontend-led redesign

---

## 1. Product intent

Redesign the logged-in StrikeNova experience as a coherent options-intelligence and paper-trading workspace. The product should guide the trader through one connected workflow:

1. Discover the market.
2. Interpret option-chain and market-structure information.
3. Design a strategy.
4. Validate payoff, Greeks, scenarios and capital assumptions.
5. Submit an explicitly reviewed paper execution.
6. Manage paper positions and orders.
7. Review performance and improve the process.

The redesign is not a cosmetic restyle of the existing sidebar. It changes the authenticated application's information architecture, page hierarchy, global navigation, workflow boundaries and responsive experience while reusing existing domain logic and backend contracts wherever possible.

### Product promise

**See the market. Understand the structure. Build the strategy. Control the risk.**

### Primary outcome

A trader who logs in should immediately understand market/data state, know where to inspect an instrument, move from research into strategy analysis, and manage paper trades without navigating unrelated or duplicated screens.

---

## 2. Repository baseline and integration warnings

The design is grounded in the repository inspected on 28 December 2026.

- Current default branch `main` HEAD observed: `5d3149441478b19fec3ee05280ec05ccfde1562c`.
- Frontend: Next.js App Router, React 18, JavaScript/JSX, Recharts, Vitest.
- Authenticated routes live under `options-dashboard-project/frontend/app/(app)/`.
- Shared app shell: `frontend/components/Shell.js`.
- Shared color bridge: `frontend/lib/ui.js`.
- Canonical design tokens: `frontend/components/public/tokens.js`.
- Existing app styles: `frontend/components/app/styles.js`.
- Existing principal pages: Dashboard, GEX, `/paper`, Portfolio, Positions, Orders, Brokers and Settings.
- `/market`, `/strategies` and `/activity` are currently placeholder/redirect-style experiences, not finished independent workspaces.
- `/paper` is a large page combining strategy creation, analysis, paper execution, capital, portfolio panels and broker-related UI. Its logic must be decomposed carefully; do not rewrite it wholesale.
- Portfolio and Brokers already extract portions of the `/paper` experience. Reuse those components and data contracts instead of creating duplicate calculations or API calls.

### Branch/PR reconciliation is mandatory

- PR #226 was merged into `develop` at merge commit `756d93f96244adf36583ba55f8f6f54bbadb3c2a`; it was **not merged into `main`** when inspected. It contains Dashboard Analytics / scenario-matrix work, with a NIFTY-only and entitlement-constrained scenario matrix. Do not claim those changes are on `main`, cherry-pick them, or merge branches without authorization. Inspect the relevant refs and decide how the UI should behave on the actual implementation base. Preserve an integration slot for those capabilities; only render them when the active branch/API genuinely supports them.
- PR #208 (`fix/market-status-indicator`) is an open Draft against `main`, and its reported PR diff is extremely broad/divergent. Do not merge, cherry-pick, or transplant it wholesale. Inspect only the specific market-status behavior and tests if needed, and preserve the current `MarketStatusProvider` / server-authoritative status contract.
- PR #158 (`feat/issue157-dashboard-option-chain-design`) is an open Draft against an older release branch, not current `main`. Its dashboard screenshots/patches are reference material only. Do not assume its UI or CSS has been accepted into `main`.
- Check all current branches, open PRs, issue references, current worktree and recent commits at execution time. These facts can change after this specification was prepared.

---

## 3. Non-negotiable product and engineering boundaries

### 3.1 Authentication and identity

- Platform identity/session and broker connectivity are separate states.
- A successful StrikeNova login must not imply an Upstox broker connection or an Analytics Token connection.
- An identity-only login is sufficient to enter the authenticated workspace. Do not gate all pages on broker connection.
- Do not change login methods, OAuth state, callback handling, cookie attributes, CSRF behavior, session transport, MFA, password/reset/verification behavior, session revocation or auth routing as part of this UI redesign.
- Follow current `SECURITY.md`, `INVARIANTS.md` (especially the current session, cookie, CSRF and broker-token rules), and `DECISIONS.md`.
- Never expose a session identifier, broker credential, API secret or token value in UI, URL, local storage, logs or analytics.

### 3.2 Broker and market-data separation

Show separate connection cards and status for:

1. StrikeNova identity/session.
2. Read-only market-data/Analytics Token access.
3. Broker OAuth/API connection and its permitted capabilities.

Do not imply one status from another. Do not combine credentials, connection flows or permissions. Keep sensitive credential handling server-side as currently designed.

### 3.3 Paper execution and quantitative authority

- Paper execution remains server-authoritative.
- The frontend displays backend-confirmed fills, order state, positions, cash/capital and realized P&L; it does not decide them.
- The UI must never represent a client-side estimate as an accepted execution or confirmed fill.
- Keep all order/exit review and confirmation flows, idempotency, typed acknowledgement, risk validation, market-hours gates and fail-closed behavior intact.
- No live trading mode, live-order pathway or real-money action is in scope.
- Do not change GEX formulas, Greeks, pricing, lot-size rules, risk calculations, market-session logic or other quantitative methodology.
- GEX is market-structure intelligence, not a buy/sell instruction. Avoid directional labels unless the current domain contract explicitly supports them.

### 3.4 Data integrity and provenance

- Do not fabricate quotes, volatility, GEX history, chart points, historical candles, win rates, P&L, risk values or success states.
- Preserve unavailable, partial, unsupported, stale, blocked, unauthorised and insufficient-history states.
- Clearly distinguish live/current data, last available snapshot, historical capture, delayed/polling data and unavailable data using only source-backed metadata.
- Historical collection/backfill remains opt-in and governed by existing decisions. A UI redesign must not start or enable it.
- Preserve user-scoped ownership for watchlists, templates, broker connections, positions, orders, journals and analytics.

### 3.5 Scope

Included: authenticated frontend layout, navigation, routes, screen composition, reusable UI components, responsive behavior, client-side presentation state and tests.

Excluded: backend/API behavior, broker/provider integrations, DB schema/migrations, credentials, deployment/environment changes, production data, market-data entitlements, paid data, live trading, public marketing site, new quantitative engines, AI-generated signals and speculative features.

---

## 4. Information architecture and routes

### 4.1 Primary sidebar

Use a grouped, collapsible sidebar with a small set of primary destinations:

**WORKSPACE**
- Home — `/dashboard`
- Market Explorer — `/market`
- GEX Intelligence — `/gex`

**STRATEGY WORKSPACE**
- Strategy Lab — `/paper` (retain the existing route initially to avoid disrupting the current builder)
- My Strategies — `/strategies`

**PAPER TRADING**
- Paper Desk — `/paper-desk` (new route)
- Performance Centre — `/portfolio`

**ACCOUNT**
- Connections — `/brokers` (retain route)
- Settings — `/settings`

Trading Journal should initially be a Paper Desk subview, not an additional top-level destination. Scenario analysis should remain a Strategy Lab subview unless the repository demonstrates a clear existing independent route and capability.

### 4.2 Route and legacy mapping

| Route | New purpose | Migration notes |
|---|---|---|
| `/dashboard` | Home / Command Centre | Replace the old option-chain-first landing composition with the new home. |
| `/market` | Market Explorer | Expand the current placeholder; host Overview, Option Chain and Watchlists/Alerts subviews. |
| `/gex` | GEX Intelligence | Retain working GEX features; modernize presentation and data-quality communication. |
| `/paper` | Strategy Lab | Keep current strategy-builder route and behavior initially; decompose the large page incrementally. |
| `/strategies` | My Strategies | Replace placeholder only where existing template APIs support the shown actions. |
| `/paper-desk` | Paper Desk | New route; compose/refactor existing paper positions, orders and journal surfaces without duplicating domain logic. |
| `/portfolio` | Performance Centre | Preserve existing capital and analytics data contracts; reorganize into tabs/sections. |
| `/brokers` | Connections Centre | Keep route; add separate identity, data-access and broker-connection status presentation. |
| `/settings` | Account & Preferences | Preserve all account-security and session-management workflows. |
| `/positions` | Legacy entry to Paper Desk Positions | Preserve as redirect/alias only after the destination is verified. |
| `/orders` | Legacy entry to Paper Desk Orders | Preserve as redirect/alias only after the destination is verified. |
| `/activity` | Legacy entry to Paper Desk Journal | Preserve as redirect/alias only after the destination is verified. |

Market Explorer subviews should have stable URLs, preferably `/market?tab=overview`, `/market?tab=chain` and `/market?tab=watchlists`, unless existing routing conventions justify nested routes. The old Dashboard option-chain entry should be given a compatibility path such as `/dashboard?view=chain` redirecting to `/market?tab=chain`; do not make `/dashboard` ambiguously render two different page types.

Keep browser back/forward behavior, deep links, query filters and table selections predictable. Do not silently break existing links. Use Next.js App Router patterns already established in the project.

---

## 5. Global application shell

### 5.1 Desktop layout

- Fixed or sticky top bar with brand mark, sidebar toggle, optional global search, active market status, data-source/freshness status, explicit PAPER MODE indicator, notifications and account menu.
- Collapsible left navigation, approximately 228–248 px expanded and icon-only/collapsed where appropriate.
- Main workspace uses responsive grid columns and consistent page gutters; do not impose a narrow marketing-site max-width on analytical pages.
- Page header contains breadcrumb, title, one-line purpose statement, and a contextual primary action.
- Keep key controls visible without allowing the top bar to become a dashboard of unrelated metrics.

### 5.2 Header status model

Represent independent statuses independently:

- **Market session:** OPEN / CLOSED / UNKNOWN from the existing authoritative market-status provider. Never infer from browser clock or weekday.
- **Market-data feed:** CONNECTED / DELAYED / STALE / UNAVAILABLE / UNKNOWN only when supported by provider/API metadata.
- **Broker connection:** CONNECTED / NOT CONNECTED / EXPIRED / ERROR only from the relevant broker state.
- **Execution mode:** PAPER. No LIVE switch in this scope.

Use text labels and icon/status semantics, not color alone. A market can be open while data is unavailable; a platform can be signed in while the broker is disconnected.

### 5.3 Global context

- Instrument selector can be globally available within Market Explorer and strategy-related screens.
- Expiry selection should appear only where expiry is relevant.
- Preserve selected symbol/expiry across related market/strategy flows where safe and intentional, but do not override a page-specific explicit selection.
- Use URL query parameters or existing application state patterns; do not invent persistent storage or server state for convenience.

### 5.4 Mobile shell

- On small screens use a compact top bar and bottom navigation for Home, Markets, Strategy, Paper Desk and Account.
- Sidebar may become a drawer for secondary destinations.
- Keep key account/connection status reachable.
- No horizontal overflow on primary layouts; wide data tables may use their own intentional horizontal scroll region with sticky identity columns where feasible.

---

## 6. Screen specifications

## 6.1 Home / Command Centre — `/dashboard`

**Job:** Answer “What is happening, what needs my attention, and where should I go next?” It is not the full option-chain screen.

### Layout

1. **Welcome/page header:** concise greeting or neutral “Market workspace”; current date/time only if sourced appropriately; quick actions for Open Market Explorer, New Strategy and Paper Desk.
2. **Market snapshot row:** compact tiles for the selected underlying's spot/price change, market-session status, data freshness, and a GEX summary only when source data exists.
3. **Market intelligence panel:** a restrained mini-view of currently available market structure (for example the current GEX summary/profile), with a clear link to GEX Intelligence. Never invent a market narrative.
4. **Watchlist panel:** user's selected symbols/strikes, current quote and movement only when data is available; stale/empty states must be explicit.
5. **Paper account panel:** backend-backed paper capital/equity, open-position count and confirmed paper P&L. Unknown metrics show `—` with a reason, not zero.
6. **Recent paper activity:** recent orders/executions and links into Paper Desk; no unsupported activity feed.
7. **Saved strategies:** a small number of recently used/saved templates when available; “Create strategy” action.
8. **Attention/connection panel:** identity, analytics-data and broker connection states shown separately, plus actionable explanations.

### Empty / disconnected state

If the user has only signed in to StrikeNova and has no data/broker connection, keep Home usable. Display “Connect market data to load quotes” and “Connect a broker separately for broker-dependent capabilities” as distinct actions. Do not block strategy drafting or account settings solely because broker connection is absent.

### Acceptance

- Home gives a clear starting point within one viewport at common desktop dimensions.
- No fabricated KPIs, charts, watchlist rows or activity records.
- All cards navigate to the appropriate full module.
- Loading, empty, partial, stale, error and auth-expired states are distinct.

## 6.2 Market Explorer — `/market`

**Job:** Research underlying instruments and move into a selected option chain.

Use three primary subviews:

### Overview
- Supported index/instrument selector.
- Market status and quote freshness.
- Current underlying snapshot, watchlist shortcuts and available market summary.
- No unsupported candles or historical price chart; show only chart/timeframes that real endpoints support.

### Option Chain
- Re-home the existing option-chain capability from the current Dashboard.
- Underlying and expiry selectors grouped in a clear toolbar.
- Calls left, central strike column, puts right.
- Available columns: LTP, OI, change in OI, volume and Greeks only when present in the payload.
- ATM/spot row and Max Pain annotation only when calculated by existing trusted functions.
- Column visibility/density options; keyboard navigation and accessible table headers.
- Watchlist toggle and “Use leg in Strategy Lab” action must pass the actual selected contract identity and route state without fabricating a strategy leg.
- Clear loading/error/stale/unavailable states, timestamp/source and responsive table behavior.

### Watchlists & Alerts
- Show actual user-owned watchlist entries.
- Support existing add/remove and alert flows.
- Alert conditions, history and triggered states must reflect the existing client/server source of truth.
- Do not claim alerts are running in the background unless the current implementation actually guarantees it.

### Analytics / scenario matrix integration
- Preserve a place for Dashboard Analytics and the top scenario matrix if the active target branch has these features.
- The PR #226 scenario matrix is currently documented as NIFTY-only, on-demand, broker-token-dependent and entitlement-fail-closed. Do not show it as universal or available without checking its actual integration state.
- Never issue additional polling loops merely to populate the UI.

## 6.3 GEX Intelligence — `/gex`

**Job:** Explain market gamma structure and the quality/provenance of observations.

Retain existing sections and components:
- Overview / Net GEX.
- GEX profile by strike.
- Gamma regime and regime timeline.
- Gamma flip.
- Call/put gamma walls.
- Historical GEX (only available records).
- Captured snapshots (discrete captures, not a fabricated continuous time series).
- Data quality.

### Layout
- Header with underlying/context selectors only if the GEX APIs support them.
- Top summary row for available Net GEX, regime, flip and wall values.
- Primary profile visualization; secondary regime/timeline/wall panels.
- Historical and captured-snapshot sections clearly distinguished.
- Persistent data-quality/provenance panel: source, timestamp, freshness, missing fields and limitations.
- Navigation from a strike/wall to matching Option Chain strike when supported.

### Language and truth
- Describe this as market-structure analytics, not trading signals.
- Do not infer bullish/bearish recommendations.
- Do not label a client-side refresh timestamp “LIVE” unless the API contract proves live source data.
- Preserve existing GEX sign convention/formula and tests.

## 6.4 Strategy Lab — `/paper`

**Job:** Create, analyze and review a paper strategy before submission.

Keep `/paper` as the initial route for compatibility. Rework the page as a workspace, not a rewrite of strategy domain logic.

### Desktop layout

- **Left rail — Build:** underlying, expiry, template picker, strategy name, legs, option type, buy/sell action, strike, quantity/lots and leg management actions.
- **Center — Analyze:** payoff visualization as the dominant element; price range/scenario controls; break-even markers; expiry payoff and any supported time/scenario analysis clearly distinguished.
- **Right rail — Validate & Risk:** max profit/loss where mathematically bounded, break-evens, Greeks, capital estimates, warnings, pricing provenance and validation results.
- **Bottom/review area:** strategy summary, save/duplicate controls and explicit Review Paper Execution action.

### Workflow steps

1. Build legs.
2. Analyze payoff/scenarios.
3. Validate strategy and available market/price inputs.
4. Review all legs, prices/assumptions, capital and warnings.
5. Confirm paper submission through the existing backend acknowledgement/preview/execute contract.

### Functional requirements
- Preserve multi-leg and multi-expiry behavior, contract identities, template operations, draft operations, leg add/remove/reverse/duplicate, hedge construction and current strategy identity rules.
- Preserve existing scenario, Greeks and IV panels where their inputs are valid.
- Missing historical observations must remain unavailable/insufficient-history; no synthetic statistical values.
- Show price source and market status; exact execution-time server gate remains authoritative.
- Keep the existing acknowledgement flow and all backend validation. No direct submit shortcut bypassing review.
- On mobile use a guided Build → Analyze → Review step flow, not a compressed three-column view.

## 6.5 My Strategies — `/strategies`

**Job:** Find, manage and reuse saved strategies.

- Replace the current placeholder only for actions supported by the existing strategy-template API.
- Provide searchable/filterable saved-strategy list or cards with name, underlying, expiry/leg summary, last updated/created metadata where available.
- Actions: load in Strategy Lab, duplicate, edit/rename and delete only if corresponding APIs exist.
- Clear empty state with “Build your first strategy”.
- No invented performance ranking or win-rate stats. Strategy performance must come from the authoritative performance/journal data, not template metadata.

## 6.6 Paper Desk — `/paper-desk`

**Job:** Manage the paper account after strategy submission. It is explicitly simulated.

Use four subviews:

### Overview
- Server-backed paper capital/cash/equity and P&L.
- Open exposure/positions summary.
- Recent confirmed paper orders/executions.
- Recent exits and account activity.
- Shortcuts to Positions, Orders, Journal and Strategy Lab.

### Positions
- Active and closed positions.
- Strategy-level grouping with expandable CE/PE legs.
- Entry average, current LTP, quantity/lots, market value, realized and live/unrealized P&L where each value is available.
- Price source and valuation freshness.
- Full and partial exit workflow: select position/strategy, quantity, preview exit intent, show warnings/remaining exposure, confirm, then display the server-returned result.
- Bulk exits retain existing safeguards and explicit confirmation.

### Orders
- Status filters and counts using actual status values.
- Instrument, expiry, strike, call/put, side, quantity, price, timestamp and strategy attribution.
- Order detail view with request, execution, fills, rejection reason and provenance.
- Do not imply broker order IDs exist for paper orders if the API says they do not.

### Trading Journal
- Existing backend-backed journal/history where available.
- Timeline, date/underlying/strategy filters, entry/exit details and user notes only if stored by current implementation.
- Export only if existing code/API already supports it.

### Compatibility
- Existing `/positions`, `/orders` and `/activity` routes must remain usable as redirects/aliases to the corresponding Paper Desk subview after that subview is verified.
- Reuse existing data loaders and page components. Do not copy complex position/order calculations into a second implementation.

## 6.7 Performance Centre — `/portfolio`

**Job:** Explain how the paper account and strategies have performed.

Organize existing Portfolio/Capital/Analytics functionality into:
- Overview.
- Equity curve and drawdown.
- Strategy breakdown.
- Risk and Greeks exposure.
- Trade statistics / journal summary.

Only include a panel if its data and calculation source already exist. For each metric, specify its definition, source and coverage period. Separate realized from unrealized P&L. Show insufficient-history/unavailable rather than deriving unsupported win rate, percentile or statistical claims.

Filters may include date range, underlying and strategy only where server/client data supports them. Keep capital source/estimate labels visible.

## 6.8 Connections Centre — `/brokers`

**Job:** Make account, market data and broker connectivity understandable and diagnosable.

Show three independent cards:


1. **StrikeNova Identity:** signed-in account, platform session state and link to profile/security settings.
2. **Market Data Access:** read-only Analytics Token state, data-feed capability/health and safe connect/refresh/revoke actions where already implemented.
3. **Broker Connection:** Upstox OAuth/API connection state, permitted capabilities, safe diagnostics and disconnect/reconnect controls where implemented.

Never display actual credentials or tokens. Do not combine analytics-token and OAuth broker state. Do not present a successful platform login as a successful broker connection.

## 6.9 Account & Preferences — `/settings`

Retain existing security functionality and reorganize into clear sections:
- Profile and identity.
- Password and account recovery.
- Two-factor authentication and recovery codes.
- Active sessions and revocation.
- Market/display preferences.
- Strategy defaults.
- Paper risk preferences (user-selected preferences only; must not silently change central risk rules).
- Notifications and appearance only where functionality exists.

Do not remove, weaken or hide password, MFA, recovery-code, session-inventory, logout-all, email verification or account-claim flows. Sensitive actions should retain step-up/authentication requirements.

---

## 7. Visual system

### 7.1 Preserve the canonical StrikeNova design tokens

`frontend/components/public/tokens.js` is the canonical source. Do not introduce a competing token file or redefine the brand palette in `lib/ui.js`.

Key current values:

| Role | Token | Value |
|---|---|---|
| Deep page background | `COLOR.base` | `#06080B` |
| Elevated page background | `COLOR.baseElevated` | `#0B0E14` |
| Primary surface | `COLOR.surface` | `#12161F` |
| Raised surface | `COLOR.surfaceElevated` | `#171C27` |
| Deep/inset surface | `COLOR.surfaceDeep` | `#0E1118` |
| Border | `COLOR.border` | `#242B3A` |
| Primary text | `COLOR.textPrimary` | `#E7E9EE` |
| Secondary text | `COLOR.textSecondary` | `#A3ABBE` |
| Muted text | `COLOR.textMuted` | `#98A1B6` |
| Faint text | `COLOR.textFaint` | `#7C8599` |
| Information / live | `COLOR.info` | `#22D3EE` |
| Intelligence | `COLOR.intelligence` | `#A78BFA` |
| Strategy | `COLOR.strategy` | `#C9A15A` |
| Positive | `COLOR.positive` | `#4CAF7D` |
| Negative / risk | `COLOR.negative` | `#E45A5A` |
| Warning | `COLOR.warning` | `#F59E0B` |

Use semantic accents consistently: cyan for information/live source status, violet for intelligence, gold for strategy/primary emphasis, green for positive outcomes, red for negative/risk outcomes and amber for warnings. Color is never the only status cue.

### 7.2 Typography

- Reuse canonical `TYPE` definitions and current font setup.
- Inter/system sans-serif for interface text; JetBrains Mono/available monospace for financial data and aligned numerical columns.
- Page title: 24–30 px depending on viewport.
- Section title: 15–18 px.
- Primary body: 13–15 px.
- Secondary body: 12–13 px.
- Table labels and metadata should generally be at least 11 px and maintain WCAG AA contrast.
- Use tabular numerals for prices, quantities and P&L.

### 7.3 Layout and density

- Use the existing spacing tokens (`SPACE`) and component conventions.
- Prefer calm, restrained panels with meaningful whitespace; reduce unnecessary nested cards, borders and badges.
- Analytical screens can be dense, but should support an intentional compact/comfortable table density rather than making every label tiny.
- Charts must have legible axes, labels, legends, tooltips, empty states and responsive sizing.
- Use consistent radius, elevation, focus rings and hover states.
- Avoid emoji as primary navigation icons. Prefer an existing icon abstraction or small inline SVGs; do not add a new icon dependency without clear justification and approval.

---

## 8. Shared component inventory

Build or consolidate reusable components only after auditing what already exists. Do not create duplicates.

### Application shell
- `AppShell` / existing `Shell` evolution.
- `AppSidebar` with grouped navigation and mobile drawer.
- `AppTopBar` with independent status indicators.
- `PageHeader` / breadcrumb.
- `GlobalInstrumentContext` only if a real cross-page state need is confirmed.

### Data and status
- `DataFreshnessIndicator`.
- `ConnectionStatusCard`.
- `MarketSessionIndicator` (consume shared provider; no local market-hours inference).
- `DataQualityNotice`.
- `LoadingState`, `EmptyState`, `ErrorState`, `UnavailableState`, `SessionExpiredState`.

### Analytical UI
- `MetricCard`.
- `ChartPanel`.
- `DataTable` with accessible headers, empty/loading rows and intentional overflow.
- `FilterBar` / `TabBar`.
- `SymbolSelector` / `ExpirySelector` where current components can be reused.

### Strategy and paper workflows
- Strategy leg row/editor.
- Payoff/chart frame.
- Risk summary panel.
- Strategy review/confirmation surface.
- Position group/leg table.
- Exit preview/confirmation surface.
- Order detail drawer/panel.

Prefer existing components in `components/app/styles.js`, GEX components, `/paper` subcomponents and the canonical public design system where appropriate. Component contracts should stay small and domain-agnostic; calculations belong in existing domain modules.

---

## 9. Data state and user feedback matrix

Every data-backed page/panel must account for:

| State | UI behavior |
|---|---|
| Initial loading | Stable skeleton/placeholder; avoid layout shift. |
| Empty, no records | Explain what is empty and offer a truthful next action. |
| Disconnected | Explain which connection is missing; do not imply platform logout. |
| Partial | Render valid sections and label missing sections individually. |
| Stale | Show last known source timestamp/age and avoid “live” claims. |
| Unavailable / unsupported | Show provider/API reason when safe and useful; never fill with fabricated values. |
| Error | Explain failure, offer retry only when safe. |
| Session expired / unauthorized | Use the established auth/session handling; do not clear or overwrite unrelated identity state. |
| Data-quality warning | Explain missing fields, limited sample or source/entitlement limitation. |

Avoid silent catch blocks that turn an API failure into an empty successful-looking page.

---

## 10. Responsive behavior

### Desktop (>= 1200 px)
- Full sidebar and top bar.
- Multi-column Home and Strategy Lab.
- Full option-chain table with internal horizontal scroll if needed.
- Detailed GEX and performance panels.

### Compact desktop / tablet (768–1199 px)
- Collapsible sidebar.
- Two-column dashboards.
- Strategy Lab may collapse the risk rail into a drawer/tab.
- Tables retain a useful strike/contract identity column.

### Mobile (< 768 px)
- Bottom navigation for Home, Markets, Strategy, Paper Desk and Account.
- Drawer for secondary routes.
- Strategy Lab becomes a guided multi-step workflow.
- Market Chain has sticky symbol/expiry controls, readable strike identity and controlled horizontal scrolling.
- Position/order details use stacked cards or detail sheets; critical exit controls remain obvious and confirmation-first.
- Touch targets should be comfortably usable; no action depends on hover.

---

## 11. Accessibility and interaction requirements

- Semantic page landmarks and heading hierarchy.
- Keyboard-operable navigation, tabs, tables, dialogs, drawers and chart controls.
- Visible focus states using canonical tokens.
- Correct ARIA labels, roles and expanded/selected state.
- Do not rely on hover for critical functionality.
- Color contrast meets WCAG AA for readable text.
- Respect reduced-motion preferences.
- Modal/drawer focus management and Escape behavior.
- Tables have meaningful captions/labels and proper header associations.
- Financial values are understandable without color alone; include plus/minus signs and labels.

---

## 12. Phased implementation strategy

Deliver the redesign in coherent, reviewable frontend phases. These are phases within one programme, not permission for backend or release changes.

1. **Baseline and design contract:** inspect active branch, routes, PR conflicts, existing components, tests, APIs and current browser baseline. Produce a route/component/data mapping and implementation plan.
2. **Shell and tokens:** evolve app shell, navigation, header/status model, page layout primitives, responsive nav and shared status/empty/error states.
3. **Home and Market Explorer:** make `/dashboard` the Command Centre; expand `/market`; move/reuse option-chain UI without duplicating chain polling or calculations.
4. **GEX and Strategy Lab:** modernize presentation while preserving GEX and strategy logic; split UI components incrementally from the `/paper` monolith.
5. **My Strategies and Paper Desk:** add library and management composition; reuse positions/orders/journal domain logic and existing APIs.
6. **Performance and Connections/Settings:** reorganize current portfolio, broker and account experiences without losing controls.
7. **Responsive/accessibility/final QA:** verify all primary flows at desktop/tablet/mobile widths, data-state matrix, auth and paper-trading invariants.

Do not attempt a single giant rewrite. Keep each phase buildable and regression-tested. Prefer additive composition and incremental extraction.

---

## 13. Acceptance criteria

### Product and navigation
- Home is a true Command Centre, not the old Option Chain page under a new title.
- Market Explorer contains Overview, Option Chain and Watchlists/Alerts.
- GEX remains a dedicated intelligence workspace.
- Strategy Lab and Paper Desk are separate workflows.
- My Strategies is functional only to the degree supported by current template APIs.
- Paper Desk provides a cohesive route into Overview, Positions, Orders and Journal.
- Performance Centre preserves existing portfolio/capital analytics.
- Connections distinguishes identity, read-only market-data access and broker connection.
- Settings preserves all current account-security capabilities.
- Legacy routes/links have verified aliases or safe redirects.

### Visual
- Uses canonical StrikeNova tokens; no parallel palette.
- Consistent page headers, navigation, tables, cards, chart frames and feedback states.
- Appropriate numeric typography and minimum readable labels.
- Desktop, tablet and mobile layouts are deliberate and usable.

### Functional and safety
- No backend/API/database/broker/provider/quantitative behavior changes.
- No live trading path or real-money controls.
- No weakening of authentication, CSRF, MFA, session revocation, ownership, broker-token checks or execution gates.
- All paper execution and exits retain backend preview/confirmation/acknowledgement/validation behavior.
- No invented data or misleading freshness/status labels.
- No cross-user leakage or client-authoritative financial state.

### Verification
- Focused component/route tests for all changed navigation and workflows.
- Full frontend Vitest suite.
- Next.js production build.
- Browser visual verification at desktop (1440×900 and 1280×800), tablet (1024×768), and mobile (390×844 and 360×800).
- Verify signed-in, signed-out/session-expired, identity-only/no-broker, connected data/broker, stale/unavailable data, empty portfolio, active positions, rejected order and paper exit-confirmation states.
- `git diff --check` and careful file/diff scope review.
- Report pre-existing failures distinctly; do not hide or rewrite unrelated failures.

### Release boundary
- No merge, deployment, promotion, production branch change, database migration, infrastructure change, provider configuration, credential rotation or production data action is authorized by this redesign specification.

---

## 14. Implementation-agent prompt

Use the prompt below as one complete Mission-mode instruction. It is intentionally self-contained so it can be pasted into the user's coding agent.

---

# MISSION: Implement the StrikeNova Authenticated Application Redesign

You are working in `shahid1995/options-dashboard`.

The founder has approved the product direction in this specification: redesign the logged-in StrikeNova application as a coherent options-intelligence and paper-trading workspace. Your objective is to implement the authenticated frontend redesign in controlled, test-backed phases while preserving all established product, security, data, broker, quantitative and execution behavior.

## A. Mandatory first actions — reconnaissance before edits

1. Read, in order: `AI.md`, `AGENTS.md`, `PROJECT-CONTROL.md`, `CONTEXT.md`, `INVARIANTS.md`, `DECISIONS.md`, `ARCHITECTURE.md`, `SECURITY.md`, `DATA.md`, `TESTING.md` and the relevant current design-system/token documentation.
2. Inspect the actual working tree, current branch, uncommitted changes, latest `main` and `develop` refs, active PRs/issues, and recent frontend commits. Preserve all user work. Do not reset, clean, force-push, rebase destructively or overwrite changes.
3. Treat the current contents of this specification as the approved product direction, but treat current repository decisions, invariants and code as the implementation constraints.
4. Build a route inventory and component/API map from the actual checkout. Verify every component, endpoint, query parameter and capability before relying on it.
5. Explicitly reconcile PR #226: its recorded merge target was `develop`, not `main`. Determine whether its Dashboard Analytics/scenario-matrix work exists in the implementation base. Do not cherry-pick, merge or transplant it. Where unavailable on the chosen base, leave a clear integration point and display only currently supported information.
6. Inspect PR #208 and PR #158 for relevant isolated work, but do not merge or copy either branch wholesale. PR #208 is a very broad open Draft; PR #158 targets an older release branch. Protect current mainline work and report any overlap.
7. Before coding, write a concise implementation plan containing: chosen base SHA/branch, changed routes, reused components, new components, compatibility behavior, affected tests, risks and exact files likely to change. If the intended target branch is ambiguous or a required approved decision conflicts, stop and report the blocker rather than guessing.

## B. Implementation scope

Implement authenticated frontend UI only:

- app shell and navigation;
- Home/Command Centre at `/dashboard`;
- Market Explorer at `/market` with Overview, Option Chain and Watchlists/Alerts;
- GEX Intelligence at `/gex`;
- Strategy Lab at `/paper`;
- My Strategies at `/strategies`;
- new Paper Desk at `/paper-desk` with Overview, Positions, Orders and Journal views;
- Performance Centre at `/portfolio`;
- Connections Centre at `/brokers`;
- Account & Preferences at `/settings`;
- verified legacy aliases for `/positions`, `/orders`, `/activity` and prior option-chain links.

Use the detailed screen, visual, responsive, accessibility and acceptance requirements in this specification. Keep `/paper` as the existing Strategy Lab route initially. Do not rename it to Paper Desk.

## C. Hard no-touch boundaries

Do not modify:

- backend/FastAPI business logic or API contracts;
- DB models, migrations or data;
- broker/provider implementations, scopes, permissions or credentials;
- authentication/OAuth/session/CSRF/MFA/password/verification flows;
- quantitative calculations, GEX methodology, Greeks, pricing, lot sizes, scenario formulas or risk rules;
- paper execution semantics, server validation, acknowledgements, idempotency, market-hours gates, fills, positions, orders or exits;
- production/staging environment configuration or infrastructure;
- public marketing website routes/components;
- deployment, merge, release promotion or production branch settings.

No paid data provider, new service, new API endpoint, new database persistence, new historical backfill, new AI signal or LIVE trading mode.

If the UI cannot be implemented truthfully with existing API contracts, show a clear unavailable/unsupported state and document a separate future requirement. Do not add backend scope to make a screen look complete.

## D. Required product behavior

1. Platform login, Analytics Token access and broker OAuth/API connection are three separate states. Never imply one from another.
2. Identity-only users can enter and use non-broker-dependent parts of the app. Do not globally gate the workspace on broker connection.
3. The header must display market-session status from the existing authoritative provider, not local time. Market status, market-data freshness, broker status and PAPER mode are separate indicators.
4. Home shows only real values/records. Missing, stale, partial, insufficient-history and unsupported values remain explicit; never substitute fake values or zeros.
5. Market Explorer reuses the current option-chain data/polling architecture. Do not create duplicate feed hooks or polling loops.
6. GEX remains market-structure intelligence. Preserve current formulas, sign conventions, provenance and data-quality semantics. Do not call a last-fetched snapshot “LIVE” without source proof.
7. Strategy Lab retains multi-leg, multi-expiry, template, draft, payoff, scenario, Greeks, IV, risk review and current strategy-identity behavior. Refactor presentation incrementally; do not rewrite calculation modules.
8. Paper execution remains preview/review/acknowledgement/confirmation based on the existing backend contract. No UI shortcut may bypass the user's explicit acknowledgement or backend gate.
9. Paper Desk uses server-returned order/position/capital/P&L state. Exit operations preserve preview, quantity, warning, confirm and result behavior.
10. Performance Centre reuses existing analytics/capital panels and only displays metrics whose definitions/data are supported.
11. Connections clearly distinguishes StrikeNova identity, read-only market-data access and broker trading connection. Never show secrets.
12. Settings retains every existing account-security and session-revocation capability.

## E. Design-system implementation

- Use `frontend/components/public/tokens.js` as the canonical token source.
- Reuse and carefully extend the existing `C` bridge in `frontend/lib/ui.js` only when required; do not create a second token palette.
- Reuse canonical type, spacing, motion and surface primitives where available.
- Preserve StrikeNova's deep obsidian/slate identity, cyan information accents, violet intelligence accents, gold strategy accent, green positive and red risk semantics.
- Use Inter/system sans-serif for interface text and the existing numerical/monospace type for aligned financial data.
- Keep normal content comfortably readable; do not shrink meaningful labels below 11px.
- Avoid emoji as primary navigation icons. Do not add a UI/icon/chart dependency without a proven need and explicit scope approval.
- Use semantic React components, accessible controls, keyboard focus, proper ARIA attributes, reduced-motion support and clear table/chart labels.

## F. Route compatibility and decomposition

- Keep `/paper` as Strategy Lab initially.
- Expand `/market` and relocate/reuse the existing option-chain experience from `/dashboard` without duplicating chain calculations or data fetching.
- `/dashboard` becomes Command Centre. Preserve old option-chain deep links using a verified compatibility redirect/alias such as `/dashboard?view=chain` → `/market?tab=chain`.
- Create `/paper-desk` by composing/extracting existing Positions, Orders and Journal views, not by copying their business logic.
- Keep `/portfolio`, `/brokers` and `/settings` stable and improve their composition.
- Preserve `/positions`, `/orders` and `/activity` with safe, tested redirects/aliases into the new Paper Desk tabs. Preserve filters/query parameters where possible.
- Do not delete old components until new routes and regression tests prove they are unused.

## G. Delivery approach

Work incrementally in this order:

1. Baseline, route mapping, UI inventory and implementation plan.
2. Shell, tokens, navigation, top bar and common loading/empty/error/status components.
3. Home and Market Explorer, including option-chain move/reuse.
4. GEX and Strategy Lab presentation improvements.
5. My Strategies and Paper Desk composition.
6. Performance Centre, Connections and Settings presentation.
7. Responsive, accessibility and end-to-end browser acceptance.

Keep each phase buildable. Avoid a single 1000-line shell/page rewrite or a giant all-routes commit. Extract shared components only where repeated behavior exists.

## H. Verification requirements

For each phase:

- run focused Vitest tests for changed components/routes;
- run relevant existing tests for option chain, GEX, strategy builder, templates, positions, orders, exits, brokers and settings;
- run the complete frontend Vitest suite;
- run the Next.js production build;
- test navigation and deep links;
- verify auth/session-expired and identity-only/no-broker states;
- verify broker/data-access separation;
- verify stale/partial/error/unavailable states;
- verify strategy review and paper exit-confirmation flows without executing live orders;
- use browser screenshots at 1440×900, 1280×800, 1024×768, 390×844 and 360×800;
- confirm keyboard navigation, focus states, ARIA and no horizontal page overflow;
- run `git diff --check` and inspect the full diff for accidental backend, auth, broker, quantitative or unrelated edits.

Classify failures honestly as changed-code defects, pre-existing failures, flaky failures or environment failures. Never mask failures or weaken tests to make the redesign green.

## I. Completion and change control

- Work on a new clearly named feature branch from the approved current base; never code directly on `main`.
- Keep changes limited to authenticated frontend files and necessary frontend tests/docs.
- Update relevant living docs only if the new route/component architecture materially changes the current map; do not create duplicate governance documents.
- Create or update one controlling GitHub issue if an equivalent active issue does not already exist. Do not duplicate #157/#158 or existing dashboard work; explain any supersession clearly.
- Open a Draft PR with phase-by-phase summary, route map, screenshots, tests, known limitations and exact base/head SHAs.
- Do not mark the PR ready, merge it, deploy it, promote it or change infrastructure. Do not run migrations. Stop after producing the Draft PR and evidence report.

## J. Final report

Report:

1. chosen base branch and exact base/head SHAs;
2. route and navigation changes;
3. screens/components delivered;
4. files changed and reason for each group;
5. existing functionality preserved;
6. tests, build and browser screenshot evidence;
7. exact limitations/unavailable states;
8. any pre-existing failures and how they were classified;
9. confirmation that backend, database, authentication, brokers, calculations, execution rules and deployment were not changed;
10. Draft PR URL and remaining acceptance items.

**Success means a coherent, truthful, responsive authenticated StrikeNova workspace with all existing security and trading invariants intact — not merely a visually attractive dashboard.**
