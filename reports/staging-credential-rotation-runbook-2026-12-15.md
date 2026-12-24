# StrikeNova — Staging Credential Rotation Runbook (Final)

**Status:** NOT READY FOR FOUNDER ACCEPTANCE — FOUNDER DECISIONS AND PHASE 1 GATES REMAIN OPEN
**Date:** 2026-12-16
**Scope:** Staging only. Repository documentation only in this mission. No credential
operation is authorized by this document.
**Supersedes:** the rotation sections of the 2026-12-10 issue-177 reports and the
2026-12-15 plan-mode reports, where they conflict with this document.
**Founder-authorized staging deployment candidate (2026-12-18):** `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`
(PR #195 merge; includes the manual/custom paper-trade acknowledgement fix and retains the original PR #190 tip as an ancestor).
**Original PR #190 code tip:** `e5e151e01b398d750c7b66f577a90d127d82f5ed` (historical baseline; not the candidate for the combined Phase 1 deploy).
**Candidate reconciliation:** the `e5e151e01b398d750c7b66f577a90d127d82f5ed` → `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5` comparison contains the 10 PR #195 merge commits and 13 changed paths, limited to paper-execution/acknowledgement backend code, the paper UI/API client, related tests, pytest floor, and the PostgreSQL compatibility workflow. It adds no Alembic migration, database schema change, provider credential change, Render/Vercel configuration change, or infrastructure manifest. The new candidate is selected so the Phase 1 code deploy includes the user-authorized manual-entry fix. This SHA selection does not waive Phase 0, the Render stop/resume gate, identity verification, or any per-action founder authorization.
**Last verified live staging build:** `bf6cbf5b6b97125370ddb5a717e51a398b6d6073`
(single-key code; predates multi-key support).
**Sequencing correction (2026-12-15):** the database credentials are prepared and
saved **before** the multi-key code is deployed, and the two steps share **one**
deploy of the exact approved SHA. There is no intermediate-build deploy. See the
combined Phase 1 in section 10. Do not deploy any build — old or new — against
values whose host class is unproven, and never against the lease project.
**Stop/resume correction (2026-12-16):** the actual staging service is a
Free-plan web service. Official Render docs confirm that Suspend and Resume
actions exist and that Save only saves values without a deploy, applying them
only to deployments started after the save. The connected Render tool
(render-mcp-server) documents a plan distinction: most services resume through
a new deploy (which for a Git-backed service builds the latest commit on its
branch), whereas a **Free-plan** service resumes **without a new deploy**. So,
the only documented fact is that Free-plan Resume does not trigger a new
deployment (connected Render tool documentation); whether it starts or restarts
an instance, and which deployed build and environment values it uses, is not
established by the sources and remains subject to actual-service verification.
Because Save-only values apply only to deployments started after the save, a
non-deploy Resume is not documented to apply saved environment values. That documented fact is not behaviour proven on
this actual service. Official Free-plan
docs say Render may restart a Free web service at any time and spins it up on
request after idle spin-down. Manual Suspend durability and Resume behaviour on
this actual service are unproven: a restart, unexpected start, or unproven
suspension during the credential window remains a safety concern. Phase 1 is
blocked on the Render stop/resume gate in section 10 until reliable evidence
exists. Do not reset credentials while the service cannot be provably stopped
and no safe bring-up path is proven. Do not generalize the Free-plan Resume
semantics to paid services.

This document contains variable names only. It contains no secret value.

---

## 1. Executive decision

**CONDITIONALLY READY — execute only phase by phase, each under its own founder
authorization.**

The four corrections in section 2 remove the unsafe points in earlier plans.
Execution still waits on the Phase 0 founder checks and the Render stop/resume
gate in section 10. Production is a separate confirmed incident (section 4).
Staging rotation does not fix production.

## 2. The four corrections

### Correction 1 — both database variables target the original project

Both variables must point at the original approved Neon project. A password reset
does not change the endpoint or the project. The runbook must verify the host,
database, and username for each variable. It must never reconnect staging to
`strikenova-staging-lease`. See section 5.

### Correction 2 — Render save, deploy, restart, and stop are different operations

Official Render behaviour (verified 2026-12-16):

- **Save only** stores new values without a deploy. The running service does not
  use them until its next deploy; saved values apply to deployments started
  after the save.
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
A plain restart never applies saved values. One exception: in the stopped
window of Phase 1 the new database values are **Save only** and wait for the
single combined deploy of the exact approved SHA. They are never applied by
an intermediate deploy. See sections 6 and 10.

**Suspend and Resume actions exist; their deployment effect is documented for some plans but not proven on this service.** Official Render API docs and the Dashboard changelog confirm Suspend/Resume actions. They do not state that Resume is deployment-neutral on a paid service, or that it avoids a restart. The connected Render tool (render-mcp-server) documents a plan distinction: most services resume through a new deploy (which for a Git-backed service builds the latest commit on its branch), whereas a Free-plan service resumes without a new deploy. For this Free-plan staging service, the only documented fact is that Free-plan Resume does not trigger a new
deployment (connected Render tool documentation); whether it starts or restarts
an instance, and which deployed build and environment values it uses, is not
established by the sources and remains subject to actual-service verification.
Because Save-only values apply only to deployments started after the save, a
non-deploy Resume is not documented to apply saved environment values. That documented fact is not behaviour proven on this actual service. Official docs do state Save only behaviour and Free-plan idle spin-down/spin-up and that Render "might restart a Free web service at any time". Treat an unexpected start, restart, or Resume during the credential window as a safety concern until the section 10 gate proves otherwise. Phase 1 requires the Render stop/resume gate in section 10 before any reset. See section 6. Do not generalize the Free-plan Resume semantics to paid services.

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
listing. **Potential indirect** = a value is stored encrypted in the database
whose access credentials and encryption key were exposed together; this includes
user-owned BYOB broker pairs. This classification means exposure is plausible,
not that plaintext access or decryption has been proven. **Not in scope** may be
used only where evidence shows the value is not stored under the affected
database/key pair or is protected by an independent control.

| Variable / credential | Target | Exposure |
|---|---|---|
| `DATABASE_URL` | Neon runtime login, staging | Confirmed direct |
| `STRIKENOVA_MIGRATION_DATABASE_URL` | Neon migrator login, staging | Confirmed direct |
| `TOKEN_ENCRYPTION_KEY` | Encrypted broker values, staging | Confirmed direct |
| `UPSTOX_API_KEY` | Upstox platform app (client ID), fallback pair | Confirmed direct |
| `UPSTOX_API_SECRET` | Upstox platform app (client secret), fallback pair | Confirmed direct |
| `BREVO_API_KEY` | Brevo email, staging | Confirmed direct |
| Upstox Analytics Token (stored value) | Account-level read-only token, stored encrypted per connection | **Potential indirect** |
| User-owned BYOB broker pairs (stored, encrypted) | Per-user apps | **Potential indirect** — database credentials and encryption key were exposed together; actual plaintext access is not proven |

The exposed-names list may not be complete. Treat every value returned by that
listing as compromised. For indirectly exposed encrypted values, do not claim
that ciphertext alone proves plaintext compromise; equally, do not classify the
records as unaffected merely because the stored values were encrypted. Phase 5
re-encryption changes the protection of stored ciphertext going forward; it does
not prove that no earlier copy or decryption occurred. Appendix C.12 requires a
founder decision for the affected user-owned BYOB pairs.

## 4. Production incident boundary (separate)

The prior production-incident evidence supplied for this runbook states that
the same listing also returned production values for `DATABASE_URL`,
`STRIKENOVA_MIGRATION_DATABASE_URL`, and `TOKEN_ENCRYPTION_KEY`. Treat those
production values as **confirmed exposed**. The private incident-tracker
reference has not been verified in this PR; see Appendix C.11. Do not infer that
GitHub Issue #177 tracks this security incident: Issue #177 is a separate
repository-documentation task.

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
| Neon provisioning/admin login (conditional reset only if an exposed URL uses it as the login) | `strikenova_staging_owner` |
| Optional DDL object-owner role (`STRIKENOVA_OWNER_ROLE`; Topology B only; NOLOGIN) | Exact non-secret setting value; must be distinct from the provisioning login |

The privileged Neon provisioning/admin login `strikenova_staging_owner` is
separate from the application's optional `STRIKENOVA_OWNER_ROLE`. ADR-017
Topology B's DDL object-owner is a distinct NOLOGIN role; never configure the
provisioning login as `STRIKENOVA_OWNER_ROLE`. Topology A leaves that setting
empty. Read and record the exact non-secret setting in Phase 0; do not infer it
from the provisioning role name.

`strikenova-staging-lease` (`weathered-bread-91530244`) is **not approved**.
Never point either staging variable at it.

Required variable targets:

- `DATABASE_URL` → original endpoint host above, database `strikenova_staging`,
  user `strikenova_staging_app`.
- `STRIKENOVA_MIGRATION_DATABASE_URL` → same host and database,
  user `strikenova_staging_migrator`.

**Fail-closed username exception:** the current username in each exposed URL
has not yet been proven from the live Render values. If either exposed URL
authenticates as `strikenova_staging_owner`, that role's password was directly
exposed through the URL and must be treated as compromised. Phase 0 FAILS:
do not execute the two-role reset sequence or Phase 1 under this runbook.
Obtain a separate founder-approved remediation plan that resets the exposed
provisioning credential and retargets the affected application URL to the
least-privilege role above. Never reinstall the provisioning password in
Render or use the provisioning identity for application or migration traffic.
Only when the exposed URL usernames are proven to be exactly
`strikenova_staging_app` and `strikenova_staging_migrator` is the
provisioning-login password outside this direct-exposure path.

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

- **Runtime (`strikenova_staging_app`): controlled in-place reset.** Suspend
  Render staging first under the Render stop/resume gate in section 10 so it
  cannot retry with the old password. Founder resets in the Neon Console and
  pastes the new value directly into Render, **Save only**. Restart the Neon
  compute. The value goes live only on the single Phase 1 deploy of the exact
  approved SHA (section 10). No intermediate build is deployed with the new
  value. Verify health and identity after that deploy. Downtime: minutes,
  inside the stopped window.
- **Migrator (`strikenova_staging_migrator`): controlled in-place reset.** Same
  method. A parallel migrator is **prohibited**: the migrator owns the tables,
  sequences, and indexes (per prior audit evidence), and default privileges
  follow the creating role. A replacement migrator would need ownership or
  membership that weakens the security model.
- **Neon provisioning/admin login (`strikenova_staging_owner`): conditional
  exposure, no routine reset.** If Phase 0 proves neither exposed URL used this
  username, this role's password was not directly exposed through those URLs
  and no reset is prescribed. If either URL used it, the fail-closed exception
  above applies: stop this runbook and use a separately authorized plan to
  reset the directly exposed privileged credential and retarget the URL to the
  least-privilege role. Never install the provisioning password in Render.
  Preserve Neon-managed memberships, grants and ownership; do not repurpose
  this role as the Topology B NOLOGIN DDL-owner.

Parallel-role rotation for runtime only is possible (new role by SQL, same grants,
migrate consumers, reset old last) but is not the default: one consumer does not
need zero downtime, and a wrong grant is a new risk.

Rollback after any reset: generate another fresh password and install it. Never
restore the compromised password. Configuration rollback (old values) and
credential rollback (old password) are different things; only the first is ever
allowed, and only before the reset completes.

Proof the old password is dead: the founder tests the old password from a local
tool and reports only yes/no. The agent never receives any password.

## 6. Render save/deploy/restart/stop semantics (staging service `srv-daj4vetg1s2s739ecvfg`)

Read-only service metadata verified 2026-12-16 ~07:12 UTC (and earlier
2026-12-15):

| Property | Verified value |
|---|---|
| Name / ID | `strikenova-api-staging` / `srv-daj4vetg1s2s739ecvfg` |
| Type | `web_service` (Python, uvicorn, health path `/health`) |
| Compute plan / instances | `free` / 1 |
| Region | Singapore |
| Linked branch | `feat/strikenova-day35-portfolio-intelligence` |
| Auto-deploy | `no` (`autoDeployTrigger: off`) |
| Suspended state / suspenders | `not_suspended` / none |
| Running instances | none returned (read-only metadata, 2026-12-16 ~07:12 UTC) |
| Current live deploy | `dep-dccdh6nf3r2c73f6fru0`, commit `bf6cbf5b6b97125370ddb5a717e51a398b6d6073`, status `live`, trigger `api` |

Read-only events for 2026-12-01 to 2026-12-15 show `server_failed` /
`server_available` restarts (2026-12-10) and no `service_suspended` or
`service_resumed` event.

**Official Render facts (verified 2026-12-16):**

- **Save only** saves environment values without triggering a deploy. The
  service does not use the values until its next deploy; saved values apply to
  deployments started after the save.
- The API and Dashboard provide Suspend/Resume actions; service events include
  `service_suspended` and `service_resumed`. The connected Render tool lists
  `service_resumed` among lifecycle/maintenance events and `server_restarted`
  among runtime-health events as separate event types, so the presence of a
  `service_resumed` event is not by itself evidence that an instance restarted
  or that a build changed.
- Official API docs define Suspend as "Suspend the service with the provided
  ID" and Resume as "Resume the service with the provided ID (if it's currently
  suspended)." They do not state whether Resume starts, restarts, deploys, or
  applies saved environment values on a paid service. The connected Render tool
  (render-mcp-server) documents a plan distinction: most services resume
  through a new deploy (which for a Git-backed service builds the latest commit
  on its branch), whereas a Free-plan service resumes without a new deploy. For
  this Free-plan staging service, the only documented fact is that Free-plan Resume does not trigger a new
  deployment (connected Render tool documentation); whether it starts or restarts
  an instance, and which deployed build and environment values it uses, is not
  established by the sources and remains subject to actual-service verification.
  Because Save-only values apply only to deployments started after the save, a
  non-deploy Resume is not documented to apply saved environment values. That
  documented fact is not behaviour proven on this actual service.
  Treat an unexpected start, restart, or Resume during the credential window as
  a safety concern.
- Free-plan caveat: a Free web service spins down after 15 minutes idle and
  spins up on the next request; Render "might restart a Free web service at any
  time"; Render may suspend a Free web service on usage limits.
- Official docs do not state that manual Suspend overrides idle spin-up or
  platform restarts.

**Conclusion:** read-only metadata confirms the actual staging service is a
Free web service, `not_suspended`, with no suspenders, no running instance, and
auto-deploy off. Documented platform behaviour (render-mcp-server) says a Free-plan service
resumes without a new deploy, whereas most (paid) services resume through a new
deploy. Official docs and read-only metadata do **NOT** establish on this actual
service: that manual Suspend works and remains effective throughout the
credential window; that Save only while suspended starts nothing; that Resume on
this actual service does not start, restart, or deploy the old build and does
not apply saved values; that the first deploy/build can be the exact approved
SHA; or that no queued deploy/hook/CI trigger can start an unintended build.
Documented Free-plan semantics are not generalized to paid services and are not
treated as proof for this service. Phase 1 is blocked until the Render
stop/resume gate in section 10 passes.

Six distinct operations. Do not mix them. Suspend/Resume actions exist; their
actual-service effect is gated in section 10.

| # | Operation | Effect on live service |
|---|---|---|
| 1 | Save environment values (Save only) | None. Saved values apply to deployments started after the save |
| 2 | Save and deploy / Save, rebuild, and deploy | New values go live on (re)deployed build |
| 3 | Manual Deploy → Deploy a specific commit (exact SHA) | Builds and deploys that SHA with current saved values. Dashboard method disables auto-deploys (already off) |
| 4 | Manual Deploy → Restart service | Same commit, same values as running deploy. Does **not** apply saved-but-undeployed values |
| 5 | Rollback to a previous deploy | Old build **and old environment values** go live. Prohibited after Phase 5 promotion, and prohibited to any pre-Phase-1 deploy after the database reset (its saved values hold dead passwords; see section 8) |
| 6 | Suspend / Resume service | Suspend/Resume actions exist in the API and Dashboard. Documented platform behaviour (render-mcp-server) says a Free-plan service resumes without a new deploy, whereas most (paid) services resume through a new deploy; Save-only values apply only to deployments started after the save, so documented Free-plan Resume does not trigger a new deployment; whether it starts or restarts an instance and which build and values it uses is unproven, and it is not documented to apply saved values. On this actual Free web service, Suspend durability and whether Resume starts, restarts, deploys, or applies saved values are not proven and are gated in section 10. Never use Resume to start the old build before the exact-SHA deploy |

Rules for every phase:

- Auto-deploy is off. A merged commit does not deploy itself. Each phase names
  its exact Render operation.
- Free-plan caveat: official docs say Render might restart a Free web service
  at any time and spins it up on request after idle spin-down. Documented
  platform behaviour (render-mcp-server) says a Free-plan service resumes
  without a new deploy, whereas most (paid) services resume through a new
  deploy. Read-only metadata and docs do not prove this service stays
  suspended, nor that Resume on this actual service behaves as documented; the
  section 10 gate must prove both.
- To apply saved values without a code change: **Save and deploy** (existing
  build) — or Save only, then Manual Deploy → Deploy latest commit. Never
  "save only, then restart" and expect the new values. **Exception (Phase 1):**
  the new database values are Save only inside the stopped window, and neither
  Save and deploy nor Deploy latest commit is used there. The only deploy in
  that window is the exact-SHA deploy below, which uses the saved values.
  Documented Free-plan behaviour (connected Render tool) says Resume does not
  trigger a new deploy; whether it starts or restarts an instance, and which
  build and values it uses, is unproven. It is not documented to apply saved
  values. Do not use it to start the old
  build before the exact-SHA deploy; inside the stopped window it is used only
  if the section 10 gate proves on this actual service that it cannot start,
  restart, or deploy the old build and cannot apply saved values, and only at
  the point the gate identifies.
- To change code: Manual Deploy → Deploy a specific commit with the exact SHA.
- After any deploy, verify the live SHA on the Deploys page (and/or
  `RENDER_GIT_COMMIT`) equals the approved SHA before health checks count.
- A failed deploy leaves the last successful deploy running. That is the
  deployment recovery path. It is not a credential rollback path.
- If a deploy fails: stop, read the build/start logs (they contain no secrets
by policy), fix the cause, redeploy the same approved SHA. Do not improvise
a different SHA inside a rotation phase. In Phase 1 the service stays suspended
under the gate while the cause is fixed: prepare another fresh credential if
needed, Save only, then redeploy the same exact SHA. A failed Phase 1 deploy
must never be "recovered" by restarting or starting the old build or by pointing
a variable at the lease project to make it connect.

Combined Phase 1 deploy (exact): first pass the stop/resume gate, suspend the
service, and Save only both new database values (section 10, Phase 1). Then
Manual Deploy → Deploy a specific commit → full SHA
`3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`. That deploy uses the saved values
and must be the first deploy/build after Save only. There is no earlier deploy
in the window: no Save and deploy of the old build, no Deploy latest commit, and
no restart. Documented Free-plan behaviour (connected Render tool) says Resume
  does not trigger a new deploy; whether it starts or restarts an instance, and
  which build and values it uses, is unproven. It is not documented to apply
  saved values, and on this actual service Resume is not proven safe. Use it only as the section 10 gate
permits, and only if the gate proves on this actual service that it cannot
start, restart, or deploy the old build and cannot apply saved values; verify
that no deploy or build other than the exact-SHA deploy occurs, no restart
occurs, and no Resume event occurs except the gate-authorized post-deploy
bring-up in section 10 step 6, if the gate proved it is required. If the
gate cannot prove a safe bring-up path, stop. Verify live SHA, then `/health`,
then startup identity proof. Keep
`TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=false` (code default; do not set it true
in this rotation).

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
- The job rewrites 7 columns in 3 tables (keyset-paged by 500, one conditional
  update per value pinned to the exact ciphertext read; reports are counts
  only; exit 0 only when stale = 0, undecryptable = 0, conflicts = 0):
  `broker_connections.broker_api_key_encrypted`,
  `broker_connections.broker_api_secret_encrypted`,
  `broker_connections.broker_analytics_token_encrypted`,
  `broker_tokens.broker_token_encrypted`,
  `broker_tokens.broker_refresh_token_encrypted`,
  `broker_authorizations.access_token_encrypted`,
  `broker_authorizations.refresh_token_encrypted`.
- The job uses the runtime identity for row reads/updates and the migrator
  identity for the target proof. It runs no DDL.

### Compatibility boundaries (mark every deployment checklist with these)

| Boundary | Moment | Consequence |
|---|---|---|
| **B1 — promotion** | Replacement key becomes `TOKEN_ENCRYPTION_KEY` (current) | **Old single-key build is unsafe from this moment.** New writes use the replacement key immediately, even in legacy format. Never roll back to the single-key build after B1 |
| **B2 — first rewrite** | Job `--apply` rewrites the first value (v2 envelope) | Pre-v2 build unsafe even with the same key. Recovery is forward-only with multi-key/v2-aware code |
| **B3 — compromised key** | Always | The compromised key must never be current again |

### Procedure (staged; no step skipped or reordered)

Before B1: keep the multi-key code live with the old key current and no
incompatible ciphertext written (the old single-key build is then only a code
rollback *shape* — but see the recovery note below: after the Phase 1 database
reset, a Render rollback to a pre-Phase-1 deploy restores dead database
passwords and is never the recovery path):

1. Phase 1 live: the combined stopped-window deploy (section 10) put the
   multi-key code on the exact approved SHA with fresh database credentials.
   Old token key still current, V2 gate false. Brevo (Phase 3) and Upstox
   (Phase 4) run only after Phase 1 verification passes.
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
stored values. It is prohibited for the same reason as a code rollback. The
same prohibition applies to any rollback to a pre-Phase-1 deploy after the
database reset: that deploy's stored values contain the compromised database
passwords (now dead) and may name an unapproved host. Recovery in that window
is always forward: service stays suspended under the section 10 gate, another
fresh credential if needed, Save only, redeploy the same exact full approved
SHA. Never start the old build against the saved values; saved values apply
only to deployments started after the save, and the first such deployment must
be the exact approved SHA.

## 9. Upstox OAuth and Analytics Token treatment

Keep four components separate. Do not mix them.

| Component | Facts (source class) | Treatment |
|---|---|---|
| Platform API key/secret | App `client_id`/`client_secret`. In code, fallback only: used when a user connection has no own pair | Rotate in Phase 4 |
| User-owned BYOB pairs | Per-user apps, stored encrypted in the database | **Potential indirect exposure** under section 3. Do not automatically revoke or regenerate user-owned apps; Phase 5 re-encryption is necessary but does not resolve the exposure/notification decision. See Appendix C.12 |
| OAuth access tokens | Issued per app flow; authorization code is single-use; tokens are short-lived (daily) | Users log in again after cutover. No refresh-token behaviour is documented in the sources read |
| Analytics Token | Account-level, read-only, 1-year validity. One per account: a new token revokes the previous (official). Static IPs are user-level; an IP change kills the current access token (official) | **Potentially compromised** (Correction 4). Inventory consumers, then regenerate only under separate authorization |

Upstox app-limit behaviour (whether multiple apps coexist; whether a new app or a
new token invalidates another) is **not stated in the official pages read**.
Community posts are context only. Phase 0 must confirm by founder console check or
written Upstox support confirmation.

**Cross-environment/shared-account branch (required):** the founder must record
whether staging and production use the same Upstox developer account, platform
app/key-secret pair, Analytics Token account, static-IP allowlist, or any
user-owned BYOB app. Record each relationship separately; do not infer
independence from different Render environment-variable names. If any
credential or provider account is shared, treat the replacement/revocation as
cross-environment and route the production impact to its separate incident
plan. If sharing is unknown, record **UNKNOWN** and do not assume a staging-only
change is isolated. See Appendix C.4 and C.13.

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

### Platform pair procedure (Phase 4)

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

Phases stop-start. Phase 5 needs Phases 1, 3 and 4 closed. Phase 1 needs
Phase 0 and the Render stop/resume gate below. One stopped window contains the
database reset and the code deploy together (Phase 1); no phase deploys an
intermediate build to "test" values. Do not combine independent provider
revocations into one unverified batch.

### Phase 0 — Preconditions

- Verify original Neon project, branch, endpoint (section 5 table).
- Confirm both database variables will use the original project and endpoint.
  Never the lease project.
- Establish variable → role mapping (host, database, username per variable).
- Confirm production exposure is a separate incident (section 4). Classify
  sharing per credential: staging-only / shared / unknown. Any "shared" stops
  that credential here.
- Inventory Upstox apps and record the known holder. Overlap behaviour may be
  recorded as UNKNOWN; it blocks Phase 4, not Phase 1, provided no Upstox
  credential or Analytics Token rotation occurs during Phase 1.
- Inventory Analytics Token consumers (section 9). Name the holder. Completion
  is required before regeneration (Phase 4), not before Phase 1.
- Confirm the evidence path for the Render stop/resume gate (section 10)
  before scheduling the maintenance window.
- Confirm the secret-safe handoff: founder pastes values directly in provider
  consoles and Render fields. No value passes through chat, logs, files, reports,
  or agent-readable output.
- Select the maintenance window. Record approvals needed (section 12).
- **Stop if:** mapping unclear; any credential shared with production; endpoint
  is not the original `c-3` host; an Upstox or Analytics Token rotation is
  planned for Phase 1 without a safe overlap or cutover plan.

### Phase 1 — Database credentials, then the single code deploy (one stopped window)

This phase replaces the old separate phases "code readiness" and "database
rotation". The order is mandatory: **credentials first, code second, one
deploy**. The current live build is single-key and predates the approved SHA,
so it must never be the build that first runs with the fresh database values
(it could be redeployed by Save and deploy, Deploy latest commit, or Rollback
with the new values, and it cannot read v2 ciphertext after B2). No
build is deployed against the lease project or against a
host/database/username whose target is unproven.

**Render stop/resume gate — hard blocker before any reset:**

Verified facts:
- Read-only metadata (2026-12-16 ~07:12 UTC): `web_service`, plan `free`,
  1 instance, Singapore, auto-deploy `no` (`autoDeployTrigger: off`), state
  `not_suspended`, no suspenders, no running instance; live deploy
  `dep-dccdh6nf3r2c73f6fru0` at `bf6cbf5b6b97125370ddb5a717e51a398b6d6073`.
- Official Render docs (2026-12-16): Save only saves values without a deploy
  and applies them only to deployments started after the save; Free-plan
  services spin down after 15 minutes idle and spin up on request; Render
  "might restart a Free web service at any time"; usage limits can suspend a
  Free web service.
- Official API docs and the Dashboard changelog confirm Suspend/Resume actions
  exist. They do not state that Resume is deployment-neutral on a paid service.
  The connected Render tool (render-mcp-server) documents a plan distinction:
  most services resume through a new deploy (which for a Git-backed service
  builds the latest commit on its branch), whereas a Free-plan service resumes
  without a new deploy. For this Free-plan staging service, the only documented fact is that Free-plan Resume does not trigger a new
  deployment (connected Render tool documentation); whether it starts or restarts
  an instance, and which deployed build and environment values it uses, is not
  established by the sources and remains subject to actual-service verification.
  Because Save-only values apply only to deployments started after the save, a
  non-deploy Resume is not documented to apply saved environment values. Treat an unexpected start, restart, or Resume on this actual service
  during the credential window as a safety concern until the gate proves
  otherwise.
- Not yet proven on this service: manual Suspend works and remains effective
  throughout the credential window; Save only while suspended causes no deploy,
  restart, or unintended start; that Resume on this actual service does not
  start, restart, or deploy the old build and does not apply saved values (even though documented Free-plan behaviour (connected Render tool) says Resume
  does not trigger a new deploy; instance start/restart and build/values used
  remain unproven); the first deploy after Save only can be explicitly
  initiated as the full approved SHA; no queued deploy, deploy hook, CI
  trigger, or other mechanism can start an unintended build.

**Founder-selected path:** Option A (written Render Support confirmation) is
the selected gate path. Option B is not the current plan and must not be
performed unless the founder explicitly changes that choice.

**Important Option A viability condition:** Render's public Free-plan
documentation states that a Free web service spins down after 15 minutes
without inbound traffic, spins back up on a later request, and may restart at
any time:
https://render.com/docs/free. Render's Save-only documentation says saved
variables are not used until the next deploy:
https://render.com/docs/configure-environment-variables. These documented
behaviours do not by themselves prove whether a manually suspended Free service
is protected from every idle spin-up or platform restart. Option A passes only
if Render Support gives an explicit, service-applicable written answer to that
specific interaction and the remaining controls below. A generic statement
that Suspend/Resume is supported is insufficient. If Support cannot affirm
the required behavior, Option A remains BLOCKED and the founder must choose a
different controlled path; the agent must not switch to Option B, choose a
paid plan, or accept the risk.

Before any password reset, record reliable evidence for this exact service,
with old credentials still valid and no new values saved:
- **Option A — written Render Support confirmation** (date/ticket recorded, no
  secrets): the response must explicitly answer each item for this exact Free
  service, not merely state that Suspend/Resume is a supported feature:
  (a) whether a manually suspended Free service is exempt from idle-triggered
  spin-up and platform restart while it remains suspended;
  (b) whether manual Suspend remains effective until an explicit founder
  Resume, including across platform maintenance/restarts and usage events;
  (c) whether Save only while suspended causes no deploy, restart, Resume or
  environment application;
  (d) exactly what Resume does (start, restart, deploy, build/commit selected,
  and which environment values are applied);
  (e) whether the approved full-SHA deploy can be initiated while suspended,
  whether Resume is required before/after it, and how the old live build is
  prevented from starting with saved new values; and
  (f) whether queued deploys, deploy hooks, CI triggers or other triggers can
  bypass the hold. Any unsupported, conditional, ambiguous or unknown answer
  is a FAIL for the corresponding gate point.
- **Option B — founder-observed pre-change control test on this exact service**
  (separate authorization, old credentials still valid): record live deploy and
  SHA; Suspend; verify `suspended: suspended` in read-only metadata and a
  `service_suspended` event; wait long enough to show no idle spin-up or
  platform restart; perform a harmless Save only check (no new credential) and
  confirm no deploy, restart, or Resume starts; then test whether a Manual
  Deploy → Deploy a specific commit can be initiated while the service remains
  suspended, using the current live SHA
  `bf6cbf5b6b97125370ddb5a717e51a398b6d6073` as a harmless probe. Record
  whether that deploy starts directly while suspended or whether Resume is
  required first. If Resume is required before the deploy and would bring up the
  old live build, that path is unsafe and fails the gate. If Resume is only
  needed after the deploy, record its exact effect and verify that only the
  probe SHA `bf6cbf5b6b97125370ddb5a717e51a398b6d6073` is brought back into
  service and that the approved SHA
  `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5` is not started by this
  pre-change test. This probe is separate from the actual Phase 1 deployment:
  after the two database credential values are saved with Save only, the first
  deploy must be the approved SHA in step 6. Do not equate "no new deploy" with
  "no old-build start." If Resume is used or required, record its exact effect
  and verify it does not start an unintended build or apply new credential
  values; record every event and confirm no other build started. Do not use
  replacement credentials in this test.

**Founder-selected path:** Option A — written Render Support confirmation. Do
not perform Option B's live control test unless the founder explicitly changes
this selection. If Support cannot confirm the required behaviour for this
service, the gate remains BLOCKED; public documentation is not a substitute
for actual-service assurance.

The evidence must prove all five points, or Phase 1 stays **BLOCKED**:
1. Manual Suspend is confirmed to work on this actual service: Option A
   requires written Support confirmation that the action takes effect and what
   state/events prove it; Option B records the observed pre-change test. The
   actual offline state (`suspended: suspended`, `service_suspended` event, no
   running instance) is verified at Phase 1 step 2 before any password reset;
   it is not a precondition for the gate itself to pass.
2. Suspension remains effective against Free-plan idle spin-up and unexpected
   platform restarts throughout the required window.
3. Save only while suspended triggers no deploy, restart, or Resume.
4. The safe bring-up path is proven separately for the pre-change control test
   and the actual Phase 1 credential window:
   - **Option B pre-change test:** while the old database credentials remain
     valid and no rotated values have been saved, the harmless probe deploy uses
     only the current live SHA
     `bf6cbf5b6b97125370ddb5a717e51a398b6d6073` shown above. If the gate-approved
     test requires Resume after that probe, prove that only this probe SHA is
     brought back and that the approved SHA is not started by the test.
   - **Actual Phase 1 window:** after both replacement database values have been
     saved with Save only, the first and only deploy is Manual Deploy → Deploy a
     specific commit of the full approved SHA below. Establish whether this
     deploy can be initiated while suspended and whether Resume is needed after
     it. Resume before this exact-SHA deploy fails the gate if it can bring up
     the old live build. If Resume is needed after the exact-SHA deploy, prove
     that only the approved SHA is brought back. Do not equate "no new deploy"
     with "no old-build start."
   Documented Free-plan behaviour (connected Render tool) says Resume does not
   trigger a new deploy; whether it starts or restarts an instance, and which
   build and values it uses, is unproven and must still be proven on this actual
   service. If the probe or actual deploy is already running the SHA permitted
   for that stage, do not invoke Resume. If Resume is required or used, prove it
   cannot start, restart, or deploy a different/old build or apply saved values
   to it; record every event and confirm no unintended build started.
5. Auto-deploy remains off, and no queued deploy, deploy hook, CI trigger, or
   other mechanism can start an unintended build.

If the Free plan cannot satisfy point 2, stop. If Resume cannot be proven safe
under point 4, stop. A founder-approved change to a paid compute plan is a
separate authorization and does not by itself satisfy this gate for this
service: the same evidence is still required. Do not reset any password and do
not save any new value until the gate passes. If Render Support cannot affirm
the Free-plan suspend/restart behavior required by point 2, or cannot prove the
Save-only/Resume/build behavior required by points 3–5, the runbook has no
passing Option A result. Stop and return to the founder for a decision among
keeping Phase 1 blocked, explicitly authorizing a different control path, or
separately authorizing a different compute/hosting arrangement. No agent may
make that decision or document silence as risk acceptance.

Run order inside the window:

1. **Pre-checks (service still running; no value changed):** Phase 0 complete
   (host/database/username mapping proven from the current values, production
   sharing classified, provisioning login excluded and DDL-owner topology
   verified, maintenance window, founder
   authorizations for suspend, resets, saves, deploy). Confirm the Render
   stop/resume gate above is PASS with evidence recorded. Record the exact
   approved full 40-character SHA
   `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`; this exact string, with no
   abbreviation, is the only commit SHA permitted in step 6. Confirm
   `TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=false` (code default; do not set
   it true in this rotation) and that the old token key stays current.
2. **Suspend Render staging** (founder operation, authorized, using the
   confirmed method from the gate). The app cannot retry with the old password
   during the reset. Confirm `suspended: suspended` in read-only metadata, a
   `service_suspended` event, and no running instance. Keep it suspended
   through steps 3–5 and until the exact approved-SHA deploy in step 6 has
   completed. Step 6 then permits only the post-deploy bring-up path proven by
   the gate; that bring-up is required before step 7 can run its live-SHA,
   health, and identity checks. Do not Resume, start, restart, or deploy anything
   before the exact-SHA deploy in step 6.
3. **Reset the runtime password** (`strikenova_staging_app`) in the Neon
   Console: project `strikenova-staging` only, branch `main` only. Founder
   installs the fresh value directly in Render as `DATABASE_URL`, using
   **Save only** (no deploy). The value must target the original `c-3`
   endpoint host, database `strikenova_staging`, user
   `strikenova_staging_app`. Confirm the service is still suspended and no
   deploy/restart/resume event appeared. Restart the Neon compute (drops old
   sessions; harmless when a reset already dropped them).
4. **Reset the migrator password** (`strikenova_staging_migrator`) the same
   way: project and branch as above. Founder installs the fresh value
   directly in Render as `STRIKENOVA_MIGRATION_DATABASE_URL`, **Save only**.
   Target: same `c-3` host and database, user `strikenova_staging_migrator`.
   Confirm the service is still suspended and no deploy/restart/resume event
   appeared. Restart the Neon compute again. Runtime and migrator stay
   separate throughout; a parallel migrator is prohibited (section 5).
5. **Entry gate to the deploy — all must hold, or do not deploy:** the Render
   stop/resume gate is PASS with evidence recorded; the service is still
   suspended; no deploy, restart, or resume occurred after Save only; both
   variables show host = original `c-3` endpoint, database =
   `strikenova_staging`, correct distinct usernames (parts only, no password
   shown); neither variable names the lease project or any other host;
   auto-deploy is off; the full 40-character SHA
   `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5` is recorded exactly as the commit
   to be pasted in step 6 and matches step 1 character-for-character. Do not
   accept an abbreviated SHA or any other commit. If a database-variable check
   fails: fix the **variable value** (a password reset never changes host,
   project, or role), or generate another fresh password. Never deploy to "see
   if it connects".
6. **The single deploy (first deploy after Save only):** Manual Deploy →
   Deploy a specific commit → paste the full 40-character SHA
   `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`. Before clicking Deploy Commit,
   verify the commit field or selected commit ID is exactly this same
   40-character SHA recorded in steps 1 and 5. This deploy, and only this
   deploy, applies the Save-only database values. There is no intermediate
   deploy: no Save and deploy of the old build with the new values, no Deploy
   latest commit, and no restart. Keep the service suspended until this
   exact-SHA deploy has completed. Then use only the post-deploy bring-up path
   proved by the Render gate: if the exact-SHA deployment has already brought
   the service up, do not Resume; if the gate proved that Resume is required
   after this deploy, perform only that authorized post-deploy Resume. Before
   step 7, confirm that the running service is the approved SHA and that no old
   or unintended build started. Never Resume before this exact-SHA deploy. If
   the service cannot be brought up by the proven sequence, stop and keep Phase
   1 NO-GO; do not improvise.
7. **Verify, in this order:** live SHA on the Deploys page (and/or
   `RENDER_GIT_COMMIT`) equals the full approved SHA
   `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5`; `/health` passes; startup
   identity proof passes with **both** role names — runtime
   `strikenova_staging_app` and migrator `strikenova_staging_migrator`,
   distinct; migration head as expected. Founder tests each **old** database
   password from a local tool and reports only yes/no (rejected = yes).
8. **If the deploy or verification fails:** do not Restart or Rollback to the
   pre-Phase-1 deploy from the first reset onward: Restart/Rollback restores
   the old build **and** the compromised (now dead) database values. Read the
   build/start logs (they contain no secrets by policy) and record the failure.
   If a retry is separately authorized, prepare another fresh credential if
   needed and Save only; redeploy the **same** exact full SHA. Do not Resume
   before that retry deploy. After it completes, use only the same
   post-deploy bring-up path proved by the Render gate and described in step 6;
   if the exact-SHA retry is already running, do not Resume. If verification
   fails after bring-up, use only the manual Suspend procedure already proven
   by the gate, then stop for founder direction. If the gate does not prove a
   safe bring-up or any old/unintended build starts, keep Phase 1 NO-GO and
   stop. Never point either variable at the lease project to make a failed
   deploy connect.
9. **Stop if:** the Render stop/resume gate is not PASS; suspension is not
   confirmed; any deploy, restart, resume, idle spin-up, or instance start
   appears after Save only and before the exact-SHA deploy; any entry-gate
   check fails; live SHA differs; identity proof fails; roles not distinct; an
   old password is still accepted; any sign of the lease project. On stop:
   service stays suspended, record the failed check, return to owner. Do not
   proceed to Phases 2–5.

### Phase 2 — Provisioning-identity custody (no credential rotation)

- Retain the Neon provisioning/admin login `strikenova_staging_owner` only in
  founder-controlled provider custody. It must not appear in
  `DATABASE_URL`, `STRIKENOVA_MIGRATION_DATABASE_URL`, Render app variables,
  or operator application scripts.
- Its password is not a separately named exposed environment variable. The
  live username mapping for both exposed URLs is an explicit Phase 0 check:
  if either uses this role, its password is directly exposed and this runbook
  stops before Phase 1 for separate authorization and remediation. If both
  URLs use their required least-privilege roles, no reset is prescribed here.
  Do not infer compromise from the role's existence or database ownership.
- Preserve its Neon-managed memberships, grants and database ownership.
  Never repurpose it as the Topology B NOLOGIN DDL object-owner.

### Phase 3 — Brevo

Section 7. Interruption: mail only. Recovery: second fresh key. Never the
compromised key. Depends on: Phase 0 readiness **and Phase 1 closed** (the
service is running the approved multi-key build on fresh database
credentials; Brevo proves mail on that build). Do not batch its revocation
with other providers.

### Phase 4 — Upstox

Section 9. Platform pair first (window cutover or proven overlap). Analytics
Token only after consumer inventory + separate authorization. Read-only paper
verification only. No orders. BYOB user credentials untouched.

### Phase 5 — Token encryption

Section 8. Mark B1 (promotion) and B2 (first rewrite) on the deployment
checklist before starting. Stage → prove both-key reads → promote (B1) →
dry-run → apply (B2) → full restart → second apply (0 rewrites, exit 0) →
clear compromised previous key only after all acceptance evidence passes.
Recovery after B1: forward-only fresh fallback key. Never single-key rollback.
Never compromised key as current. Never clear previous keys on a failed run.

### Phase 6 — Closeout

- Old database passwords rejected (founder yes/no per role).
- Old Brevo key deactivated, then deleted; new key proven by test mail.
- Old Upstox platform pair revoked or gone; replacement proven by read-only call.
- Analytics Token: old token revoked by regeneration (only if authorized and
  inventoried); consumers reconnected; read-only verification passed.
- Compromised token key removed from every store; no compromised credential
  operational anywhere in staging.
- `/health` and app checks pass on the exact approved SHA, with the new
  database credentials live (Phase 1).
- Evidence recorded without secrets: times, role names, SHAs, counts, exit codes.
- Confirm staging-only scope in writing. Production remains NO-GO, separate.

## 11. Readiness gates

No gate is PASS without evidence. Unknown is not PASS.

| Gate | Status | Basis / needed evidence |
|---|---|---|
| Exact staging target verified (original project/branch/endpoint) | PASS | Neon read-only metadata, 2026-12-15 |
| Both DB variables retargeted to original project (design) | PASS (design) | Section 5 requirements. Execution: combined Phase 1 (Save only, then the single exact-SHA deploy) |
| Production exposure separately identified | PASS (identified) | Incident record §E. Remediation: separate mission |
| Variable → role mapping established | BLOCKED | Phase 0 founder check |
| Runtime identity safe | UNKNOWN | Prior audit evidence; no live SQL proof in plan missions |
| Migrator identity safe | UNKNOWN | Same |
| Provisioning login excluded from app traffic | BLOCKED | Phase 0 check; DDL-owner topology recorded separately |
| Render save/deploy semantics verified | PASS | Official Render docs, 2026-12-16 (section 6) |
| Render Suspend/Resume actions exist; Free-plan Resume documented without a new deploy | PASS (documented platform behaviour) | Official Render API docs and Dashboard changelog, 2026-12-16: Suspend/Resume endpoints/actions exist; docs do not state Resume is deployment-neutral on a paid service. Connected Render tool (render-mcp-server) documents a plan distinction: most services resume through a new deploy, whereas a Free-plan service resumes without a new deploy. For this Free-plan staging service, the only documented fact is that Free-plan Resume does not trigger a new deployment (connected Render tool documentation); whether it starts or restarts an instance, and which build and values it uses, is unproven. It is not documented to apply saved values (Save-only values apply only to deployments started after the save). Actual-service behaviour remains unproven and BLOCKED (row below). Treat unexpected start/restart/Resume on this service as a safety concern (section 6) |
| Manual Suspend durability, Resume behaviour, and no-unintended-build behaviour verified on actual staging Free web service | BLOCKED | Read-only metadata 2026-12-16 ~07:12 UTC: `web_service`, plan `free`, `suspended: not_suspended`, no suspenders, no running instance. Documented platform behaviour (render-mcp-server) says a Free-plan service resumes without a new deploy, but official docs and metadata do not prove on this actual service that manual Suspend remains effective against idle spin-up/platform restarts, that Save only while suspended starts nothing, that Resume does not start/restart/deploy the old build or apply saved values, that the first deploy can be the exact SHA, or that no queued deploy/hook/CI trigger exists. Phase 1 stop/resume gate required before any reset (section 10) |
| Exact approved full SHA used at pre-check and deploy | PASS (design) | `3e250bae6416fd1a8ae2a20c726d76ad248b1ca5` at Phase 1 steps 1, 5, 6, 7; step 5 requires a character-for-character 40-character match with step 6; section 6 uses the same full SHA |
| Multi-key code deploy authorization | NOT STARTED | Founder decision; one deploy inside Phase 1, after stop/resume gate, suspension, both resets, and Save only |
| Multi-key code live and tested | NOT STARTED | Live build predates multi-key code; first runs only on the Phase 1 deploy, with fresh credentials already saved |
| Brevo replacement path verified (design) | PASS (design) | Official Brevo docs (section 7) |
| Upstox app-limit behaviour verified | BLOCKED | Official pages silent; console/support check needed |
| Analytics Token consumers inventoried | NOT STARTED | Phase 4 holder inventory; recorded in Phase 0 if known |
| Analytics Token classified potentially compromised | PASS (design) | Correction 4 |
| Neon reset sequence verified (design) | PASS (design) | Official Neon docs (section 5) |
| Secret-safe handoff designed | PASS (design) | Founder-only pastes (Phases 0, 3) |
| Encryption boundary B1 marked | PASS (design) | Section 8, source-backed |
| Token re-encryption acceptance evidence defined | PASS (design) | Section 8 |
| Render reconnection prerequisites | BLOCKED | Phase 0 map + Render stop/resume gate + Phase 1 close (stopped window, one exact-SHA deploy, identity proof) |
| Production incident plan separated | PASS (separated) | Section 4 |

Overall: **CONDITIONALLY READY — PHASE 1 BLOCKED**. Blockers are the Phase 0
founder checks and the Render stop/resume gate for the actual Free web service.
Phase 1 cannot start until both pass.

## 12. Authorization matrix

Each row needs its own founder authorization in an execution mission. No row
authorizes another row. This document authorizes nothing.

| Action | Approval |
|---|---|
| Phase 0 console checks (read-only) | Founder performs; no agent action |
| Render Support written confirmation (Option A, founder-selected path) | Founder obtains and records written response, ticket/date; no live service operation |
| Render stop/resume pre-change control test (Option B, not selected) | Only after a separate founder decision changes the selected path; before any reset; old credentials stay valid; no value change |
| Deploy exact SHA to staging (Phase 1, after stop/resume gate, suspension, runtime + migrator resets, Save only) | Yes — deploy approval with the full SHA; must not be separated from the credential window |
| Suspend Render staging | Yes — only after stop/resume gate passes |
| Resume Render staging | Yes — only as permitted by the section 10 gate. Documented Free-plan behaviour (render-mcp-server, commit 63c776087a9104a1d37b9be3c0d8e9c0dbfba665) says Resume does not trigger a new deploy; whether it starts or restarts an instance, and which build and values it uses, is unproven. It is not documented to apply saved values, and on this actual service it is not proven safe; treat as potentially restarting, deploying, or applying saved values until proven; verify no old-build start and no unintended deploy/build/restart/Resume event |
| Change staging compute plan (only if required by stop/resume gate) | Yes — separate authorization; not authorized here |
| Create Brevo key; deactivate compromised key; delete old key | Yes, each |
| Send one authorized test email | Yes |
| Reset runtime / migrator Neon passwords | Yes, each — separate founder authorization |
| Reset Neon provisioning/admin password (`strikenova_staging_owner`) | Not authorized by this runbook; separate incident only after independent exposure evidence |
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
| Render rollback to a previous deploy | Prohibited after B1 and after the Phase 1 database reset (restores dead passwords). Before both: yes, explicit |
| Render Restart service | Prohibited in Phase 1 (restarts the old build with its old values) |
| Render Resume service | Only as permitted by the section 10 gate. Documented Free-plan behaviour (render-mcp-server, commit 63c776087a9104a1d37b9be3c0d8e9c0dbfba665) says Resume does not trigger a new deploy; whether it starts or restarts an instance, and which build and values it uses, is unproven. It is not documented to apply saved values, and on this actual service it is not proven safe; treat as potentially restarting, deploying, or applying saved values until proven; verify no old-build start and no unintended deploy/build/restart/Resume event |
| Any production action | Separate mission. Not authorized here |

## 13. Official provider sources

- PostgreSQL 16 privileges and default ACL semantics:
  https://www.postgresql.org/docs/16/ddl-priv.html
- PostgreSQL 16 privilege inquiry functions (`has_database_privilege`,
  `has_schema_privilege`, `has_table_privilege`, `has_function_privilege`,
  `pg_has_role`, `acldefault`, `aclexplode`):
  https://www.postgresql.org/docs/16/functions-info.html
- PostgreSQL 16 `pg_proc` routine owner/security/configuration fields
  (`proowner`, `prosecdef`, `proconfig`, `proacl`):
  https://www.postgresql.org/docs/16/catalog-pg-proc.html
- PostgreSQL 16 `pg_default_acl` catalog and per-schema/global semantics:
  https://www.postgresql.org/docs/16/catalog-pg-default-acl.html
- Neon reset and rotation: https://neon.com/docs/security/security-overview#rotate-credentials
- Neon roles and password reset: https://neon.com/docs/manage/roles#reset-a-password
- Neon reset API: https://neon.com/docs/reference/api/branches/reset-project-branch-role-password
- Render environment variables (Save only / Save and deploy / Save, rebuild, and deploy):
  https://render.com/docs/configure-environment-variables
- Render deploys, manual deploy, specific commit, restart semantics:
  https://render.com/docs/deploys
- Render rollbacks (environment values reuse): https://render.com/docs/rollbacks
- Render Free plan (spins down on idle, may restart at any time, suspension):
  https://render.com/docs/free
- Render service events (webhooks; includes `service_suspended` and
  `service_resumed`): https://render.com/docs/webhooks
- Render deploying a specific commit: https://render.com/docs/deploying-a-commit
- Render API suspend/resume and service fields:
  https://api-docs.render.com/reference/suspend-service-1
  and https://api-docs.render.com/reference/resume-service-1
  and https://api-docs.render.com/reference/service-fields
- Render Dashboard bulk suspend/resume changelog:
  https://render.com/changelog/suspend-and-resume-services-in-bulk-from-the-render-dashboard
- Render MCP server and connected Render tool documentation (service metadata,
  events, resume): https://render.com/docs/mcp-server
- Render MCP server README at commit 63c776087a9104a1d37b9be3c0d8e9c0dbfba665,
  `resume_service` description (line 204): "Resume a service that a user
  suspended. Most services come back through a new deploy, which for a service
  built from a Git repo builds the latest commit on its branch; follow it with
  `list_deploys`. A service on the free plan resumes without a new deploy."
  Pinned URL: https://github.com/render-oss/render-mcp-server/blob/63c776087a9104a1d37b9be3c0d8e9c0dbfba665/README.md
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
| Day-35 tip `e5e151e01b398d750c7b66f577a90d127d82f5ed` | GitHub branch ref, 2026-12-15 ~13:11 UTC | Verified |
| Multi-key decrypt; current-only encrypt; v2 gate default false; job scope, CAS updates, exit codes | `app/crypto.py`, `app/config.py`, `app/tools/rotate_token_encryption_key.py` at tip (read 2026-12-15, worktree `staging189`) | Verified (source) |
| B1/B2 boundaries; forward-only rollback; compromised key never current | Same source files, module docstrings | Verified (source) |
| Analytics token stored encrypted per connection; platform pair is fallback | `app/identity.py`, `app/services/upstox.py` | Verified (source) |
| Render Save only / Save and deploy / rebuild; saved values apply to deployments started after save; restart reuses running values; specific-commit deploy; rollback reuses old env values | Render official docs listed in section 13, read 2026-12-16 | Verified (official) |
| Render Suspend/Resume actions exist (API and Dashboard); service events include `service_suspended` / `service_resumed`; connected Render tool (render-mcp-server) documents a plan distinction: most services resume through a new deploy, whereas a Free-plan service resumes without a new deploy; official docs do not state Resume is deployment-neutral on a paid service | Render API docs, Dashboard changelog, webhooks docs, and render-mcp-server README at commit 63c776087a9104a1d37b9be3c0d8e9c0dbfba665 listed in section 13, read 2026-12-16 | Verified (documented platform behaviour for Free plan; Resume deployment effect on this actual service not proven) |
| Staging Render metadata: `strikenova-api-staging` = `web_service`, plan `free`, 1 instance, Singapore, branch `feat/strikenova-day35-portfolio-intelligence`, auto-deploy `no` (`autoDeployTrigger: off`), `suspended: not_suspended`, no suspenders, no running instance | Render read-only service metadata, 2026-12-16 ~07:12 UTC (also 2026-12-15) | Verified |
| Staging live deploy `dep-dccdh6nf3r2c73f6fru0` at `bf6cbf5b6b97125370ddb5a717e51a398b6d6073`, status `live`, trigger `api`; recent events show restarts and no suspend/resume event | Render read-only deploys/events, 2026-12-16 and 2026-12-15 | Verified |
| Render Free web service: idle spin-down/spin-up, "might restart ... at any time", suspension on usage limits | Render official docs in section 13, read 2026-12-15/16 | Verified (official) |
| Manual Suspend durability, Resume effect, Save-only-while-suspended behaviour, first-deploy control, and no unintended build trigger on actual staging service | No suspend/resume or Save-only test performed on staging; official docs and read-only metadata do not establish actual-service durability or Resume behaviour | Unknown — Phase 1 blocker |
| Neon reset timing, session survival, compute restart, branch scope, parallel role | Neon official docs in section 13 | Verified (official) |
| Brevo coexist, deactivate/reactivate, delete permanent, compromised lock read-only | Brevo official help in section 13 | Verified (official) |
| Upstox OAuth flow; IP change invalidates token; Analytics Token one-per-account, new revokes old | Upstox official docs in section 13 | Verified (official) |
| Exposed names, staging and production | Prior sanitized incident evidence supplied during this mission; original historical file paths are not present on this branch and the traceable private incident record is requested in C.11 | Reported historical; source path not independently retrievable here |
| Roles, privileges, migration head `d49aa0000001` | Prior post-recovery audit; `artifacts/neon-gates-2-3-evidence.md` (2026-11-05) | Reported, not re-proven by SQL in this mission |
| Analytics Token CONNECTED / OAuth NOT CONNECTED in staging paper UI (prior state) | Prior staging evidence reported in mission brief and earlier audits | Reported |
| Upstox app limit and cross-app token invalidation | No official statement found | Unknown — Phase 0 check |
| Variable → role mapping; owner app-traffic use; credential sharing with production | No safe evidence obtained | Unknown — Phase 0 check |
| Analytics Token consumers inventory | Not yet performed | Unknown — Phase 0 holder inventory |

Governance read for this finalization: `AGENTS.md`, `PROJECT-CONTROL.md`,
`INVARIANTS.md`, `SECURITY.md`, `TESTING.md`, `DECISIONS.md` (ADR-013, ADR-016,
ADR-017, ADR-018), `NEON_STAGING_EXECUTION_PLAN.md`,
`NEON_STAGING_MIGRATION_PREFLIGHT.md`, `NEON_STAGING_PRIVILEGE_PROPOSAL.md`,
source files enumerated in Appendix A, available PR #190 evidence, and the
sanitized historical incident statements supplied for this runbook. The two
Issue #177 report paths previously referenced are not present on this branch;
C.11 therefore requests a traceable private incident record rather than treating
those public paths as verified sources.

## Appendix A — Source-level credential architecture audit (source-reviewed against the Day-35 branch tip 2026-12-16)

This appendix records what the repository source proves. It does not assert runtime
behaviour. Provider and infrastructure claims are recorded separately in sections
3, 6, and 10.

### A.1 Database credentials and roles

- `app/config.py` exposes `DATABASE_URL`, `STRIKENOVA_MIGRATION_DATABASE_URL`,
  `STRIKENOVA_OWNER_ROLE` (default empty string), `STRIKENOVA_MIGRATOR_ROLE`,
  and `STRIKENOVA_RUNTIME_ROLE`.
- `app/db.py` builds the application engine from `DATABASE_URL` when it is set,
  otherwise from a local SQLite file. On PostgreSQL the runtime identity guard
  (`_create_runtime_engine`) is attached to every pooled connection, so every
  connection authenticates and then proves its principal against `pg_roles`.
- `_engine()` selects the SQLite path only for local development. The production
  safety check in `validate_production_config()` fails closed when the production
  signal is active and `DATABASE_URL` is missing; staging uses the same engine
  path.
- `STRIKENOVA_RUNTIME_ROLE` and `STRIKENOVA_MIGRATOR_ROLE` must both be set on
  PostgreSQL. `_create_runtime_engine` raises when either is missing, so the
  application cannot start with a single-role configuration.
- `STRIKENOVA_OWNER_ROLE` is optional and defaults to empty. The runtime
  application engine never authenticates as the owner. In Topology B, the
  guarded migration path may issue an explicit `SET ROLE` into the configured
  NOLOGIN object-owner role only for the DDL window; there is no owner
  connection URL or separate owner login. In Topology A, the setting remains
  empty and the migration identity owns the objects it creates.
- `_engine()` never falls back to the migrator or owner role. There is no silent
  upgrade path from runtime to migrator.
- Operations requiring migrator privileges: Alembic migrations (`init_db()` at
  startup and the manual `alembic` CLI), and the backfill scripts under
  `app/tools/` that write schema or data. On PostgreSQL the guard in
  `app/db.py::assert_guarded_migration_configuration` requires
  `STRIKENOVA_MIGRATION_DATABASE_URL` to be set, distinct from
  `DATABASE_URL`, and to name the same database and endpoint. If it is
  missing or identical, startup fails closed (SQLSTATE 45004). The
  resolver `resolve_migration_database_url` may *propose* `DATABASE_URL`
  as a candidate, but that candidate never executes a PostgreSQL
  migration. SQLite keeps its historical single-identity behaviour and
  ignores the migration URL.
- Startup connections: the lifespan in `app/main.py` calls `init_db()` through
  the migration identity, then runs the durable token health/reconciliation
  checks through the runtime database session. The optional background GEX
  capture loop starts only when both `GEX_CAPTURE_ENABLED` and
  `GEX_USER_ID` are configured; it also opens runtime database sessions while
  running. No CLI backfill/job worker is automatically scheduled by this
  lifespan.
- Standalone CLI database paths (source-verified at this branch tip):
  `run_jobs.py` and `run_daily.py` are manual commands, not server-scheduled
  jobs, but neither uses `STRIKENOVA_MIGRATION_DATABASE_URL`. Both construct a
  separate SQLAlchemy engine directly from `DATABASE_URL` (or the local SQLite
  fallback); neither uses the guarded `app.db` runtime-engine factory for that
  connection. Do not describe them as using both database identities or as
  inheriting the server's per-connection role proof.
- **Do not run `run_daily.py` against PostgreSQL staging in its current
  source state.** Its `_get_db_session()` calls `Base.metadata.create_all()`,
  conflicting with the repository invariant that Alembic is the sole schema
  authority. This is a source-level follow-up requiring its own issue and
  authorized code change; this documentation PR does not change application
  code. The `run_jobs.py` command has no `create_all()` path, but its
  standalone `DATABASE_URL` engine still needs separate identity/guard review
  before it is relied on for a staging operation.
- Hidden or legacy paths: `app/_migration_lease.py` exists for the retired
  lease project. ADR-019 retires CockroachDB. The application keeps a historical
  engine branch for `cockroachdb+psycopg` URLs, but that branch is not the
  staging path and must not be used for the staging rotation.
- Source files that read database settings: `app/config.py`, `app/db.py`,
  `app/main.py`, `app/_migration_lease.py`, `run_jobs.py`, `run_daily.py`,
  `app/tools/backfill_*.py`, `app/tools/rotate_token_encryption_key.py`.

### A.2 Token encryption and broker credentials

- Encrypted columns (seven, across three tables, per
  `app/tools/rotate_token_encryption_key.py::_ROTATION_SURFACE`, verified
  against `app/identity.py` and every encrypt() call site):
  - `broker_connections`: `broker_api_key_encrypted`,
    `broker_api_secret_encrypted`, `broker_analytics_token_encrypted`.
  - `broker_tokens`: `broker_token_encrypted`,
    `broker_refresh_token_encrypted`.
  - `broker_authorizations`: `access_token_encrypted`,
    `refresh_token_encrypted`.
  The encryption key is `TOKEN_ENCRYPTION_KEY`. `TOKEN_ENCRYPTION_KEY_PREVIOUS`
  (comma-separated legacy form or JSON array of strings) enables decryption of
  values written under older keys during a rotation window.
- Read/write paths: `app/identity.py` owns the encrypted Analytics Token
  resolution/decryption path; `app/services/market_data_authorization.py`
  prefers that user-owned Analytics Token for read-only market data and falls
  back to the user's active OAuth authorization; `app/services/token_store.py`
  handles the separate legacy/session OAuth token path; `app/crypto.py`
  supplies encryption/decryption; `app/tools/rotate_token_encryption_key.py`
  rewrites the seven encrypted columns. The generic Upstox API adapter receives
  the selected bearer token; it does not decide which credential type is used.
- Current-key and previous-key behaviour: decryption tries the current key first,
  then the previous key when it is set. Encryption always uses the current key.
  When the previous key is unset, values written under the old key cannot be
  read.
- Re-encryption job requirements: `rotate_token_encryption_key.py` re-encrypts
  every stored token under the current key. It must run after the new key is
  saved and before the previous key is cleared. It is a manual CLI command, not
  an automatic startup task.
- Concurrency and conditional-update protections: the job rewrites each value
  with one conditional UPDATE pinned to the exact ciphertext read, so a
  competing credential write wins and the job counts the value as a conflict
  instead of overwriting it. The job is therefore safe to run concurrently
  with normal writes at the implementation level. Operationally, writers must
  still be quiesced before final acceptance: the second apply after old
  writers stop is mandatory so the independent recount can report zero stale
  values.
- Exact points where old-code rollback becomes unsafe:
  - B1 (promotion): once the replacement key becomes `TOKEN_ENCRYPTION_KEY`
    and the app restarts, any build running the old key cannot decrypt values
    written by the new key, even in legacy format. Old single-key code must not
    start after B1.
  - B2 (first rewrite): once the job rewrites the first value as a v2 envelope,
    a pre-v2 build cannot decrypt that value even with the same key. Recovery
    is forward-only with multi-key/v2-aware code.
  - B3 (compromised key): the compromised key must never become current again.
- Required restart and verification conditions: restart the application after
  saving the new key; verify token health at startup; verify each consumer can
  read its token; then clear the previous key only after verification passes.
- Upstox Analytics Token precedence: the source-reviewed market-data resolver
  prefers the user's connected Analytics Token and falls back to that user's
  active OAuth authorization when an Analytics Token is unavailable. The
  option-chain HTTP/WebSocket path uses this resolver. The background GEX loop
  first tries the user's Analytics Token and then falls back to OAuth. These
  are read-only data credentials; account/order operations remain separate.
- Source-proven consumers of the Analytics Token:
  - `app/services/market_data_authorization.py` and
    `app/routers/chains.py` — preferred Analytics Token resolution for the
    option-chain REST and WebSocket paths, with OAuth fallback.
  - `app/main.py` — background GEX capture when both
    `GEX_CAPTURE_ENABLED` and `GEX_USER_ID` are configured; it tries the
    Analytics Token first and then OAuth.
  - `app/identity.py` — storage, validity and decryption authority (supporting
    path, not itself an external token consumer).
- The root `run_jobs.py` / `run_daily.py` CLIs use the separate
  `TokenBridge` path, which checks the file-backed `UpstoxTokenManager` OAuth
  cache and then the legacy/session OAuth token store. They are **not proven
  Analytics Token consumers** and are not counted as such here. Any other
  operator script must be inventoried by exact call site before it is counted.
  UI status routes that display token status are not token-consuming processes.
- Components that can silently lose access after regeneration: any process that
  holds a cached Analytics Token or that starts with a stale key. Because tokens
  are read from the store at request time, a regeneration takes effect on the
  next read, but in-flight WebSocket sessions may need to reconnect.
- External consumer inventory outside the repository is not established by a
  source search. The founder must complete the inventory in Appendix C.

### A.3 Brevo

- Configuration: `EMAIL_PROVIDER` selects the sender. `brevo` selects
  `BrevoEmailSender`, which requires `BREVO_API_KEY`, `BREVO_API_URL`, and
  `EMAIL_FROM_ADDRESS`. A missing key raises a clear error; there is no silent
  fallback to the in-memory test sink.
- Source-proven consumers: authentication and account-security flows that send
  email (verification, password reset, notification). These are the only
  consumers in the repository.
- What must be tested after replacement: send a test message through the
  configured sender, confirm delivery, and confirm no message content or key
  appears in logs.
- Provider-console evidence required from the founder: API key scope, allowed
  sender address, whether the key is restricted to transactional email, and
  whether staging and production share the same Brevo account, API key, sender,
  or domain. If a key/account is shared, replacement or deactivation is
  cross-environment; do not treat a staging variable name as proof of
  isolation. See Appendix C.6 and C.13.

### A.4 Jobs and deployment triggers

- GitHub Actions workflows in `.github/workflows/`: `ci.yml`,
  `postgres-compatibility.yml`, `security-scan.yml`. These run tests and scans.
  None of them deploys to Render or changes Render environment variables.
- Render deployment configuration: the staging service has auto-deploy off. No
  deploy is triggered by a push. Deploys are manual or API-triggered.
- Scheduled workflows: none in the repository. No cron job is defined in the
  application or in GitHub Actions.
- Manual CLI commands include `run_jobs.py`, `run_daily.py`, `alembic`, and
  tools under `app/tools/`. Their connection paths are not interchangeable:
  `run_jobs.py` and `run_daily.py` each build a direct engine from
  `DATABASE_URL` (or local SQLite), do not consume the migration URL, and do
  not use the guarded runtime-engine factory for that connection.
  `run_daily.py` additionally calls `Base.metadata.create_all()`; do not run
  it against PostgreSQL staging until that invariant conflict is resolved by a
  separately authorized code change. The focused follow-up is tracked in
  [Issue #192](https://github.com/shahid1995/options-dashboard/issues/192);
  this runbook does not authorize the code change. The token-key rotation job is different:
  it uses the runtime identity for row reads/conditional updates and the
  migration identity for target proof, as described in A.2.
- Application startup and lifespan tasks: `init_db()` (migrations) and the token
  health check. The GEX capture loop runs only when explicitly enabled.
- Background processes: none beyond the GEX loop. No separate worker process is
  defined in the repository.
- External deployment triggers visible through connected tools: the Render deploy
  history shows manual and API triggers only. No deploy hook metadata is visible
  in the read-only service record. Whether a deploy hook or external CI trigger
  exists outside the repository is not proven and is a founder check.

## Appendix B — Read-only Neon SQL audit queries (PostgreSQL 16.16 fixture-executed; live Neon unverified)

These queries were statically reviewed against the ADR requirements and
PostgreSQL 16 semantics. The previous version of the 28-block Appendix B
inventory was reported executed against disposable PostgreSQL 16.16 fixtures:
Topology A ran 22 applicable blocks and skipped six Topology-B-only blocks;
Topology B ran all 28 blocks. The sanitized block matrix, positive-result
summary, named negative controls, ACL observations and limitations are
preserved in
[`reports/pr191-appendix-b-postgresql-16-validation-2026-12-16.md`](pr191-appendix-b-postgresql-16-validation-2026-12-16.md)
and [PR comment #7769562187](https://github.com/shahid1995/options-dashboard/pull/191#issuecomment-7769562187).

This is disposable PostgreSQL fixture execution, not live Neon validation.
The fixtures do not prove Neon-managed role, grantor, membership or service
contracts, and they do not prove the live staging catalog matches either
topology. The original harness was temporary and is not committed.

The new B.5 execution record documents seven negative controls per topology:
removal of each of the five expected grants, removal of all expected defaults,
and no matching `pg_default_acl` entries. The two missing-default cases were
executed and detected in both topologies. A catalog row whose `defaclacl`
value is actually NULL was not produced by supported DDL; that branch remains
reasoned from the query's LEFT JOIN behavior and the verified
`aclexplode(NULL::aclitem[])` result, not directly executed. Do not mutate
system catalogs to manufacture such a row. Direct execution of that NULL-row
case is not a precondition while supported DDL cannot produce it, but the
limitation must remain explicit and be accepted by the independent reviewer
before founder acceptance.

A separate review has also identified PostgreSQL 16 superuser semantics in
the reverse `pg_has_role(..., 'MEMBER')` query and the need to preserve
routines with empty ACL arrays in the routine inventory. The corrected B.2
and B.4 queries below were executed against isolated disposable PostgreSQL
16.16 fixtures in the separate Issue #193 / PR #194 deliverable. That
validation records sanitized per-block results, direct and transitive
controls, and empty-ACL observations in PR #194 only; it is not copied into
this PR. It uses disposable local fixtures, so it does not prove
Neon-managed role, grantor, membership or service contracts, or the live
staging catalog. In particular, the local fixture records the bootstrap
superuser (`postgres`) as membership grantor rather than Neon's documented
`cloud_admin`; that grantor contract and all live Neon catalog evidence
remain outstanding and founder-only. Do not claim that a green CI job or the
fixture results constitute a Neon security audit.

Run them only during the maintenance window, against the approved staging
branch, by the founder. They are read-only. They do not modify data or schema.
They do not wake an idle compute on their own; running them requires a live
connection, which the founder controls.

The three fixed role names below are the Neon provisioning/admin login
(`strikenova_staging_owner`), migration login, and runtime login. The optional
`STRIKENOVA_OWNER_ROLE` is a separate DDL object-owner role; it is **not**
`strikenova_staging_owner`. Record its exact value in C.1. If it is non-empty
(Topology B), also run the optional-object-owner checks in B.1 and B.2.
Run each query as a superuser or as a role that can read the catalog.

### B.1 Role attributes

```sql
SELECT rolname,
       rolsuper,
       rolcreaterole,
       rolcreatedb,
       rolcanlogin,
       rolinherit,
       rolbypassrls,
       rolreplication,
       rolconnlimit,
       rolvaliduntil
FROM pg_roles
WHERE rolname IN ('strikenova_staging_owner',
                  'strikenova_staging_migrator',
                  'strikenova_staging_app');
```

Pass: app and migrator have `rolcanlogin = true`; neither has `rolsuper`,
`rolcreaterole`, `rolcreatedb`, `rolreplication`, or `rolbypassrls`;
`rolinherit` is interpreted alongside the per-membership `inherit_option`
values in B.2. The provisioning/admin login
`strikenova_staging_owner` matches the Neon provisioning-identity contract in
ADR-017 §8.2 (LOGIN with the expected provisioning attributes; not SUPERUSER),
and is never used as an application or migration login. In Topology A,
`STRIKENOVA_OWNER_ROLE` is empty. In Topology B, the separately configured
DDL object-owner role is distinct from `strikenova_staging_owner`, NOLOGIN,
and has no elevated attributes (see optional query below). Fail: app or
migrator has any provisioning/elevated attribute; the provisioning identity
does not match its ADR-017 contract; app and migrator are the same login; or
the optional DDL-owner state does not match the configured topology.

Topology B only — replace the string below with the exact value read from
`STRIKENOVA_OWNER_ROLE`; do not substitute `strikenova_staging_owner`:

```sql
SELECT rolname,
       rolsuper,
       rolcreaterole,
       rolcreatedb,
       rolcanlogin,
       rolinherit,
       rolbypassrls,
       rolreplication
FROM pg_roles
WHERE rolname = '<exact STRIKENOVA_OWNER_ROLE value>';
```

Pass: one row is returned; it is NOLOGIN, non-superuser, and has no
CREATEROLE, CREATEDB, REPLICATION, or BYPASSRLS attribute. Fail: no row,
LOGIN, any elevated attribute, or the configured value equals the provisioning,
migrator, or runtime role.

### B.2 Membership and role inheritance

Direct edges (with grant options):

```sql
SELECT r.rolname AS member,
       g.rolname AS granted_role,
       m.admin_option,
       m.inherit_option,
       m.set_option,
       m.grantor::regrole AS grantor
FROM pg_auth_members m
JOIN pg_roles r ON r.oid = m.member
JOIN pg_roles g ON g.oid = m.roleid
WHERE r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app')
   OR g.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

Transitive membership (recursive closure over `pg_auth_members`):

```sql
WITH RECURSIVE membership(member_role, granted_role, depth, path) AS (
    SELECT r.rolname, g.rolname, 1,
           r.rolname || ' -> ' || g.rolname
    FROM pg_auth_members m
    JOIN pg_roles r ON r.oid = m.member
    JOIN pg_roles g ON g.oid = m.roleid
    WHERE r.rolname IN ('strikenova_staging_owner',
                        'strikenova_staging_migrator',
                        'strikenova_staging_app')
    UNION ALL
    SELECT mm.member_role, g.rolname, mm.depth + 1,
           mm.path || ' -> ' || g.rolname
    FROM membership mm
    JOIN pg_roles mid ON mid.rolname = mm.granted_role
    JOIN pg_auth_members m ON m.member = mid.oid
    JOIN pg_roles g ON g.oid = m.roleid
    WHERE mm.depth < 10
)
SELECT member_role, granted_role, depth, path
FROM membership
ORDER BY member_role, depth, granted_role;
```

Outgoing effective membership for the three named roles via PostgreSQL's
resolver (what those identities can become or inherit from, including
transitive paths):

```sql
SELECT r.rolname AS role_name,
       g.rolname AS potential_member_of,
       pg_has_role(r.rolname, g.rolname, 'MEMBER') AS is_member,
       pg_has_role(r.rolname, g.rolname, 'USAGE') AS has_usage,
       pg_has_role(r.rolname, g.rolname, 'SET') AS can_set_role
FROM pg_roles r
CROSS JOIN pg_roles g
WHERE r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app')
  AND g.rolname NOT IN ('pg_database_owner');
```

Superuser inventory (review separately from membership edges):

```sql
SELECT rolname,
       rolcanlogin,
       rolcreaterole,
       rolcreatedb,
       rolreplication,
       rolbypassrls
FROM pg_roles
WHERE rolsuper
ORDER BY rolname;
```

Pass: for live Neon staging, the superuser inventory must match the
provider-managed superuser contract recorded in ADR-017/018 (currently
`cloud_admin`). The provisioning login, migrator, runtime app, and optional
DDL-owner must not be superusers. A disposable local PostgreSQL fixture may
also have the local `postgres` role as a superuser; that fixture role is not
evidence that Neon staging has a `postgres` superuser. Any unexpected live
superuser identity is a stop/fail requiring provider-contract reconciliation,
not an allowed membership exception.

**Important PostgreSQL 16 behavior:** `pg_has_role(member, role, 'MEMBER')`
returns true when the `member` argument is a superuser, even without a
`pg_auth_members` grant. Therefore superusers must not be interpreted as
membership edges in the reverse-direction result. The direct-edge query above
remains the source for explicit grants, grantors, and membership options; the
superuser inventory above audits the identities that bypass membership-based
permission checks. See the PostgreSQL 16 implementation of role membership
resolution:
[PostgreSQL 16 acl.c](https://github.com/postgres/postgres/blob/REL_16_STABLE/src/backend/utils/adt/acl.c).

Incoming effective membership of every non-superuser role into the protected
identities (provisioning login, migrator, runtime app). This reverse-direction
check is required because a scan seeded only by the protected roles cannot
prove that an otherwise-unlisted non-superuser role has no direct or
transitive path into them:

```sql
SELECT r.rolname AS potential_member,
       g.rolname AS protected_role,
       pg_has_role(r.rolname, g.rolname, 'MEMBER') AS is_member,
       pg_has_role(r.rolname, g.rolname, 'USAGE') AS has_usage,
       pg_has_role(r.rolname, g.rolname, 'SET') AS can_set_role,
       pg_has_role(
           r.rolname, g.rolname, 'MEMBER WITH ADMIN OPTION'
       ) AS can_administer
FROM pg_roles r
CROSS JOIN pg_roles g
WHERE g.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app')
  AND r.oid <> g.oid
  AND NOT r.rolsuper
  AND pg_has_role(r.rolname, g.rolname, 'MEMBER')
ORDER BY g.rolname, r.rolname;
```

This output lists direct or transitive incoming **non-superuser** members,
including intermediate roles and the exact membership options visible through
PostgreSQL's effective resolver. Superusers are intentionally excluded here
because `pg_has_role(..., 'MEMBER')` treats them as members of every role;
review them in the separate superuser inventory above. Compare every returned
row with the explicitly permitted Neon bootstrap and application-topology
rows below. Any unrecognized non-superuser member is a failure.

Effective ADMIN OPTION (whether a role can administer membership in another
role, directly or through an effective membership path):

```sql
SELECT r.rolname AS role_name,
       g.rolname AS potential_admin_of,
       pg_has_role(r.rolname, g.rolname, 'MEMBER WITH ADMIN OPTION') AS can_administer
FROM pg_roles r
CROSS JOIN pg_roles g
WHERE r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app')
  AND g.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

Pass: the runtime app has no direct or transitive membership in the migrator,
provisioning/admin login, or optional DDL-owner role. The reverse-direction
incoming-membership query must show only the exact ADR-017-allowed memberships
for the protected roles: the provisioning login's bootstrap membership rows
granted by `cloud_admin` with `ADMIN TRUE`, `SET FALSE`,
`INHERIT FALSE`; plus the Topology B migrator-to-DDL-owner row with
`INHERIT FALSE`, `SET TRUE`, `ADMIN FALSE`. The provisioning login's
sole managed-system-role membership is `neon_superuser`, grantor
`cloud_admin`, `ADMIN FALSE`, `SET TRUE`, `INHERIT TRUE`; no further
outgoing membership is permitted. In Topology A, `STRIKENOVA_OWNER_ROLE` is
empty and there is no DDL-owner membership. In Topology B, the DDL-owner has
no outgoing membership and no other role may become it. Compare the complete
incoming-role output to these exact exceptions; any other row, effective
inheritance/SET path, admin path, or option mismatch fails. Fail: any missing,
extra or option-mismatched provisioning/managed membership, any unexpected
membership edge, or any app path to migrator/provisioner/DDL-owner privileges.

Note: the recursive display above is depth-limited to 10. It is not proof of
absence of membership. The `pg_has_role` outgoing and reverse-direction
incoming checks (MEMBER, USAGE, SET, and MEMBER WITH ADMIN OPTION) are the
effective proof; the incoming query must be checked for every role returned.

Note: a direct-edge listing alone does not prove absence of indirect privilege
inheritance. The recursive and `pg_has_role` checks are required.

Topology B only — run this additional direct-membership check after replacing
the literal with the exact `STRIKENOVA_OWNER_ROLE` value:

```sql
SELECT r.rolname AS member,
       g.rolname AS granted_role,
       m.admin_option,
       m.inherit_option,
       m.set_option,
       m.grantor::regrole AS grantor
FROM pg_auth_members m
JOIN pg_roles r ON r.oid = m.member
JOIN pg_roles g ON g.oid = m.roleid
WHERE r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app',
                    '<exact STRIKENOVA_OWNER_ROLE value>')
   OR g.rolname = '<exact STRIKENOVA_OWNER_ROLE value>'
ORDER BY member, granted_role;

SELECT r.rolname AS potential_member,
       pg_has_role(
           r.rolname, '<exact STRIKENOVA_OWNER_ROLE value>', 'MEMBER'
       ) AS is_member,
       pg_has_role(
           r.rolname, '<exact STRIKENOVA_OWNER_ROLE value>', 'USAGE'
       ) AS has_usage,
       pg_has_role(
           r.rolname, '<exact STRIKENOVA_OWNER_ROLE value>', 'SET'
       ) AS can_set_role,
       pg_has_role(
           r.rolname, '<exact STRIKENOVA_OWNER_ROLE value>',
           'MEMBER WITH ADMIN OPTION'
       ) AS can_administer
FROM pg_roles r
WHERE r.rolname <> '<exact STRIKENOVA_OWNER_ROLE value>'
  AND NOT r.rolsuper
  AND pg_has_role(
      r.rolname, '<exact STRIKENOVA_OWNER_ROLE value>', 'MEMBER'
  )
ORDER BY r.rolname;

SELECT
    pg_has_role(
        'strikenova_staging_migrator',
        '<exact STRIKENOVA_OWNER_ROLE value>',
        'MEMBER'
    ) AS migrator_is_member,
    pg_has_role(
        'strikenova_staging_migrator',
        '<exact STRIKENOVA_OWNER_ROLE value>',
        'SET'
    ) AS migrator_can_set,
    pg_has_role(
        'strikenova_staging_migrator',
        '<exact STRIKENOVA_OWNER_ROLE value>',
        'MEMBER WITH ADMIN OPTION'
    ) AS migrator_can_administer,
    pg_has_role(
        'strikenova_staging_app',
        '<exact STRIKENOVA_OWNER_ROLE value>',
        'MEMBER'
    ) AS app_is_member;
```

Superusers are excluded from the Topology B reverse check for the same
PostgreSQL 16 reason as the protected-role reverse query; review them in the
superuser inventory above. Expected non-superuser Topology B rows for the
configured object-owner: the Neon provisioning identity's bootstrap row has
grantor `cloud_admin`, `ADMIN TRUE`, `SET FALSE`, `INHERIT FALSE`; the
migrator membership has `INHERIT FALSE`, `SET TRUE`, `ADMIN FALSE`. Effective
checks: migrator is a member and can SET but cannot administer; app is not a
member. The object-owner is NOLOGIN and has no outgoing membership. The
grantor on the migrator edge must match the authorized provisioning path
described in ADR-017; do not accept an unexplained grantor. Topology A has no
configured object-owner role and these queries are not run.

### B.3 Object ownership

Report ownership for the non-system relation-like application objects covered
by this query, including objects owned by roles outside the expected three:

```sql
SELECT n.nspname AS schema_name,
       c.relname AS object_name,
       c.relkind AS object_type,
       r.rolname AS owner
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_roles r ON r.oid = c.relowner
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND c.relkind IN ('r', 'v', 'm', 'S', 'f', 'p', 'i', 'I', 'c')
ORDER BY n.nspname, c.relname;
```

Schema ownership:

```sql
SELECT n.nspname AS schema_name,
       r.rolname AS owner
FROM pg_namespace n
JOIN pg_roles r ON r.oid = n.nspowner
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$';
```

Pass: application tables, sequences, views, indexes, and composite types
covered by this query are owned by the migrator in Topology A or by the
configured NOLOGIN DDL-owner role in Topology B, not by the runtime app or
Neon provisioning/admin login. No unexpected owner appears among the covered
classes. The migration_internal schema and its lease control tables/functions
are checked separately in B.4 and must be owned by the migrator in both
topologies.
Fail: a covered application object is owned by the runtime app, provisioning/
admin login, or any role outside the active ADR-017 topology.
Scope: functions, procedures, large objects, and TOAST relations are not
enumerated by this query. This appendix does not establish their ownership or
ACL status; obtain separate evidence for those object classes if they are in
scope. Indexes are included here for ownership only, not for independently
grantable privileges.

### B.4 Table, view, column and sequence privileges

Table and view grants (including PUBLIC), via `information_schema.table_privileges`:

```sql
SELECT grantor,
       grantee,
       table_catalog,
       table_schema,
       table_name,
       privilege_type,
       is_grantable
FROM information_schema.table_privileges
WHERE table_schema NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND table_schema::text !~ '^pg_(toast_)?temp_[0-9]+$'
ORDER BY grantee, table_schema, table_name, privilege_type;
```

Note: PostgreSQL 16 defines `table_privileges` as grants to a currently
enabled role or by a currently enabled role. Removing the grantee filter avoids
the previous artificial omission, but does not guarantee visibility of grants
to every arbitrary intermediary role. PUBLIC grants are represented in this
view, but a missing row is not proof that no ACL entry exists. Use the catalog
ACL expansion below for the complete explicit relation-ACL inventory. Object
ownership and owner-inherent rights are recorded separately in B.3; effective
inherited access for the three staging roles is checked in B.6.

Complete explicit table/view/sequence ACL inventory (including arbitrary
intermediary roles and PUBLIC):

```sql
SELECT n.nspname AS object_schema,
       c.relname AS object_name,
       c.relkind AS object_kind,
       CASE WHEN acl.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(c.relacl) AS acl
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND c.relkind IN ('r', 'v', 'm', 'f', 'p', 'S')
ORDER BY n.nspname, c.relname, grantee, acl.privilege_type;
```

This catalog query reports explicit ACL entries, including grantee, grantor,
privilege type, and grantability. A NULL `relacl` produces no explicit ACL
rows; the object's owner rights remain covered by B.3. Run with sufficient
catalog visibility. Do not infer effective inherited access from this raw
listing; B.6 supplies the effective checks.

Column-level grants:

```sql
SELECT grantor,
       grantee,
       table_catalog,
       table_schema,
       table_name,
       column_name,
       privilege_type,
       is_grantable
FROM information_schema.column_privileges
WHERE table_schema NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND table_schema::text !~ '^pg_(toast_)?temp_[0-9]+$';
```

Note: `column_privileges` also reports grants to or by currently enabled
roles, so its visibility has the same limitation as `table_privileges`.
The catalog query below enumerates explicit column ACL entries for every
grantee. Table-level grants are stored in `pg_class.relacl`, not
`pg_attribute.attacl`; those are listed by the relation-ACL query above.
The information-schema view can display table-level privileges at column
granularity, while the catalog query below is specifically for column ACLs.

Complete explicit column ACL inventory (including intermediary roles and
PUBLIC):

```sql
SELECT n.nspname AS table_schema,
       c.relname AS table_name,
       a.attname AS column_name,
       CASE WHEN acl.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(a.attacl) AS acl
WHERE a.attnum > 0
  AND NOT a.attisdropped
  AND c.relkind IN ('r', 'v', 'm', 'f', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
ORDER BY n.nspname, c.relname, a.attnum, grantee, acl.privilege_type;
```

This lists only explicit column-level ACL entries; it does not repeat
table-level grants. The B.4 effective column checks include both table-level
and column-level access.

Effective column privileges (inherited and PUBLIC accounted for via
`has_column_privilege`):

```sql
SELECT r.rolname AS role_name,
       n.nspname AS schema_name,
       c.relname AS table_name,
       a.attname AS column_name,
       has_column_privilege(r.rolname, c.oid, a.attname, 'SELECT') AS can_select,
       has_column_privilege(r.rolname, c.oid, a.attname, 'INSERT') AS can_insert,
       has_column_privilege(r.rolname, c.oid, a.attname, 'UPDATE') AS can_update,
       has_column_privilege(r.rolname, c.oid, a.attname, 'REFERENCES') AS can_reference
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN pg_roles r
WHERE a.attnum > 0
  AND NOT a.attisdropped
  AND c.relkind IN ('r', 'v', 'm', 'f', 'p')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

Sequence USAGE, SELECT, and UPDATE privileges:

```sql
SELECT r.rolname AS role_name,
       n.nspname AS schema_name,
       c.relname AS sequence_name,
       has_sequence_privilege(r.rolname, c.oid, 'USAGE') AS has_usage,
       has_sequence_privilege(r.rolname, c.oid, 'SELECT') AS has_select,
       has_sequence_privilege(r.rolname, c.oid, 'UPDATE') AS has_update
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN pg_roles r
WHERE c.relkind = 'S'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

Schema-level CREATE and USAGE:

```sql
SELECT r.rolname AS role_name,
       n.nspname AS schema_name,
       has_schema_privilege(r.rolname, n.oid, 'CREATE') AS can_create,
       has_schema_privilege(r.rolname, n.oid, 'USAGE') AS can_use
FROM pg_namespace n
CROSS JOIN pg_roles r
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

### Database-level privileges, migration schema and lease-function ACLs

Current-database effective privileges (the TEMPORARY result is recorded; do
not assume it must be false because PostgreSQL's built-in database default
grants TEMPORARY to PUBLIC):

```sql
SELECT d.datname,
       pg_get_userbyid(d.datdba) AS database_owner,
       r.rolname AS role_name,
       has_database_privilege(r.rolname, d.oid, 'CONNECT') AS can_connect,
       has_database_privilege(r.rolname, d.oid, 'CREATE') AS can_create,
       has_database_privilege(r.rolname, d.oid, 'TEMPORARY') AS can_temp,
       has_database_privilege('public', d.oid, 'CONNECT')
           AS public_can_connect,
       has_database_privilege('public', d.oid, 'CREATE')
           AS public_can_create,
       has_database_privilege('public', d.oid, 'TEMPORARY')
           AS public_can_temp
FROM pg_database d
CROSS JOIN pg_roles r
WHERE d.datname = current_database()
  AND r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

Raw current-database ACL, expanding PostgreSQL's built-in default when
`pg_database.datacl` is NULL (this is not an empty-array fallback):

```sql
SELECT d.datname,
       pg_get_userbyid(d.datdba) AS database_owner,
       CASE WHEN acl.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable
FROM pg_database d
CROSS JOIN LATERAL aclexplode(
    COALESCE(d.datacl, acldefault('d', d.datdba))
) AS acl
WHERE d.datname = current_database()
ORDER BY grantee, acl.privilege_type;
```

Effective and raw ACL checks for the migration-control schema:

```sql
SELECT n.nspname AS schema_name,
       pg_get_userbyid(n.nspowner) AS schema_owner,
       CASE WHEN acl.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable,
       has_schema_privilege('strikenova_staging_migrator', n.oid, 'USAGE')
           AS migrator_can_use,
       has_schema_privilege('strikenova_staging_migrator', n.oid, 'CREATE')
           AS migrator_can_create,
       has_schema_privilege('strikenova_staging_owner', n.oid, 'USAGE')
           AS provisioner_can_use,
       has_schema_privilege('strikenova_staging_owner', n.oid, 'CREATE')
           AS provisioner_can_create,
       has_schema_privilege('strikenova_staging_app', n.oid, 'USAGE')
           AS app_can_use,
       has_schema_privilege('strikenova_staging_app', n.oid, 'CREATE')
           AS app_can_create,
       has_schema_privilege('public', n.oid, 'USAGE')
           AS public_can_use,
       has_schema_privilege('public', n.oid, 'CREATE')
           AS public_can_create
FROM pg_namespace n
LEFT JOIN LATERAL aclexplode(
    COALESCE(n.nspacl, acldefault('n', n.nspowner))
) AS acl ON true
WHERE n.nspname = 'migration_internal'
ORDER BY grantee, acl.privilege_type;
```

The LEFT JOIN preserves the migration-control schema row if its explicit ACL
array is empty, so the schema owner and effective privilege checks remain
visible even when there are no explicit ACL entries.

Topology B only — replace the placeholder with the exact non-secret
`STRIKENOVA_OWNER_ROLE` value. The DDL object-owner must not access the
migration-control schema:

```sql
SELECT n.nspname AS schema_name,
       pg_get_userbyid(n.nspowner) AS schema_owner,
       has_schema_privilege(
           '<exact STRIKENOVA_OWNER_ROLE value>', n.oid, 'USAGE'
       ) AS ddl_owner_can_use,
       has_schema_privilege(
           '<exact STRIKENOVA_OWNER_ROLE value>', n.oid, 'CREATE'
       ) AS ddl_owner_can_create
FROM pg_namespace n
WHERE n.nspname = 'migration_internal';
```

Topology B only — replace the placeholder with the exact non-secret
`STRIKENOVA_OWNER_ROLE` value. It must be able to create application objects
in `public` (or own the schema), while the runtime app and PUBLIC must not
have CREATE:

```sql
SELECT n.nspname AS schema_name,
       pg_get_userbyid(n.nspowner) AS schema_owner,
       has_schema_privilege(
           '<exact STRIKENOVA_OWNER_ROLE value>', n.oid, 'USAGE'
       ) AS ddl_owner_can_use,
       has_schema_privilege(
           '<exact STRIKENOVA_OWNER_ROLE value>', n.oid, 'CREATE'
       ) AS ddl_owner_can_create,
       has_schema_privilege('strikenova_staging_app', n.oid, 'CREATE')
           AS app_can_create,
       has_schema_privilege('public', n.oid, 'CREATE')
           AS public_can_create
FROM pg_namespace n
WHERE n.nspname = 'public';
```

Raw ACL and effective execution checks for every routine in
`migration_internal`:

```sql
SELECT n.nspname AS schema_name,
       p.proname AS routine_name,
       pg_get_function_identity_arguments(p.oid) AS identity_arguments,
       pg_get_userbyid(p.proowner) AS routine_owner,
       p.prosecdef AS is_security_definer,
       p.proconfig AS routine_settings,
       CASE WHEN acl.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable,
       has_function_privilege(
           'strikenova_staging_migrator', p.oid, 'EXECUTE'
       ) AS migrator_can_execute,
       has_function_privilege(
           'strikenova_staging_app', p.oid, 'EXECUTE'
       ) AS app_can_execute,
       has_function_privilege(
           'strikenova_staging_owner', p.oid, 'EXECUTE'
       ) AS provisioner_can_execute
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
LEFT JOIN LATERAL aclexplode(
    COALESCE(p.proacl, acldefault('f', p.proowner))
) AS acl ON true
WHERE n.nspname = 'migration_internal'
ORDER BY p.proname, identity_arguments, grantee;
```

The LEFT JOIN preserves every routine in `migration_internal` when its
explicit `proacl` is an empty ACL array. For such a routine the raw ACL
columns are NULL, but the routine owner, SECURITY DEFINER flag, settings, and
effective EXECUTE checks remain visible. A false required EXECUTE flag or an
unexpected owner/security setting is a failure; an empty ACL must not make the
routine disappear from this audit.

Topology B only — replace the placeholder with the exact non-secret
`STRIKENOVA_OWNER_ROLE` value. The DDL object-owner must not execute lease
functions:

```sql
SELECT n.nspname AS schema_name,
       p.proname AS routine_name,
       pg_get_userbyid(p.proowner) AS routine_owner,
       has_function_privilege(
           '<exact STRIKENOVA_OWNER_ROLE value>', p.oid, 'EXECUTE'
       ) AS ddl_owner_can_execute
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'migration_internal';
```

The `acldefault` calls above expand PostgreSQL's documented object defaults
for a NULL ACL: database (`d`), schema (`n`), and function/procedure (`f`).
They return valid one-dimensional ACL arrays; do not replace them with
`'{}'::aclitem[]`. PostgreSQL's built-in database defaults include PUBLIC
CONNECT and TEMPORARY, while built-in function/procedure defaults include
PUBLIC EXECUTE. The raw results must therefore be reviewed, not assumed safe
merely because an ACL column is NULL.

Pass: `strikenova_staging_owner` is the database owner and Neon
provisioning/admin identity; it is not used by application or migration
connections. Runtime app and migrator can CONNECT; app cannot CREATE on the
database; migrator can CREATE on the database so it can create/own
`migration_internal`. PUBLIC has CONNECT and TEMPORARY only, no CREATE, and
no grant option. The raw database ACL lists no unexpected grantee, grantor or
privilege. TEMPORARY for the three named identities is recorded and compared
with the approved role contract; it is not failed solely because PostgreSQL's
built-in PUBLIC default grants it.

The `migration_internal` schema owner is exactly
`strikenova_staging_migrator` in both topologies. Migrator has effective
USAGE and CREATE there; PUBLIC, the provisioning/admin login and runtime app
have neither. In Topology B, the separately configured NOLOGIN DDL-owner also
has neither USAGE nor CREATE there.

The `migration_internal.migration_lease` and
`migration_internal.lease_protocol` tables are owned by the migrator in both
topologies. B.3 records their owners, B.4 records every explicit ACL, and B.6
reports the effective table privilege matrix for the provisioning/admin,
migrator and runtime logins across all non-system schemas. The Topology B
query below separately proves that the DDL-owner has no effective privileges
on either lease table. The expected effective result is owner-only: provisioner
and runtime have no table privileges; migrator is the owner.

Topology B only — replace the placeholder with the exact non-secret
`STRIKENOVA_OWNER_ROLE` value. The DDL object-owner must not have any table
privilege on the lease-control tables:

```sql
SELECT c.relname AS table_name,
       priv.privilege_type,
       has_table_privilege(
           '<exact STRIKENOVA_OWNER_ROLE value>', c.oid, priv.privilege_type
       ) AS ddl_owner_has_privilege
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN (VALUES
    ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'),
    ('TRUNCATE'), ('REFERENCES'), ('TRIGGER')
) AS priv(privilege_type)
WHERE n.nspname = 'migration_internal'
  AND c.relkind IN ('r', 'p')
  AND c.relname IN ('migration_lease', 'lease_protocol')
ORDER BY c.relname, priv.privilege_type;
```

Every lease routine is owned by the migrator, is SECURITY DEFINER with exactly
`search_path=pg_catalog`, and grants EXECUTE only to the migrator. Effective
EXECUTE is true for the migrator and false for PUBLIC, the provisioning/admin
login, runtime app and (in Topology B) the DDL-owner. No extra routine or
unexpected grantee/grant option is accepted. Fail: database owner or required
CONNECT/CREATE privileges differ from this topology; schema/table/routine
owner differs from the migrator; PUBLIC or any non-migrator identity has
`migration_internal` access or lease-function EXECUTE; migrator cannot
use/execute its lease objects; a routine is not SECURITY DEFINER / lacks the
exact fixed search path; or an unexpected ACL/grant option appears.

Effective privileges inherited through role membership are covered by the
`has_*_privilege` functions above, which account for inheritance.

Pass: the runtime app has only the ADR-018 runtime matrix in B.6 (SELECT,
INSERT, UPDATE, DELETE on application tables; USAGE only on sequences), has
USAGE but not CREATE on schema `public`, and has no migration_internal
access. PUBLIC has no CREATE on schema `public`. In Topology A, the migrator
has the required CREATE/USAGE on `public` for Alembic DDL. In Topology B,
the configured NOLOGIN DDL-owner has the required CREATE/USAGE on `public`
(or owns the schema); the migrator may use it only in the guarded SET ROLE
DDL window. The configured DDL-owner is absent in Topology A and distinct,
NOLOGIN, non-elevated in Topology B. The three ADR-017 backfill tables
(`positions`, `paper_orders`, `strategy_leg_exposures`) must match the
Topology A/B migrator matrix in ADR-017 §8.1/§8.2, including no migrator
UPDATE/DELETE/TRUNCATE/REFERENCES/TRIGGER and sequence USAGE only; preserve
the full B.6 output for every other application table and sequence for the
separate ADR-018 runtime comparison. No unexpected PUBLIC grant exists.
Fail: the app has privileges beyond its contract, the migrator lacks a
required migration privilege, or ownership/ACLs do not match the active
topology.

### B.5 Default privileges

The creator role checked here is the configured `STRIKENOVA_OWNER_ROLE` only
in Topology B; it is the migrator in Topology A. This optional DDL object-owner
role is distinct from the Neon provisioning/admin login
`strikenova_staging_owner`. The actual setting must be recorded in C.1.

```sql
SELECT d.defaclrole::regrole AS owner_role,
       n.nspname AS schema_name,
       d.defaclobjtype AS object_type,
       CASE WHEN a.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE a.grantee::regrole::text END AS grantee,
       a.grantor::regrole AS grantor,
       a.privilege_type,
       a.is_grantable
FROM pg_default_acl d
LEFT JOIN LATERAL aclexplode(d.defaclacl) AS a ON true
LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
WHERE n.nspname IS NULL
   OR (n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$');
```

Before declaring PASS, verify that the result contains each of these five
explicit grants for the configured creator role and schema `public`:

- `defaclobjtype = 'r'`, grantee `strikenova_staging_app`: `SELECT`.
- `defaclobjtype = 'r'`, grantee `strikenova_staging_app`: `INSERT`.
- `defaclobjtype = 'r'`, grantee `strikenova_staging_app`: `UPDATE`.
- `defaclobjtype = 'r'`, grantee `strikenova_staging_app`: `DELETE`.
- `defaclobjtype = 'S'`, grantee `strikenova_staging_app`: `USAGE`.

Pass: all five expected grants are explicitly present for the configured
object-creator role (`STRIKENOVA_OWNER_ROLE` when configured; otherwise
`strikenova_staging_migrator`) in schema `public`; none is grantable; and no
global default (`schema_name IS NULL`), non-`public` schema default, PUBLIC
grant, unexpected grantee, or other object-type default is present. Preserve
the complete output and compare it with this exact five-grant contract.

Fail: **zero rows**, a missing catalog row, a missing expected grant, or a NULL
`defaclacl` for the expected creator/schema/table-or-sequence default; any
default is global or outside schema `public`; any default grants PUBLIC or an
unexpected role; any privilege exceeds the four table DML privileges or
sequence USAGE; any grant option is enabled; or any default is attached to an
unexpected creator role. A NULL `defaclacl` expands to no explicit ACL rows
and therefore cannot satisfy any of the five required grants. Do not treat
zero rows or NULL as PASS.

### B.6 Effective privileges for table-like objects, sequences, and composite types

```sql
SELECT r.rolname AS role_name,
       n.nspname AS schema_name,
       c.relname AS object_name,
       c.relkind AS object_type,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'SELECT') END AS can_select,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'INSERT') END AS can_insert,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'UPDATE') END AS can_update,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'DELETE') END AS can_delete,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'TRUNCATE') END AS can_truncate,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'REFERENCES') END AS can_reference,
       CASE WHEN c.relkind IN ('r', 'v', 'm', 'f', 'p')
            THEN has_table_privilege(r.rolname, c.oid, 'TRIGGER') END AS can_trigger,
       CASE WHEN c.relkind = 'S'
            THEN has_sequence_privilege(r.rolname, c.oid, 'USAGE') END AS seq_usage,
       CASE WHEN c.relkind = 'S'
            THEN has_sequence_privilege(r.rolname, c.oid, 'SELECT') END AS seq_select,
       CASE WHEN c.relkind = 'S'
            THEN has_sequence_privilege(r.rolname, c.oid, 'UPDATE') END AS seq_update
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN pg_roles r
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND c.relkind IN ('r', 'v', 'm', 'f', 'p', 'S')
  AND r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app')
ORDER BY n.nspname, c.relname, r.rolname;
```

This covers every table, view, materialized view, foreign table, partitioned
table, and sequence in non-system schemas. It does not cover indexes or
partitioned indexes (they have no separately auditable grantable privileges;
their ownership is covered by B.3), functions, procedures, large objects, or
TOAST relations.

Effective type privileges for composite types (if composite-type access must be
audited):

```sql
SELECT r.rolname AS role_name,
       n.nspname AS schema_name,
       t.typname AS type_name,
       has_type_privilege(r.rolname, t.oid, 'USAGE') AS can_use
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
CROSS JOIN pg_roles r
WHERE t.typtype = 'c'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$'
  AND r.rolname IN ('strikenova_staging_owner',
                    'strikenova_staging_migrator',
                    'strikenova_staging_app');
```

## Appendix C — Founder action and evidence pack

For every outstanding founder-only requirement, the exact question, why it is
safety-critical, where to inspect it, the evidence to record, the passing result,
the failing result, the action if the answer is unknown, and whether it blocks
Phase 1 or belongs to the production incident.

### C.1 Database identity and credential separation

- Question: For `DATABASE_URL` and `STRIKENOVA_MIGRATION_DATABASE_URL`, what are
  the host, database, and username (never the password), and what exact
  non-secret value is configured for `STRIKENOVA_OWNER_ROLE` (empty or role
  name)?
- Why it is safety-critical: a wrong host or role would deploy against an
  unproven or retired database.
- Where to inspect: Render staging service environment variables (read host,
  database, username portions only).
- Evidence to record: host = `ep-shy-sea-az899irl.c-3.ap-southeast-1.aws.neon.tech`,
  database = `strikenova_staging`, usernames = `strikenova_staging_app` and
  `strikenova_staging_migrator`, distinct; the non-secret
  `STRIKENOVA_OWNER_ROLE` setting is either empty (Topology A) or the exact
  distinct NOLOGIN DDL object-owner role (Topology B). It must not be
  `strikenova_staging_owner`.
- Pass: both URLs point at the approved endpoint and database; app and migrator
  roles are distinct; neither uses the privileged provisioning login or the
  retired lease project. In Topology B, only the guarded migration DDL window
  may set the optional NOLOGIN DDL-owner role.
- Fail: any URL points elsewhere, either URL authenticates as the provisioning
  login or optional DDL-owner, or either URL targets the retired lease project.
  If an exposed URL authenticates as the provisioning login, treat its password
  as directly exposed and stop for a separately authorized remediation plan.
- If unknown: stop; do not save any replacement value.
- Blocks: Phase 1.

### C.2 Neon privileges

- Question: Do the Neon provisioning/admin login, runtime and migrator
  roles—and, if configured, the separate Topology B DDL object-owner role—have
  the attributes, memberships, ownership, and grants recorded in Appendix B?
- Why it is safety-critical: role names alone do not prove privileges; ADR-017
  and ADR-018 depend on this evidence.
- Where to inspect: run Appendix B queries against the approved staging branch.
- Evidence to record: query results for B.1 to B.6, including the database ACL,
  both outgoing and reverse-direction incoming role-membership outputs in B.2,
  `migration_internal` schema ACL, `public` schema DDL-identity output,
  lease-table effective privileges and lease-routine ACL/execution outputs
  under B.4, the optional DDL-owner checks when Topology B is configured, and
  the table name used in B.6.
- Pass: results match the pass criteria in Appendix B.
- Fail: any result matches a fail criterion.
- If unknown: mark UNKNOWN and keep Phase 1 NO-GO.
- Blocks: Phase 1.

### C.3 Provisioning-identity and DDL-owner separation

- Question: Does any application, external job, or operator process
  authenticate as the privileged Neon provisioning/admin login
  `strikenova_staging_owner`?
- Why it is safety-critical: ADR-017 treats the provisioning identity as a
  privileged Neon-management identity, never an app or migration credential.
  It is distinct from the optional `STRIKENOVA_OWNER_ROLE` used only as the
  NOLOGIN DDL object-owner role in Topology B. Phase 1 requires proof that no
  application or operator authenticates as the provisioning identity. This
  evidence does not authorize resetting that credential; no such reset is
  included in this runbook.
- Where to inspect: application logs, Render logs, scheduled job records,
  operator scripts, and Neon connection logs.
- Evidence to record: a written statement listing every process that
  authenticates to the staging database, its `session_user`, and, where
  applicable, its `current_user` after a guarded migration `SET ROLE`.
- Pass: application/runtime and operator processes authenticate only as the
  intended app or migrator login; none authenticates as
  `strikenova_staging_owner`. The optional Topology B DDL object-owner role is
  distinct, NOLOGIN, and can appear only as `current_user` during the guarded
  migrator `SET ROLE` DDL window. It is absent in Topology A.
- Fail: any application or scheduled process authenticates as the provisioning
  identity, or the optional DDL-owner role is LOGIN / used outside its guarded
  migration window.
- If unknown: treat as FAIL; do not save database credentials or begin Phase 1.
  Resolve the exact `STRIKENOVA_OWNER_ROLE` value and verify its Topology A/B
  contract before Phase 1.
- Blocks: Phase 1 (identity/topology and exclusion proof). Any independent
  provisioning-credential incident is separate.

### C.4 Upstox

- Question: What happens when the Analytics Token is regenerated, and are app
  secrets, OAuth tokens, and Analytics Tokens independent?
- Why it is safety-critical: regeneration revokes the old token and can silently
  break market-data consumers.
- Where to inspect: Upstox developer console and written provider confirmation.
- Evidence to record: console screenshots or written confirmation of app limits,
  token independence, regeneration behaviour, and whether staging and production
  share the same developer account, app/key-secret pair, static-IP policy or
  Analytics Token account. Record each relationship separately without
  displaying credential values.
- Pass: written confirmation of token/app invalidation behavior; every
  staging/production sharing relationship is known; the consumer/reconnect list
  is complete; and any shared credential/account is routed through the separate
  production impact plan. Unknown sharing is not isolation and does not PASS.
- Fail: any confirmation that regeneration invalidates other credentials, or no
  confirmation at all.
- If unknown: keep the Upstox gate BLOCKED.
- Blocks: Phase 4 (regeneration). Phase 1 may proceed with overlap recorded as
  UNKNOWN if no console confirmation exists.

### C.5 Analytics Token consumer inventory

- Question: Which components consume the Analytics Token, and who owns each?
- Why it is safety-critical: regeneration breaks every consumer that is not
  reconnected.
- Where to inspect: repository source (Appendix A.2), plus any external or
  operator process.
- Evidence to record: a table of consumer, owner, purpose, and reconnection
  step, including source-proven and external consumers.
- Pass: every consumer is listed with an owner and a reconnection step.
- Fail: any consumer is unlisted or has no owner.
- If unknown: treat unlisted consumers as at risk; complete before regeneration.
- Blocks: Phase 4 (regeneration).

### C.6 Brevo

- Question: What is the API key scope, allowed sender, and permission set?
- Why it is safety-critical: replacement must not widen or narrow email
  delivery.
- Where to inspect: Brevo provider console.
- Evidence to record: key scope, allowed sender address, permission list,
  whether the same Brevo account/API key/sender/domain is used by production,
  and every service or external sender using the key. Never record the key
  value.
- Pass: a restricted key scoped to transactional email from the configured
  sender address exists and is ready; staging/production account, key, sender
  and domain sharing is known; every consumer is inventoried; and any shared
  scope is routed through the separate production impact plan. Unknown sharing
  is not isolation and does not PASS.
- Fail: only a broad or unscoped key is available.
- If unknown: keep Brevo replacement BLOCKED.
- Blocks: Phase 3 only.

### C.7 Render stop/resume control test

- Question: Does manual Suspend stay effective, does Save-only update env vars
  without a deploy or restart, and does each gate-approved bring-up return only
  the SHA permitted for that stage (probe SHA during Option B; approved SHA
  during the actual Phase 1 credential window)?
- Why it is safety-critical: this is the hard gate before any password reset.
- Where to inspect: the staging service `strikenova-api-staging`
  (`srv-daj4vetg1s2s739ecvfg`) during a founder-observed test.
- Evidence to record: timestamps, deploy IDs, service state, and instance state
  for each step in section 10 Option A or Option B.
- **Option A Pass:** the dated Support response explicitly confirms, for this
  exact Free service, that manual Suspend prevents idle-triggered spin-up and
  platform restarts until founder Resume; Save-only while suspended creates no
  deploy/restart/Resume and does not apply new values; Resume's exact start,
  restart, deploy, build/SHA and environment behavior; the approved full-SHA
  deploy can be performed in the required order without starting the old build;
  and no queued/deploy-hook/CI trigger can bypass the hold. Every answer must be
  affirmative and unambiguous. A generic feature confirmation is not PASS.
- Option B criteria apply only after the founder explicitly selects Option B:
  the pre-change probe uses only the current live SHA and, if Resume is needed
  after that probe, brings back only the probe SHA without starting the approved
  SHA. The actual Phase 1 path deploys the full approved SHA first after both
  database Save-only changes and uses only the gate-approved post-deploy
  bring-up, if any, to verify that approved SHA live.
- Fail: any required Option A behavior is unsupported, ambiguous or unknown;
  any Resume or Save starts an old/unintended build; the approved SHA starts
  during an authorized Option B probe; or any actual Phase 1 bring-up starts
  a build other than the approved SHA.
- If unknown or Support cannot provide the evidence: keep the Render gate
  BLOCKED and return the path decision to the founder.
- Blocks: Phase 1.

### C.8 Production incident separation

- Question: What is the scope and remediation plan for the production credential
  exposure?
- Why it is safety-critical: production values for `DATABASE_URL`,
  `STRIKENOVA_MIGRATION_DATABASE_URL`, and `TOKEN_ENCRYPTION_KEY` are confirmed
  exposed and are a separate incident.
- Where to inspect: production service and provider consoles, in a separate
  mission.
- Evidence to record: a separate incident record and remediation plan.
- Pass: a separate production mission is authorized and scoped.
- Fail: none; this does not block staging but must not be implied to be fixed by
  staging work.
- If unknown: keep production NO-GO.
- Blocks: production only.

### C.9 Confirmed-exposure dwell time and interim containment

- Question: For each confirmed-direct exposed provider credential
  (`UPSTOX_API_KEY`, `UPSTOX_API_SECRET`, and `BREVO_API_KEY`), what is the
  approved maximum continued-exposure window, and what interim containment is
  actually in force until replacement?
- Why it is safety-critical: the current phase order could otherwise leave
  confirmed-exposed provider credentials usable for an unbounded period while
  later phases await readiness.
- Where to inspect: the private incident record and the relevant provider
  console. Agents must not access or operate either.
- Evidence to record, without values: exposure/detection timestamp (UTC),
  last-known-use timestamp if available, accountable owner, provider/account
  scope, staging/production sharing status, provider-confirmed interim
  restriction or containment state, founder-approved maximum dwell deadline
  (UTC), replacement window, and evidence that the old credential is retired.
- Interim containment must be a control the provider actually supports and the
  founder has explicitly applied. Examples to investigate—not assumed
  capabilities—include restricting allowed scope/sender/IP, disabling the
  exposed credential where safe, or temporarily stopping the dependent
  integration. Encryption at rest does not contain a provider API key that can
  be used directly.
- Pass: each confirmed-exposed credential has a recorded owner, bounded
  founder-approved deadline, documented provider-supported containment or an
  explicit founder decision to keep it active until that deadline, and a
  replacement/retirement step. No credential may be left with an indefinite
  “later phase” target.
- Fail: any deadline is missing/expired, sharing scope is unknown, or the
  stated containment is assumed rather than evidenced. If safe containment
  would interrupt service, the founder—not the agent—decides the acceptable
  outage/risk trade-off.
- If unknown: keep the relevant provider phase BLOCKED and raise an immediate
  founder decision. This gate does not itself authorize rotation, revocation,
  a provider change or a deployment.

### C.10 Public-repository disclosure decision

- Question: Does the founder approve keeping exact non-secret staging target
  metadata in this public repository, or require the current runbook to use
  non-resolving aliases?
- Why it is safety-critical: the public runbook contains operational target
  metadata (service/project/branch/endpoint identifiers, database and role
  names, deploy SHAs, and provider topology). These are not credentials, but
  they disclose infrastructure relationships and reduce reconnaissance cost.
- Evidence to record: the founder's explicit decision and brief rationale,
  recorded without adding any secret or private incident detail.
- Option A — retain: founder explicitly accepts public disclosure of the listed
  non-secret metadata after reviewing the risk.
- Option B — redact: replace exact infrastructure identifiers in the current
  public document with stable non-resolving aliases; keep the crosswalk in an
  approved private record. A current-file edit does not erase earlier public
  commits, comments or caches. Any history rewrite, comment redaction or other
  repository-wide removal requires separate authorization and must not be
  improvised.
- Pass: one option is explicitly selected by the founder and the current
  document matches that decision.
- If unknown: this PR is not ready for public acceptance. No agent may decide
  that the identifiers are harmless or silently redact operational references.

### C.11 Private production-incident tracking

- Question: What is the restricted/private tracking reference for the separate
  production credential-exposure incident, and who owns it?
- Why it is safety-critical: staging work must not become the only record of a
  confirmed production exposure. Public Issue #177 is a separate Neon
  documentation-reconciliation task, not the production security incident.
- Evidence to record: private tracker reference, owner, detection date, scope
  held in the private system, current status and separately authorized
  remediation plan. Do not place secret values, credential fingerprints or
  sensitive production identifiers in this public runbook or a public issue.
- Pass: a private incident record exists, has an accountable owner, and remains
  explicitly separate from PR #191.
- If unknown: production remains NO-GO and the founder must establish the
  private tracking record. This does not authorize any production action.

### C.12 User-owned BYOB credential exposure decision

- Question: Which encrypted user-owned BYOB broker pairs were stored in the
  affected database/key scope, and what action does the founder choose for
  each account owner?
- Why it is safety-critical: section 3 classifies these encrypted pairs as
  Potential indirect because both database access credentials and the
  encryption key were exposed together. This does not prove plaintext access,
  but re-encryption alone cannot establish that no earlier copy/decryption
  occurred.
- Evidence to record: count and ownership scope of affected encrypted records,
  whether any independent backup/export/log copy exists, and the account-level
  decision (retain after re-encryption, notify the owner, regenerate/revoke,
  or another documented action). Do not copy credential values or user secrets.
- Pass: the affected population is enumerated to the extent safely possible
  and the founder records the chosen response for each affected account class.
  No automatic revocation is authorized by this runbook.
- If unknown: do not classify BYOB pairs as unaffected; retain Potential
  indirect status and keep the founder decision open.

### C.13 Cross-environment provider account-sharing branch

- Upstox: record whether staging and production share the developer account,
  platform app, API key/secret pair, Analytics Token account, static-IP
  configuration, or any BYOB app. Record any consumer outside the staging
  application.
- Brevo: record whether staging and production share the Brevo account, API key,
  sender identity/domain, and any external or scheduled sender.
- For each provider, identify the account owner, each environment, affected
  consumers, rotation/revocation blast radius, and recovery/reconnection step.
- Pass: the sharing map is evidence-backed and each shared credential/account
  has an approved cross-environment plan. If no sharing exists, record how that
  was established. Unknown means treat as potentially shared and block the
  affected provider operation.
- Do not place credential values in this map. No provider console access,
  credential change, notification or revocation is authorized here.

Repository note: `reports/` is public-repo documentation. This file holds no
secret and no exploit detail. The founder should keep the operational incident
record and any metadata crosswalk in an approved private location; this runbook
holds only the non-secret decisions, targets, roles and procedures approved for
public disclosure.
