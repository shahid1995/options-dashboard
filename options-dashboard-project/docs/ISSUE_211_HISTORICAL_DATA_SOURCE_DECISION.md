# Issue #211 — Historical Data Source, Entitlement and Ownership Decision

**Issue:** `shahid1995/options-dashboard#211`
**Status:** Decision recorded; historical collection remains disabled by default
**Scope:** option candles, NIFTY candles, historical Greeks, historical GEX, captured GEX snapshots

---

## 1. Purpose

Issue #211 asked for historical market data to be resolved so that GEX
Intelligence becomes a truthful historical product: historical option
candles, index candles, historical Greeks, historical GEX, and a clear view
of already-captured GEX snapshots.

This document records what was found, what was fixed in code, what remains
blocked by account entitlement or licensing, and which decisions require the
founder.

---

## 2. Evidence baseline (as observed)

- Neon project inspected: `strikenova-staging` (project id
  `gentle-field-42671929`), branch `main` (`br-old-lab-azh0l76s`), database
  `strikenova_staging`.
- Historical tables in that inspected project were empty:
  `option_candles`, `option_greeks`, `nifty_candles`, `historical_gex`,
  `contract_specs`, `historical_ingestion_runs`, `ingestion_checkpoint`,
  `ingestion_log`, `data_completeness` — 0 rows each.
- `gex_snapshots` held 52 rows (49 NIFTY, 3 BANKNIFTY, `data_source =
  'api_upload'`) — discrete captured snapshots, not reconstructed history.
- The live Render staging service (`strikenova-api-staging`) has a
  `DATABASE_URL` environment key whose Neon host/branch was **not** verified
  against the inspected project. Until that is confirmed by the operator,
  the inspected database must not be treated as the live staging database.

### 2.1 Why `option_candles` was empty — two concrete code defects

1. **Range defect.** Both ingestion paths called the Upstox expired-candle
   endpoint with the contract expiry for *both* `to_date` and `from_date`
   (`/v2/expired-instruments/historical-candle/{key}/{interval}/{to_date}/{from_date}`,
   both inclusive). That can only ever return the expiry-day window, never
   the contract's lifetime.
2. **Rate-limiter stub.** `GlobalRateLimiter` had been reduced to a bare
   concurrency stub without the methods the backfill orchestrator calls
   (`on_success`, `on_429`, `mark_instrument_done`, `log_status`). The
   resulting `AttributeError` marked every option instrument FAILED, so even
   the expiry-day window was never persisted.

Both are fixed (see §4).

---

## 3. Upstox entitlement and usage-policy findings

| Question | Finding |
|---|---|
| Does a connected Analytics Token or broker OAuth mean expired historical candles are entitled? | **No.** A valid token proves authentication, not entitlement. |
| What happens to an unentitled expired-candle request? | Upstox returns error code `UDAPI1149` (Upstox Plus / higher plan required). This is a permanent entitlement failure, not a transient error. |
| What is available on the current entitlement? | The connected account's entitled endpoints only. Expired-instrument historical candles are the blocked category. |
| Is Upstox market data redistributable? | **No.** Upstox terms restrict use to private personal use. The founder's broker data may not be shown to other StrikeNova users. |
| What would allow display to other users? | A commercial agreement with an exchange-authorised market-data vendor (e.g. an authorised data vendor or exchange direct feed). None has been signed or purchased. |

No subscription was purchased, no vendor agreement accepted, and no paid
source was enabled.

---

## 4. What was delivered in code

### 4.1 Bounded range planning (`backend/app/services/candle_range.py`)

- `build_contract_candle_plan(expiry, interval, lookback_days, max_window_days)`
  returns a chronological list of contiguous, inclusive `CandleRangeChunk`
  windows.
- Bounded lookback before expiry: `CANDLE_CONTRACT_LOOKBACK_DAYS` (default
  **90** days) — long enough to cover the longest listed contract life
  without requesting an unbounded past.
- Provider-sized windows per interval: 28 days for minute intervals, 84 days
  for `1hour`, 365 days for `1day` (`DEFAULT_MAX_WINDOW_DAYS`).
- No chunk extends past expiry; no gaps or overlaps between chunks.
- Used by `backfill_orchestrator.py` (options backfill) and
  `daily_ingestion.py` (expired options refresh). Every chunk's `to_date` and
  `from_date` is passed in Upstox path order (`to_date` first).

### 4.2 Entitlement classification and fail-closed behaviour

- `upstox_client.py`: `ErrorCategory.ENTITLEMENT_REQUIRED` and
  `UpstoxEntitlementError` (with `error_code`). `UDAPI1149` and messages
  naming the required subscription are classified from both error responses
  and "success" envelopes. Entitlement failures are **not retried**.
- `backfill_orchestrator.py`: the first `UpstoxEntitlementError` stops the
  run, marks the checkpoint `ENTITLEMENT_REQUIRED`, sets run status
  `BLOCKED`, and records `entitlement_required`, `entitlement_error_code`
  and `entitlement_error` in the run metadata. No partial option rows are
  written for the blocked instrument; no further instruments are attempted.
- `daily_ingestion.py`: breaks the loop on the same error and appends an
  explicit `entitlement required (...)` message instead of retrying.

### 4.3 Adaptive rate limiter restored (`backend/app/services/rate_limiter.py`)

- Restored `RateLimiterConfig`, `RateLimiterMetrics` and the adaptive
  `GlobalRateLimiter`: semaphore-bounded concurrency, adaptive pacing
  interval that tightens on success and widens on 429, global cooldown from
  `retry_after` capped at `cooldown_max`, exponential cooldown for
  consecutive 429s, concurrency reduction at threshold, and recovery via
  `_maybe_increase_concurrency`.
- `configure_concurrency()` replaces the orchestrator's direct private
  writes; bounds are clamped to `min_concurrency..max_concurrency`.
- `snapshot().to_dict()` exposes only operational counters — no tokens or
  secrets.

### 4.4 Captured GEX Snapshots panel

- `GET /gex/snapshots` remains authenticated and owner-scoped
  (`owner_id = require_session(user)`). `GexSnapshotOut` now also exposes
  `dataSource` (provenance only — no connection secrets).
- Frontend: new tab **Captured Snapshots** on GEX Intelligence
  (`GexCapturedSnapshotsPanel`), symbol selector NIFTY/BANKNIFTY, expiry
  filter when multiple expiries exist, loading / empty / error / auth-error
  / stale (>24h) states, summary cards, desktop table and mobile cards.
- The panel states explicitly that rows are **discrete captures, not a time
  series**, and never merges them with reconstructed Historical GEX or live
  GEX. Missing values render `—`, never estimates.

### 4.5 Three distinct GEX concepts in the product

| Concept | Source | Where shown |
|---|---|---|
| Live GEX | Current option chain via entitled connection | Live GEX (`GET /gex/live`) |
| Captured GEX snapshots | Saved `gex_snapshots` rows (upload, analytics token, broker OAuth), owner-scoped | GEX Intelligence → **Captured Snapshots** |
| Reconstructed historical GEX | Derived from historical option candles + Greeks + NIFTY candles in `historical_gex` | GEX Intelligence → Historical GEX / Regime / Walls / Flip / Data Quality |

An empty Historical GEX tab means historical candles/Greeks have not been
collected — it is not filled from captured snapshots.

---

## 5. Alternatives considered

| Option | Suitable? | Licensing | Operational | Cost |
|---|---|---|---|---|
| Upstox expired candles with Upstox Plus | Yes, for **founder's private use only** | Private personal use; not redistributable | Simplest — existing client and pipeline | Subscription per account (founder decision) |
| Exchange-authorised market-data vendor (licensed historical option data) | Yes for multi-user product | Requires commercial licence | ETL/ingest adapter + storage; replaces Upstox as shared source | Commercial contract (founder approval) |
| NSE/BSE direct historical data files | Partial (bhavcopy has OI, not full historical Greeks) | Exchange terms; redistribution restricted | New loader + daily jobs | Low direct cost, licensing review needed |
| Public/synthetic candle generation | **Rejected** | n/a | n/a | Fabricated data — forbidden by invariants |
| Reusing other users' broker data | **Rejected** | Violates Upstox private-use and ownership isolation | n/a | n/a |

**Recommended direction:** keep the founder's private Upstox collection
(`source = 'upstox_private'`-style single-owner scope) separate from any
shared multi-user historical dataset, which should come from a licensed
vendor only after a commercial agreement is approved. Collection stays
opt-in and bounded (ADR-009).

---

## 6. Blockers and founder-only decisions

1. **Upstox Plus / expired-candle entitlement** — whether to subscribe on
   the founder's Upstox account. Until then the pipeline will return
   `BLOCKED` with `UDAPI1149`; that is the correct, honest state.
2. **Licensed vendor for shared multi-user history** — which vendor, and
   approval of the commercial terms. Not purchased or agreed.
3. **Verify which Neon branch Render staging actually uses** — compare the
   `DATABASE_URL` host/branch in the Render dashboard (`strikenova-api-staging`)
   against Neon project `gentle-field-42671929`/`br-old-lab-azh0l76s`
   without copying the secret into chat, files or logs. Do not write to an
   unverified database.
4. **Enable collection** — after 1–3 are resolved, explicitly set the opt-in
   flags in the target environment (never on startup) and run the bounded
   backfill described in `ISSUE_211_HISTORICAL_INGESTION_RUNBOOK.md`.

---

## 7. Revisit triggers

- Upstox changes entitlement or offers a redistributable data licence.
- A licensed vendor agreement is signed.
- The staging `DATABASE_URL` target is conclusively identified.
- The rate-limiter provider limits change (window sizes in
  `DEFAULT_MAX_WINDOW_DAYS` must be revisited).
