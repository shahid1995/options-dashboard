# StrikeNova — Security

**Status:** Canonical · **Owner:** Founder · **Last reviewed:** 2026-12-23

---

## 1. Security model at a glance

Two independent identity planes, one secure browser transport:

1. **StrikeNova platform identity** — email/password and Google Sign-In;
   durable hashed `UserSession` records; authenticates platform routes.
2. **Broker authorization (BYOB)** — user-connected broker accounts (Upstox
   first) via OAuth; authorizes broker API calls only; encrypted at rest.

A broker token never authenticates the platform; a platform session never
implies broker authorization ([`DECISIONS.md`](DECISIONS.md) ADR-005/006).

## 2. Browser session transport (Issue #61 — cookie-only)

- The **only** browser platform-session transport is the **HttpOnly
  `strikenova_session`** cookie (`Secure`, `SameSite=None`, backend-set
  max-age).
- Login responses (`/auth/login-email`, `/auth/google`, broker callback)
  return **user info only — never `session_id` or token material**.
- **Retired and must not return:** `session_id` cookie name as a transport;
  `localStorage`/`sessionStorage` session storage; session credentials in URL
  query/fragments; frontend `X-Session-Id` injection; WebSocket subprotocol
  credentials (`Sec-WebSocket-Protocol`); session credentials in WebSocket
  URLs.
- **`X-Session-Id`** remains a **server-side compatibility transport** for
  legacy/test clients; the browser application never sends it. The frontend
  relies on `withCredentials: true` and cookie transport.
- **WebSocket authentication** reads the cookie server-side
  (`ws_session()` in `app/routers/chains.py`); the client passes no
  subprotocol (`chainWsProtocols() → undefined`).

## 3. Auth failure semantics (transient vs explicit)

- `/auth/me` is the authoritative platform-identity check (`AuthGate`).
- **401/403** → server explicitly rejected authentication → client clears
  authenticated UI state (redirect `/` where appropriate).
- **5xx / network failure** → session validity **unknown** → client
  **preserves** authenticated state and surfaces a **retryable error**. A
  transient backend outage never causes client-side logout.
- A subsequent successful `/auth/me` is authoritative and clears the error.
- The HttpOnly cookie is never cleared or touched by transient client logic.

Regression coverage: `backend/tests/test_secure_session_cookies.py`,
`frontend/lib/useAuth.behavior.test.js`, `frontend/lib/session-transport.test.js`,
`frontend/components/AuthGate.test.js`.

## 4. OAuth state and CSRF

- Broker OAuth state is **HMAC-signed** with session binding and a TTL; legacy
  unsigned state is rejected (`token_store.create_oauth_state` /
  `consume_oauth_state`).
- Google id-token flows bind a backend-generated **nonce** through the same
  signed-state mechanism (`POST /auth/google/state`), preventing replay of
  id tokens from unrelated auth attempts.

## 5. Phase 10.2 status (do not over-assume)

Account-security work **completed on this branch** — the final
end-to-end release/security gate passed 2026-09-19 (Issue #69, ADR-013) — see
[`DECISIONS.md`](DECISIONS.md) ADR-011 for the standing record. Completed:
identity/session hardening, token/OAuth-state work, the account-auth route
surface, and the secure browser session transport (PR #62). **Implemented and
verified:** the Brevo transactional-email adapter behind the provider-neutral
`EmailSender` boundary (`EMAIL_PROVIDER=brevo`; Issue #65) — real
mailbox/email-delivery verification completed on staging 2026-09-19 (Issue
#67; ADR-012): registration verification, password reset (with full session
revocation) and email-change messages were delivered by Brevo to real
external mailboxes and consumed end-to-end with single-use replay rejection.
The final end-to-end Phase 10.2 release/security gate — was Pending, now
**Complete** (update note below). Brevo credentials live
only in backend environment configuration (`BREVO_API_KEY`), are sent only in
the provider `api-key` header, and are never logged, persisted, or exposed to
the frontend.

*(Update 2026-09-19, Issue #69: the final end-to-end Phase 10.2
release/security gate PASSED on the merged feature tip `798c6c2` — full-suite,
migration, browser-matrix, email-link and broker-regression evidence recorded
in ADR-013. Phase 10.2 account security is complete on this branch. Brevo
credential handling above is unchanged.)*

### 5.1 Registration contract (local email/password)

Added 2026-12-23 (follow-up to PR #202 auth acceptance observations). Both
local registration endpoints — `POST /auth/register` (legacy path) and
`POST /auth/account/register` — enforce one shared contract
(`app/routers/auth.py::_register_local_account`):

- A brand-new address creates a **`pending_verification`** account, a
  single-use **hashed** verification token, and requests verification email
  delivery through the provider-neutral `EmailSender`. **No session is issued**
  and login is rejected with the same generic `401
  {"detail":"Invalid email or password"}` as an unknown address or a wrong
  password (no `Set-Cookie`) until the emailed link is verified.
- **Every pre-existing address** — local pending/active or Google/Upstox
  linked — receives the **identical generic response**
  (`{"ok": true, "message": "If this address needs verification, check your
  inbox for a verification link. You can request a new link if it does not
  arrive."}`)
  with no state change: no password is attached or overwritten, no profile
  field is changed, no token is created, no email is sent, and no account
  identifier is returned. An anonymous caller can never link a password onto
  an OAuth-created account through registration.
- **Delivery failure after commit is not an oracle.** Registration and resend
  route provider exceptions through `deliver_verification_email()`, which
  catches them, logs only the flow and error class (never the token, email
  body, or exception text), and records a secret-free
  `verification_email_delivery_failed` `SecurityEvent`. Recording that event
  is best effort: if event persistence itself fails, the failure is logged and
  rolled back and the public response still stays the same generic `200`; no
  unhandled `500` escapes after commit.
- **Resend preserves recovery.** `/auth/account/resend-verification` creates a
  new expiring hash with `invalidate_prior=False`, so a failed or undelivered
  replacement never destroys an earlier usable link. Any still-unexpired,
  unused hash remains valid until one token is consumed; successful
  verification atomically consumes the winning hash (compare-and-set on
  `used_at IS NULL`) and retires every other still-usable verification hash
  for the user. Replay and post-verification use fail closed. Concurrent
  verification and resend transactions lock the user row before any token row,
  so requests for one account serialize on the user row: a concurrent
  verification that loses the race receives a clean `400` (no deadlock or
  `500`), a resend arriving after activation creates no new token, and a
  resend that committed first has its new hash retired by the winning
  verification. The rollback branch for an account that is no longer
  `pending_verification` leaves token state unchanged (benign today because no
  path returns an account to `pending_verification`). Reset/email-change
  replacement behavior is unchanged (a replacement invalidates prior hashes)
  and their post-commit send handling is tracked as an out-of-scope follow-up
  in `acceptance/PR203_OUT_OF_SCOPE_EMAIL_DELIVERY_FOLLOWUPS.md`.
- **Pending-account login is non-enumerating.** Both local login routes verify
  the password first; unknown accounts run a dummy PBKDF2 verification so
  pending, unknown, and wrong-password failures share the same status, body,
  content type, headers, and no-session contract. Auditing keeps the internal
  reason (`account_not_active` vs `bad_password`). The per-account and
  `acct-resend:<email>` limits remain in place.
- **Frontend resend recovery.** `AuthModal` keeps the pending-verification
  panel and email across close/reopen, keeps the resend control mounted and
  disabled while a request is in flight, guards against repeated clicks,
  shows neutral conditional success copy (never claiming delivery), and
  returns to a retryable generic control after network, provider, or `429`
  failures. The in-flight guard is keyed by unique request identity rather
  than email, so a late response from a superseded request (including after a
  same-email re-registration) cannot overwrite a newer request's state or
  release its guard.
- **Concurrency controls.** Verification/resend lock ordering is user row →
  token rows (PostgreSQL `FOR UPDATE`). `SessionRateLimiter.check` serializes
  its read-filter-check-append sequence with a process-local lock so
  concurrent requests for one key cannot exceed the configured limit. The
  limiter remains process-local (not shared across multiple workers or
  hosts); a multi-process deployment needs a shared store, which is a
  pre-existing limitation.
- The frontend registration flow uses `/auth/account/register`
  (`registerAccount`); the legacy `registerEmail` export and endpoint remain
  only as compatibility paths sharing the same contract.
- Residual (documented, not fixed here): timing of new-vs-existing
  registration still differs because a new account computes a password hash
  and sends an email while an existing one returns immediately. Login timing
  is narrowed (dummy PBKDF2 for unknown accounts) but not proven constant:
  database lookup, account-status branching, session/audit persistence, and
  `pending_verification` vs `active` code paths can still produce small
  timing differences; no timing-equality acceptance is claimed.

Regression coverage: `backend/tests/test_auth_router.py`,
`backend/tests/test_auth_account_flows.py`,
`backend/tests/test_account_security.py`,
`backend/tests/test_platform_session_no_broker.py`,
`backend/tests/test_rate_limiter_concurrency.py`,
`backend/tests/test_verification_concurrency_pg.py` (PostgreSQL-only; runs in
the PostgreSQL compatibility workflow against a disposable PostgreSQL 16.16
database, or locally with `TEST_DATABASE_URL` pointing at a disposable
PostgreSQL database),
`frontend/lib/useAuth.behavior.test.js`,
`frontend/components/public/AuthModal.resend.test.js`.

## 6. Credential handling

- Broker tokens are encrypted at rest (Fernet; `app/crypto.py`) and stored
  server-side (`BrokerToken` / `BrokerAuthorization` ownership path). The
  browser never sees them.
- Broker authorization follows the **connection-ownership path**:
  `UserSession → user → BrokerConnection → active BrokerAuthorization`; a
  session-scoped legacy `BrokerToken` row exists only as a read fallback for
  pre-migration data.
- `TOKEN_ENCRYPTION_KEY` is server-side configuration; OAuth-state HMAC is
  derived from it.
- Session IDs are cryptographically strong (`secrets.token_urlsafe(32)`) and
  stored **hashed** (`hash_session_id`) in `UserSession`/`BrokerToken` rows.
- Agents never read, print, copy, decode, or expose credential files
  (including `.strikenova_gh_token`) — [`AGENTS.md`](AGENTS.md) §5.

## 7. Server authority

- Paper trading (equity, positions, exits, P&L) is **server-authoritative**;
  the client cannot compute or assert balances.
- Route authorization: platform routes resolve through `CurrentUser()`;
  broker-dependent routes legitimately 403 when no broker credential exists —
  platform-only sessions remain valid for platform routes.

## 8. Operational rules

- No deploy, no production database access, no infrastructure change without
  explicit Founder authorization.
- Database safety: Alembic is the schema authority; migrations run through CI
  compatibility gates (PostgreSQL service container; CockroachDB validated).
- Security-relevant events are logged **without exposing secrets** (session
  prefixes only).

### 8.1 Malformed clear-intent events and guard read failures (Round 9.4)

- **Fail closed forever until a future protocol exists.** A
  `broker_clear_all_intent` security event whose `epoch` is missing,
  empty, whitespace-only, non-string, or unreadable JSON can never be
  matched by a valid completion. The broker guard and the cache gate
  therefore refuse broker credentials permanently while such a row
  exists. This is intentional, not a bug.
- **Never delete or update the original event.** `security_events` is
  append-only audit history. Deleting or editing a malformed row to
  restore broker access is prohibited. No operator workaround exists.
- **Safe diagnostic.** The process logs at most one record per 300
  seconds per process: `auth.token.clear_intent_malformed`,
  `reason=malformed_invalid_epoch`, event type
  `broker_clear_all_intent`. The record contains no epoch value, no
  token, no ciphertext, no DSN, and no SQL.
- **Guard read failures.** If the guard cannot read durable state
  (database outage), it logs `auth.token.guard_read_failed`,
  `reason=guard_read_failed`, and the exception class name only. It
  never logs the exception message, parameters, or a traceback. The
  outward result stays `StaleBrokerAuthorization`, chained from the
  original error, so operators can tell infrastructure failure apart
  from genuine stale consent.
- **Future recovery (not implemented).** Recovery requires a
  separately designed and authorized append-only recovery protocol: a
  new durable recovery event bound to the original immutable event
  identity, with its own evidence and authorization, before broker
  access is restored. Until that protocol exists and is authorized,
  the system stays fail-closed.

## 9. Reporting

Security issues are filed as **Security** issues on the GitHub Project
([`PROJECT-CONTROL.md`](PROJECT-CONTROL.md)); see
`.github/ISSUE_TEMPLATE/security.md`.
