# StrikeNova — Security Baseline

> **Purpose:** Security model and implementation baseline for StrikeNova's identity, sessions, broker credentials, API boundaries, data ownership, and operational controls.
>
> **Status:** Active
>
> **Principle:** Security boundaries are architectural boundaries. They must not be weakened for convenience, UI simplicity, or agent implementation speed.

---

## 1. Security objectives

StrikeNova security is primarily concerned with preserving:

1. **Identity integrity** — a session resolves to the correct StrikeNova user.
2. **Tenant isolation** — one user's resources cannot be read or mutated through another user's identity.
3. **Credential confidentiality** — broker credentials, access tokens, encryption keys, and authentication secrets remain secret.
4. **Execution integrity** — paper-trading state cannot be manipulated by bypassing server-side rules.
5. **Session integrity** — expired, revoked, forged, replayed, or mismatched sessions/OAuth states are rejected.
6. **Data integrity** — orders, positions, transactions, journal records, and analytical records remain internally consistent.
7. **Configuration safety** — production security settings are not accidentally weakened by development defaults or uncontrolled environment changes.
8. **Change traceability** — material security-boundary changes are explicit, reviewed, and verified.

---

## 2. Security authority and related documents

Security behavior is governed together with:

- INVARIANTS.md — non-negotiable security and ownership properties;
- DECISIONS.md — identity, BYOB, broker, execution, and architecture decisions;
- ARCHITECTURE.md — system and trust boundaries;
- AGENTS.md — required AI-agent behavior;
- PROJECT-CONTROL.md — change/review/verification process.

A security-sensitive implementation must satisfy all of these documents.

---

## 3. Trust boundaries

The principal trust boundaries are:

    Browser
      |
      | session header / cookie
      v
    FastAPI API
      |
      +-- authentication / authorization
      |
      +-- application services
      |
      +-- broker gateway
      |       |
      |       +-- Upstream broker API
      |
      +-- database
              |
              +-- user identity
              +-- session records
              +-- encrypted broker credentials/tokens
              +-- paper-trading state
              +-- analytics/history

The frontend is an untrusted client from the backend's authorization perspective.

Client input must therefore never be treated as proof of:

- identity;
- ownership;
- authorization;
- fill price;
- position state;
- cash;
- P&L;
- execution outcome.

---

## 4. Identity model

### 4.1 Canonical identity

The canonical application identity is User.id.

The session transport identifier is not the long-term application identity.

The identity chain is:

    session identifier
          |
          v
    UserSession
          |
          v
    User.id
          |
          v
    user-owned resources

The current backend models include:

- User;
- UserSession;
- BrokerConnection;
- BrokerToken.

### 4.2 Identity separation

Broker identity and StrikeNova identity remain separate.

A broker account is a connection belonging to a StrikeNova user. It is not the user's platform identity.

Removing or changing a broker connection must not silently change the owner of existing StrikeNova-owned data.

### 4.3 Account status

The application checks the canonical user's status before allowing authenticated access.

A broker login must not silently reactivate a platform account that has been disabled/suspended by the platform.

---

## 5. Session security

### 5.1 Session generation

Broker session identifiers are generated using cryptographically strong random values.

The active token store uses session identifiers as the lookup key, while durable database records store a hash of the session identifier.

The database therefore does not need to persist the plaintext session identifier to recover a broker token.

### 5.2 Session lifetime

The current platform session TTL is 24 hours.

The authenticated cookie is also configured with a 24-hour max age in the broker callback flow.

Provider-specific broker token lifetimes are separate from the StrikeNova platform session lifetime and must not be conflated.

### 5.3 Session validation

Authenticated requests must validate:

- session presence;
- session existence;
- session expiry;
- session revocation;
- associated user existence;
- user active status.

An invalid or expired session must fail closed.

### 5.3.1 Database-backed session validity (F-03/F-04)

Platform identity is separate from broker credentials. A platform session marker (email/Google sessions) is never a broker token.

Session validity is authoritative in the database, not in the in-memory token cache:

- `/auth/status`, `/auth/me`, and `/auth/logout` resolve the `UserSession` record and owning `User` status directly; logout works after a restart or cache miss, revokes the DB record, and is idempotent;
- `/chains/*` (REST and WebSocket), `/gex/live`, and `/candles/*` resolve the session from `UserSession` plus an active `User` on every request, even when a cache entry exists;
- broker token resolution (`token_store.get_token` and the DB resolvers) rejects platform markers and requires an active user, a `BrokerConnection` owned by that user with `status="connected"`, an unexpired broker token, and the session's bound connection where one is recorded;
- a missing owned token is a failure, never a fallback to another user's connection or token.

WebSocket note: the chains stream re-validates the DB session on connect, at most every `WS_AUTH_REVALIDATE_SECONDS` (5 seconds) in the feed loop, and before each polling fetch; invalid/revoked sessions close with 4401. It does not re-query the database per streamed message, so revocation can take up to ~5 seconds to terminate an already-open stream.

### 5.4 Session transport and CSRF (F-05/F-09)

Browser authentication is cookie-only:

- the session identifier is carried exclusively by the `session_id` cookie with `HttpOnly`, `Secure`, and `SameSite=None` (cross-site frontend/backend deployment), a 24-hour max age, and `Path=/`;
- the session identifier is never returned in a JSON response body, never stored in browser storage, never placed in a URL fragment, and never sent as a WebSocket subprotocol;
- the legacy `X-Session-Id` header is accepted only when `SESSION_HEADER_TRANSPORT_ENABLED=true` (default `false`) for non-browser legacy clients; the frontend does not use it;
- browser JavaScript cannot read the session identifier, so an XSS compromise cannot exfiltrate it from storage.

All cookie-authenticated unsafe requests (`POST`, `PUT`, `PATCH`, `DELETE`) must carry an `X-CSRF-Token` header derived by HMAC from the session identifier (`services/account_security.py`) and verified with constant-time comparison. Pre-authentication endpoints (`/auth/login`, `/auth/callback`, `/auth/register`, `/auth/verify-email`, `/auth/resend-verification`, `/auth/claim/request`, `/auth/claim/complete`, `/auth/login-email`, `/auth/google`, `/auth/google/state`, `/auth/forgot-password`, `/auth/reset-password`, `/auth/mfa/verify`) are exempt because they do not act on an existing cookie session. `GET /auth/csrf` returns the current session-bound token. Missing or invalid CSRF tokens fail closed with `403`. The frontend keeps the CSRF token only in memory, lazily fetches it when needed, and retries once after a CSRF rejection.

OAuth initiation (`/auth/login` broker flow and `/auth/google/state`) binds the signed state to the initiating browser with an `HttpOnly` short-lived browser-binding cookie (`oauth_state_nonce` / `google_oauth_nonce`, required when `REQUIRE_BROWSER_STATE_BINDING=true`), so a callback cannot be completed in a different browser context. For Google sign-in the cookie value is an independent random binding embedded in the signed state, not the JWT nonce sent through the Google redirect URL.

Security-sensitive code must not assume that frontend route protection replaces backend session validation.

### 5.5 Session inventory and revocation (F-12/F-13)

- `GET /auth/sessions` lists the caller's own sessions with metadata (creation time, last-seen time, sanitized user-agent, hashed client IP) and marks the current session; it never exposes raw session identifiers or raw IP addresses.
- `DELETE /auth/sessions/{id}` revokes one session owned by the caller (fail closed for another user's row); `POST /auth/logout-all` revokes every session for the user and clears the current cookie.
- A password change (`POST /auth/change-password`) revokes all other sessions while keeping the current session; a password reset (`POST /auth/reset-password`) revokes all sessions.
- Session rows store `user_agent`, `ip_hash` (keyed HMAC), and `last_seen_at` — no raw IP addresses. Client-supplied metadata is sanitized and bounded.

---

## 6. Broker credential security

Broker credentials are high-sensitivity secrets.

Examples include:

- broker API keys;
- broker API secrets;
- Analytics Tokens;
- OAuth access tokens;
- refresh tokens;
- provider-specific authentication material.

### 6.1 Ownership

Broker credentials are stored against the user's BrokerConnection.

A credential lookup must be scoped to:

1. the authenticated StrikeNova user;
2. the intended broker/provider;
3. the intended connection.

An unrelated user's credential must never be selected as a fallback.

### 6.2 Encryption at rest

Broker credentials/tokens stored in the database are encrypted through app/crypto.py.

The current implementation derives a Fernet key from TOKEN_ENCRYPTION_KEY using PBKDF2-HMAC-SHA256 and uses the resulting Fernet instance for encryption/decryption.

The encryption key itself must not be stored in the database or source repository.

### 6.3 Secret handling rules

Secrets must never be:

- committed to Git;
- placed in Markdown documentation;
- printed in normal logs;
- embedded in API responses unless explicitly required;
- copied into screenshots or test fixtures;
- included in exception messages;
- exposed to client-side JavaScript unnecessarily.

Logs may contain safe operational identifiers such as short session prefixes where already implemented, but never full session identifiers or credential values.

### 6.4 Key rotation

The current encryption implementation does not perform automatic key rotation.

Changing TOKEN_ENCRYPTION_KEY invalidates existing encrypted ciphertext until all affected records are re-encrypted with the new key.

Therefore a key rotation is an operational security change requiring:

1. controlled maintenance;
2. re-encryption planning;
3. complete coverage of broker credential/token records;
4. verification before the old key is retired.

Do not rotate the production encryption key casually.

---

## 7. OAuth security

StrikeNova has security-sensitive OAuth flows for broker and Google authentication.

### 7.1 Dedicated OAuth state tables

OAuth state is persisted in dedicated, purpose-specific tables — never a generic
`oauth_states` table and never signed payloads that can be downgraded:

- `platform_login_oauth_states` for anonymous platform identity login;
- `broker_connect_oauth_states` for authenticated BYO broker connection.

Both tables store only the SHA-256 hash of the raw CSPRNG state (the raw value
is sent to the provider and returned in the callback URL, never stored) and the
SHA-256 hash of a protected browser-binding nonce delivered in an `HttpOnly`
short-lived cookie. Rows also record provider/broker identifier, creation
timestamp, expiry, optional validated relative return path (sanitized against
absolute URLs, protocol-relative URLs, backslashes, `%2f`/`%5c` encoding,
control characters, `://`, and over-length values), and for broker connect the
initiating user, session hash, and owned connection id. Platform-login state is
not bound to an existing user or session.

State is consumed atomically with a conditional database update (single use),
after validating expiry, browser nonce hash, and (for broker connect) the active
session user and owned connection. Replay, expiry, browser mismatch, or a
concurrent second callback fails closed with a generic error. Raw state, codes,
tokens, nonces, and secrets are never logged.

The migrations refuse to downgrade while either state table (or the TOTP
replay counter) contains data, rather than silently discarding security state.

### 7.2 Callback identity binding and BYO broker connection

Anonymous platform login (`GET /auth/login`) establishes platform
identity/session only: it never creates a `BrokerConnection`, `BrokerApiKey`, or
`BrokerCredential`, never stores a broker token, and grants no market-data or
trading capability. A broker-supplied email is attached only when creating a
brand-new unowned account and is never used to link to an existing account or
to mark email ownership verified.

Broker connection is a separate authenticated flow (`POST
/auth/broker/connect/start`, requiring a step-up proof and an owned
credential-bearing connection for that user). It resolves the user's own stored
API key/secret only, fails closed when those credentials are missing or
invalid, never falls back to platform-wide credentials, and binds state to
user + session + connection. The callback validates the active session user and
owned connection/broker, attaches the resulting broker token only to that
connection and session, and can never attach a connection or token to another
user.

Platform login sessions carry a non-retrievable marker prefix
(`email:`, `google:`, `upstox:`, `mfa:`); broker-token lookup rejects markers
and returns tokens only for an active, owned, connected broker session.

### 7.3 Google OAuth nonce binding

The current authentication design includes backend-generated, HMAC-signed Google OAuth state containing a nonce.

The nonce returned to the frontend is later checked against the Google identity token's nonce so an ID token from an unrelated authentication attempt cannot silently satisfy the current login flow.

Google ID-token verification additionally requires `email_verified === true` and non-empty `sub`/`email`, valid `iss`/`aud`/`exp`, and a `nonce` claim matching the consumed backend state. The frontend forwards the state alongside the credential for both login and authenticated linking.

### 7.3.1 Account linking and verification (F-01)

- Email/password registration creates a `pending` account with `email_verified_at = NULL`; no session is issued until the email is verified.
- An unauthenticated Google sign-in that matches an existing email does not silently link; it returns conflict guidance to sign in through the existing method and use the authenticated `POST /auth/google/link` flow (verified email must match and the user must have an active session).
- Historical Google links (`google_linked_at IS NULL`) are untrusted. Legacy unverified accounts must complete the owner-claim flow, and claiming clears any untrusted legacy Google link.
- Legacy password accounts are never backfilled as verified; they require the owner-claim flow with a new password, which also revokes all existing sessions.
- Verification and claim emails are sent through the pluggable `email_delivery` boundary. Senders must return an explicit `EmailDeliveryResult`; a missing/malformed result, an exception, or a non-accepted result is treated as failed delivery. The default no-op sender reports `not_configured` and is never treated as successful delivery, so a real provider must be configured before verification emails can leave the system.
- Failed delivery must not leave a usable undelivered token: a failed registration deletes the just-created pending account and its tokens, and failed resend/claim delivery revokes the newly issued token. Raw tokens are never logged; failed-delivery logs contain only the error class. Generic responses never assert that delivery succeeded.
- `/readiness` exposes non-sensitive email-delivery readiness (`configured` and `status`: `configured`, `not_configured`, or `unavailable`) and never exposes tokens, recipient addresses, credentials, or provider secrets. When email delivery is not configured or unavailable, overall readiness reports degraded (`503`) because required authentication email operations cannot be performed. OAuth callback error redirects use only a small allowlist of safe internal codes (`authorization_denied`, `sign_in_failed`, `account_inactive`, `account_setup_failed`, `broker_connection_failed`), never raw provider or exception strings.

### 7.4 OAuth failure behavior

Invalid, expired, tampered, missing, or already-consumed authentication state must fail closed.

Do not downgrade a malformed signed state into a weaker unsigned flow.

---

## 8. Authorization and user isolation

Authentication answers **who is calling**.

Authorization answers **what that caller may access**.

Every protected data operation must enforce both.

### 8.1 Required ownership checks

User-scoped operations must constrain database queries by the canonical authenticated user_id.

This applies to:

- paper accounts;
- trades;
- executions;
- orders;
- positions;
- transactions;
- strategy-related state;
- GEX snapshots;
- broker connections;
- session records;
- tokens.

### 8.2 Cross-user access must fail

A request must not succeed merely because the caller knows another record's numeric/string ID.

An object identifier is not an authorization credential.

The correct security pattern is:

    authenticated user
           +
    requested resource ID
           |
           v
    ownership-constrained lookup
           |
           v
       allow or reject

### 8.3 No unsafe fallback

When the preferred user-owned resource is missing, the backend must not:

- select the first global record;
- select another user's connection;
- reuse an arbitrary broker token;
- fall back to another session;
- infer ownership from the client.

---

## 9. API security

### 9.1 Server-side validation

All externally supplied inputs must be validated on the server.

Pydantic/request validation is not a substitute for business-rule enforcement.

Security-sensitive business rules belong at or below the service/domain boundary so alternate API routes cannot bypass them.

### 9.2 Execution authorization

Paper execution endpoints must preserve:

- authentication;
- user ownership;
- market-status gating;
- authoritative server pricing;
- quantity/exposure validation;
- idempotency;
- transaction consistency.

Adding a new endpoint that writes execution state without these controls is a security defect.

### 9.3 Error responses

Error messages should reveal enough information for safe client behavior but should not disclose:

- credentials;
- access tokens;
- encryption material;
- internal authentication secrets;
- another user's protected data.

Provider errors should be sanitized where necessary before being exposed to clients.

---

## 10. CORS and browser boundary

The backend uses explicit CORS origins derived from configured frontend origins.

The current middleware:

- allows configured origins;
- allows credentials;
- allows the application HTTP methods required by the product;
- allows Content-Type, X-CSRF-Token, and the legacy X-Session-Id headers.

Production origins should remain explicit.

ALLOW_LOCALHOST_CORS is intended for development and must not become an accidental production-wide trust setting.

Never replace the explicit-origin model with unrestricted wildcard origins while credentials are enabled.

---

## 11. Authentication documentation and API docs

FastAPI interactive API documentation is disabled unless the configured debug mode enables it.

This reduces accidental exposure of the interactive API surface in production.

When debugging or enabling API documentation in a non-local environment, treat the exposure as an operational security decision.

---

## 12. Password security

Where email/password authentication is used, passwords are not stored as plaintext.

The current implementation:

- requires 15–128 characters for password-only accounts, rejects a local blocklist of common/weak passwords (including email local-part matches), and imposes no composition rules (`PASSWORD_MIN_LENGTH=15`, `PASSWORD_MAX_LENGTH=128`, `services/account_security.py:validate_password`); passwords are not trimmed, transformed, or logged; the policy is enforced on registration, reset, and change but is not retroactively applied to existing legacy users;
- generates a random 16-byte salt;
- hashes with scrypt (`N=16384, r=8, p=1, dklen=32`) and stores the parameters, salt, and derived digest in a self-describing `scrypt$N$r$p$salt$digest` format;
- verifies legacy PBKDF2-HMAC-SHA256 (480,000 iterations) hashes and rehashes them to scrypt on successful sign-in (`password_needs_rehash`, updated `password_changed_at`);
- compares derived digests using constant-time comparison.

Password verification failures must not leak whether an account or credential component exists beyond what the application's authentication contract intentionally exposes.

### 12.1 Anonymous registration cannot link credentials

An unauthenticated registration request is not proof of ownership of an existing account. `POST /auth/register` therefore returns the same non-enumerating generic `200` response (`GENERIC_REGISTER_RESPONSE`) for every outcome — new, duplicate, OAuth-existing, or concurrent `IntegrityError` — regardless of the account's identity source:

- new accounts are created `pending` with `email_verified_at = NULL` and no session;
- it never creates or replaces `password_hash` on an existing account;
- it does not overwrite `display_name`, status, identity source, verification state, or broker associations;
- it does not create a session or set a cookie;
- it does not reveal whether the address belongs to a local or OAuth-created account.

Verification/resend/claim endpoints also return generic responses that do not reveal account existence.

Verification tokens are stored only as hashes, are single-use with an expiry, and are consumed atomically; reissuing a token revokes prior active tokens of the same purpose. Legacy unverified accounts (including pre-F-01 password accounts and historical Google links) require the owner-claim flow (`POST /auth/claim/request` + `/auth/claim/complete`) with a new password, which verifies the email, activates the account, revokes all existing sessions, and clears untrusted legacy Google links. Legacy accounts are never backfilled as verified.

Linking a local password to an OAuth-created account requires a separate, explicitly designed flow that proves ownership — authenticated plus recent authentication, or a verified single-use, expiry-bound token. Supplying an existing address is never sufficient proof on its own.

### 12.2 Authentication anti-automation (F-02)

All unauthenticated auth entry points (`/auth/register`, `/auth/login-email`, `/auth/google`, `/auth/google/state`, `/auth/login`, `/auth/callback`, verify/resend/claim endpoints) and authenticated `/auth/google/link` are rate-limited through `services/rate_limiter.py`:

- separate progressive per-account and per-IP buckets with backoff and automatic recovery (no permanent lockout); pre-auth IP throttling always applies;
- account buckets are **source-scoped**: the keyed HMAC input binds endpoint, account identifier, and client IP, so an attacker on another source cannot exhaust the victim's account bucket and cause an email-only global lockout DoS;
- account failure state is reset after successful authentication for that source/account; IP buckets are retained so success cannot bypass pre-auth IP throttling;
- account identifiers and source IPs are never stored raw in account limiter keys;
- client IP trusts `X-Forwarded-For` only when the direct peer is in `TRUSTED_PROXY_IPS`, walking the chain right-to-left;
- excess requests return `429` with `Retry-After`; limiter failure fails closed with `503` and `Retry-After`;
- memory is bounded: idle entries are pruned and a hard tracked-key cap evicts the least-recently-seen entries;
- state is process-local in memory. It is lost on restart and not shared across multiple workers, so a shared limiter store is a deployment follow-up if horizontally scaled.

### 12.3 Password reset and change (F-06)

- `POST /auth/forgot-password` always returns the same generic non-enumerating response. A single-use, hashed, expiring reset token (`PASSWORD_RESET_PURPOSE`, 30-minute TTL, `PASSWORD_RESET_TOKEN_TTL_MINUTES`) is issued only for an active, email-verified account with a password, and only after delivery succeeds; failed delivery revokes the just-issued token immediately (fail-safe, no usable undelivered token, no raw token in logs).
- `POST /auth/reset-password` consumes the token atomically, validates the new password against the policy, stores the new scrypt hash, updates `password_changed_at`, and revokes every session for the user. Invalid/expired tokens return a generic error.
- `POST /auth/change-password` requires an authenticated session, verifies the current password, validates the new password, revokes other sessions (keeping the current one), and reports the number of revoked sessions.
- The frontend reset page (`/reset-password`) reads the token from the URL fragment into memory and scrubs it from the URL before submitting.

### 12.4 Multi-factor authentication (F-07 / Priorities B, C)

- TOTP (RFC 6238, SHA-1, 30-second step, 6 digits) with single-use recovery codes (`MFA_ENABLED=true` by default); no third-party dependency is introduced.
- TOTP replay prevention: a matched code is tied to its time-step counter and the last accepted counter is persisted per user (`users.last_totp_counter`). A counter less than or equal to the stored value is rejected; the update is atomic and the counter is not consumed when verification fails. Migration `f2a3b4c5d6e7` adds this column and refuses to downgrade while any counter is set.
- Recovery codes carry 128 bits of CSPRNG entropy (`secrets.token_hex(16)`, displayed as grouped hex) and are stored only as salted hashes. They are consumed atomically and single-use, never returned by status endpoints, and shown only once at enablement or regeneration. Regeneration and MFA disable invalidate prior codes; legacy 8-hex codes remain verifiable for compatibility.
- Enrollment (`POST /auth/mfa/enroll`) generates a secret bound to the account, returns an `otpauth://` URI, and requires a valid TOTP code before enabling (`POST /auth/mfa/enable`); the TOTP secret is stored encrypted (`users.mfa_secret_encrypted`). Account-level rate limiting applies to login verification, enrollment, enablement, disablement, and recovery-code use.
- Disabling MFA (`POST /auth/mfa/disable`) requires a step-up proof whose issuance itself requires the current password AND a valid TOTP or recovery code — neither password alone nor a TOTP code alone is sufficient.
- A pending MFA challenge awaiting second-factor entry is held only in memory by the frontend (never `localStorage`/`sessionStorage`) and expires with a short TTL.
- Login (`POST /auth/login-email`, `POST /auth/google`) for an MFA-enabled account returns `mfa_required: true` with a short-lived single-use challenge token (`MFA_LOGIN_PURPOSE`, 5-minute TTL) and no session cookie; `POST /auth/mfa/verify` accepts a TOTP code or a single-use recovery code and only then issues the session cookie and CSRF token. Recovery codes are consumed atomically.
- Passkeys/WebAuthn are not implemented in the current baseline; TOTP + recovery codes are the supported second factor. Passkey support would be a separate approved change.

### 12.5 Step-up re-authentication for sensitive actions (Priority D)

Sensitive account-security actions require a fresh, short-lived proof issued by
`POST /auth/step-up` immediately before the action:

- protected actions: MFA enrollment, enablement, disablement, recovery-code
  regeneration, broker API credential store/update, broker OAuth reconnection,
  and Analytics Token connect/replace/revoke;
- the proof is bound to the current user, session, and exact purpose; TTL is
  clamped to at most 5 minutes; only its SHA-256 hash is stored; the raw value
  is returned once in the JSON response and sent via `X-Step-Up-Token` (or body
  field), never in a URL or log; ordinary login/MFA challenge tokens cannot
  substitute;
- consumption is an atomic single-use conditional update; missing, invalid,
  expired, replayed, wrong-purpose, wrong-user, or wrong-session proofs fail
  closed with `403`;
- issuance requires the primary password; MFA-enabled accounts also require a
  second factor (TOTP or recovery code), and `mfa_disable` always requires both;
  failed second-factor checks do not consume the TOTP counter or a recovery
  code; passwordless accounts fail closed until a password is configured.

The frontend settings page collects re-authentication in memory in a step-up
panel and sends the proof only as the `X-Step-Up-Token` header.

---

## 13. Paper-trading security boundary

Paper trading is not merely a UI feature; it is a stateful financial simulation domain.

The security model therefore treats:

- order acceptance;
- fill price;
- fill quantity;
- position changes;
- cash changes;
- P&L;
- journal updates

as protected server-side state.

### Required properties

1. The frontend cannot declare a fill successful by itself.
2. Client-provided prices cannot override the authoritative execution price unless an explicitly supported, validated path permits it.
3. Closed or unknown market state must reject execution.
4. Replayed requests must not produce duplicate financial effects.
5. Cross-user position/exposure references must be rejected.
6. Concurrent state changes must preserve transaction and locking guarantees.

---

## 14. Broker capability separation

Broker connections track distinct capability concerns such as:

- authentication;
- market-data access;
- trading access.

The existence of a valid broker connection does not automatically mean every capability is active.

Code must check the capability needed for the operation.

For example, a read-only data credential must not be assumed to authorize trading.

---

## 15. GEX and analytics security

GEX is an analytics domain, but the same ownership and authentication rules apply.

### User-scoped GEX

Authenticated GEX snapshots must be scoped to the authenticated user.

### Background capture

Background GEX capture must require explicit:

- user identity;
- broker connection;
- usable authorization;
- configured capture enablement.

The capture loop must not choose an arbitrary broker connection belonging to another user.

### Data handling

Market analytics must preserve provenance and ownership distinctions.

A derived analytical record must not accidentally become an authorization bypass merely because its contents are non-transactional.

---

## 16. Logging and observability

Logging is required for security-relevant operational events, but logs are not a credential store.

Safe examples include:

- event type;
- outcome;
- sanitized provider error code;
- timestamp;
- short non-sensitive identifier/prefix;
- request/correlation identifier where available.

Never log:

- passwords;
- broker API secrets;
- access tokens;
- refresh tokens;
- encryption keys;
- full session IDs;
- authorization codes;
- signed OAuth state when it contains reusable authentication material.

Review new logging code specifically for accidental secret leakage.

---

## 17. Background-task security

Background tasks operate without a browser request and therefore must not invent user context.

A background process must explicitly know:

- which user it is operating for;
- which broker connection it may use;
- what capability is required;
- what authorization artifact is valid;
- what data may be persisted.

The current GEX capture loop is intentionally configured with a specific GEX_USER_ID and resolves an explicit default connection.

Future background jobs must follow the same principle rather than scanning all users or choosing arbitrary credentials.

---

## 18. Database security

### 18.1 Schema authority

Alembic is the authoritative production schema mechanism.

Security-sensitive constraints, indexes, ownership fields, uniqueness rules, and foreign keys must be migrated deliberately.

### 18.2 Data integrity

Security includes integrity, not only confidentiality.

Changes involving identity, broker connection, execution, positions, or transaction records must preserve transaction boundaries and concurrency controls.

### 18.3 Sensitive columns

Sensitive database fields must be classified deliberately.

Examples include:

- password hashes;
- encrypted broker credentials;
- encrypted broker tokens;
- refresh tokens;
- session hashes;
- encrypted MFA TOTP secrets (`users.mfa_secret_encrypted`);
- MFA recovery-code hashes (`users.mfa_recovery_codes_hashed`);
- keyed client IP hashes (`user_sessions.ip_hash`).

Encrypted-at-rest does not mean the plaintext may be freely exposed elsewhere in the application.

---

## 19. Frontend security rules

The frontend must be treated as an untrusted execution environment.

Do not put into browser-visible code:

- broker API secrets;
- encryption keys;
- backend-only credentials;
- server authorization decisions;
- private provider tokens that do not need to reach the browser.

The session identifier lives only in an `HttpOnly` cookie set by the backend; the frontend must not read it, persist it in `localStorage`/`sessionStorage`, place it in a URL fragment, or send it as a WebSocket subprotocol. The CSRF synchronizer token is held only in memory. Step-up proofs are likewise held only in memory, sent only via `X-Step-Up-Token`, and never placed in URLs or storage.

The Next.js app emits security headers (`nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, restrictive `Permissions-Policy`, production-only HSTS) from `next.config.js` and a Content-Security-Policy from `middleware.js` with a per-request CSPRNG nonce (`lib/csp.js`). Next.js only attaches the nonce to its inline bootstrap/streaming scripts during dynamic rendering, so the root layout sets `dynamic = "force-dynamic"` and all routes render per request. In production `script-src` is `'self' 'nonce-…' https://accounts.google.com` with no `'unsafe-inline'` and no `'unsafe-eval'`; development additionally allows `'unsafe-eval'` for framework tooling but still forbids inline scripts. `script-src-attr 'none'`, `frame-ancestors 'none'`, `base-uri 'self'`, `form-action 'self'`, `object-src 'none'`, and API/WS-origin `connect-src` are enforced in both modes.

Known limitation: `style-src` retains `'self' 'unsafe-inline'` because existing components use React inline `style` props; migrating to a nonce/hash-based style pipeline is a follow-up and is not treated as a substitute for script protection.

Backend authorization remains mandatory regardless of frontend route protection.

Do not treat hidden UI controls as access control.

---

## 20. Configuration security baseline

The following configuration categories are security-sensitive:

- TOKEN_ENCRYPTION_KEY;
- broker API keys/secrets;
- broker tokens;
- database credentials/URLs;
- frontend/backend origins;
- OAuth configuration;
- Google authentication configuration;
- debug flags;
- CORS development switches.

Operational rules:

- secrets belong in protected environment configuration;
- do not commit .env or secret values;
- production configuration should be explicitly reviewed;
- development-only flags must not be silently enabled in production;
- changing security-critical configuration requires verification.

---

## 21. Threat categories

The architecture should explicitly defend against at least these classes of failure:

| Threat | Primary control |
|---|---|
| Session theft/reuse | Strong random session IDs, expiry, revocation, ownership checks |
| Session exfiltration via XSS | HttpOnly cookie-only transport; no session ID in JS/storage/URL |
| Cross-site request forgery | Session-bound HMAC synchronizer token (`X-CSRF-Token`) enforced on unsafe cookie-auth requests |
| Clickjacking / MIME sniffing | `X-Frame-Options: DENY`, CSP `frame-ancestors 'none'`, `nosniff` |
| Credential stuffing / brute force | Progressive source-scoped account + IP rate limiting, fail-closed limiter |
| MFA bypass / replay | TOTP time-step counter persistence (`<=` replay rejection), 128-bit single-use recovery codes, short-lived single-use challenge token, step-up re-authentication; encrypted secret, hashed recovery codes |
| Sensitive-action CSRF/session abuse | Purpose/user/session-bound single-use step-up proofs (<=5 min, hashed at rest, header transport) |
| Password reset token abuse | Hashed single-use expiring token; generic responses; fail-safe delivery; revoke all sessions on reset |
| Session mix-up | Canonical UserSession → User.id resolution |
| OAuth CSRF/state tampering | CSPRNG state hashed at rest, protected browser-binding nonce, dedicated purpose tables, atomic consume |
| OAuth replay | Short expiry + atomic single-use consumption; conservative downgrade refusal |
| Google ID-token replay across auth attempts | Nonce binding |
| Cross-user resource access | User-scoped authorization queries |
| Broker credential disclosure | Encryption at rest + secret-safe logging |
| Duplicate paper execution | client_order_id idempotency |
| Client-side price manipulation | Server-authoritative market price resolution |
| Execution outside market session | Backend execution-time market gate |
| Concurrent state corruption | Transactions, constraints, locks, and concurrency tests |
| CORS over-permission | Explicit configured origins |
| Production debug/API-doc exposure | Debug-gated API documentation |
| Historical/analytics data leakage | Explicit ownership and data-source boundaries |

This table is a baseline, not a complete threat model.

---

## 22. Security-sensitive changes require additional review

Treat a change as security-sensitive when it touches:

- backend/app/identity.py;
- backend/app/routers/auth.py;
- backend/app/routers/deps.py;
- backend/app/services/token_store.py;
- backend/app/crypto.py;
- broker connection/token models;
- authentication dependencies;
- CORS settings;
- session cookies/headers;
- OAuth state or nonce handling;
- user-scoped query logic;
- execution authorization;
- encryption configuration;
- secret handling/logging;
- database constraints protecting ownership;
- production security configuration.

For these changes, normal functional tests are not enough. Verify both the positive path and the relevant rejection/isolation path.

---

## 23. Security verification expectations

A security-sensitive change should, where applicable, verify:

### Authentication

- valid session succeeds;
- missing session is rejected;
- expired session is rejected;
- revoked session is rejected;
- inactive/suspended user is rejected.

### Authorization

- user can access owned data;
- user cannot access another user's data;
- object IDs alone cannot bypass ownership;
- missing resources do not trigger unsafe fallback.

### OAuth

- valid state succeeds;
- tampered/unknown state fails;
- expired state fails;
- replayed state fails (single-use consumption is enforced by an atomic conditional update);
- incorrect browser-binding nonce fails;
- wrong user/session/connection broker callback fails without attaching tokens;
- migration upgrade/downgrade refusal preserves state.

### Step-up re-authentication

- missing, invalid, expired, replayed, wrong-purpose, wrong-user, and
  wrong-session proofs are rejected with `403`;
- MFA-enabled accounts require primary + second factor; disable requires both;
- failed second-factor attempts do not consume TOTP counters or recovery codes.

### Secrets

- encrypted values decrypt correctly with the configured key;
- plaintext secrets do not appear in logs or API responses;
- key-mismatch behavior fails safely.

### Trading

- market-closed execution is rejected;
- unknown market state is rejected;
- duplicate idempotency requests do not double-apply state;
- cross-user execution references are rejected;
- concurrent updates preserve consistency.

### Browser boundary

- allowed origins work;
- unauthorized origins are rejected;
- production does not accidentally enable development CORS behavior.

---

## 24. Incident-response baseline

When a secret or authentication artifact is suspected to be compromised:

1. stop further exposure;
2. identify the affected secret class and scope;
3. revoke/rotate the affected credential where supported;
4. rotate TOKEN_ENCRYPTION_KEY only through the controlled re-encryption procedure when applicable;
5. invalidate affected sessions/tokens;
6. inspect logs and recent changes for exposure paths;
7. record the incident and remediation;
8. add a regression check where a code defect caused the exposure.

Do not hide a security incident by deleting only the visible artifact from Git history or logs while leaving the credential active.

---

## 25. Security change-control rule

Security architecture must not drift through small unreviewed changes.

When a proposed implementation weakens a security invariant:

- do not silently implement the weaker behavior;
- record the conflict;
- inspect the relevant decision/invariant;
- obtain the required architectural/security approval;
- update the decision/invariant record if the change is intentional;
- add verification covering the new boundary.

Security is part of correctness.

---

## 26. Security principle

The secure default for StrikeNova is:

**Authenticate explicitly → authorize by canonical user identity → keep secrets server-side and encrypted → enforce domain rules at the backend boundary → fail closed → verify both success and rejection paths.**
