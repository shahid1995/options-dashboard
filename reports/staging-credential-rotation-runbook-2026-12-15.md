# StrikeNova — Staging Credential Rotation Runbook (Final)

**Status:** READY FOR SEPARATE FOUNDER AUTHORIZATIONS — DO NOT EXECUTE WITHOUT THEM
**Date:** 2026-12-15
**Scope:** Staging only. Repository documentation only in this mission. No credential
operation is authorized by this document.
**Supersedes:** the rotation sections of the 2026-12-10 issue-177 reports and the
2026-12-15 plan-mode reports, where they conflict with this document.
**Approved code tip:** `e5e151e01b398d750c7b66f577a90d127d82f5ed`
(branch `feat/strikenova-day35-portfolio-intelligence`, PR #190 merge).
**Last verified live staging build:** `bf6cbf5b6b97125370ddb5a717e51a398b6d6073`
(single-key code; predates multi-key support).

This document contains variable names only. It contains no secret value.

---

## 1. Executive decision

**CONDITIONALLY READY — execute only phase by phase, each under its own founder
authorization.**

The four corrections in section 2 remove the unsafe points in earlier plans.
Execution still waits on the Phase 0 founder checks in section 11. Production is a
separate confirmed incident (section 4). Staging rotation does not fix production.

## 2. The four corrections

### Correction 1 — both database variables target the original project

Both variables must point at the original approved Neon project. A password reset
does not change the endpoint or the project. The runbook must verify the host,
database, and username for each variable. It must never reconnect staging to
`strikenova-staging-lease`. See section 5.

### Correction 2 — Render save, deploy, and restart are different operations

Official Render behaviour (verified 2026-12-15):

- **Save only** stores new values. The running service does not use them until the
  next deploy.
- **Save and deploy** deploys the existing build with the new values.
- **Save, rebuild, and deploy** builds again and deploys with the new values.
- **Manual Deploy → Restart service** reuses the same commit and the same
  environment values as the running deploy. If values were saved but not yet
  applied, a restart does **not** incorporate them.
- **Manual Deploy → Deploy a specific commit** deploys an exact SHA. From the
  Dashboard this disables auto-deploys. Auto-deploy is already off for staging.
- **Rollback** to a previous deploy reuses that deploy's build artifact **and its
  environment variables**. A Render rollback is therefore a configuration
  rollback to old values. It is unsafe after token-key promotion (section 8).

Because auto-deploy is off, every value change in this runbook ends with an
explicit deploy operation, and every deploy ends with an exact-SHA check.
A plain restart never applies saved values. See section 6.

### Correction 3 — the encryption rollback boundary is at promotion, not at the job

**The old single-key build becomes unsafe for rollback as soon as the replacement
key becomes current.**

`encrypt()` writes under the current key only. The moment the replacement key is
current, new values can be written under it — in legacy format, even while
`TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=false`. The old single-key build cannot
decrypt those values. A downgrade after promotion can make stored broker
credentials unreadable. The boundary is promotion. It is not the re-encryption
job. Two further boundaries exist and are stricter (section 8):

- after the job rewrites the first value, a pre-v2 build is unsafe even with the
  same key, because rewrites use the `v2:` envelope;
- the compromised key must never become current again, at any point.

### Correction 4 — the Analytics Token is potentially compromised

The Analytics Token value was not among the Render variables returned in the
incident. But the incident exposed the database passwords and the token
encryption key together. The token is stored encrypted in the database. Treat it
as **potentially compromised — indirect exposure risk; actual access not proven**.
Do not downgrade it to unaffected. Inventory its consumers before any
regeneration, because a new Analytics Token revokes the old one. See section 9.

## 3. Exposure inventory (names only)

Classification: **Confirmed direct** = the value was returned in the Render
listing. **Potential indirect** = stored encrypted in the database whose access
credentials and encryption key were exposed together. **Not in scope** = user-owned
credentials stay separate (section 9).

| Variable / credential | Target | Exposure |
|---|---|---|
| `DATABASE_URL` | Neon runtime login, staging | Confirmed direct |
| `STRIKENOVA_MIGRATION_DATABASE_URL` | Neon migrator login, staging | Confirmed direct |
| `TOKEN_ENCRYPTION_KEY` | Encrypted broker values, staging | Confirmed direct |
| `UPSTOX_API_KEY` | Upstox platform app (client ID), fallback pair | Confirmed direct |
| `UPSTOX_API_SECRET` | Upstox platform app (client secret), fallback pair | Confirmed direct |
| `BREVO_API_KEY` | Brevo email, staging | Confirmed direct |
| Upstox Analytics Token (stored value) | Account-level read-only token, stored encrypted per connection | **Potential indirect** |
| User-owned BYOB broker pairs (stored, encrypted) | Per-user apps | Not directly exposed; covered by re-encryption (Phase 6) |

The exposed-names list may not be complete. Treat every value returned by that
listing as compromised.

## 4. Production incident boundary (separate)

Per `reports/issue177-consolidated-no-go.md` §E, the same listing also returned
production values for `DATABASE_URL`, `STRIKENOVA_MIGRATION_DATABASE_URL`, and
`TOKEN_ENCRYPTION_KEY`. Treat those production values as **confirmed exposed**.

- This is a separate, high-priority incident. It needs its own mission and its
  own founder authorization.
- Staging rotation does not remediate production. Do not claim it does.
- Do not assume same-name values are identical, and do not compare values.
- If any Phase 0 check shows a staging credential is shared with production,
  stop for that credential and move it to the production incident plan.
- Production stays **NO-GO** until its rotation, database identity verification,
  encryption migration, and gates pass.
- This runbook contains no production execution steps.

## 5. Neon target and role requirements

Authoritative staging database:

| Property | Required value |
|---|---|
| Neon project | `strikenova-staging` |
| Project ID | `gentle-field-42671929` |
| Branch | `main` |
| Branch ID | `br-old-lab-azh0l76s` |
| Database | `strikenova_staging` |
| Endpoint ID | `ep-shy-sea-az899irl` |
| Endpoint host | `ep-shy-sea-az899irl.c-3.ap-southeast-1.aws.neon.tech` |
| Runtime role | `strikenova_staging_app` |
| Migration role | `strikenova_staging_migrator` |
| Owner role (break-glass only) | `strikenova_staging_owner` |

`strikenova-staging-lease` (`weathered-bread-91530244`) is **not approved**.
Never point either staging variable at it.

Required variable targets:

- `DATABASE_URL` → original endpoint host above, database `strikenova_staging`,
  user `strikenova_staging_app`.
- `STRIKENOVA_MIGRATION_DATABASE_URL` → same host and database,
  user `strikenova_staging_migrator`.

A password reset changes only the password. It does not change host, project, or
role. The founder verifies, for each variable, by reading only the host, database,
and username parts (never the password part needed for the check, never in chat):

- host and endpoint identity match the table above;
- database name is `strikenova_staging`;
- runtime username is `strikenova_staging_app`;
- migration username is `strikenova_staging_migrator`;
- runtime and migrator are distinct logins;
- no application service uses `strikenova_staging_owner`.

Write the map (variable → role → host class) in the Phase 0 record. Write no
password, no full connection string.

### Reset method per role

Official Neon behaviour: a reset takes effect for new connections when the reset
completes (API text: the old password stays valid until the last operation
finishes; then it stops). Open sessions, direct and pooled, can survive until
disconnect, restart, or suspend. Restarting the compute drops them and forces
re-authentication. Resets are branch-scoped; reset only on branch `main`.
A Console/CLI/API reset changes only the password; attributes, memberships, and
grants stay.

- **Runtime (`strikenova_staging_app`): controlled in-place reset.** Stop Render
  staging first so it cannot retry with the old password. Founder resets in the
  Neon Console and pastes the new value directly into Render. Restart the Neon
  compute. Apply through a deploy (section 6). Verify health and identity.
  Downtime: minutes, inside the stopped window.
- **Migrator (`strikenova_staging_migrator`): controlled in-place reset.** Same
  method. A parallel migrator is **prohibited**: the migrator owns the tables,
  sequences, and indexes (per prior audit evidence), and default privileges
  follow the creating role. A replacement migrator would need ownership or
  membership that weakens the security model.
- **Owner (`strikenova_staging_owner`): in-place reset.** After Phase 0 proves no
  app traffic uses it. Break-glass only. Do not alter its grants or ownership.

Parallel-role rotation for runtime only is possible (new role by SQL, same grants,
migrate consumers, reset old last) but is not the default: one consumer does not
need zero downtime, and a wrong grant is a new risk.

Rollback after any reset: generate another fresh password and install it. Never
restore the compromised password. Configuration rollback (old values) and
credential rollback (old password) are different things; only the first is ever
allowed, and only before the reset completes.

Proof the old password is dead: the founder tests the old password from a local
tool and reports only yes/no. The agent never receives any password.

## 6. Render save/deploy semantics (staging service `srv-daj4vetg1s2s739ecvfg`)

Five distinct operations. Do not mix them.

| # | Operation | Effect on live service |
|---|---|---|
| 1 | Save environment values (Save only) | None. Values wait for the next deploy |
| 2 | Save and deploy / Save, rebuild, and deploy | New values go live on (re)deployed build |
| 3 | Manual Deploy → Deploy a specific commit (exact SHA) | Builds and deploys that SHA with current saved values. Dashboard method disables auto-deploys (already off) |
| 4 | Manual Deploy → Restart service | Same commit, same values as running deploy. Does **not** apply saved-but-undeployed values |
| 5 | Rollback to a previous deploy | Old build **and old environment values** go live. Prohibited after Phase 6 promotion |

Rules for every phase:

- Auto-deploy is off. A merged commit does not deploy itself. Each phase names
  its exact Render operation.
- To apply saved values without a code change: **Save and deploy** (existing
  build) — or Save only, then Manual Deploy → Deploy latest commit. Never
  "save only, then restart" and expect the new values.
- To change code: Manual Deploy → Deploy a specific commit with the exact SHA.
- After any deploy, verify the live SHA on the Deploys page (and/or
  `RENDER_GIT_COMMIT`) equals the approved SHA before health checks count.
- A failed deploy leaves the last successful deploy running. That is the
  deployment recovery path. It is not a credential rollback path.
- If a deploy fails: stop, read the build/start logs (they contain no secrets
  by policy), fix the cause, redeploy the same approved SHA. Do not improvise
  a different SHA inside a rotation phase.

Phase 1 deploy (exact): Manual Deploy → Deploy a specific commit →
`e5e151e01b398d750c7b66f577a90d127d82f5ed` (or a founder-approved successor SHA
recorded before the window). Verify live SHA, then `/health`, then startup
identity proof. Keep `TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=false` (code
default; do not set it true in this rotation).

## 7. Brevo replacement and recovery

Official Brevo behaviour: many keys coexist; a key shows once at creation; keys
can be deactivated and reactivated; delete is permanent; a compromised key can be
locked read-only by Brevo and then cannot be reactivated.

Procedure:

1. Founder creates a fresh key with restricted permissions (mail send only) and a
   dated name. Founder copies it straight into Render as `BREVO_API_KEY`.
2. Apply with **Save and deploy**. Founder authorizes one test email to a
   founder-controlled mailbox (execution mission only).
3. Verify: test mail arrives; no auth failures in logs.
4. Founder deactivates the compromised key immediately after proof.
5. If the fresh key fails: create a **second fresh key** and install that.
   Never reactivate, reuse, or restore the compromised key — not even to
   "roll back". Configuration rollback exists here only as: install another
   fresh key. Credential rollback to the compromised key is prohibited.
6. Delete the compromised key only after replacement proof and evidence
   retention needs are met. Delete is permanent.
7. If Brevo already locked the old key read-only: leave it locked; delete it in
   step 6. Do not attempt reactivation.

Stop condition: test mail fails twice (second fresh key) → keep mail off, stop,
fix sender configuration. Do not fall back to the compromised key.

## 8. Encryption compatibility boundary and procedure

Source facts at the approved tip (`app/crypto.py`,
`app/tools/rotate_token_encryption_key.py`, verified 2026-12-15):

- `encrypt()` writes under the current key only. Format: legacy bare Fernet
  while `TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=false` (the default); `v2:`
  envelope when enabled or forced by the job.
- `decrypt()` tries current, then each `TOKEN_ENCRYPTION_KEY_PREVIOUS` key;
  it reads legacy and `v2:` formats.
- The job rewrites 7 columns in 3 tables (including
  `broker_analytics_token_encrypted`), keyset-paged by 500, one conditional
  update per value pinned to the exact ciphertext read. Reports are counts
  only. Exit 0 only when stale = 0, undecryptable = 0, conflicts = 0.
- The job uses the runtime identity for row reads/updates and the migrator
  identity for the target proof. It runs no DDL.

### Compatibility boundaries (mark every deployment checklist with these)

| Boundary | Moment | Consequence |
|---|---|---|
| **B1 — promotion** | Replacement key becomes `TOKEN_ENCRYPTION_KEY` (current) | **Old single-key build is unsafe from this moment.** New writes use the replacement key immediately, even in legacy format. Never roll back to the single-key build after B1 |
| **B2 — first rewrite** | Job `--apply` rewrites the first value (v2 envelope) | Pre-v2 build unsafe even with the same key. Recovery is forward-only with multi-key/v2-aware code |
| **B3 — compromised key** | Always | The compromised key must never be current again |

### Procedure (staged; no step skipped or reordered)

Before B1 (old build may still be a rollback target only while the old key is
current and no incompatible ciphertext exists):

1. Phase 1 live: multi-key code serving staging, old key current, V2 gate false.
2. Stage the fresh key as previous (decrypt-only). Old key stays current.
   Restart/redeploy. Prove both-key reads.
3. **Promote (crosses B1):** fresh key → `TOKEN_ENCRYPTION_KEY`; compromised key
   → `TOKEN_ENCRYPTION_KEY_PREVIOUS`. Apply via a deploy operation (section 6).
   From this instant, the old single-key build is prohibited as a rollback.

After B1:

4. Dry run (expect stale > 0, exit 1). Apply (expect exit 0, stale_remaining = 0).
   This crosses B2 at the first rewrite.
5. Restart/reconcile every instance. Apply again. It must rewrite 0 values and
   exit 0. Two clean runs are required; one clean run is not proof.
6. Only now remove the compromised key from the previous list. Restart/redeploy.
   Spot-check one read per affected connection.
7. Acceptance evidence (all required, counts recorded): two exit-0 apply runs;
   second run rewrote 0; stale_remaining = 0; undecryptable = 0; conflicts = 0;
   reads pass with the new key alone; no decrypt errors in logs after the
   final restart.

**Forward-only recovery (any failure after B1):** stop writes. Generate a fresh
fallback key F. Set `TOKEN_ENCRYPTION_KEY=F`; previous list = every key that may
have encrypted stored values (compromised key included, decrypt-only). Keep
multi-key code live. Re-run dry-run then apply until exit 0 twice. Never clear
the previous list on a failed or incomplete run. Never make the compromised key
current. Never deploy the old single-key build. Users sign in again after
restarts; do not keep the compromised key live to preserve sessions.

Note: a Render rollback after B1 would restore the old build **and** the old
stored values. It is prohibited for the same reason as a code rollback.

## 9. Upstox OAuth and Analytics Token treatment

Keep four components separate. Do not mix them.

| Component | Facts (source class) | Treatment |
|---|---|---|
| Platform API key/secret | App `client_id`/`client_secret`. In code, fallback only: used when a user connection has no own pair | Rotate in Phase 5 |
| User-owned BYOB pairs | Per-user apps, stored encrypted in the database | Do not revoke user apps. Covered by Phase 6 re-encryption only |
| OAuth access tokens | Issued per app flow; authorization code is single-use; tokens are short-lived (daily) | Users log in again after cutover. No refresh-token behaviour is documented in the sources read |
| Analytics Token | Account-level, read-only, 1-year validity. One per account: a new token revokes the previous (official). Static IPs are user-level; an IP change kills the current access token (official) | **Potentially compromised** (Correction 4). Inventory consumers, then regenerate only under separate authorization |

Upstox app-limit behaviour (whether multiple apps coexist; whether a new app or a
new token invalidates another) is **not stated in the official pages read**.
Community posts are context only. Phase 0 must confirm by founder console check or
written Upstox support confirmation. Until proven, plan a short cutover window.

### Analytics Token consumer inventory (required before regeneration)

The founder (token holder) records, names only:

- every known consumer of the account-level Analytics Token: staging app users
  who connected it, any script, dashboard, job, or other account integration;
- for each consumer: owner, purpose, and the reconnection step it needs;
- whether any consumer outside staging depends on the same token.

Then: separate founder authorization → generate replacement (revokes the old) →
holder installs the new value through the app's normal encrypted storage path →
verify with one read-only market-data call (quote/profile/market status).
Regeneration without the inventory is prohibited: it silently breaks consumers.

### Platform pair procedure (Phase 5)

1. Non-trading window. Founder creates the replacement app or regenerates the
   secret in the console. Same redirect address. Same static IPs. Do not change
   IPs in this rotation.
2. Founder sets `UPSTOX_API_KEY` / `UPSTOX_API_SECRET` directly in Render.
   Apply with **Save and deploy**.
3. Fresh OAuth login. One read-only paper-data call. No real order, no paper order.
4. Existing OAuth sessions from the old app may fail. Users reconnect.
5. Recovery: correct the new app settings (redirect, IPs) or issue another fresh
   credential through a supported path. Do not assume the old app still exists.
   Do not restore the exposed secret as a fallback.

If Phase 0 proves overlap, use parallel order instead (prove new pair, then
revoke old). Default until proof: short cutover.

## 10. Integrated execution runbook

Phases stop-start. Phase 6 needs Phases 1 and 3 closed. Phase 3 needs Phase 0.
Do not combine independent provider revocations into one unverified batch.

### Phase 0 — Preconditions

- Verify original Neon project, branch, endpoint (section 5 table).
- Confirm both database variables will use the original project and endpoint.
  Never the lease project.
- Establish variable → role mapping (host, database, username per variable).
- Confirm production exposure is a separate incident (section 4). Classify
  sharing per credential: staging-only / shared / unknown. Any "shared" stops
  that credential here.
- Inventory Upstox apps; confirm overlap behaviour or record UNKNOWN.
- Inventory Analytics Token consumers (section 9). Name the holder.
- Confirm Brevo replacement readiness (console access, permissions).
- Confirm the secret-safe handoff: founder pastes values directly in provider
  consoles and Render fields. No value passes through chat, logs, files, reports,
  or agent-readable output.
- Select the maintenance window. Record approvals needed (section 12).
- **Stop if:** mapping unclear; any credential shared with production; endpoint
  is not the original `c-3` host; Upstox overlap unknown and no cutover window.

### Phase 1 — Code readiness

- Verify exact approved SHA `e5e151e0…` (or recorded successor).
- Deploy with Manual Deploy → Deploy a specific commit, after separate founder
  deploy authorization. Auto-deploy stays off.
- Keep `TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=false`. Old key still current.
- Verify: live SHA equals approved SHA; `/health` passes; startup identity
  proof passes; runtime and migrator identities distinct; migration head as
  expected.
- **Recovery:** a failed deploy leaves the prior build live (safe here: no key
  change yet). Fix and redeploy the same SHA.
- **Stop if:** live SHA differs; identity proof fails; roles not distinct.

### Phase 2 — Brevo

Section 7. Interruption: mail only. Recovery: second fresh key. Never the
compromised key. Depends on: Phase 0 readiness. Independent of Phases 3–6 timing,
but do not batch its revocation with other providers.

### Phase 3 — Neon runtime and migrator (original project only)

For each role (`strikenova_staging_app`, then `strikenova_staging_migrator`):

1. Stop Render staging (founder operation). The app cannot retry with the old
   password during the window. Render must not reconnect until step 5 verifies.
2. Founder resets the role password in the Neon Console, branch `main` only,
   project `strikenova-staging` only.
3. Founder installs the fresh connection value directly in Render. The value
   must target the original `c-3` endpoint, database `strikenova_staging`, and
   the correct username. Use **Save only** at this point if a deploy must wait
   for step 4; saved-but-undeployed values are not live yet.
4. Restart the Neon compute (drops old sessions). Required when the reset method
   in use does not drop sessions; harmless when it does.
5. Apply values through the correct Render operation: **Save and deploy**
   (existing build) if only values changed. Restart service does **not** apply
   saved values — do not use it for this step.
6. Verify: live SHA unchanged and correct; `/health`; startup identity proof with
   the correct role name; founder confirms the old password is rejected (yes/no
   only).
7. Repeat for the second role. Keep runtime and migrator separate throughout.

- **Recovery:** generate another fresh password; install it; redeploy values.
  Never restore the compromised password. A password reset never changes the
  endpoint — if the host is wrong, fix the variable value, not the password.
- **Stop if:** health or identity proof fails; wrong host/database/username;
  old password still accepted; any sign of the lease project.

### Phase 4 — Owner

- Confirm (Phase 0 map + session evidence) no app service uses
  `strikenova_staging_owner`.
- Founder resets the owner password on branch `main`. Founder stores it in own
  vault. Break-glass only.
- Do not alter ownership, grants, or memberships.
- **Stop if:** any app traffic uses the owner → return to Phase 0/3 mapping fix.

### Phase 5 — Upstox

Section 9. Platform pair first (window cutover or proven overlap). Analytics
Token only after consumer inventory + separate authorization. Read-only paper
verification only. No orders. BYOB user credentials untouched.

### Phase 6 — Token encryption

Section 8. Mark B1 (promotion) and B2 (first rewrite) on the deployment
checklist before starting. Stage → prove both-key reads → promote (B1) →
dry-run → apply (B2) → full restart → second apply (0 rewrites, exit 0) →
clear compromised previous key only after all acceptance evidence passes.
Recovery after B1: forward-only fresh fallback key. Never single-key rollback.
Never compromised key as current. Never clear previous keys on a failed run.

### Phase 7 — Closeout

- Old database passwords rejected (founder yes/no per role).
- Old Brevo key deactivated, then deleted; new key proven by test mail.
- Old Upstox platform pair revoked or gone; replacement proven by read-only call.
- Analytics Token: old token revoked by regeneration (only if authorized and
  inventoried); consumers reconnected; read-only verification passed.
- Compromised token key removed from every store; no compromised credential
  operational anywhere in staging.
- `/health` and app checks pass on the exact approved SHA.
- Evidence recorded without secrets: times, role names, SHAs, counts, exit codes.
- Confirm staging-only scope in writing. Production remains NO-GO, separate.

## 11. Readiness gates

No gate is PASS without evidence. Unknown is not PASS.

| Gate | Status | Basis / needed evidence |
|---|---|---|
| Exact staging target verified (original project/branch/endpoint) | PASS | Neon read-only metadata, 2026-12-15 |
| Both DB variables retargeted to original project (design) | PASS (design) | Section 5 requirements. Execution: Phase 3 |
| Production exposure separately identified | PASS (identified) | Incident record §E. Remediation: separate mission |
| Variable → role mapping established | BLOCKED | Phase 0 founder check |
| Runtime identity safe | UNKNOWN | Prior audit evidence; no live SQL proof in plan missions |
| Migrator identity safe | UNKNOWN | Same |
| Owner excluded from app traffic | BLOCKED | Phase 0 check |
| Render save/deploy semantics verified | PASS | Official Render docs, 2026-12-15 (section 6) |
| Multi-key code deploy authorization | NOT STARTED | Founder decision |
| Multi-key code live and tested | NOT STARTED | Live build predates multi-key code |
| Brevo replacement path verified (design) | PASS (design) | Official Brevo docs (section 7) |
| Upstox app-limit behaviour verified | BLOCKED | Official pages silent; console/support check needed |
| Analytics Token consumers inventoried | NOT STARTED | Phase 0 holder inventory |
| Analytics Token classified potentially compromised | PASS (design) | Correction 4 |
| Neon reset sequence verified (design) | PASS (design) | Official Neon docs (section 5) |
| Secret-safe handoff designed | PASS (design) | Founder-only pastes (Phases 0, 3) |
| Encryption boundary B1 marked | PASS (design) | Section 8, source-backed |
| Token re-encryption acceptance evidence defined | PASS (design) | Section 8 |
| Render reconnection prerequisites | BLOCKED | Phase 0 map + Phase 3 close |
| Production incident plan separated | PASS (separated) | Section 4 |

Overall: **CONDITIONALLY READY**. Blockers are Phase 0 founder checks, not design gaps.

## 12. Authorization matrix

Each row needs its own founder authorization in an execution mission. No row
authorizes another row. This document authorizes nothing.

| Action | Approval |
|---|---|
| Phase 0 console checks (read-only) | Founder performs; no agent action |
| Deploy exact SHA to staging (Phase 1) | Yes — deploy approval with SHA |
| Stop/start Render staging | Yes |
| Create Brevo key; deactivate compromised key; delete old key | Yes, each |
| Send one authorized test email | Yes |
| Reset runtime / migrator / owner Neon password | Yes, each |
| Restart Neon compute | Yes, with each reset |
| Change `DATABASE_URL` / `STRIKENOVA_MIGRATION_DATABASE_URL` in Render | Yes, each (founder types values) |
| Render deploy operations (Save and deploy; Deploy specific commit) | Yes, each phase step |
| Create/regenerate Upstox app or secret | Yes |
| Change `UPSTOX_API_KEY` / `UPSTOX_API_SECRET` | Yes, each |
| Fresh OAuth + one read-only paper call | Yes |
| Generate replacement Analytics Token | Yes — separate, after inventory |
| Stage fresh token key as previous | Yes |
| Promote fresh token key to current (crosses B1) | Yes — explicit boundary approval |
| Run job dry-run; run apply (each window) | Yes |
| Clear compromised key from previous list | Yes, after acceptance evidence |
| Render rollback to a previous deploy | Prohibited after B1. Before B1: yes, explicit |
| Any production action | Separate mission. Not authorized here |

## 13. Official provider sources

- Neon reset and rotation: https://neon.com/docs/security/security-overview#rotate-credentials
- Neon roles and password reset: https://neon.com/docs/manage/roles#reset-a-password
- Neon reset API: https://neon.com/docs/reference/api/branches/reset-project-branch-role-password
- Render environment variables (Save only / Save and deploy / Save, rebuild, and deploy):
  https://render.com/docs/configure-environment-variables
- Render deploys, manual deploy, specific commit, restart semantics:
  https://render.com/docs/deploys
- Render rollbacks (environment values reuse): https://render.com/docs/rollbacks
- Brevo API keys (coexist, deactivate/reactivate, delete permanent, compromised lock):
  https://help.brevo.com/hc/en-us/articles/209467485-Create-and-manage-your-API-keys
- Upstox authentication (OAuth flow, single-use code): https://upstox.com/developer/api-documentation/authentication
- Upstox My Apps / static IPs (IP change invalidates token): https://upstox.com/developer/api-documentation/appendix/my-apps-support-for-algo-trading-circular/
- Upstox Analytics Token (one per account; new revokes old): https://upstox.com/developer/api-documentation/analytics-token
  and https://upstox.com/developer/api-documentation/announcements/analytics-token

## 14. Evidence register

| Conclusion | Evidence | Class |
|---|---|---|
| Branch `br-old-lab-azh0l76s` ready; database `strikenova_staging`; owner name in metadata | Neon read-only metadata, 2026-12-15 ~13:12 UTC | Verified |
| Day-35 tip `e5e151e0…` | GitHub branch ref, 2026-12-15 ~13:11 UTC | Verified |
| Multi-key decrypt; current-only encrypt; v2 gate default false; job scope, CAS updates, exit codes | `app/crypto.py`, `app/config.py`, `app/tools/rotate_token_encryption_key.py` at tip (read 2026-12-15, worktree `staging189`) | Verified (source) |
| B1/B2 boundaries; forward-only rollback; compromised key never current | Same source files, module docstrings | Verified (source) |
| Analytics token stored encrypted per connection; platform pair is fallback | `app/identity.py`, `app/services/upstox.py` | Verified (source) |
| Render Save only / Save and deploy / rebuild; restart reuses running values; specific-commit deploy; rollback reuses old env values | Render official docs listed in section 13, read 2026-12-15 | Verified (official) |
| Neon reset timing, session survival, compute restart, branch scope, parallel role | Neon official docs in section 13 | Verified (official) |
| Brevo coexist, deactivate/reactivate, delete permanent, compromised lock read-only | Brevo official help in section 13 | Verified (official) |
| Upstox OAuth flow; IP change invalidates token; Analytics Token one-per-account, new revokes old | Upstox official docs in section 13 | Verified (official) |
| Exposed names, staging and production | `reports/issue177-consolidated-no-go.md` §E; `reports/issue177-security-remediation-2026-12-10.md` | Sanitized historical |
| Roles, privileges, migration head `d49aa0000001` | Prior post-recovery audit; `artifacts/neon-gates-2-3-evidence.md` (2026-11-05) | Reported, not re-proven by SQL in this mission |
| Analytics Token CONNECTED / OAuth NOT CONNECTED in staging paper UI (prior state) | Prior staging evidence reported in mission brief and earlier audits | Reported |
| Upstox app limit and cross-app token invalidation | No official statement found | Unknown — Phase 0 check |
| Variable → role mapping; owner app-traffic use; credential sharing with production | No safe evidence obtained | Unknown — Phase 0 check |
| Analytics Token consumers inventory | Not yet performed | Unknown — Phase 0 holder inventory |

Governance read for this finalization: `AGENTS.md`, `PROJECT-CONTROL.md`,
`INVARIANTS.md`, `SECURITY.md`, `TESTING.md`, `DECISIONS.md` (ADR-013, ADR-016,
ADR-017, ADR-018), `NEON_STAGING_EXECUTION_PLAN.md`,
`NEON_STAGING_MIGRATION_PREFLIGHT.md`, `NEON_STAGING_PRIVILEGE_PROPOSAL.md`,
`reports/issue177-consolidated-no-go.md`,
`reports/issue177-security-remediation-2026-12-10.md`,
`reports/issue189-final-security-correction-2026-12-10.md`, PR #190 evidence.

Repository note: `reports/` is public-repo documentation. This file holds no
secret and no exploit detail. The founder should keep the operational incident
record in a private location; this runbook holds targets, roles, and procedures
only.
