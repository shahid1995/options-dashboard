# StrikeNova — Decision Records

**Status:** Canonical · **Owner:** Founder · **Last reviewed:** 2026-09-18

Durable reasoning and full context live in the **Obsidian Second Brain**
(knowledge authority). This file mirrors the **engineering effect** of accepted
decisions so agents can honor them from inside the repository. When a decision
changes, it changes through the governance process — not by silent edits.

Format: **ADR-NNN · Title · Status · Evidence**.

---

## ADR-001 · Authority hierarchy and single governance system · Accepted

Founder (final) · Obsidian (knowledge/context) · GitHub (implementation/
project) · Hermes/FreeBuff (execution). Exactly one governance layer: the
canonical control-document set at the repository root. Evidence:
[`PROJECT-CONTROL.md`](PROJECT-CONTROL.md).

## ADR-002 · Alembic is the sole schema authority · Accepted

All schema changes flow through Alembic migrations. Application code and tests
never issue ad-hoc DDL. Existing migrations are never edited to satisfy tests;
new migrations require independent evidence of a schema-contract gap. Evidence:
`docs/PHASE_10_1A_DATABASE_MIGRATIONS.md`, `backend/alembic/`,
`backend/tests/test_day5_alembic_authority.py`.

## ADR-003 · Database portability with CockroachDB production target · Superseded by ADR-019

> **Superseded (ADR-019, accepted on `main` in PR #148, 2026-11-20).**
> CockroachDB is **retired**; the accepted strategic production database is
> **Neon PostgreSQL** (PostgreSQL 16). The `strikenova-production` project and
> Neon provisioning-membership artifacts are recorded as observed in the
> ADR-017/018 amendment below. Those project-level artifacts do **not** mean
> that the production application database has completed guarded bootstrap,
> role/privilege verification, data carry-over or cutover; those remain
> separately controlled readiness steps. The historical CockroachDB evidence
> cited below is retained as historical record and is not active target
> configuration. ADR-017/018 (the row-lock migration lease) is PostgreSQL-only;
> `app/db.py` refuses an unleased CockroachDB migration path.

The backend stays portable: SQLite for local development, PostgreSQL-compatible
CI (service container), CockroachDB validated as the production runtime
(dialect `cockroachdb+psycopg`). Production deploys target CockroachDB Cloud.
Evidence: `docs/architecture/COCKROACH_RUNTIME_VALIDATION.md`,
`docs/architecture/COCKROACH_LIVE_COMPATIBILITY_VALIDATION.md`,
`backend/tests/test_cockroachdb_compat.py`, CI `PostgreSQL compatibility`.
(Historical.)

## ADR-004 · Railway superseded; production topology is Vercel/Render/Neon PostgreSQL · Superseded database target (ADR-019)

> **Database target superseded (ADR-019, accepted on `main` in PR #148).** The
> topology is frontend on **Vercel**, backend on **Render**, strategic production
> database **Neon PostgreSQL** — not CockroachDB Cloud. The Neon project and
> provisioning-membership artifacts are recorded in the ADR-017/018 amendment
> below; their existence does not certify the application database as
> production-ready or cut over. Guarded application role/privilege verification,
> lease bootstrap, data carry-over, Render configuration and production cutover
> remain distinct founder-controlled readiness steps. No Render or production
> cutover is authorized by this record. The CockroachDB wording below is
> historical.

Railway was an early staging experiment (see `docs/RAILWAY_INFRASTRUCTURE_AUDIT.md`,
2026-08-31 — historical). Current topology: frontend on **Vercel**, backend on
**Render**, production database on **CockroachDB Cloud**. Evidence:
`docs/architecture/VERCEL_STAGING_DEPLOYMENT.md`,
`docs/architecture/RENDER_STAGING_DEPLOYMENT.md`, `frontend/vercel.json`.
(Historical database target.)

## ADR-005 · BYOB broker architecture · Accepted

Users connect their own broker accounts (Upstox first) through OAuth. Broker
tokens authorize broker API calls only; they never authenticate the StrikeNova
platform. Broker credentials are encrypted at rest and scoped per connection.
Evidence: `docs/BROKER_AUTHORIZATION_ARCHITECTURE.md`,
`docs/PHASE_10_2B_CONNECTION_ARCHITECTURE.md`.

## ADR-006 · Platform identity separate from broker authorization · Accepted

StrikeNova platform identity (email/Google) issues its own durable
`UserSession` records. A valid platform session needs no broker token;
platform-only users authenticate with `access_token = None`. Evidence:
`docs/PHASE_10_2_IDENTITY_HARDENING.md`, `docs/superpowers/specs/2026-09-16-strikenova-auth-account-security-design.md`.

## ADR-007 · Secure browser session transport (cookie-only) · Accepted

The only browser platform-session transport is the HttpOnly `strikenova_session`
cookie. Retired: `session_id` cookie name, `localStorage`/`sessionStorage`
session storage, URL-fragment/query session capture, frontend `X-Session-Id`
injection, WebSocket subprotocol credentials. `X-Session-Id` remains a
server-side compatibility transport for legacy/test clients. Transient (5xx/
network) `/auth/me` failures preserve authenticated UI state with a retryable
error; only 401/403 clear it. Evidence: PR #62 (merged at `aa70629`),
`backend/app/routers/deps.py`, `frontend/lib/session.js`,
`backend/tests/test_secure_session_cookies.py`,
`frontend/lib/session-transport.test.js`, `frontend/lib/useAuth.behavior.test.js`.

## ADR-008 · Signed broker OAuth state · Accepted

Broker OAuth state is HMAC-signed with session binding and a TTL; legacy
unsigned state is rejected. Google id-token flows bind a nonce through the same
signing mechanism. Evidence: `docs/PHASE_10_2B_3` line of work,
`backend/app/services/token_store.py` (`create_oauth_state`,
`consume_oauth_state`, Google nonce binding), `backend/tests/test_day3_security.py`.

## ADR-009 · Server-authoritative paper trading · Accepted

Paper-trading equity, positions, exits, and P&L are computed and persisted
server-side; the client is a renderer. GEX conventions (sign, flip/wall,
aggregation) are owned by `docs/GEX_V1_0_SPEC.md`. Evidence:
`backend/app/services/paper_execution.py`, `docs/GEX_V1_0_SPEC.md`.

## ADR-010 · Historical engineering record is evidence, not open work · Accepted

`options-dashboard-project/docs/` documents completed phases. They are not
recreated as open issues unless an issue explicitly reopens or supersedes the
work. The current status snapshot is
`docs/superpowers/STRIKENOVA_IMPLEMENTATION_STATUS.md`. Evidence:
[`PROJECT-CONTROL.md`](PROJECT-CONTROL.md) §Existing project history.

## ADR-011 · Phase 10.2 account security — standing status record · Accepted

The approved Phase 10.2 design and execution plan
(`docs/superpowers/specs/2026-09-16-strikenova-auth-account-security-design.md`,
`docs/superpowers/plans/2026-09-16-strikenova-auth-account-security-execution-plan.md`)
was **not uniformly complete**. Standing status (all workstreams complete as
of 2026-09-19 — Issue #69/ADR-013):

| Workstream | Status |
|---|---|
| Identity/session hardening | Completed |
| Token/OAuth-state work | Completed |
| Account-auth implementation | Completed (email-token landing routes added by PR #70, Issue #69) |
| Secure browser session transport | Completed by PR #62 (Issue #61) |
| Transactional email provider integration | **Implemented and live (Brevo adapter, Issue #65); real delivery verified (Issue #67) — see ADR-012** |
| Real mailbox/email-delivery verification | **Verified 2026-09-19 (staging, Brevo delivery; Issue #67)** — see ADR-012 |
| Final end-to-end Phase 10.2 release/security gate | **Complete (2026-09-19, Issue #69)** — see ADR-013 |

Evidence: account-auth route surface (`/auth/account/*` in
`backend/app/routers/auth.py`), security record models and services
(`backend/app/services/account_security.py`, `app/identity.py`), provider-neutral
`EmailSender` boundary with the explicit `EMAIL_PROVIDER` selection and the
Brevo adapter behind it (`backend/app/services/email.py` —
`BrevoEmailSender`, `api-key` header, Brevo `smtp/email` payload; default
remains the deterministic in-memory test sender), secure-transport regressions
(`backend/tests/test_secure_session_cookies.py`,
`frontend/lib/useAuth.behavior.test.js`). Real mailbox/email-delivery
verification and the final Phase 10.2 release/security gate remained pending —
until both pass, no document may describe Phase 10.2 account security as
fully complete. *(Update 2026-09-19, Issue #67: real mailbox/email-delivery
verification is now COMPLETE on staging — registration verification,
resend-verification, password reset (with full session revocation), and
e-mail change all delivered by Brevo to real external mailboxes and consumed
end-to-end with single-use replay rejection; see ADR-012. The final
end-to-end Phase 10.2 release/security gate remains PENDING.)* *(Update
2026-09-19, Issue #69: the final end-to-end Phase 10.2 release/security gate
is now COMPLETE on the merged feature tip `798c6c2` — see ADR-013.)*

## ADR-013 · Phase 10.2 final release/security gate PASSED on the merged tip · Accepted

Date: 2026-09-19 · Reference: Issue #69

**Decision/record:** the final end-to-end Phase 10.2 release/security gate was
executed fresh against the integrated feature tip
`798c6c295a3fcdce58de5a78816ffa7c8049494c` (merge of PR #70, which added the
missing email-token landing routes `/verify-email`, `/reset-password`,
`/verify-email-change` — the last gate blocker). All criteria passed with
fresh evidence:

- Focused backend suites (account-security, account flows, secure session
  cookies, security gaps, Brevo provider, rate limiter, session/token
  separation, platform-session-no-broker): **228 passed**.
- Full backend suite: **5895 passed / 5 failed / 102 skipped** — the 5 are the
  documented TESTING.md baseline failures (market-data/timestamp/upstox
  adapter), no auth/email signatures.
- Frontend: **85 files / 1878 tests passed**; production build succeeds.
- Alembic chain from a clean disposable PostgreSQL 17 database reaches single
  head `c1d2e3f4a5b6`; identity/account-security tables coexist with all
  broker/BYOB and GEX tables.
- Security-material audit: tokens never rendered/stored/logged; URL tokens
  stripped on open; HttpOnly `strikenova_session` remains the only browser
  session transport; no retired transports or secrets in source.
- Browser matrix on the integrated tip (11/11): unauth redirect, login,
  refresh persistence, protected navigation, logout, Back-after-logout,
  direct protected URL, revoked session, `/auth/me` 401 → `/`, network
  failure → retryable without forced logout, broker-disconnected ≠ platform
  logout.
- Email flows user-facing through the integrated routes: registration →
  clicked verification link → verified (replay 400); password reset → clicked
  link → new password set on-page → prior sessions revoked, old password 401,
  new password 200 (replay 400); email change → confirmation delivered to the
  new address only → clicked → account email changed (replay 400). Link-free
  password-changed and email-changed notifications delivered.
- Broker OAuth/BYOB regression: **141 passed**.

**Effect on ADR-011:** "Final end-to-end Phase 10.2 release/security gate"
moves from Pending to **Complete (2026-09-19, Issue #69)**. Phase 10.2
account security is complete on this branch.

## ADR-012 · Real transactional-email delivery verified on staging (Brevo) · Accepted

Date: 2026-09-19 · References: Issue #65 (implementation), Issue #67 (verification)

**Decision/record:** the Brevo transactional provider was configured on the Render
staging service (`strikenova-api-staging`, `srv-daj4vetg1s2s739ecvfg`) and real
mailbox delivery was verified end-to-end at deploy
`dep-damommnf3r2c73ap40jg` (commit `546307d576b9775250be85c5561e3fdea29196ae`).

Configuration (secrets never printed): `EMAIL_PROVIDER=brevo`,
`BREVO_API_KEY` present (Render secret store only),
`BREVO_API_URL=https://api.brevo.com/v3/smtp/email`,
`EMAIL_FROM_ADDRESS=business.ikon@gmail.com` (delivered by Brevo via its
authenticated relay `business.ikon@12187463.brevosend.com`),
`EMAIL_BASE_URL=https://strikenova-frontend-staging.vercel.app`.

Verified with real external mailboxes (GuerrillaMail-controlled):
1. Registration verification email — DELIVERED; tracking-redirect target proven to
   be `…/verify-email?token=…` on `EMAIL_BASE_URL`; token consumption 200; replay
   rejected 400.
2. Resend-verification — generic-success contract honored (no email after the
   account was already verified; enumeration resistance intact).
3. Password reset — DELIVERED; link `…/reset-password?token=…`; reset 200; replay
   400; ALL existing sessions revoked (old session 401); old password rejected;
   "Your StrikeNova password was changed" notification DELIVERED (link-free).
4. Email change — confirmation DELIVERED to the NEW address only
   (`…/verify-email-change?token=…`); consumption 200 changed the account email;
   replay 400; "Your StrikeNova email address was changed" notification DELIVERED
   (link-free).

Evidence limitation (recorded, not blocking): the Brevo credential is
send-scoped — `/senders`, statistics and account read endpoints are not
accessible (HTTP 403/404) and the events feed returned no rows for this key, so
provider-side per-message ids could not be collected. Delivery evidence is the
actual receipt in the controlled mailboxes, which is the stronger standard.

**Effect on ADR-011:** "Real mailbox/email-delivery verification" moves from
Pending to **Verified (2026-09-19, staging)**. *(Update 2026-09-19, Issue #69:
the final gate subsequently passed — ADR-013; Phase 10.2 is complete on this
branch.)*
## ADR-014 · Production database configuration is fail-closed · Accepted

Context: the production SQLite refusal (Day 4) relied on Railway-era
markers (`RAILWAY_ENVIRONMENT`, `RAILWAY_SERVICE_NAME`, `PRODUCTION`) and
only logged a warning, so a Render production deployment without a valid
`DATABASE_URL` would silently boot onto ephemeral in-container SQLite.

Decision (post-merge hardening on the Day 46 release tree, `b960ca2f`):

* `STRIKENOVA_ENV=production` (case-insensitive) is the provider-neutral
  production signal; the Railway-era indicators remain only for backward
  compatibility.
* When production mode is active, startup **fails closed**: missing
  `DATABASE_URL` or a SQLite `DATABASE_URL` raises `RuntimeError`
  ("production database configuration is required"); PostgreSQL/CockroachDB
  URLs proceed unchanged through the existing psycopg normalization.
* Failure messages never embed the connection string (no credential leak).
* Non-production environments keep intentional SQLite behavior; Alembic
  remains the sole schema authority and startup still runs
  `init_db()` → `alembic upgrade head`.

Evidence: `tests/test_production_db_guard.py` (fail-closed, provider-neutral,
redaction cases); Day 4 contract tests updated to the fail-closed semantics.

## ADR-015 · Production frontend API configuration is fail-closed · Accepted

Context: `next.config.js` substituted a hardcoded Railway URL
(`options-dashboard-production-fb47.up.railway.app`) whenever
`NEXT_PUBLIC_API_URL` was absent, and Next.js inlines `env` values into the
client bundle. A production build without the variable therefore succeeded
while silently pointing every REST/WebSocket/OAuth-derivation at a backend
that no longer exists — the exact failure mode observed in the current
Vercel production deployment.

Decision:

* `NEXT_PUBLIC_API_URL` is **mandatory for production builds**. The
  `next.config.js` boundary calls the pure validator `lib/apiConfig.js`
  (`requireApiUrl`) and any missing/blank/whitespace, non-URL, non-http(s),
  plain-http, localhost/loopback, or historical-Railway value aborts the
  build with a clear configuration error before any artifact is produced.
* No fallback backend URL exists in executable configuration; the Railway
  URL is rejected outright and may appear only in clearly historical docs.
* Non-production builds keep intentional local behavior: an unset value
  yields relative-URL mode, and http/localhost backends are allowed (with a
  non-https warning).
* `NEXT_PUBLIC_API_URL` remains the single source of truth driving REST
  (`baseURL`), WebSocket (`chainWsUrl`, http→ws / https→wss), and the
  OAuth callback/origin derivations; no second backend variable is
  introduced.

Evidence: `lib/apiConfig.test.js` (19 tests: valid/missing/empty/whitespace,
Railway rejection, https/localhost/scheme rules, REST+WS consistency,
no-fallback source assertions); production build probes (build fails without
the variable; with a synthetic `https://api.example.test` the value is baked
into client chunks and SSR output with zero Railway references).

## ADR-016 · Runtime/migration database identity separation (opt-in) · Accepted

Context: production startup runs `init_db()` → `alembic upgrade head` under
the same identity that serves requests, forcing the runtime credential to
hold database-owner/DDL privileges. The 2026-09-25 privilege-probe incident
(a `DROP DATABASE` executed by the application identity during a boundary
check) demonstrated the blast radius of that model.

Decision:

* `STRIKENOVA_MIGRATION_DATABASE_URL` (optional) runs Alembic under a
  dedicated migration identity; the runtime credential can then be
  restricted to DML with no schema ownership.
* When unset, behavior is identical to the historical single-identity model
  (fallback = the runtime engine URL) — existing deployments, staging, and
  all current tests are unaffected.
* Migration URLs pass through the existing `normalize_database_url` and the
  ADR-014 production guard semantics remain authoritative.
* The validated end-state (proven on a disposable database): migrator
  identity runs the full 27-revision chain from empty to `d46aa0000001`
  (52 tables) and is a no-op at head; runtime identity with DML-only grants
  passes INSERT/SELECT/UPDATE/DELETE while CREATE/DROP/ALTER, CREATE
  DATABASE/ROLE, and GRANT admin are all denied.

 rollout note: production cutover to the two-identity model is a separate
founder-authorized deployment task (create `strikenova_prod_migrator`,
grant per ADR-014 analysis, set `STRIKENOVA_MIGRATION_DATABASE_URL` on
Render, redeploy, verify, then downgrade the runtime credential's grants).

## ADR-017 · Migration serialization via transactional lease lock · Accepted

> **Superseded in part (2026-11-21, Issue #145).** The founder approved the
> ADR-017/018 lease protocol (`docs/ADR-017-018-POSTGRES-LEASE-DESIGN.md`,
> commit `ae2226e`), which retires the renewal thread described below. The
> implemented protocol is a PostgreSQL row-lock lease with a 256-bit owner
> token (only its SHA-256 hash stored), a versioned `SECURITY DEFINER`
> function set in `migration_internal`, an authoritative `lease_protocol`
> control row, a transaction-scoped cross-version advisory guard, a deployment
> barrier, and `python -m app.migrate` as the only supported migration path.
> A bare `alembic upgrade head` against PostgreSQL now fails closed. The
> operating contract, runbook and measured TTL are recorded in
> `docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md`. The historical decision text
> below is retained for provenance.

Context: every application instance runs `init_db() -> alembic upgrade head`
during startup (Render free plan has no release command, so migrations cannot
be moved to a deploy step without changing the deployment model). Two
instances starting simultaneously can execute the same schema DDL
concurrently; this produced a real `DuplicateTable` startup failure during
the 2026-09 production recovery event. ADR-016 changed WHO migrates, not
WHETHER concurrent migration attempts can overlap.

Decision:

* A single-row transactional lease lock (`_migration_lock`) is acquired
  around the entire Alembic execution, using the migration identity URL
  (ADR-016); SQLite targets skip the lock (single-process by construction).
* Bootstrap (`CREATE TABLE IF NOT EXISTS` + `INSERT ON CONFLICT DO NOTHING`)
  uses only transactional statements with bounded 40001 retries, so an EMPTY
  database is safe: no Alembic table or application table is required first.
* The lease carries an expiry (`MIGRATION_LOCK_TTL_SECONDS`, default 120)
  renewed by the holder (interval `max(1.0, TTL/3)`, i.e. TTL/3 with a 1s
  floor — strictly below the TTL so an alive holder never leaves an expiry
  gap). Configuration enforces `MIGRATION_LOCK_TTL_SECONDS >= 2`: the
  renewal interval is only strictly below the TTL when TTL >= 2, so TTL <= 1
  could let a live, renewing holder's lease lapse between renewals and let
  a waiter steal it. The no-expiry-gap guarantee holds only for valid
  (TTL >= 2) configurations. A crashed holder stops renewing;
  waiters take over the expired lease and re-run the idempotent chain, so a
  wedged holder can never block recovery permanently.
* *(Retired 2026-11-21)* Waiters polled up to `MIGRATION_LOCK_WAIT_SECONDS`
  (default 900) and then failed closed. The implemented lease replaces this
  with a monotonic admission budget (`MIGRATION_LEASE_WAIT_SECONDS`, default
  180 s) over retryable SQLSTATEs only (`45002`, `55P03`, `40001`, `40P01`).
* Lock lifecycle emits structured credential-free logs: acquisition started,
  acquired (incl. takeover flag), already-current observation, released.

Validation (disposable CockroachDB, 2026-09-25): two simultaneous full-chain
migrations from an empty database serialized correctly (second instance
waited the whole ~10.5-minute chain and acquired 1.1s after release; no
duplicate DDL); 3x synthetic concurrent-DDL rounds serialized; a crashed
holder's lease was taken over in ~6s; a renewing holder caused a bounded
fail-closed; runtime identity remained DML-only and owns zero tables.

Residual: the CLI path (`alembic upgrade head` run manually) bypasses the
lease and remains operator-controlled; the startup race is eliminated for
application instances, not for out-of-band operator execution. Standalone
CLI runs resolve their database through
`app.db.resolve_migration_database_url` (precedence: explicit
`sqlalchemy.url`/CLI-configured URL, then `STRIKENOVA_MIGRATION_DATABASE_URL`,
then `DATABASE_URL`), so a manual run uses the migration identity by default
— the same identity as startup migrations — and only an explicit operator
URL overrides it. Operators must ensure that identity is the intended one:
running a manual migration under a DML-only runtime identity would create
future tables that lack the runtime default privileges (ADR-018).

## ADR-018 · Production future-table privilege defaults (actual creator-role scope) · Accepted

Context: a table-level `GRANT ... ON ALL TABLES IN SCHEMA` affects only
objects that exist when the grant is applied. Future application objects must
therefore receive runtime privileges through schema-scoped default ACLs.
Those defaults must be attached to the role that actually creates the objects,
which differs between the supported ownership topologies.

Decision:

* Default privileges are scoped to database `strikenova`, schema
  `public`, and the actual application-object creator. They are never a
  global default ACL.
* **Topology A:** the migrator itself creates application objects, so defaults
  are bound to `strikenova_prod_migrator`.
* **Topology B:** the migration connection authenticates as
  `strikenova_prod_migrator`, but application DDL executes inside the
  verified `SET ROLE strikenova_prod_ddl_owner` window. The DDL owner is the
  object creator, so defaults are bound to
  `strikenova_prod_ddl_owner`, not the migrator login.
* In either topology the defaults grant exactly
  `SELECT, INSERT, UPDATE, DELETE` on future tables and `USAGE` on future
  sequences to `strikenova_production_app`.
* The runtime identity receives no `CREATE`, `ALTER`, `DROP`,
  `TRUNCATE`, ownership, admin or role-management privileges through these
  defaults or otherwise.
* Creator-role changes require reapplying and verifying the schema-scoped
  defaults for the new creator in the same approved topology change. Defaults
  do not follow a creator-role change automatically (Invariant 6f).

Historical evidence: the 2026-09-26 verification and the PR #106 live
confirmation described the earlier Topology A migrator-creator arrangement.
The two migrator-bound `pg_default_acl` rows and the
`_migration_lock` observation are retained as a dated historical snapshot;
they are not instructions for Topology B. The Topology B role sequence and
the privilege verifier matrix are specified in
`docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md` §§5.1, 8.1 and 8.2. The
Neon project/provisioning membership observations are recorded in the
ADR-017/018 amendment immediately below; they do not, on their own, certify
production cutover or completion of the application database readiness gates.

## ADR-017/018 amendment · Neon bootstrap membership compatibility · Accepted (2026-12-03)

> Founder-approved compatibility adjustment to the ADR-017/018 membership
> verification. It changes no privilege, grant, role or topology: it makes the
> existing verifier accept an unavoidable Neon provisioning artifact while
> every other membership remains a failure. The operating detail, operator
> query and refusal matrix are in
> `docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md` §8.2.

Context: the identities involved are distinct and must not be conflated.
`cloud_admin` is the project superuser and the membership grantor;
`strikenova_prod_owner` is the Neon provisioning identity (a `LOGIN` role with
`CREATEROLE`, `CREATEDB`, `REPLICATION` and `BYPASSRLS`, and the database
owner); `strikenova_prod_ddl_owner` is the separate `NOLOGIN` Topology B object
owner; `strikenova_prod_migrator` is the `LOGIN` migration identity; and
`strikenova_production_app` is the `LOGIN` runtime. Neon's project provisioning
records its own provisioning identity as an `ADMIN` member of every role it
creates. On the production project (`strikenova-production`, database
`strikenova`, PostgreSQL 16.16) three rows exist with grantor `cloud_admin`
(the project's only superuser):
`strikenova_prod_owner` → `strikenova_prod_ddl_owner`,
→ `strikenova_prod_migrator` and → `strikenova_production_app`, each
`ADMIN TRUE, SET FALSE, INHERIT FALSE`. Only `cloud_admin` may revoke them; a
non-superuser revoke fails with `42501`. The ADR-017/018 verifier treated any
incoming member of the migrator or the owner as an elevation path, so the
Neon-created rows caused the guarded startup path to refuse with `45004`.
In the guarded migration flow, the privilege verifier runs after Alembic DDL
and the topology step, inside the lease-protected transaction and before
commit; a refusal rolls back that transaction and the lease is then released.
The startup backfill path verifies the membership graph again before its first
write. Without the exception, the application could not complete this
verified startup path on Neon. The rows cannot be removed from inside the
project, so the verifier had to account for them or the topology could not be
deployed to Neon at all.

Decision: `verify_application_privileges` accepts exactly this shape of
incoming membership, and only for the topology's own roles (the configured
owner, the migration identity, the runtime identity):

* grantee `strikenova_prod_owner` — the provisioning identity, no other role;
* grantor `cloud_admin` — the project superuser, no other grantor;
* `ADMIN TRUE`, `SET FALSE`, `INHERIT FALSE` — all three mandatory;
* at most one such row per role.

The provisioning identity's own outgoing memberships are bounded to exactly
those rows, so an `ADMIN` membership of any other role is still refused. Every
other incoming or outgoing membership, every role attribute, schema ACL, table
ACL, column grant, sequence grant, ownership and default-ACL check is
unchanged. A different grantor, grantee, target or option still fails closed
with `45004`, naming the row's actual shape.

Why `SET FALSE` and `INHERIT FALSE` are mandatory: together they deny the
grantee any inherited privilege from the role (so it cannot touch application
tables, sequences or `migration_internal` through it) and any `SET ROLE` path
into it (so it cannot act as the owner or the migrator). `ADMIN TRUE` is
accepted only because it is what Neon grants, only for the named provisioning
identity, and only on the named roles. It is **not** inert: it authorizes that
identity to grant membership in those roles to other identities, including
logins under its control. The verifier reads the membership graph at
verification time; it does not prevent the provisioning identity from changing
it afterwards, and a row added later is caught only at the next verification
(`45004`). What bounds the risk is credential custody: the application never
authenticates as `strikenova_prod_owner`, that role is a `LOGIN` role with
elevated attributes and database ownership, it is not configured in any
`STRIKENOVA_*` URL, it must never be configured in Render application
credentials or a migration URL, and its credential must be held and protected
as an operator provisioning credential.

Why this does not weaken the verifier globally: the exception is not "a
provisioning administrator may be a member". It is one exact grantor, one exact
grantee, the active topology's roles as targets, and one exact option triple,
plus a bound on the grantee's own memberships. Anything else — another
grantor, another grantee, a target outside the topology, `SET TRUE`,
`INHERIT TRUE`, `ADMIN FALSE`, a duplicate or an absent required membership —
remains a `45004` refusal, covered by named regression tests.

Residual: the rows are production state the project cannot revoke. Operators
must keep them exactly as recorded and verify the graph with the §8.2 query
before a first deployment; a new row or a changed option is a refusal, not
something to repair by widening this exception. If Neon ever stops creating
the rows, the verifier still accepts an installation without them.

## ADR-019 · Adopt Neon PostgreSQL as the clean-slate production database target · Accepted (2026-11-20)

> Standalone record: [`docs/ADR-019-NEON-CLEAN-SLATE.md`](docs/ADR-019-NEON-CLEAN-SLATE.md),
> added unchanged from `main` (PR #148). This entry summarises it without
> changing its accepted decision. ADR-019 supersedes the CockroachDB
> production-target direction recorded in ADR-003 and the database-target
> part of ADR-004.

Decision: Neon PostgreSQL is the strategic production database target on a
**clean slate** — the approved Alembic chain is applied to a fresh, empty
Neon PostgreSQL database. No historical CockroachDB data is restored,
exported, copied or migrated, and no data-only carry-over from any old
database is performed. Neon staging remains a separate project and is never
repurposed as production. ADR-019 does **not** authorise provisioning,
role/credential creation, Render changes, deployment or cutover: each of
those is separate founder-controlled work, and production readiness
evidence (endpoint isolation, migration-chain compatibility, roles /
ownership / grants / default privileges, startup and representative
functionality, backup/recovery configuration, and the approved Render
connection-variable plan) is required before cutover. Historical documents
that name CockroachDB as the production target remain historical record of
the prior direction. ADR-017/ADR-018 remain separate; ADR-019 does not
approve or implement the migration-lease protocol.

## ADR-020 · Historical acquisition rights gate for unresolved entitlement · Accepted

The Day 48 dataset catalog seeds every Upstox market-data dataset with
`entitlement_status = REVIEW_REQUIRED` pending a documented licensing review.
This record fixes what a durable `HISTORICAL_INGESTION` job is permitted to do
while that state is unresolved. It is a rights decision, not a readiness one,
and it does not assert that redistribution is permitted.

* **Enforcement point.** `execute_historical_ingestion` calls
  `assert_acquisition_allowed` before any acquisition and before the ingestion
  manifest is created. A job refused here fails permanently and leaves no
  manifest behind, so a refused acquisition is never half-recorded.
* **Unresolved entitlement.** `REVIEW_REQUIRED` may be acquired only for the
  `INTERNAL_RESEARCH` and `BACKTEST` purposes, and only through the existing
  explicit `allow_review_required` mechanism on `assert_entitlement_ready`. It
  is an exception, not an entitlement: the catalog value stays
  `REVIEW_REQUIRED` and the run records which datasets it proceeded under.
* **No widening.** `PRIVATE_USER` and `PUBLIC` never receive the exception and
  are refused outright while entitlement is unresolved.
* **License state is NOT covered by this exception, and is not adjudicated
  here.** The catalog carries `license_status` as a field distinct from
  `entitlement_status`, and the Upstox market-data datasets are seeded
  `REVIEW_REQUIRED` on both. The approved exception was granted for the
  entitlement state and is deliberately not read as resolving the license
  state. This record also does not make license an acquisition gate, because
  the approved policy enumerated exactly three gates (entitlement, usage,
  redistribution) and a license gate would halt every historical acquisition
  against the current catalog. `license_status` is therefore recorded in the
  manifest's entitlement snapshot on every run and enforced nowhere.
  **Open founder decision:** whether an unresolved `license_status` must
  independently block acquisition is unresolved and is deliberately left to a
  separate governance decision rather than settled by inference here. Until
  that decision exists, no code treats license as either blocking or
  cleared.
* **Auditable, not silent.** Every exception applied is written to the
  manifest's metadata alongside the catalog snapshot, so a run that relied on
  one is distinguishable from a run whose entitlements were verified.
* **Usage stays fail-closed.** `assert_usage_allowed` is enforced for every
  acquisition regardless of the entitlement exception.
* **Redistribution stays fail-closed.** Acquiring data for internal analysis
  is not redistribution, so the redistribution gate blocks any acquisition
  whose purpose can publish. Unresolved redistribution rights are recorded on
  the manifest and remain refused at the point of redistribution.

This record does not authorize deployment, a scheduler, or any production
purge. It closes the Day 48 gap in which the entitlement assertions existed but
had no production caller.

Evidence: PR #115,
`options-dashboard-project/backend/app/services/historical_data_governance.py`,
`options-dashboard-project/backend/app/services/background_jobs.py`,
`options-dashboard-project/backend/tests/test_historical_data_governance.py`,
[`ARCHITECTURE.md`](ARCHITECTURE.md) §2.2, [`DATA.md`](DATA.md).


## ADR-021 · IV observation timestamps: naive IST storage, labelled on read · Accepted

Decision `4810123914`. Evidence: `app/services/iv_history.py`,
`app/utils/market_time.py`, `alembic/versions/d49aa0000001_*.py`.

* **Storage.** `iv_observations.observed_at` is naive IST in every database:
  writes go through `to_ist_naive()`, and the d49 one-time rewrite converts
  legacy naive-UTC rows to naive IST. A fresh empty Neon PostgreSQL 16
  database holds zero IV rows when d49 runs, so the rewrite touches nothing.
* **Wire.** `get_iv_observations` labels the stored wall clock with its
  `+05:30` offset (`_serialise_observed_at`). The instant is identical on
  write, storage, and read; nothing is shifted twice, and no reader can
  mistake the value for UTC. Aware values are converted to IST, preserving
  the instant.
* **Alternatives rejected.** Storing aware UTC would break the repository's
  single naive-IST market clock (`app/utils/market_time.py`) and force every
  comparison to convert. A speculative backfill of historical rows is not
  performed: d49 is the only conversion, it runs once per database, and its
  downgrade stays refused by design.
* **Tests.** `test_iv_history.py` (offset label and instant preservation),
  `test_alembic_migrations.py` (empty-table skip, legacy conversion,
  downgrade refusal).

## ADR-022 · PostgreSQL 16 gate branch filters · Accepted

Decisions `4810401153` (push) and `4809714510` (pull request). Evidence:
`.github/workflows/issue145-application-pg16.yml`.

* **Push.** Runs on `main`, the feature base, the two transient Issue #145
  branches, and every `release/**` branch. A release line can no longer go
  silent when a new `release/<date>` branch is cut.
* **Pull request.** Runs against `main`, the feature base, and every
  `release/**` base (a base-side glob). Unrelated bases skip this expensive
  three-job suite instead of wasting runners.
* **Concurrency.** Unchanged: one run per workflow + ref, a newer push
  cancels the stale run.
* **Tests.** `test_workflow_service_ports.py` parses both trigger lists.

## ADR-023 · libpq5 pinned from the PGDG archive · Accepted

Decision `4810123859`. Evidence: `.github/workflows/issue145-application-pg16.yml`
(`restart-runtime-reconnect` job), `tests/test_workflow_service_ports.py`.

* The restart job fetches `libpq5_18.7-1.pgdg24.04+2_amd64.deb` from the same
  PGDG historical archive as the server package (pool directory
  `postgresql-18`, the source package that build comes from), verifies its SHA-256
  (`c982d16d…`), and installs the local file with `dpkg -i`.
* The floating `apt-get install libpq5` line is removed: the runner apt index
  can move between runs, which made the client-library half of the proof
  non-reproducible. The server package requires `libpq5 (>= 16)`; the pinned
  build satisfies it, and the job still asserts the exact `postgres
  --version` (16.16) before any test runs.
* **Platform assumption.** Ubuntu 24.04 amd64 (`ubuntu-24.04` runner), the
  same target as the server `.deb`. A different platform needs its own
  pinned pair.
