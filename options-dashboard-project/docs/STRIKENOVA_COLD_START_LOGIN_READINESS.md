# StrikeNova — cold-start login readiness (frontend)

**Issue branch:** `fix/frontend-cold-start-login-readiness`
**Code commits:** `6a285dc1fb2743e471eeb7e3921551785e127266` (implementation), `d69b2e4c1221649f4ad7aea1ed393381e91a8010` (review follow-up: CORS-safe probe + thrown-HTTP-error classification) and `4e85c8f65f8e20e3757bf92d121a6b6432efcfae` (edge-case hardening: rejected status-200 / non-integer statuses), all on top of `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`.
**Status:** Implemented and verified locally on the frontend (source + tests only).
**Not done here:** the branch has not been pushed, no GitHub issue exists, and no Draft PR has been created — this environment has no GitHub credentials. Nothing was merged or deployed. Live Render cold-start behaviour has **not** been verified against a browser or staging deployment.

> **Post-publication update (2026-12-22):** Sections 1–6 below are retained as the original pre-publication record, so statements such as "not pushed", "no GitHub issue" and "no Draft PR" describe that earlier state only. The branch was subsequently pushed, issue [#201](https://github.com/shahid1995/options-dashboard/issues/201) and Draft PR [#202](https://github.com/shahid1995/options-dashboard/pull/202) were opened, and a CodeRabbit review of `b86e49c` raised four findings. Section 7 records their remediation. Section 8 records the final verification closeout at code SHA `bfab5caaf0f63832527db8ecf616392b5cee5822` and reconciles commit-specific counts. Nothing was merged, deployed or marked ready; the base branch was not modified.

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

- `GoogleSignInButton` owns a controller, disables the button while busy, shows a `role="status"` line (`Checking server…` / `Waking the staging server…` / `Redirecting to Google…`), reports errors through the modal's existing error banner, and calls `flow.cancel()` in a passive unmount effect so later phase/waking callbacks are suppressed. *(Correction, see §8.4 finding 1 and §8.6: because this is a passive effect, cancellation is not synchronous; a narrow window exists where completion of the readiness wait between the close commit and the cleanup can still POST `/auth/google/state` and navigate. This is not a regression versus base, which had no cancellation at all.)*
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

> **Commit-specific historical record.** This table describes `daf03a8` (and the doc commit `45806f1`). It is superseded for current verification by §8, which was run at the final code SHA `bfab5caaf0f63832527db8ecf616392b5cee5822`. In particular, the "20 passed (8 + 12)" row is correct for `daf03a8`; `bfab5ca` adds one test to each of the two flow test files, making the focused set 22 (9 + 13) and the full suite 2,028. The synchronous modal-close cancellation fix belongs to `bfab5ca`, not `daf03a8`.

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

---

## 8. Final verification closeout (`bfab5ca`)

**Final code verification SHA:** `bfab5caaf0f63832527db8ecf616392b5cee5822` (`fix(frontend): cancel pre-POST readiness synchronously on modal close`), the 8th commit on `fix/frontend-cold-start-login-readiness`, on base `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`. The branch still has its original 8 commits; none were squashed, rebased, amended or force-pushed. PR [#202](https://github.com/shahid1995/options-dashboard/pull/202) remained **open, Draft (not ready), unmerged** throughout.

Sections 1–7 are retained as historical records and describe earlier commits:

| Section | Commit it describes | Key historical numbers |
|---------|---------------------|------------------------|
| §1–§5 | `4e85c8f` / `c2101f0` (pre-publication) | 92 files / 2,006 tests; build after `4e85c8f` |
| §7 | `daf03a8` (text in `45806f1`) | 94 files / 2,026 tests; focused email/reset 2 files / 20 tests (8 + 12) |
| §8 (this section) | **`bfab5ca`** | **94 files / 2,028 tests**; focused email/reset **2 files / 22 tests (9 + 13)** |

### 8.1 Full frontend suite at `bfab5ca`

- **Command:** `cd options-dashboard-project/frontend && npx vitest run` (Node v24.24.0, npm 11.21.3).
- **SHA before and after:** `bfab5caaf0f63832527db8ecf616392b5cee5822`; working tree clean before and after except the pre-existing untracked status note.
- **Result (run twice, identical):** exit `0`, **94 files passed / 2,028 tests passed**, 0 failed, 0 skipped, 0 todo; duration ~19.7–20 s. `package.json` and `package-lock.json` unchanged.
- **Non-failing warnings observed** (pre-existing, not caused by this change, no test failed):
  - Vite SSR esbuild warnings `Duplicate key "body" in object literal` and `Duplicate key "data" in object literal` (from `components/public/tokens.js`).
  - React SSR warning that it does not recognize the `marginLeft` prop on a DOM element (in `app/(public)/workflow.test.js` and `app/(public)/page.test.js`).

Focused subsets at `bfab5ca` (all exit `0`):

| Command | Result |
|---------|--------|
| `npx vitest run lib/emailLoginFlow.test.js lib/resetPasswordFlow.test.js` | **2 files / 22 passed** (9 + 13) |
| `npx vitest run lib/backendReadiness.test.js lib/googleAuthFlow.test.js components/public/AuthModal.googleConfig.test.js` | **3 files / 59 passed** (39 + 18 + 2) |
| `npx vitest run tests/auth-flow.test.js components/public/AuthModal.test.js components/public/AuthModal.googleConfig.test.js lib/api.test.js lib/session-transport.test.js lib/useAuth.test.js lib/useAuth.behavior.test.js components/AuthGate.test.js` | **8 files / 99 passed** |

**Reconciliation of the 20-vs-22 discrepancy:** §7.2's "2 files / 20 passed (8 + 12)" was measured at `daf03a8`. Commit `bfab5ca` added synchronous pre-POST modal-close cancellation and **one test in each** of `lib/emailLoginFlow.test.js` (close while readiness is still resolving) and `lib/resetPasswordFlow.test.js` (same scenario), so the files went 8 → 9 and 12 → 13, and the full suite 2,026 → 2,028 with the file count unchanged at 94. There is no conflict between the two records.

### 8.2 Production build at `bfab5ca`

- **Command:** `NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=https://strikenova-api-staging.onrender.com NEXT_PUBLIC_GOOGLE_CLIENT_ID=test-client-id.apps.googleusercontent.com npx next build` (non-secret placeholder values, same as §4/§7.2).
- **SHA before and after:** `bfab5caaf0f63832527db8ecf616392b5cee5822`.
- **Result:** exit `0`; `✓ Compiled successfully`; `✓ Generating static pages (25/25)`; 23 route lines emitted (`/`, `/_not-found`, `/about`, `/activity`, `/admin`, `/brokers`, `/dashboard`, `/features`, `/gex`, `/how-it-works`, `/market`, `/market-intelligence`, `/orders`, `/paper`, `/paper-trading`, `/portfolio`, `/positions`, `/reset-password`, `/settings`, `/strategies`, `/strategy-lab`, `/verify-email`, `/verify-email-change`). No warnings or errors in the build log.
- The generated `.next/` directory (build output, gitignored) was deleted after the result was captured; the source tree is unchanged.

### 8.3 Fresh independent read-only review at `bfab5ca`

A new reviewer (different session from earlier reviews) audited `bfab5ca` against `3e250bae` read-only: no edits, no dependency installs, 11 changed paths (10 frontend source/test files + this doc), and re-ran 5 focused test files → **81 passed** (39 / 18 / 9 / 13 / 2).

- **Verdict: PASS — no BLOCKER, no MAJOR.**
- **Verified clean (static reading + tests):** readiness probe uses only `GET /readiness` with no custom headers, `withCredentials: false`, cache-busting query param, correct retryable/non-retryable classification in both response and thrown-status paths, 90 s budget / 10 s attempt cap / 1-2-4-8 s backoff, single-flight, per-waiter cancellation, timers cleared, no stale updates; Google readiness strictly precedes the single state POST with state/nonce/redirect_uri/redirect contract unchanged, concurrent-click dedupe, no replay; email pre-POST cancellation is synchronous on close (`requestClose` + render-phase branch + `shouldDispatch`), a dispatched login POST is kept alive and hands off at most once, `already_pending` guards overlaps, stale runs cannot touch newer state, handoff timer cleared on close/unmount; reset ownership/`finally`/supersede logic is sound, `resetPasswordErrorMessage` maps only HTTP 400 to the 60-minute fresh-link guidance, 422/network/readiness keep their own wording, reset token never exposed; `api.js` unchanged; scope clean. §7.3's backend analysis was confirmed accurate against the backend source (cited as static inspection, no live run). Frontend readiness polling is bounded to one single-flight 90 s loop per tab (~8–12 `GET /readiness` worst case), aborted on close/unmount when no waiters remain, no background polling; multi-tab is not coordinated, matching §7.3.
- **Limitations:** no live browser, staging backend or jsdom; React semantics assessed statically; backend inspected statically only; the reviewer did not re-run the full suite or production build (the runs in §8.1/§8.2 are the parent's).

### 8.4 Review findings — recorded, not fixed in this docs-only closeout

The fresh review raised 3 MINOR and 4 NIT findings. None is a blocker; none was fixed here because this closeout is restricted to documentation. They are recorded for a separate, explicitly authorized code change if the founder wants them:

1. **MINOR — Google cancellation on close is passive, not synchronous.** `AuthModal.js` cancels the Google flow only in the `useEffect` unmount cleanup; the `bfab5ca` render-phase/`requestClose` cancellation covers the email and reset flows only. A readiness wait resolving between the close commit and the passive cleanup can still POST `/auth/google/state` and navigate. Narrow window; not a regression versus base (base had no cancellation). The §2 wording has been corrected above (§8.6).
2. **MINOR (latent) — `handoffDoneRef` latch is never reset on reopen.** If a parent kept `AuthModal` mounted after a completed handoff (for example by supplying an `onAuth` that does not unmount or navigate), later email/signup/forgot/reset submits would be silently swallowed while buttons look enabled. With the real `AuthModalProvider` (mounted in `components/public/PublicLayout.js`, used by the `(public)` route group only), handoff navigates to `/dashboard` or assigns `window.location`, unmounting the provider and resetting the latch, and the provider passes no `onAuth`. Not reached by the current app wiring.
3. **MINOR (latent) — `closedRef` is set before/independently of the parent actually closing.** With a missing, no-op or deferred `onClose`, the next submit would be treated as cancelled and could remain in the loading state. The real provider's `onClose` sets open to false, so the modal is not stuck in practice.
4. **NIT — duplicate `onClose` call** on the close-then-succeed handoff path; idempotent with the current provider.
5. **NIT — this doc was stale relative to `bfab5ca`** (addressed by §8 and the §2/§7.2 corrections).
6. **NIT — redundant branch** at `googleAuthFlow.js:155-158` (`if (error instanceof BackendReadinessError) throw error; throw error;`).
7. **NIT (pre-existing) — unused imports** `registerEmail`, `useCallback` in `AuthModal.js` (present in base `3e250bae`).

### 8.5 GitHub checks for `bfab5ca` (observed 2026-12-22 ~12:30 UTC)

PR #202: `state: OPEN`, `isDraft: true`, `mergedAt: null`, head `bfab5caaf0f63832527db8ecf616392b5cee5822`, base `feat/strikenova-day35-portfolio-intelligence` @ `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`, `mergeable: MERGEABLE`, `mergeStateStatus: UNSTABLE`. The 8 PR commits match the local branch.

Check runs attached to `bfab5ca`:

| Check | Conclusion | Detail |
|-------|-----------|--------|
| Vercel Preview Comments | success | — |
| PostgreSQL 16.16 restart and runtime-pool reconnection | success | workflow run 51054496200 job 157634712436 |
| Disposable PostgreSQL support unit tests | success | workflow run 51054496200 job 157634712289 |
| PostgreSQL 16.16 application lease integration | success | workflow run 51054496200 job 157634711772 |
| Status tracker and master plan validation | success | workflow run 51054488244 job 157634684053 |
| Status tracker and master plan validation | success | workflow run 51054496415 job 157634713274 |
| semgrep-cloud-platform/scan | success | — |
| CodeRabbit | **skipped** | title: "Review skipped: reviews are disabled for this base branch" (run ID `a4254a29-ecb6-4f2a-8e48-334b6f3db2e0`) |
| OpenCodeReview Analysis | failure | excluded per founder direction; not acted on (it also failed on `b86e49c`) |

Commit statuses on `bfab5ca`:

| Context | State | Description |
|---------|-------|-------------|
| security/snyk (shahid1995) | success | No manifest changes detected in 3 projects |
| Vercel – options-dashboard | success | Deployment has completed |
| Vercel – strikenova-frontend-staging | success | Deployment has completed |

- **CodeRabbit:** the only review it posted on PR #202 was at 11:43:37Z against **`b86e49c`** (`COMMENTED`), the basis for §7. On `bfab5ca` its check is a **skip**, with GitHub's exact reason "reviews are disabled for this base branch". No claim is made that CodeRabbit reviewed `bfab5ca`.
- **OpenCodeReview:** ignored entirely per instructions; its failing check on `bfab5ca` is recorded only for completeness.
- **Gitar** and **SonarCloud Code Analysis** check runs exist on `b86e49c` only (SonarCloud's comment on the PR was posted at 12:15:04Z referencing its `b86e49c` analysis); they are not attached to `bfab5ca` and are not counted as results for `bfab5ca`.
- No check on `bfab5ca` was pending at observation time.

### 8.6 Corrections to earlier sections (no history rewritten)

- **§2 Google wording:** "calls `flow.cancel()` on unmount so no stale state update or navigation happens after close" overstated the guarantee. The cancellation is a passive unmount effect, so a narrow race remains for Google only (see §8.4 finding 1); the sentence now carries a correction note pointing here. This does not apply to the email/reset flows, whose close-time cancellation is synchronous as of `bfab5ca`.
- **§2 AuthModal cancellation:** the guarantee that a closed modal cannot proceed into a login/reset POST is rendered synchronous by `bfab5ca`'s `requestClose`/render-phase cancellation and dispatch guard; synchronous pre-POST cancellation is **not** part of `daf03a8`.
- **§7 / 7.2:** numbers and commit references there are accurate for `daf03a8`/`45806f1`; a note now marks §7.2 as commit-specific and points to §8 for the final SHA.

### 8.7 Documentation-only correction commit

The commit that adds this section changes only `options-dashboard-project/docs/STRIKENOVA_COLD_START_LOGIN_READINESS.md`. Application source, tests, manifests and lockfiles are byte-for-byte identical to `bfab5ca`; the tests and build in §8.1–§8.2 were run on `bfab5ca`, not on the documentation commit. It was pushed fast-forward to the existing PR branch after re-checking that the remote head was still `bfab5ca`; the PR remains open and Draft.

### 8.8 Remaining risks and recommendation

- **No live browser/staging cold-start proof:** the 90 s wake behaviour, real CORS preflight, and close-during-login have been exercised only against stubbed probes/fake timers; a maintainer should idle the Render staging service and manually confirm Google, email, reset and a mid-login close in a browser.
- **Vercel environment values** (`NEXT_PUBLIC_GOOGLE_CLIENT_ID`, `NEXT_PUBLIC_API_URL`) remain unread/unverified; the build uses non-secret placeholders.
- **Interactive DOM behaviour** (render-phase cancellation timing, passive unmount effects, handoff timer) is covered by plain-JS flow tests and SSR tests, not jsdom; no test dependency was added.
- **Render 512 MiB OOM** is a separate, unproven investigation; nothing here addresses it.
- **Backend readiness operational-event side effect (finding C / §7.3)** remains as-is; the follow-up optimization is outside this frontend PR and has not been filed.
- **Fresh-review minor findings 1–3** remain open, latent/narrow as described in §8.4; findings 2 and 3 would need attention if a future consumer of `AuthModal` keeps it mounted across handoff or supplies a non-closing `onClose`.
- **Recommendation:** the test/build/review evidence supports that `bfab5ca` implements the intended frontend cold-start protection and that the code is stable under automated checks; it is **not** by itself a recommendation to merge. The founder's next gate is the manual staging cold-start check (and a decision on the open minor findings and backend follow-up) before any merge or deploy; whether to mark the Draft PR ready, merge, or deploy remains a founder decision.

## 9. Follow-up 2026-12-22 — synchronous Google cancellation

### 9.1 Issue

The independent read-only review of `bfab5ca` (§8.4 finding 1) identified a narrow race, and the staging CORS diagnosis at `562a096` confirmed it in source: `GoogleSignInButton` owned its `createGoogleAuthFlow` controller and cancelled it only in the passive unmount `useEffect` cleanup. `AuthModal`'s synchronous close paths (`requestClose`, the render-phase `!open` branch, the `[open]` layout effect and the unmount layout cleanup) cancelled email/reset work only, so closing via the close button, Escape, backdrop or parent `open={false}` could commit before the passive cleanup ran. If readiness resolved in that window, the Google flow could dispatch `POST /auth/google/state` and navigate after the modal had closed. Email and reset flows were not affected; their close cancellation was already synchronous as of `bfab5ca`.

### 9.2 Fix

Fixing commit: `73a661636b8cd12a68993742541f06edd0fe2585` (on top of `562a096`; PR #202 remains open and Draft).

- `frontend/lib/cancellationRegistry.js` (new): a tiny synchronous parent-owned registry (`register`, `cancel`, `isRegistered`). `cancel()` invokes the currently registered callback immediately; registered callbacks must be idempotent; an identity-guarded unregister prevents a stale cleanup from clearing a newer registration.
- `frontend/components/public/AuthModal.js`:
  - `GoogleSignInButton` receives the modal's registry and registers `() => flowRef.current?.cancel()` in `useIsomorphicLayoutEffect`. Its layout-effect cleanup cancels before unregistering, so a direct child unmount is synchronous regardless of parent/child cleanup ordering; the existing passive `useEffect` cleanup remains as a fallback and for `mountedRef`.
  - The modal owns `googleCancellationRef`, and `cancelInFlightWork()` now also calls `googleCancellationRef.current?.cancel()`. The render-phase `if (!open)` branch calls the same `cancelInFlightWork()` (previously it repeated the email/reset calls inline), and `requestClose` (close button, Escape, backdrop), the `[open]` layout effect and the unmount layout cleanup all call it.
  - There is still exactly one Google flow controller per mounted `GoogleSignInButton`; no controller was lifted or duplicated. Readiness completion after cancellation is rejected by the flow's existing `isCurrent()` guards, so no state POST, navigation or UI callback follows. A state POST already dispatched when close occurs is not replayed or claimed to be aborted; its result cannot navigate or emit stale callbacks because cancellation clears the active run.
  - On reopen the modal renders a fresh `GoogleSignInButton` (fresh controller and phase), and `cancel()` also leaves the controller reusable, so a new attempt starts cleanly.

### 9.3 Regression tests

Commands (run in `options-dashboard-project/frontend` after `npm ci` at `73a661636b8cd12a68993742541f06edd0fe2585`):

- Focused: `npx vitest run lib/googleAuthFlow.test.js lib/cancellationRegistry.test.js components/public/AuthModal.test.js components/public/AuthModal.googleConfig.test.js` → **4 files passed, 45 tests passed** (`googleAuthFlow.test.js` 22, `cancellationRegistry.test.js` 4, `AuthModal.test.js` 17, `AuthModal.googleConfig.test.js` 2).
- Full suite: `npm test` → **95 files passed, 2,036 tests passed** (baseline at `bfab5ca`: 94 files / 2,028 tests; +1 file, +8 tests).
- Production build: `NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=https://strikenova-api-staging.onrender.com NEXT_PUBLIC_GOOGLE_CLIENT_ID=test-client-id.apps.googleusercontent.com npx next build` → **exit 0**. Non-secret placeholder values, same convention as §8.2.
- `git diff --check` → clean.

New tests in `lib/googleAuthFlow.test.js` (`Google flow — synchronous modal-close cancellation`):

1. close while readiness is pending → no state POST, no navigation, no callbacks after cancel;
2. readiness resolved and close invoked in the same synchronous block → close wins, no state POST or navigation;
3. close after the state POST is dispatched → POST resolves, no navigation, POST not replayed;
4. close while readiness is pending, then start a fresh attempt → new readiness wait, exactly one state POST and one navigation.

`lib/cancellationRegistry.test.js` covers cancel-before-registration, synchronous repeated cancel, a stale unregister not clearing a newer registration, and non-function registration.

Existing exactly-once, single-flight, no-replay, state/nonce contract, missing-client-ID, readiness-failure and manual-retry tests remain in place and pass (22 tests in `googleAuthFlow.test.js`). No dependency or manifest change; no DOM test harness was added.

### 9.4 Independent review

Fresh read-only review of the patched snapshot against `562a096` returned **PASS WITH NOTES** (no blocker or major finding). It confirmed: synchronous parent cancellation; every close path reaching it; no state POST after close; no navigation after cancellation; no replay after an in-flight state POST; reopen; preserved OAuth/exactly-once behaviour; no email/reset regression (including TDZ safety of the reordered `cancelInFlightWork`); no new timers or controllers; and meaningful flow/module-level tests. Two minor notes were recorded: (a) DOM-level component wiring is verified by static review, not by an executable component test, and the flow tests register `flow.cancel` themselves; (b) direct unmount originally relied on parent/child layout-cleanup ordering. Note (b) was addressed before commit by cancelling in the child layout cleanup before unregistering, and the reviewer confirmed the follow-up with the same PASS WITH NOTES verdict. Note (a) remains a stated limitation.

### 9.5 Resolution status and remaining limitations

- **Google cancellation race:** addressed at the source level and covered by module/flow tests plus independent static review. Evidence supports that a modal closed during readiness no longer dispatches the state POST or navigates.
- **DOM-level browser test:** still outstanding. No jsdom/RTL/browser test was added; clicks, Escape, backdrop, prop-driven close and unmount wiring were reviewed statically, not executed in a DOM. Closing during readiness on a live staging build remains unverified in a browser.
- **Live staging cold start:** still unverified. The Render staging service, canonical origin `https://strikenova-frontend-staging.vercel.app`, CORS configuration, Vercel deployment metadata and the earlier 512 MiB OOM investigation are outside this follow-up; no live staging login or Render cold-start proof is claimed here.
