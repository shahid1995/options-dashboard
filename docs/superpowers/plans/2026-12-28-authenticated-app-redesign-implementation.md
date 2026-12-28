# Authenticated App Redesign — Implementation Plan

**Date:** 2026-12-28
**Branch:** `feat/authenticated-app-redesign`
**Base:** `origin/develop` @ `235c0f919b104f09ad74305020ff6234099026dc`
**Repo:** `shahid1995/options-dashboard`

## 0. Reconnaissance facts (verified 2026-12-28)

- `origin/main` = `5d3149441478b19fec3ee05280ec05ccfde1562c`; `origin/develop` = `235c0f91...`.
  `main` and `develop` have diverged (18 / 38). `main` is NOT an ancestor of `develop`.
- `app/` routes: `(app)/dashboard`, `(app)/market` (placeholder), `(app)/gex`, `(app)/paper`
  (176 KB monolith), `(app)/strategies` (placeholder), `(app)/portfolio`, `(app)/positions`,
  `(app)/orders`, `(app)/activity` (placeholder), `(app)/brokers`, `(app)/settings`.
- PR #226 (Dashboard analytics + top scenario matrix) **is merged into `develop`** at
  `756d93f`, so it is present on this implementation base. Not cherry-picked, not merged.
- PR #208 (open Draft, base `main`): top-bar market-status indicator. Not merged, not copied.
  Current `MarketStatusProvider` + fail-closed `normalizeMarketStatus` contract is preserved.
- PR #158 (open Draft, base `release/production-paper-exit-hotfix-2026-11-25`): reference only.
- Frontend stack: Next.js 14.2.35 App Router, React 18.3.1, Recharts 2.12.7, Vitest 4.1.10, jsx-in-.js.
- `lib/api.js` exports 63 API functions. Templates CRUD, GEX suite, strategy resolve/execute,
  positions/orders/journal/capital/analytics exits all exist.
- Design tokens: `components/public/tokens.js` (canonical). `lib/ui.js` `C` bridge is an alias,
  not a second palette. `components/app/styles.js` holds app primitives.

## 1. Route architecture

| Route | Purpose | Change |
|---|---|---|
| `/dashboard` | Home / Command Centre | replace chain-first landing; `/dashboard?view=chain` → `/market?tab=chain` |
| `/market` | Market Explorer | expand from placeholder; tabs `overview` / `chain` / `watchlists` via `?tab=` |
| `/gex` | GEX Intelligence | presentation modernized; features preserved |
| `/paper` | Strategy Lab | same route; decomposed presentation |
| `/strategies` | My Strategies | replace placeholder; template API backed |
| `/paper-desk` | Paper Desk | new; tabs `overview` / `positions` / `orders` / `journal` |
| `/portfolio` | Performance Centre | recomposed into sections |
| `/brokers` | Connections Centre | three separate status cards |
| `/settings` | Account & Preferences | reorganized, all controls preserved |
| `/positions` | legacy | redirect → `/paper-desk?tab=positions` |
| `/orders` | legacy | redirect → `/paper-desk?tab=orders` |
| `/activity` | legacy | redirect → `/paper-desk?tab=journal` |

Subviews use `?tab=` query params on the existing page files (App Router, no nested-route
migration), which keeps existing links working and back/forward predictable.

## 2. Data / API mapping (reused, never duplicated)

- Option chain: `getExpiries`, `useChainFeed` (single poll loop) — unchanged. Chain UI moves to
  Market Explorer and shares the same hook; no second poller.
- Market status: `MarketStatusProvider` / `useMarketStatus` — single 60s schedule, unchanged.
- GEX: `getGexHistory/Regime/Flip/Walls/DataQuality`, `useGexCapture`, `Gex*` components.
- Templates: `getStrategyTemplates`, `create/update/duplicate/deleteStrategyTemplate`,
  `resolveInlineLegs`, `resolveTemplateLegs`, `executeTemplatePreview`, `executeTemplate`.
- Paper: `getPaperPositionsFiltered`, `getPaperOrdersFiltered`, `getPaperJournal`,
  `getPaperCapital`, `getPaperAnalytics`, `getPaperPortfolio`, `getPaperReconcile`,
  `previewExitIntent`, `confirmExitIntent`, `exitPaperPosition`, `exitPaperStrategy`,
  `exitAllPaperPositions`.
- Connections: `getMe`, `getAnalyticsTokenStatus`, `connectAnalyticsToken`,
  `removeAnalyticsToken`, `getBrokerProfile`, `connectBroker`.
- Scenario matrix: `useScenarioMatrix` (on-demand, entitlement-fail-closed).

## 3. Shared component inventory

New under `components/app/`:
- `NavIcons.js` — inline SVG icons (no new dependency, no emoji nav).
- `AppShellChrome.js` — top bar status indicators + grouped sidebar + mobile drawer + bottom nav.
- `PageHeader.js` — breadcrumb, title, one-line purpose, contextual action.
- `DataState.js` — `LoadingState`, `EmptyState`, `ErrorState`, `UnavailableState`, `StaleBanner`.
- `StatusPill.js` — text+icon status pills (market session, data feed, broker, PAPER).
- `Tabs.js` — accessible tablist (keyboard, ARIA).

Preserved: `Shell.js` (evolved), `components/app/styles.js`, `lib/ui.js` `C`, GEX components,
`/paper` sub-panels, `DashboardAnalyticsPanel`, `TopScenarioMatrix`.

## 4. Affected files

- `components/Shell.js`, `components/Shell.test.js`
- `components/app/*` (new files above)
- `app/(app)/dashboard/page.js` (+ test)
- `app/(app)/market/page.js` (expanded)
- `app/(app)/gex/page.js`
- `app/(app)/strategies/page.js`
- `app/(app)/paper-desk/page.js` (new)
- `app/(app)/positions/page.js`, `orders/page.js`, `activity/page.js` (redirects)
- `app/(app)/portfolio/page.js`, `app/(app)/brokers/page.js`, `app/(app)/settings/page.js`
- `app/(app)/paper/page.js` (presentation only)

No backend, database, auth, broker, quantitative or deployment file is touched.

## 5. Compatibility behaviour

- `/dashboard?view=chain` redirects to `/market?tab=chain`.
- `getActiveKey` maps legacy and new routes so sidebar highlighting stays correct.
- Existing chain watchlist/alert localStorage keys are unchanged and move with the chain view.

## 6. Risks

- `Shell.test.js` asserts source-level facts about `Shell.js` (no `new Date()`, no `setInterval`,
  no `getMarketStatus`, must contain `MarketStatusProvider`). The rewritten shell keeps those
  properties; the test is not weakened.
- `dashboard/page.js` has 12 KB of tests pinning the chain + analytics behaviour. The chain view
  moves to `/market`, so the dashboard test is re-pointed at the component that now owns chain,
  not deleted; new Home tests are added.
- `/paper` is 176 KB. Presentation extraction only; no calculation module changes.

## 7. Verification plan

Focused Vitest per phase, full Vitest suite, `next build`, browser checks at 1440×900, 1280×800,
1024×768, 390×844, 360×800, keyboard/ARIA checks, `git diff --check`, changed-file review.


## 8. Mainline account-security integration guardrail

This redesign branch is correctly based on `develop`. Account-security PR #225 was merged into `main`, not `develop`; those branches have diverged. Do not retarget this redesign PR or merge the histories by assumption.

Before any eventual `develop` → `main` release integration:

- Reconcile the redesigned Settings composition with the MFA/TOTP, recovery-code and step-up confirmation UI introduced by PR #225. The current `develop`-based Settings page does not contain those controls; section labels or explanatory copy are not a replacement.
- Preserve PR #225's authenticated app layout integration (including `AuthModalProvider`) and cookie-backed `Shell` authentication/logout behavior. Do not overwrite these with the older `develop` versions.
- Treat `main`'s active `INV-035` and `INV-036`, relevant account-security decisions and `SECURITY.md` as mandatory release-integration constraints.
- Do not copy isolated Settings UI or invent missing endpoints on this branch. MFA/step-up behavior depends on the matching API/auth/security implementation; reconcile these contracts together on the release-integration branch under security-aware review.
- This PR remains frontend-only and based on `develop`. This note does not authorize backend/auth changes, retargeting, merging or deployment.
