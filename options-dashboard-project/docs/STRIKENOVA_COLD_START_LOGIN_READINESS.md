# StrikeNova — cold-start login readiness (frontend)

**Issue branch:** `fix/frontend-cold-start-login-readiness`
**Code commits:** `6a285dc1fb2743e471eeb7e3921551785e127266` (implementation), `d69b2e4c1221649f4ad7aea1ed393381e91a8010` (review follow-up: CORS-safe probe + thrown-HTTP-error classification) and `4e85c8f65f8e20e3757bf92d121a6b6432efcfae` (edge-case hardening: rejected status-200 / non-integer statuses), all on top of `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`.
**Status:** Implemented and verified locally on the frontend (source + tests only).
**Not done here:** the branch has not been pushed, no GitHub issue exists, and no Draft PR has been created — this environment has no GitHub credentials. Nothing was merged or deployed. Live Render cold-start behaviour has **not** been verified against a browser or staging deployment.

> **Post-publication update (2026-12-22):** Sections 1–6 below are retained as the original pre-publication record, so statements such as "not pushed", "no GitHub issue" and "no Draft PR" describe that earlier state only. The branch was subsequently pushed, issue [#201](https://github.com/shahid1995/options-dashboard/issues/201) and Draft PR [#202](https://github.com/shahid1995/options-dashboard/pull/202) were opened, and a CodeRabbit review of `b86e49c` raised four findings. Section 7 records their remediation. Nothing was merged, deployed or marked ready; the base branch was not modified.

---

## 1. Problem

The Render staging backend sleeps when idle and needs tens of seconds to boot. While it boots, the first sign-in requests either fail at the network layer or return `502`/`503`/`504`. The frontend treated those as final errors:

- **Google Sign-In**: clicking the button called `POST /auth/google/state` immediately. On a sleeping backend the call failed → "Failed to initialize Google Sign-In. Please try again." The user had to retry manually until the server happened to be awake.
- **Email/password sign-in, registration, forgot/reset password**: the single auth POST failed with "Could not reach the server. Check your connection and try again." on the first attempt.

The backend already exposes `GET /readiness` (`backend/app/main.py`), which checks the database (`SELECT 1`) and the token store and answers `200 {"status": "ready", ...}` only when both are usable, `503 {"status": "degraded", ...}` otherwise. `/health` is liveness only (the process can be alive before it can serve requests), so readiness is the correct signal. No backend change was required.

## 2. What changed (commits `6a285dc` + `d69b2e4` + `4e85c8f`)

Scope is strictly frontend source and tests — 6 files across the code commits, no backend, dependency-manifest, Vercel/Render/Google infrastructure, or production changes.

| File | Purpose |
|------|---------|
| `frontend/lib/backendReadiness.js` | Single uncached readiness probe + shared, bounded, cancellable polling coordinator (`ensureBackendReady`) |
| `frontend/lib/googleAuthFlow.js` | Google redirect flow controller: readiness → one `POST /auth/google/state` → redirect |
| `frontend/components/public/AuthModal.js` | Thin UI wiring: Google button phases, waking status, email/register/forgot/reset readiness guard, unmount/close cancellation |
| `frontend/lib/backendReadiness.test.js` | 39 tests for probe classification, CORS-safe headers, thrown-error edge cases, retry budget, single-flight, cancellation, timers |
| `frontend/lib/googleAuthFlow.test.js` | 18 tests for the Google flow, exactly-once state POST, no replay, dedupe, cancellation |
| `frontend/components/public/AuthModal.googleConfig.test.js` | 2 SSR tests for the configured / not-configured Google button |

### Readiness coordinator (`backendReadiness.js`)

- Issues **only** `GET /readiness` through the existing axios instance with:
  - `params: { _ts: Date.now() }` — a unique cache-busting query parameter on every probe, so neither the browser nor an intermediary serves a stale "ready"/"unavailable" answer. **No custom request headers are sent**: `Cache-Control`/`Pragma` are not CORS-safelisted and are not in the backend's `allow_headers` (`["Content-Type", "X-Session-Id"]`), so they would fail the preflight and make every real-browser probe look like a network failure. Without them the probe carries only axios' default `Accept`, keeping it a CORS-simple request (an independent review caught the header problem; fixed in `d69b2e4`).
  - `validateStatus: () => true` (statuses are classified locally, never flattened into "network error" by axios),
  - per-request `timeout` + a private abort controller,
  - `withCredentials: false` — the probe needs no session and sends no cookies; no business records are read or written.
- **Classification:** `200` → ready. `502`/`503`/`504` → retryable (`unavailable`). No response / timeout → retryable (`network` / `timeout`). Any other HTTP status (`400`, `401`, `403`, `404`, `500`, …) → **non-retryable** `BackendReadinessError` (`code: "http_error"`, `status` preserved, server `detail` used when present, otherwise "Server readiness check failed (HTTP N)."). A rejected/thrown error that nevertheless carries an HTTP status (`error.response.status` or numeric `error.status`) is classified by that same status rule in both the probe and the coordinator, so a genuine HTTP error can never be retried or shown as a network failure.
- **Bounds:** default policy `totalBudgetMs: 90000`, `attemptTimeoutMs: 10000`, delays `1s → 2s → 4s → 8s → 8s…` (`initialDelayMs 1000`, `maxDelayMs 8000`, factor 2). Each attempt's timeout is clamped to the remaining budget. When the budget is exhausted the wait rejects with `code: "cold_start_timeout"` and a manual retry can start a new wait.
- **Single-flight:** concurrent `wait()` callers share one polling loop, so double clicks never double traffic. `onWaking` fires at most once per waiter, only after a retryable "not ready" answer (a waiter that joins an already-waking loop is notified immediately).
- **Cancellation:** each waiter has its own `AbortSignal`. Aborting one waiter rejects only that waiter with `code: "aborted"`; the shared loop keeps running for others. When the last waiter leaves, the shared loop is aborted, its sleep timer is cleared, and no further probes or callbacks occur. Every timer is cleared on success, failure and cancellation.

### Google flow (`googleAuthFlow.js`)

- Missing `NEXT_PUBLIC_GOOGLE_CLIENT_ID` → rejects immediately with `Google Sign-In not configured.`; no readiness probe, no state POST, no navigation.
- Otherwise: readiness wait (UI phase `checking` → `waking` on retryable failure) → **one** `POST /auth/google/state` via the existing `getGoogleState()` export → redirect to `https://accounts.google.com/o/oauth2/v2/auth` with the unchanged contract (`client_id`, `redirect_uri = window.location.origin`, `response_type=id_token`, `scope=openid email profile`, backend `state`, backend `nonce`, `prompt=select_account`).
- The state POST is guarded by a `stateRequested` flag and is **never** retried or replayed — on network or HTTP failure the flow rejects and only a new user click starts a new attempt. A readiness-time `cold_start_timeout` or HTTP error propagates unchanged and no state POST is made.
- Concurrent clicks return the same in-flight promise (one readiness wait, one state POST, one navigation).
- `cancel()` (called on unmount/close) aborts the readiness wait, suppresses navigation and all later phase/waking callbacks, and leaves the controller able to serve a later click. `dispose()` additionally disables the controller.
- Navigation is only attempted when `state` and `nonce` are non-empty strings and an origin exists; a malformed state response fails with `Failed to initialize Google Sign-In. Please try again.` and does not redirect.
- A state-POST HTTP error is surfaced as `state_request_http_error` with the status and server detail (or "Could not start Google Sign-In (HTTP N)…"), distinct from a no-response failure (`state_request_network_error`). Neither is retried.

### AuthModal wiring

- `GoogleSignInButton` owns a controller, disables the button while busy, shows a `role="status"` line (`Checking server…` / `Waking the staging server…` / `Redirecting to Google…`), reports errors through the modal's existing error banner, and calls `flow.cancel()` on unmount so no stale state update or navigation happens after close.
- Email/password sign-in, registration, forgot-password and reset-password each `await ensureBackendReady(...)` **before** their single existing API call. While waiting, the modal shows `Waking the staging server…` in a `role="status"` block (`data-testid="auth-waking"`). The auth POST itself is not retried by the frontend. Closing the modal or unmounting aborts the wait (via an `AbortController` aborted on close/unmount) and post-await state updates are gated on a mounted/current check, so a closed modal cannot proceed into an auth POST.
- The existing SSR-only rendering and `NEXT_PUBLIC_APP_URL` handoff behaviour are unchanged. Session transport remains the HttpOnly `strikenova_session` cookie (`withCredentials: true` on auth calls); nothing is written to storage, no credential is placed in a URL, and the only URL parameters added are the OAuth ones already used plus the readiness cache-buster.
- The unused `onSuccess`/`loginGoogle` branch on the Google button (the redirect flow never called it) was removed; `loginGoogle` remains exported from `lib/api.js` and is still used by the callback handling elsewhere.

## 3. Test coverage map

All required scenarios are covered with deterministic stubs and fake timers (no network, no real 90 s waits).

| Scenario | Test |
|----------|------|
| Ready immediately | `backendReadiness.test.js` › "resolves immediately when the backend is ready"; `googleAuthFlow.test.js` › "waits for readiness, posts state exactly once, and redirects…" |
| Unavailable → ready | "waits through 502/503/504 with increasing delays and resolves once ready"; Google › "shows waking while the backend starts, then posts state once and redirects" |
| Never ready → error after budget | "gives up with a cold-start timeout at the total budget when never ready"; Google › "fails with a cold-start error after the budget, calls no state POST, and allows manual retry" |
| Manual retry | "allows a manual retry after the budget is exhausted"; Google › same test + "a cancel followed by a fresh click starts a new attempt" |
| Exactly-once state POST | Google › "posts state exactly once even after several failed readiness probes"; "waits for readiness, posts state exactly once…" |
| No replay of auth POSTs | Google › "does not retry a network-failed state POST…"; "surfaces a genuine HTTP error from the state POST…" (advances 5 minutes and asserts call count unchanged); "does not replay the state POST when navigation throws" |
| Missing client ID message | Google › "reports the missing client id message and makes no requests"; `AuthModal.googleConfig.test.js` fallback render |
| 401/non-retryable is not a cold start | "does not retry a non-retryable HTTP status (401/403/404/500)…"; "does not mask a genuine HTTP error as a network error"; Google › "surfaces a non-retryable readiness HTTP error without waking or posting state" |
| 502/503/504 retried | `probeBackendReadiness` `it.each([502, 503, 504])`; coordinator backoff test; "still retries a thrown error that carries a retryable 503 status"; Google cold-start tests |
| CORS-safe probe | "adds no headers the backend CORS allow-list rejects (no Cache-Control/Pragma preflight failure)"; "sends a cache-busted, cookie-free GET /readiness…" (asserts `config.headers` is absent); default axios-client test asserts only `Accept`/`Content-Type` defaults reach the adapter; "uses a fresh cache-busting timestamp on every probe" |
| Thrown-error edge cases | "never treats a rejected request carrying status 200 as ready"; "ignores non-integer or non-positive thrown status values and falls back to network" |
| Concurrent clicks deduped | "dedupes concurrent callers into one polling loop"; Google › "dedupes concurrent clicks…"; "dedupes clicks while the state POST is already in flight" |
| Unmount/cancellation, no stale updates | "cancels only the caller that aborted…"; "stops polling, clears timers, and does not notify wake after the last waiter cancels"; Google › "cancels during cold-start readiness…"; "cancels while the state POST is in flight…" |
| Timer cleanup | `vi.getTimerCount() === 0` assertions after success, timeout, non-retryable error, cancellation, probe timeout and in the singleton test |
| Email/password contract unchanged | Existing `tests/auth-flow.test.js`, `components/public/AuthModal.test.js`, `lib/api.test.js`, `lib/useAuth*.test.js`, `lib/session-transport.test.js` all pass; the readiness call sits in front of the same single `loginEmail` / `registerAccount` / `forgotPassword` / `resetPassword` calls |

Notes on "fail without the protection": the tests are written as behavioural assertions, not snapshots — e.g. the no-replay test advances fake timers by five minutes and asserts `requestState` was called exactly once; the budget test asserts rejection with `cold_start_timeout` and `vi.getTimerCount() === 0`; the dedupe tests assert `probe`/`requestState` call counts of 1 for concurrent callers. Removing the single-flight guard, the state-POST guard, the retry classification, or the timer cleanup makes the corresponding assertion fail. The interactive DOM behaviour of `AuthModal` itself is not unit-tested because the project has no jsdom/testing-library dependency and dependency-manifest changes are out of scope; its logic is covered through the two plain-JS modules plus SSR tests.

## 4. Verification performed

Environment: Linux workspace, Node v24.24.0, npm 11.21.3. Commands run in `options-dashboard-project/frontend` unless noted.

| Check | Command | Result |
|-------|---------|--------|
| Install | `npm ci --no-audit --no-fund` | 147 packages installed, lockfile unchanged |
| New focused tests | `npx vitest run lib/backendReadiness.test.js lib/googleAuthFlow.test.js components/public/AuthModal.googleConfig.test.js` | **59 passed** (39 + 18 + 2) |
| Auth/API/session regression set | `npx vitest run tests/auth-flow.test.js components/public/AuthModal.test.js lib/api.test.js lib/session-transport.test.js lib/useAuth.test.js lib/useAuth.behavior.test.js` | **6 files / 90 passed** |
| Full frontend suite | `npx vitest run` | **92 files / 2,006 passed**, exit 0 (baseline: 89 files / 1,947 passed → +3 files / +59 tests) |
| Production build | `NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=https://strikenova-api-staging.onrender.com NEXT_PUBLIC_GOOGLE_CLIENT_ID=test-client-id.apps.googleusercontent.com npx next build` | Compiled successfully, 25/25 static pages, exit 0 (run after `4e85c8f`) |
| Diff hygiene | `git diff --check`, `git show --name-only 6a285dc`, `git show --name-only d69b2e4`, `git show --name-only 4e85c8f` | clean; only `options-dashboard-project/frontend/{lib,components/public}/…` files |
| Lint | — | `package.json` has no lint script and no ESLint config exists in the frontend; nothing to run |

`npx next build` runs Next's own lint/type-validity phase; it reported no errors.

### Independent review of `6a285dc`

A separate reviewer audited the first commit against the task requirements and returned **CHANGES REQUESTED** with one blocker and several minor/nit observations. All findings were addressed or explicitly recorded:

1. **Blocker — CORS preflight on the probe headers (fixed in `d69b2e4`).** `Cache-Control`/`Pragma` request headers are not CORS-safelisted and the backend only allows `Content-Type` and `X-Session-Id`; in a real browser every readiness probe would have failed preflight and looked like a network error, timing out after ~90 s even on a warm backend. The headers were removed; cache-busting relies on the unique `_ts` query parameter. Tests now assert that only axios' default headers are sent.
2. **Minor — thrown errors carrying an HTTP status (fixed in `d69b2e4`).** Both `probeBackendReadiness` and the coordinator now classify `error.response.status` / numeric `error.status` with the same 502/503/504-vs-everything-else rule; tests added for thrown 500 (non-retryable, no waking) and thrown 503 (retried).
3. **Minor — component-level behaviour untested.** The readiness/Google logic and cancellation paths are covered in the plain-JS modules with fake timers; the interactive DOM wiring inside `AuthModal` (email wait, close-aborts-wait) is not unit-tested because the project has no jsdom/testing-library dependency and dependency-manifest changes are excluded from scope. SSR tests cover the configured/not-configured Google button.
4. **Nit — the state POST itself cannot be aborted on close.** `getGoogleState()` takes no signal, so closing the modal during the POST suppresses navigation and callbacks but the in-flight request completes server-side. No replay occurs and no stale UI update happens; left as-is to avoid touching the API client contract.
5. **Nit (pre-existing) — resend-verification bypasses readiness.** The resend link inside the verification panel is not in the enumerated login/register/forgot/reset set and was left unchanged; on a cold backend it still shows its generic failure copy.

### Second review pass (`c2101f0`) — verdict: PASS

The same reviewer re-audited `d69b2e4` and `c2101f0` and returned **PASS**, confirming the CORS blocker and thrown-status finding were fixed, the tests meaningful, the docs accurate, and the scope clean (7 files, frontend source/tests + docs only). Three non-blocking notes remained; two were cleaned up in `4e85c8f` and the third was a doc wording fix committed with this doc:

- **Minor — a rejected probe carrying status 200 was treated as ready by the probe but as an error by the coordinator (fixed in `4e85c8f`).** The probe now converts a `ready` classification reached through a rejection into a non-retryable `http_error` (`"Server readiness check failed (HTTP 200)."`); test added.
- **Nit — `statusFromThrownError` accepted `NaN` and ignored numeric strings (fixed in `4e85c8f`).** Only positive integers are honoured now; `NaN`/`0` fall back to the retryable `network` classification; test added.
- **Nit — stale test name in the coverage map (fixed in this doc).** Replaced with the actual test names; added a row for the thrown-error edge cases.

## 5. Not verified / excluded

- **Live cold start on Render / browser E2E**: not exercised. No staging deployment, Render API token, or browser is available here, and the branch has not been pushed. The 90 s budget and polling behaviour are verified only against stubbed probes and fake timers. The CORS behaviour was checked against the backend's `CORSMiddleware` configuration (`allow_headers=["Content-Type", "X-Session-Id"]`) and by asserting the probe sends only axios' default headers; a maintainer should still confirm in a browser against staging after the backend has idled to sleep.
- **Vercel environment values** (`NEXT_PUBLIC_GOOGLE_CLIENT_ID`, `NEXT_PUBLIC_API_URL`): cannot be read without Vercel access. The earlier finding stands: the client ID variable is targeted at Production only, and the staging custom domain serves a `target: production` deployment built from `main`, so the target is not itself a defect; actual values are unverified. The missing-client-ID path now fails fast with the existing config message and makes no requests.
- **Backend OOM investigation**: out of scope for this frontend fix. The prior investigation established no confirmed defect and explicitly did **not** establish the root cause of the Render 512 MiB OOMs; no backend change is included.
- **No keep-alive / cron / external monitoring** was added (explicitly excluded by the task).
- **GitHub publication**: no GitHub token or `gh` CLI is present in this environment, so the issue, push and Draft PR below have not been performed.

## 6. GitHub handoff

### Suggested issue title

```
Staging sign-in fails while Render backend cold-starts (frontend should wait for /readiness)
```

### Suggested issue body

```markdown
## Problem
When the Render staging backend has idled and is booting, the first sign-in attempt fails:

- Google Sign-In calls `POST /auth/google/state` immediately and shows "Failed to initialize Google Sign-In. Please try again."
- Email/password sign-in, registration, forgot/reset password show "Could not reach the server. Check your connection and try again."

The backend already exposes `GET /readiness` (DB `SELECT 1` + token store; 200 only when both work, 503 while degraded/booting; `/health` is liveness only). The frontend never waited for it.

## Expected behaviour
1. On Google click: check `/readiness`; while not ready show `Waking the staging server…`; retry with bounded backoff (≈90 s total ceiling, bounded per-request timeout); once ready call `POST /auth/google/state` exactly once and redirect to Google with the existing `state`/`nonce`.
2. Retry only no-response/timeouts and 502/503/504. Do not retry 400/401/403/404/500 or arbitrary errors, and never present genuine HTTP errors as network failures.
3. Never replay auth POSTs (Google state, email login/register, forgot/reset). Manual retry stays available.
4. Readiness probe must be safe (no business records), uncached, deduplicated across concurrent callers, and cancellable on unmount/close.
5. Preserve the OAuth state/nonce contract, the HttpOnly `strikenova_session` cookie transport, CORS/CSRF behaviour, and no credentials in storage/URLs/logs.
6. Reuse the readiness wait before email/password login/register/forgot/reset.

## Scope
Frontend source and tests only. No backend, dependency-manifest, Vercel/Render/Google, or production changes. No keep-alive/cron/monitoring.

## Acceptance
- Focused tests cover: ready immediately; unavailable→ready; never ready→error at budget; manual retry; exactly-once state POST; no replay; missing client ID message; 401/non-retryable is not a cold start; 502/503/504 retried; concurrent clicks deduped; unmount/cancellation with no stale updates; timer cleanup.
- Existing auth/OAuth/session/logout tests pass; full frontend suite passes; `next build` passes.
- Manual browser check against a sleeping staging backend (requires deploy access; not done in the local environment).
```

### Suggested Draft PR

- **Base:** `feat/strikenova-day35-portfolio-intelligence` (the current staging branch; retarget to `main` if maintainers prefer)
- **Head:** `fix/frontend-cold-start-login-readiness`
- **Title:** `fix(frontend): wait for backend readiness before auth on cold start`
- **Draft:** yes — do not merge or deploy from this PR until reviewed and live-verified.

```markdown
## Summary
Frontend-only fix for sign-in failures while the Render staging backend is waking from sleep.

- Add `frontend/lib/backendReadiness.js`: cache-busted `GET /readiness` probe (unique `_ts` query param, no custom headers so it stays CORS-simple, cookie-free with `withCredentials: false`) plus a shared single-flight wait with a ~90 s budget, 10 s per-attempt cap, 1/2/4/8 s backoff, per-waiter `AbortSignal`, and full timer cleanup. Retries only no-response/timeout/502/503/504; other HTTP statuses (including thrown errors that carry a status) become non-retryable `http_error` errors with the status preserved.
- Add `frontend/lib/googleAuthFlow.js`: readiness → UI `Waking the staging server…` → single `POST /auth/google/state` (never retried or replayed) → redirect to Google with the existing `state`/`nonce`/`redirect_uri` contract. Concurrent clicks share one attempt; `cancel()`/unmount aborts the wait and suppresses navigation/stale callbacks.
- Update `frontend/components/public/AuthModal.js`: Google button phases and status line; email/password sign-in, registration, forgot-password and reset-password await readiness before their single existing POST; waking status block; close/unmount cancels the wait.

## Scope / non-goals
- Files: `frontend/lib/backendReadiness.js`, `frontend/lib/googleAuthFlow.js`, `frontend/components/public/AuthModal.js` and three test files.
- No backend, dependency-manifest, Vercel/Render/Google, or production changes. No keep-alive/cron/monitoring. No merge/deploy in this PR.

## Verification
- `npx vitest run lib/backendReadiness.test.js lib/googleAuthFlow.test.js components/public/AuthModal.googleConfig.test.js` → 59 passed (39 + 18 + 2)
- Full `npx vitest run` → 92 files / 2,006 passed (baseline 89 / 1,947)
- `NEXT_PUBLIC_API_URL=https://strikenova-api-staging.onrender.com NEXT_PUBLIC_GOOGLE_CLIENT_ID=test-client-id.apps.googleusercontent.com npx next build` → success (25/25 pages)
- No lint script exists in the frontend `package.json`.
- Independent review of `6a285dc` returned one blocker (probe CORS headers), fixed in `d69b2e4`; the probe now adds no custom headers, so it stays a CORS-simple GET (cache-busting via `_ts`). Re-review of `c2101f0` returned PASS; its remaining edge-case notes were cleaned up in `4e85c8f`.

## Not verified
- Live Render cold start / browser E2E: not performed (no deploy access; branch is local). Needs a manual check after the staging backend idles.
- Vercel env values for `NEXT_PUBLIC_GOOGLE_CLIENT_ID` could not be inspected. Missing client ID fails fast with "Google Sign-In not configured." and makes no requests.
- Interactive DOM behaviour of `AuthModal` (email wait, close-aborts-wait) is covered by module-level tests and code review only; no jsdom/testing-library is installed and dependency changes are out of scope.

## Rollback
Revert this commit; it only changes frontend auth flow code and tests. No data or infrastructure state is touched.
```

### Commands to publish (maintainer with GitHub access)

```bash
cd /home/ubuntu/project/repo
git push -u origin fix/frontend-cold-start-login-readiness

# Create the issue (save the body above to /tmp/issue.md first), then open the Draft PR:
gh issue create \
  --repo shahid1995/options-dashboard \
  --title "Staging sign-in fails while Render backend cold-starts (frontend should wait for /readiness)" \
  --body-file /tmp/issue.md

gh pr create --draft \
  --repo shahid1995/options-dashboard \
  --base feat/strikenova-day35-portfolio-intelligence \
  --head fix/frontend-cold-start-login-readiness \
  --title "fix(frontend): wait for backend readiness before auth on cold start" \
  --body-file /tmp/pr.md
```

Then: wait for CI, have a reviewer inspect the Draft PR, and perform the manual cold-start check on staging before any merge/deploy decision.

---

## 7. CodeRabbit review remediation (post-publication)

**Base reviewed commit:** `b86e49ccc3c460ce16901fe4651d54e988f85998` (PR #202 head at review time, on base `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`).
**Code commit:** `daf03a83202a71a054a3ea4a7368cdb984b9f474` (`fix(frontend): keep email login handoff and reset state consistent`), followed by this documentation commit. The five original commits remain ancestors; history was not rewritten.
**Scope:** frontend source/tests plus this document only. No backend, schema, dependency, infrastructure or production changes; no merge/deploy/mark-ready. OpenCodeReview was excluded from remediation per founder direction.

### 7.1 Findings and disposition

| # | CodeRabbit finding (review 6459074141) | Disposition |
|---|----------------------------------------|-------------|
| A | Email login could establish a backend session after modal close while the frontend skipped the dashboard handoff (the aborted readiness controller suppressed `handleAuthSuccess`), leaving the user on the public page with an active HttpOnly session cookie. | **Fixed** in `daf03a8`. |
| B | Reset form `finally` cleared `waking`/`loading` without checking that it still owned the current submission, so an old attempt settling could clear a newer submission's state. | **Fixed** in `daf03a8`. |
| C | `GET /readiness` performs operational-event DB work while degraded; independent browsers repeat it. | **Confirmed by static backend analysis; unchanged in this frontend PR.** Follow-up recommendation recorded in §7.3. |
| D | Readiness wait can consume the reset token's remaining lifetime; the modal should make a fresh-link request clear when a token is rejected, using the real TTL. | **Fixed** in `daf03a8` for the AuthModal reset form. |

#### A. Email login after POST dispatch (`frontend/lib/emailLoginFlow.js`, `AuthModal.js`)

- A per-attempt `AbortController` governs readiness **only until** the credentialed `POST /auth/login-email` is dispatched.
- **Close/unmount during preflight:** the readiness wait is aborted, the attempt is cancelled, and no login POST is sent.
- **Close/unmount after dispatch:** the single POST is kept alive (no replay), UI callbacks (`waking`/error) are suppressed while hidden, and a successful response still invokes the handoff exactly once (modal closed, `onAuth`, or `/dashboard` navigation, including `NEXT_PUBLIC_APP_URL`). If the 400 ms success delay is interrupted by close/unmount, the handoff completes immediately.
- **Reopen while pending:** the modal restores the busy state and a pending notice (`Completing sign-in…`, `auth-login-pending`); a second login start is rejected with `code: "already_pending"` and sends no readiness probe or POST. Google, email submit, reset submit and forgot/register submits are guarded/disabled while a login or handoff is pending.
- **Stale attempts:** each run verifies it is still the active, non-settled run and owns its controller before emitting any callback or releasing the active slot; a cancelled/settled attempt cannot overwrite newer state or consume a newer attempt's handoff. A success is emitted at most once (`successDelivered`). No retry/replay and no extra session-reconciliation request was needed once the handoff is consistent.
- Focused tests (`lib/emailLoginFlow.test.js`, 8 tests) cover close-before-POST, close-after-dispatch handoff once, hidden UI suppression, reopen behaviour, overlapping starts, stale preflight vs newer attempt, readiness failure without POST, and single failed-POST reporting/no replay.

#### B. Reset submission ownership (`frontend/lib/resetPasswordFlow.js`, `AuthModal.js`)

- Every reset submission creates its own run + `AbortController`; a newer submission supersedes (aborts) the older one.
- Only the current run emits `onWaking`/`onSuccess`/`onError`. The module's `finally` releases the active slot only when `activeRun === run`, so a superseded attempt settling late neither clears newer ownership nor clears the newer submission's `waking`/`loading` state (the component only clears those via the owning run's callbacks).
- Modal close/unmount cancels the flow; the reset POST is sent at most once and never replayed. The reset button/handler also ignores submissions while a login or reset is already active.
- Focused tests (`lib/resetPasswordFlow.test.js`) cover superseded-A vs waking-B with late A settlement, late suppress of A's success/error after B starts, cancel before POST, single error/no replay, readiness error without POST, and success releasing ownership.

#### D. Reset-token expiry guidance (`frontend/lib/resetPasswordFlow.js`, `AuthModal.js`)

- **Real TTL from backend source:** `backend/app/config.py` defines `PASSWORD_RESET_TTL_MINUTES: int = 60`, used by `create_reset_token`; `consume_reset_token` requires `used_at IS NULL` and `expires_at > now`. Tokens are single-use; issuing a new token invalidates prior active ones.
- **Backend response contract:** `POST /auth/account/reset-password` returns HTTP **400** with the single detail `Invalid or expired reset token` for invalid, expired, already-used and missing-user tokens; password validation failures return HTTP **422** with their own detail. Network/readiness failures carry no HTTP response.
- **UI mapping:** only `error.response.status === 400` from the reset POST is mapped to: “This reset link is invalid, expired, or has already been used. Reset links are valid for 60 minutes — request a new password-reset link and try again.” (`PASSWORD_RESET_TTL_MINUTES = 60` mirrors the backend default.) HTTP 422 detail, network copy, readiness errors and other statuses keep their existing wording and are never reported as an expired token. Tests cover 400, 422, network, readiness timeout, 401/500 and missing-message fallback.
- The emailed-link page (`EmailTokenClient.js`) already tells the user to request a new reset email on HTTP 400; it was left unchanged.

### 7.2 Verification for the remediation (`daf03a8`, run in `options-dashboard-project/frontend`)

| Check | Command | Result |
|-------|---------|--------|
| New focused tests | `npx vitest run lib/emailLoginFlow.test.js lib/resetPasswordFlow.test.js` | **2 files / 20 passed** (8 + 12) |
| Auth/UI regression set | `npx vitest run tests/auth-flow.test.js components/public/AuthModal.test.js components/public/AuthModal.googleConfig.test.js lib/api.test.js lib/session-transport.test.js lib/useAuth.test.js lib/useAuth.behavior.test.js components/AuthGate.test.js` | **8 files / 99 passed** |
| Full frontend suite | `npx vitest run` | **94 files / 2,026 passed**, exit 0 (baseline at `b86e49c`: 92 files / 2,006 passed → +2 files / +20 tests) |
| Production build | `NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=https://strikenova-api-staging.onrender.com NEXT_PUBLIC_GOOGLE_CLIENT_ID=test-client-id.apps.googleusercontent.com npx next build` | Compiled successfully, **25/25** static pages, exit 0 |
| Diff hygiene | `git diff --check` | clean |

Interactive DOM wiring inside `AuthModal` is still not unit-tested at the DOM level (no jsdom/testing-library dependency; dependency changes are excluded). The race/ownership behaviour is covered by the extracted flow modules above, and SSR/static AuthModal tests still pass.

### 7.3 Readiness endpoint operational-event analysis (finding C — backend, read-only)

**Method:** static inspection of the backend source at `b86e49c`; no backend code changed, no live staging/DB run, no backend tests executed for this frontend PR. Runtime latency/pool behaviour below is inferred from configuration, not measured.

**Observed in source:**

- `backend/app/main.py` (`/readiness`, lines 427–488): runs a DB `SELECT 1` through `engine.connect()` and a token-store check (`get_session_count()` returns the length of the in-process `_sessions` dict under a lock; no DB access). If both are ok, it returns 200 and skips all event work.
- If any check failed, it opens a **new** `SessionLocal()`, loops every degraded component calling `operations.record_readiness_degradation(...)`, then `db_session.commit()` and `close()`. The entire block is wrapped in `try/except Exception: pass`, so an event-path failure never changes the returned status — the response is still 503 whenever `all_ok` is false (200 on recovery, skipping the block).
- `backend/app/services/operations.py` (`record_readiness_degradation`): publishes a platform-scoped event (`event_type="readiness.degraded"`, `severity="critical"`, `user_scope=None`, `dedup_key=f"readiness.degraded:{component}"`).
- `backend/app/services/notifications.py` (`publish`, lines 240+): before inserting, `_dedup_exists` runs a `SELECT` on `NotificationEvent` filtered by `dedup_key`, `occurred_at >= now - 300 s` (`DEDUP_WINDOW_SECONDS = 300`), and for platform events `user_scope IS NULL`; migration `d46aa0000001` defines index `ix_notification_events_scope_dedup`. A dedup hit returns the existing event with **no insert/delivery**, but the SELECT and later session commit still happen. A miss inserts, flushes, and stages channel delivery (in-memory capture + log channel; delivery fires only on commit). Thus a new event is created at most once per degraded component per 300 s window, but the DB lookup still runs for every degraded `/readiness` call, and independent browsers/tabs each call `/readiness` (browser-local single-flight only dedupes within one tab's readiness wait).
- **When the DB is down:** the initial `SELECT 1` fails, then the event block opens another session and issues the dedup SELECT against the same unavailable DB; it will most likely fail too and be swallowed, but this adds a second DB interaction on the degraded path. Runtime Postgres engine options (`backend/app/db.py`) are `pool_size=5`, `max_overflow=10`, `pool_timeout=30`, `pool_recycle=1800`, `pool_pre_ping=True`; no explicit `connect_timeout` appears in those options, so a connect attempt can wait on the driver/pool default. Exact staging latency was not measured.
- **Token-store-only degradation** (hard to trigger because it is in-memory, but statically possible if DB check passes and the token-store check raises): the DB is healthy, so the event path performs the dedup SELECT and, if outside the 300 s window, an insert/commit/delivery.
- **Recovery:** once both checks pass, `/readiness` returns 200 without entering the event block.

**Risk summary:** failure to publish never masks the readiness result (still 503), and dedup bounds new inserts to one per component per 300 s. The remaining concern is that every degraded readiness probe from any browser performs synchronous DB work on the database that auth/recovery depend on, and when the DB itself is failing, a second DB session/query is attempted on the 503 path. This is a backend design issue, not a reason to replace `/readiness` with `/health` (which is liveness-only).

**Recommended backend follow-up (separate issue/PR, not implemented or filed here):**

1. Decouple the browser wake-up signal from operational-event publication: emit readiness degradation events from a backend-owned transition/background path or an in-process throttled emitter, rather than synchronously inside every `/readiness` request.
2. If publication stays in-request, skip event work when the database check itself failed (no second DB session while DB is unavailable), use non-blocking/bounded publication, and preserve the `/readiness` status/body contract.
3. Add backend tests for: DB-down readiness returning 503 promptly without a second DB session/publish attempt; token-store degradation emitting at most one event per window; recovery returning 200 without event work.
4. No existing equivalent GitHub issue was found during the read-only check (searched issue titles/bodies for readiness operational event/degraded terms; #92 is the closed Day 46 notifications work, #201 is this cold-start issue, #176 is unrelated).

### 7.4 Remaining limitations

- Live browser/staging cold-start verification (including close-during-login against a real backend) has still **not** been performed; no staging or browser access is available in this workspace.
- Vercel environment values (`NEXT_PUBLIC_GOOGLE_CLIENT_ID`, `NEXT_PUBLIC_API_URL`) remain unverified.
- Interactive DOM behaviour is verified through extracted flow modules and SSR tests only; no jsdom/testing-library dependency was added.
- Finding C is documented but intentionally left for a backend follow-up; no backend files, schema, dependencies or infrastructure were touched.
- Render 512 MiB OOM remains a separate, unproven investigation.
