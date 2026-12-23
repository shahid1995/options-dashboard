# StrikeNova — Automated Staging Smoke Validation

Date: 2026-09-13
Scope: repeatable smoke validation of the live staging stack

```text
Vercel staging  →  https://strikenova-frontend-staging.vercel.app
Render staging  →  https://strikenova-api-staging.onrender.com
CockroachDB     →  strikenova-staging / strikenova_staging
```

Companion documents:

* `STAGING_BROWSER_ACCEPTANCE.md` — full manual browser acceptance
* `RENDER_STAGING_DEPLOYMENT.md` — backend deployment + configuration history

---

## 1. Objective

Provide **one repeatable command** that verifies the core staging path —

```text
staging authentication → session lifecycle → CRDB-backed API → logout invalidation
```

— plus health, Google-OAuth state, CORS, and the WebSocket connection layer,
without repeating the full backend test suite and without touching production.

The suite lives at `backend/tests/staging_smoke/` and uses the repository's
existing pytest infrastructure (no new framework, no new dependencies).

---

## 2. Test command

From `options-dashboard-project/backend`:

```bash
# Unauthenticated checks (health, readiness, registration contract, CORS,
# Google state, WebSocket) always run:
STAGING_SMOKE=1 python -m pytest tests/staging_smoke -v

# Full session lifecycle (tests 04-09) and broker smoke need verified accounts:
STAGING_SMOKE=1 \
STAGING_SMOKE_VERIFIED_EMAIL="<verified staging account email>" \
STAGING_SMOKE_VERIFIED_PASSWORD="<its password>" \
python -m pytest tests/staging_smoke -v

# Broker smoke additionally sets STAGING_BROKER_SMOKE=1 and, for the
# two-user isolation test, STAGING_SMOKE_VERIFIED_EMAIL_2 / _PASSWORD_2:
STAGING_SMOKE=1 STAGING_BROKER_SMOKE=1 \
STAGING_SMOKE_VERIFIED_EMAIL="…" STAGING_SMOKE_VERIFIED_PASSWORD="…" \
STAGING_SMOKE_VERIFIED_EMAIL_2="…" STAGING_SMOKE_VERIFIED_PASSWORD_2="…" \
python -m pytest tests/staging_smoke/test_staging_broker_smoke.py -v
```

Tests that need a live session skip (not fail) when the verified-account
variables are absent.

The suite is **opt-in**: without `STAGING_SMOKE=1` every test in the
directory is skipped automatically, so a plain `pytest` run of the backend
suite never contacts the live staging service.

---

## 3. Required configuration

| Variable | Required | Purpose |
| --- | --- | --- |
| `STAGING_SMOKE=1` | yes | opt-in gate for the live suite |
| `STAGING_API_URL` | no | override backend target (default: the Render staging URL) |
| `STAGING_FRONTEND_URL` | no | override frontend origin used in CORS/WS checks (default: the Vercel staging URL) |
| `STAGING_SMOKE_VERIFIED_EMAIL` / `STAGING_SMOKE_VERIFIED_PASSWORD` | for tests 04-09 and broker smoke | operator-provided staging account whose email verification was completed through the real emailed link; session tests skip without it |
| `STAGING_SMOKE_VERIFIED_EMAIL_2` / `STAGING_SMOKE_VERIFIED_PASSWORD_2` | for broker test B08 | second verified account for two-user isolation; B08 skips without it |
| `STAGING_CRDB_DSN` | no | full `postgres://…` DSN enabling the direct-CRDB tests |
| `STAGING_CRDB_DSN_FILE` | no | override the DSN file path (default `~/.strikenova_staging_crdb.txt`) |

### Credential handling (safe by construction)

* **No credentials are stored in the repository.** Synthetic registration
  identities are generated at runtime with `secrets`
  (`smoke-<hex>@smoke.example.com` + a random 20-character password) and
  live only in test memory. Verified-account env values are read from the
  process environment and never printed.
* **Session transport is cookie-only (Issue #61).** The suite asserts that
  login response bodies contain no `session_id` and that the
  `strikenova_session` cookie is set with `HttpOnly`, `Secure`,
  `SameSite=None`, `Path=/`; authenticated requests rely on the client
  cookie jar.
* **Registration leaves accounts pending.** `POST /auth/register` now returns
  a generic body with no `user_id` and no session; login before email
  verification is rejected with 403. The suite never auto-activates an
  account or bypasses verification — session tests use verified
  operator-provided accounts.
* **Session IDs are masked** in any output (prefix + length only).
* **The CRDB DSN is never printed.** It is read from the environment or a
  local user-only file and used only to open a connection. The legacy local
  file stores `<dbname>:<password>` (not a DSN); the suite deliberately
  refuses to guess host/user from it and **skips** the direct-CRDB tests
  unless a full `postgres://` DSN is supplied.
* No OAuth token, client secret, or `TOKEN_ENCRYPTION_KEY` is read,
  printed, or committed by this suite.

---

## 4. Test cases

| # | Test | What it proves |
| --- | --- | --- |
| 1 | `GET /health` → 200 `{"status":"ok"}` | service is up |
| 2 | `GET /readiness` → 200, `checks.database == "ok"` | DB connectivity from the service |
| 3 | `POST /auth/register` → 200 `{"ok":true,"message":"Check your email to verify your account."}`, no `user_id`/`session_id`, no session cookie; duplicate registration identical | pending-verification registration contract + enumeration resistance |
| 3b | register then `POST /auth/login-email` before verification → **403**, no session cookie | verification gate |
| 4 | `POST /auth/login-email` (verified account) → 200, body has **no** `session_id`, `Set-Cookie: strikenova_session=…` with `HttpOnly; Secure; SameSite=None; Path=/` | session issuance via cookie transport (value masked in output) |
| 5 | `GET /auth/me` (cookie) → 200, identity matches the verified account | session → identity resolution |
| 6 | `GET /auth/status` (cookie) → `logged_in:true` | frontend session probe contract |
| 7 | `GET /paper/capital` (cookie) → 200 (authenticated) | auth → Render → **CockroachDB** |
| 8 | `POST /auth/logout` (cookie) → 200 | session teardown |
| 9 | `GET /auth/me` replaying the logged-out cookie → **401** | logout invalidation |
| 10 | `POST /auth/google/state` → 200 with `state` + `nonce` (values never printed) | Google-OAuth backend handshake |
| 11 | direct CRDB: `ON CONFLICT … RETURNING`, transaction rollback, probe cleanup | CRDB SQL features the app relies on |
| 12 | CORS: staging-origin preflight allowed with credentials; unrelated origin rejected; no wildcard | CORS contract |
| 13 | raw RFC 6455 handshake to `/chains/ws/NIFTY?expiry_date=…` | WebSocket connection layer |
| — | `test_00_targets_are_staging` | guard: all targets are staging URLs |
| B | `test_staging_broker_smoke.py` (opt-in `STAGING_BROKER_SMOKE=1`, verified account(s) via env) | broker-path gates, analytics-token lifecycle, two-user isolation (cookie sessions) — see `UPSTOX_SANDBOX_STAGING_VALIDATION.md` §13 |

---

## 5. Results (2026-09-13, live run against deployed staging)

```text
STAGING_SMOKE=1 python -m pytest tests/staging_smoke -v

health             PASS
readiness          PASS
register           PASS
login              PASS
me                 PASS
status             PASS
paper/capital      PASS
logout             PASS
post-logout 401    PASS
google/state       PASS
CORS               PASS
WebSocket          PASS (connection layer; see §6)
CRDB direct smoke  SKIPPED (no full postgres:// DSN available — see §6)
```

```text
14 passed, 3 skipped, 0 failed in 51.64s
```

The DB-backed path (`authentication → Render → CockroachDB`) is proven live
by test 7 even with the direct-CRDB tests skipped.

---

## 6. Limitations and findings

1. **Direct-CRDB tests skip by design without a full DSN.** The legacy
   local credential file (`~/.strikenova_staging_crdb.txt`) stores
   `<dbname>:<password>` only — host/user are not derivable, and the suite
   will not guess. Supply `STAGING_CRDB_DSN` (full `postgres://` URL) to
   enable `test_crdb_on_conflict_returning`, `test_crdb_rollback`, and
   `test_crdb_probe_cleanup`. These features are separately evidenced by the
   committed backend suite (`test_cockroachdb_compat.py` etc., SQLite/CI
   matrix) and the live `/paper/capital` path.
2. **WebSocket is validated at the connection layer only.** Both handshake
   variants (anonymous and `options-dashboard-session` subprotocol) complete
   the RFC 6455 upgrade with a valid `Sec-WebSocket-Accept` proof
   (`101 Switching Protocols`) — identical to the manually verified browser
   behavior. **Finding (recorded, not auto-fixed):** the server sends no
   close frame within the observation window, although
   `app/routers/chains.py` appears to close platform/anonymous sessions with
   4401 before streaming. The earlier browser acceptance saw the same
   "OPEN, silent" behavior. Data frames are not expected on staging without
   a broker feed, so the suite asserts only the verified connection-layer
   behavior and records the close-frame observation.
3. **Session tests need a verified account.** Registration creates
   `pending_verification` accounts and there is no mailbox automation in the
   suite, so tests 04-09 and broker smoke skip unless the operator supplies
   `STAGING_SMOKE_VERIFIED_EMAIL` / `_PASSWORD` (and `_2` variants for B08)
   for accounts verified through the real emailed link.
4. **Render free-tier cold start** can add latency to the first request;
   timeouts are set generously (45 s HTTP / 30 s connect) to absorb it.

---

## 7. Security rules (enforced by the suite)

* Synthetic, runtime-generated identities only; nothing persisted.
* Session IDs masked in output; DSN, tokens, and keys never printed.
* No production host is contacted (`test_00_targets_are_staging` asserts the
  targets); no real broker account is used; no real order is placed.
* The suite never mutates Render/Vercel configuration — it is read/execute
  only against the deployed staging service plus its own throwaway
  `smoke_probe_*` tables (when the direct-CRDB path is enabled), which it
  drops afterward.

---

## 8. Production safety

```text
Vercel production touched:        NO
Railway touched:                  NO
Production DB touched:            NO
Production Google OAuth touched:  NO
Production DNS changed:           NO
Real broker used:                 NO
Real order submitted:             NO
Secrets committed:                NO
```
