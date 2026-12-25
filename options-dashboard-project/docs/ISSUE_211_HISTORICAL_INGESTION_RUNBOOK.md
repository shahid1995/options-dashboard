# Historical Ingestion Operations Runbook (Issue #211)

**Scope:** bounded historical option-candle backfill, daily incremental
ingestion, entitlement failures, safe resume, and pre-enable checks.
**Status:** reflects implemented behaviour; collection flags remain disabled
by default.

---

## 1. Feature flags and configuration

| Setting | Default | Meaning |
|---|---|---|
| `CANDLE_BACKFILL_ENABLED` | `false` | Allow the bounded historical backfill orchestrator to run. Never triggered on app startup. |
| `IV_HISTORY_ENABLED` | `false` | Historical IV collection. |
| `GEX_HISTORY_ENABLED` | `false` | Historical GEX collection. |
| `GEX_CAPTURE_ENABLED` | `false` | Periodic/live GEX snapshot capture. |
| `CANDLE_CONTRACT_LOOKBACK_DAYS` | `90` | How many days before contract expiry the range planner starts. |

All flags are opt-in. Do not enable them in staging/production until §6 is
satisfied.

---

## 2. How the bounded historical backfill works

1. Contract specs are discovered/persisted (`contract_specs`).
2. For each contract, `build_contract_candle_plan(expiry, interval, lookback)`
   produces chronological, inclusive, contiguous chunks of at most
   provider-window size (28 days for minute intervals, 84 for `1hour`, 365
   for `1day`). The plan never extends past expiry and never starts before
   `expiry − CANDLE_CONTRACT_LOOKBACK_DAYS`.
3. Each chunk calls the Upstox expired-candle endpoint in path order
   `.../{to_date}/{from_date}` (both inclusive).
4. The orchestrator respects an adaptive `GlobalRateLimiter` — max
   concurrency capped (default ceiling 6, initial 2), pacing interval that
   tightens on success and widens on HTTP 429, global cooldown from
   `Retry-After` (capped), concurrency reduction after repeated 429s, and
   recovery after cooldown.
5. A checkpoint is written per pipeline/instrument (`ingestion_checkpoint`)
   and run metadata to `ingestion_log`.

### Daily incremental ingestion

`daily_ingestion` uses the same range planner for expired contracts that
newly need filling and appends an explicit error (and stops) on entitlement
failure.

---

## 3. Failure classification

| Category | How to recognise | Retried? | Action |
|---|---|---|---|
| **Entitlement missing** | `UpstoxEntitlementError`, error code `UDAPI1149`, run status `BLOCKED`, checkpoint `ENTITLEMENT_REQUIRED`, metadata `entitlement_required=true` | **No** | Do not retry blindly. Founder must confirm/add Upstox Plus or switch source. |
| **Authentication** | `UpstoxAuthenticationError` / 401 | No | Refresh/reconnect the token; never log the token. |
| **Rate limit** | HTTP 429 surfaced to limiter; cooldown widens; `rate_limit_429s` in `snapshot()` | Within limits by the limiter | Wait for cooldown; check `snapshot().to_dict()`. |
| **Source/transient** | `UpstoxNetworkError` / 5xx after retry policy | Per client `RetryPolicy` | Re-run; checkpoints let the run resume. |
| **Malformed request** | `UpstoxValidationError` (e.g. `UDAPI1005` invalid instrument key) | No | Fix the contract spec / instrument identity. |
| **Data quality** | Rows rejected in normalisation; counters in `data_completeness` / quality API | n/a | Inspect excluded rows; never coerce missing data to zero. |

Entitlement failures must never be disguised as transient errors, and a
`BLOCKED` run must not be reported as success.

---

## 4. Safe resume after interruption / blocking

1. Check the latest run: `ingestion_log` rows for the run and
   `ingestion_checkpoint` statuses.
2. If any checkpoint is `ENTITLEMENT_REQUIRED`, resolve entitlement first.
   Re-running without entitlement will simply block again (no partial rows).
3. Otherwise re-run the orchestrator; completed instruments are skipped via
   checkpoint/existing-data checks, and instruments with data are not
   re-downloaded. Inserts are idempotent (duplicate candles are skipped).
4. If the run was interrupted mid-instrument, that instrument has no
   partial success state — it is fetched again for its planned chunks.

---

## 5. Observability checklist

- Run result: `status` (`SUCCESS` / `SUCCESS_PARTIAL` / `BLOCKED` / `FAILED`),
  `rows_inserted`, `rows_skipped`, `errors`, `metadata.entitlement_required`.
- `GlobalRateLimiter.snapshot().to_dict()` → `concurrency`, `interval_s`,
  `cooldown_remaining_s`, `rate_limit_429s`, instruments totals.
- `GET /gex/data-quality` (authenticated) for table coverage — it reports
  counts; it does not fabricate data.

---

## 6. Before enabling collection in staging or production

1. Confirm the target database is the intended one (do **not** write to an
   unverified DB; compare the Render `DATABASE_URL` host/branch against the
   Neon branch without copying the secret anywhere).
2. Confirm the account entitlement for expired candles (or have the
   licensed-vendor source configured).
3. Run the backfill with a small, bounded slice first and inspect
   `ingestion_log` and `ingestion_checkpoint`.
4. Confirm `CANDLE_CONTRACT_LOOKBACK_DAYS` and window limits still match
   Upstox's current documented limits.
5. Only then enable `CANDLE_BACKFILL_ENABLED` in the chosen environment.
   Never enable automatic backfill on FastAPI startup.

---

## 7. What NOT to do

- Do not fill missing historical candles/Greeks/GEX with synthetic values or
  zero GEX.
- Do not merge captured `gex_snapshots` into `historical_gex`.
- Do not show one user's snapshots or broker data to another user.
- Do not log tokens, connection strings or credentials.
