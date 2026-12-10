# StrikeNova Production Cutover Runbook — Clean-Slate Neon PostgreSQL 16

**Status:** Operator procedure for a future, separately founder-authorised
cutover. **This document does not authorise the cutover.** Production
migration, Render configuration changes and deployment are separate
founder-approved steps (see §11).

**Target:** Neon PostgreSQL 16, project `strikenova-production`
(`round-glade-08354110`), branch `main` (`br-still-dawn-bi12oyop`), database
`strikenova` — fresh and empty.

**Out of scope, always:** retrieving, inspecting, exporting, restoring,
copying or migrating CockroachDB data; any data-only carry-over from any old
database; any SQLite import. This is a clean-slate procedure (ADR-019):
the approved Alembic chain builds the schema on an empty Neon database.

**Migration commands — guarded only.** The only supported migration entry
points are `python -m app.migrate bootstrap-lease`, `python -m app.migrate
upgrade head` and `python -m app.migrate status`. **Never** run bare
`alembic upgrade head` against PostgreSQL — it bypasses the lease, the
identity separation and the privilege verification, and fails closed by
design. See `docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md` for the protocol.

---

## 1. Non-negotiables

1. Never migrate, bootstrap or verify directly against a database whose
   contents you have not proven empty for a first bootstrap (see §4).
2. The runtime identity (`strikenova_production_app`) never executes DDL and
   must never be used for migrations. Migrations run only as
   `strikenova_prod_migrator`.
3. The provisioning identity `strikenova_prod_owner` is **never** an
   application or migration credential. Its credential never goes into
   Render. It is operator-held only.
4. No old database data is carried over. Do not export, restore or copy
   CockroachDB (or SQLite, or staging) data into production.
5. If any verification step fails closed (`45004`), stop. No automatic
   repair is performed by design; a refusal means the catalog state does
   not match the approved contract.
6. A database previously migrated by bare Alembic is **not adoptable** in
   place (`bootstrap-lease` refuses with 45004). The supported route is a
   new empty database — which is the Neon production target here.
7. Production Render changes, the hosted bootstrap and any deployment each
   require their own explicit founder approval (§11). This runbook prepares
   the procedure; it does not grant the approvals.

---

## 2. Preconditions (GO / NO-GO gate — all must pass before Stage B)

| # | Check | Pass condition |
|---|-------|----------------|
| 1 | Release head | Exact approved release SHA checked out; Alembic head recorded (`d50aa0000001` at release `89f9f52a`) |
| 2 | Staging qualification | The exact release head has passed against the separate staging Neon project (§10) |
| 3 | Empty target proven | The target database has been verified empty (no application tables, no `alembic_version`, no `migration_internal` schema) by an operator with an admin identity — outside the application |
| 4 | Founder approvals | Separate approvals held for (a) hosted database migration and (b) production deployment (§11) |
| 5 | Role contract provisioned | §5 roles, memberships and default privileges match the approved contract exactly |
| 6 | Render variable plan approved | §6 mapping approved (keys and identities only — never secret values in tickets or chat) |
| 7 | Capacity / recovery | §9 recommendations accepted (backup/PITR retention, branch protection, network access, monitoring, Render plan) |
| 8 | Maintenance window | Writes frozen / traffic plan agreed for the cutover window; rollback decision owner named |

If any row is not proven, the gate is **NO-GO**. Do not proceed on
assumption.

---

## 3. Stage A — Freeze and record (no writes to production target yet)

1. Confirm the release head SHA and the Alembic head; record both.
2. Confirm the founder approvals in §2 row 4 are in hand.
3. Announce the maintenance window; stop scheduled writers that would
   target the old production configuration. (There is no data migration,
   so there is no data-freeze conflict — but do not leave two services
   writing to different databases.)

## 4. Stage B — Prove the target is empty

Using an operator admin identity (never the application credentials),
confirm on the Neon production database:

- no application tables in `public`;
- no `alembic_version` table;
- no `migration_internal` schema.

If any object exists, **stop**: this procedure is for a fresh empty
database only.

## 5. Stage C — Provision roles and privileges (operator identity only)

Provision exactly the ADR-017/018 contract (Topology B). Detail and the
verification queries are in `docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md`
§§5.1, 8.1, 8.2. Summary:

| Role | Attributes | Purpose |
|------|-----------|---------|
| `cloud_admin` | project superuser | Grantor of the bootstrap membership rows; the only role that may revoke them |
| `strikenova_prod_owner` | `LOGIN`, `CREATEROLE`, `CREATEDB`, `REPLICATION`, `BYPASSRLS`; database owner | Provisioning identity only — **never** an application/migration credential |
| `strikenova_prod_ddl_owner` | `NOLOGIN`, no elevated attributes | Topology B object owner |
| `strikenova_prod_migrator` | `LOGIN` | Guarded migrations, `bootstrap-lease`, startup backfill |
| `strikenova_production_app` | `LOGIN` | Runtime serving identity; DML only |

Memberships (exactly these, nothing else):

- Neon bootstrap rows, grantor `cloud_admin`:
  `strikenova_prod_owner` → `strikenova_prod_ddl_owner`,
  → `strikenova_prod_migrator`, → `strikenova_production_app`, each
  `ADMIN TRUE, SET FALSE, INHERIT FALSE`.
- Migrator's owner window:
  `GRANT strikenova_prod_ddl_owner TO strikenova_prod_migrator WITH INHERIT FALSE, SET TRUE, ADMIN FALSE`.

Schema-scoped default privileges (for the actual creator, Topology B):

```sql
ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_ddl_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO strikenova_production_app;
ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_ddl_owner IN SCHEMA public
    GRANT USAGE ON SEQUENCES TO strikenova_production_app;
```

Prerequisites: migrator holds `CREATE` on the database (so
`bootstrap-lease` can create `migration_internal`); the DDL owner holds
`CREATE, USAGE` on schema `public`; the runtime holds `USAGE` on `public`
and **no** `CREATE` (effective privilege including anything via `PUBLIC`
must be false). Never create global (non-schema-scoped) default privileges.

Then run the §8.2 operator query and confirm exactly four membership rows
exist. Any additional row is a refusal.

## 6. Stage D — Render variable mapping (keys and identities only)

| Variable | Value / identity | Notes |
|----------|------------------|-------|
| `DATABASE_URL` | `strikenova_production_app` on the Neon production endpoint | Runtime identity only |
| `STRIKENOVA_MIGRATION_DATABASE_URL` | `strikenova_prod_migrator` on the **same** Neon database and compute endpoint | Required on PostgreSQL; must differ from the runtime login |
| `STRIKENOVA_OWNER_ROLE` | `strikenova_prod_ddl_owner` | Selects Topology B; empty selects Topology A |
| `STRIKENOVA_MIGRATOR_ROLE` | `strikenova_prod_migrator` | Default |
| `STRIKENOVA_RUNTIME_ROLE` | `strikenova_production_app` | Mandatory on PostgreSQL processes |
| `STRIKENOVA_ENV` | `production` | Provider-neutral production signal |

Both URLs must name the same compute endpoint (a pooled/direct pair for one
endpoint is accepted only when declared via
`STRIKENOVA_MIGRATION_TARGET_ALIASES`). The provisioning owner credential
(`strikenova_prod_owner`) must appear in **neither** URL.

## 7. Stage E — Guarded bootstrap and migration (operator-run, migration identity)

Run from the backend directory with the §6 variables set, **in this order**:

```bash
python -m app.migrate bootstrap-lease   # creates migration_internal, verifies catalog shape/ACLs
python -m app.migrate upgrade head      # lease + full Alembic chain in one transaction
python -m app.migrate status            # read-only confirmation at head
```

Expected: `bootstrap-lease` reports the installation `ready`;
`upgrade head` applies the full chain under the lease (Topology B DDL runs
inside the verified `SET ROLE strikenova_prod_ddl_owner` window) with the
§8.3 privilege verification before commit; `status` reports the barrier
open at the recorded head. Any `45004` refusal: stop, preserve the logs,
and diagnose — do not widen privileges to make it pass.

## 8. Stage F — Application start and smoke tests

1. Start/redeploy the production service (separate founder approval, §11)
   with the §6 variables. Startup runs the guarded path itself
   (`init_db()` → migrations under lease → startup backfill) and fails
   closed on any mismatch.
2. Confirm `GET /health` succeeds.
3. Smoke-test representative flows: sign-in, read paths, a paper-trade
   write, and a background-job cycle — all against the new Neon database.
4. Confirm the runtime identity performed no DDL (catalog ownership check:
   application objects owned by `strikenova_prod_ddl_owner`).

## 9. Capacity, backup and access recommendations (record, do not silently apply)

- **Render:** the production service must not remain on the free plan for
  production traffic; approve a paid production plan with adequate CPU/RAM
  and always-on semantics before cutover. Staging may remain free.
- **Neon:** move `strikenova-production` off the free tier before cutover;
  confirm compute autoscaling/autosuspend settings suit an always-served
  API (autosuspend introduces cold-start latency on first request after
  idle), storage and transfer quotas, and the branch logical-size limit.
- **Backup / restore:** confirm the plan's point-in-time-recovery window
  and history retention are recorded and meet the recovery objective;
  rehearse a restore to a **separate** branch (never over production)
  before declaring the gate passed. Because this cutover is clean-slate,
  the pre-cutover backup that matters is the post-migration schema +
  minimal seed state (§10 note on seeding), not any CockroachDB data.
- **Hosted state note (historical accuracy):** an earlier read-only
  preflight did run read-only SQL against hosted production Neon and
  observed PostgreSQL 16, role metadata, memberships, database ownership,
  and an empty `public` schema. Those queries modified nothing but did
  wake the idle compute. They were partial — not a complete privilege
  certification. Agent A's later tasks made no hosted SQL. No further
  hosted inspection is proposed here; full certification happens at
  cutover under approval (§11.2), with the exact §8.2 query.
- **Branch protection:** protect the production Neon branch (`main`)
  against accidental deletion/reset per the plan's controls; record who
  may unprotect it.
- **Network access:** decide the IP allow-list policy for the production
  branch (Render egress is dynamic; prefer the plan's supported controls
  and record the decision). Do not change allow-lists without approval.
- **Monitoring:** health-check alerting on `/health`, Neon compute/storage
  quota alerts, and a named owner for the first-hour watch after cutover.

## 10. Staging qualification (before production — separate project, separate approval)

The exact release head must be qualified against the separate staging Neon
project before any production step:

1. Deploy the exact release SHA to the staging Render service pointed at
   the **staging** Neon project (staging roles/URLs only — production
   credentials never enter staging configuration).
2. Run the guarded sequence (§7) against the staging database from empty,
   then repeat the §8 smoke tests.
3. Record timings, refusals (if any) and the resulting migration head.
4. Only after staging passes may the §2 gate be marked green for production.

Note on initial data: a clean-slate database starts empty. Any required
initial reference/configuration data must be identified and seeded through
an approved process; it must not be copied implicitly from staging or from
any old database (ADR-019).

## 11. Required founder approvals (each separate)

1. **Hosted role provisioning** on the production Neon project (§5).
2. **Hosted guarded migration** — `bootstrap-lease` + `upgrade head`
   against production Neon (§7).
3. **Render configuration change** — production environment variables,
   plan and branch settings (§6).
4. **Production deployment** of the approved release SHA (§8).
5. **Access-control changes** — Neon branch protection, IP allow-lists,
   retention/plan changes (§9).

No approval implies another. This runbook must not be read as permission
for any of them.

## 12. Rollback posture

Because the cutover is clean-slate with no data carry-over, rollback does
not mean restoring old data into the new database. If post-cutover smoke
tests fail before the new service accepts real writes:

1. Stop the new production service.
2. Leave the Neon schema untouched (do not hand-edit objects).
3. Revert Render to the pre-cutover configuration only under a separate
   founder decision, recognising the retired CockroachDB endpoint may not
   be reachable.
4. If the new database has accepted writes, do not blindly switch back;
   escalate to the founder with the §8 evidence.

## 13. Secret exposure note and rotation plan (record only — no rotation in this task)

An earlier Render env-var tool response returned secret **values**
alongside key names (production and staging). The agent did not copy,
save or repeat any value. Treat the following variable **names** as
potentially exposed. Never record values in tickets, chat or this
runbook.

| Variable name | Service | Depends on it |
|---------------|---------|---------------|
| `DATABASE_URL` | production + staging | Runtime DB access (production currently a retired CockroachDB endpoint; staging a staging Neon endpoint) |
| `STRIKENOVA_MIGRATION_DATABASE_URL` | production + staging | Migration identity DB access |
| `TOKEN_ENCRYPTION_KEY` | production + staging | Encryption of stored broker tokens at rest |
| `BACKEND_URL`, `FRONTEND_URL`, `EMAIL_BASE_URL` | production + staging | URLs only; no credential strength, but confirm no path secrets |
| Email/broker keys (staging list) | staging | Broker/email provider access |

Rotation plan (requires a separate founder approval — not executed here):

1. Rotate the database credentials first on the target systems
   (password change / new credential per role), in staging, then
   production during the approved cutover window — never rotate a
   production credential without its replacement already provisioned.
2. Rotate `TOKEN_ENCRYPTION_KEY` only with a re-encryption plan for
   stored tokens; a bare key change orphans existing ciphertext.
3. Rotate email/broker keys in the provider consoles and update Render.
4. Re-verify: `/health`, authenticated smoke test, guarded `status`, and
   confirm old credentials fail. Record names and timestamps only.

## 14. Evidence to record at cutover

Release SHA; Alembic head before/after; `bootstrap-lease`, `upgrade head`
and `status` outputs (secret-free); the §8.2 membership-query result;
object-ownership check; `/health` and smoke-test results; Render deploy
ID; and the approvals used (§11). File them with the cutover issue.
