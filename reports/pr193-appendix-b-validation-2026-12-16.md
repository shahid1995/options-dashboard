# Issue #193 — PostgreSQL 16.16 Appendix B B.2/B.4 validation record

**Evidence date:** 2026-12-17
**Issue:** https://github.com/shahid1995/options-dashboard/issues/193
**Related PR:** https://github.com/shahid1995/options-dashboard/pull/191
**Validated PR #191 head:** `314c87a6f7e004df433a24e58044bd96e00c3e63` (retains the `NOT r.rolsuper` filter in the Topology B DDL-owner check and reconciles the Render gate, Resume check, and NULL-ACL validation wording; Appendix B SQL is unchanged from `70d7211303896a353be7c326a972edd242fc5f8c`). Earlier runs validated heads `1c8b8a0259a578abbbc8e04779f001aadc521c21`, `70d7211303896a353be7c326a972edd242fc5f8c`, and `d40adb93990151bd99e6ae3f0fe9eb0550d50f78`.
**Harness:** `pgval/` (committed in PR #194)

## 1. Server proof

- `SELECT version()` → `PostgreSQL 16.16 on x86_64-pc-linux-gnu, compiled by gcc (Ubuntu 7.5.0-3ubuntu1~18.04) 7.5.0, 64-bit`
- `SHOW server_version_num` → `160016`
- Disposable local server on a private Unix socket directory (`$HOME/.cache/pgval/run`, port `54321`). No Neon, Render, staging or production database was accessed. Synthetic local roles only.

## 2. Scope and method

- The 29 fenced Appendix B SQL blocks are extracted from the runbook at PR #191 head `314c87a6f7e004df433a24e58044bd96e00c3e63`.
- PostgreSQL roles are cluster-global, so each topology is provisioned and validated separately. `setup_topo.py A` creates only the Topology A role graph; `setup_topo.py B` drops it and creates only the Topology B graph. Earlier results that built both topologies at once let Topology B memberships leak into Topology A; those results were discarded and the harness now isolates the fixtures.
- Workstream A — B.2 membership validation (both topologies): direct `pg_auth_members` edges with grantor and ADMIN/SET/INHERIT options, recursive path, outgoing effective membership, reverse incoming membership with `NOT r.rolsuper`, separate superuser inventory, superuser implicit-membership reproduction, and negative controls.
- Workstream B — B.4 empty-ACL validation (both topologies): empty explicit schema and routine ACLs produced through supported DDL, `LEFT JOIN LATERAL` row preservation with effective privilege columns, missing migrator EXECUTE detection, and NULL versus empty ACL behavior.
- Workstream C — B.5 negative controls preserved and re-executed with distinct preconditions.

## 3. B.2 results

### 3.1 Superuser inventory and implicit membership

- Superuser inventory rows: `cloud_admin` (`rolsuper=true`) and `postgres` (`rolsuper=true`). `neon_superuser`, `strikenova_staging_owner`, `strikenova_staging_migrator`, `strikenova_staging_app` are non-superusers in both topologies; Topology B also has `strikenova_staging_ddl_owner` (`rolsuper=false`).
- `pg_has_role(superuser, protected_role, 'MEMBER')` returns true for all six superuser/protected-role pairs even though no `pg_auth_members` row grants them. The unfiltered reverse query returns 8 rows per topology (6 implicit superuser rows plus 2 real non-superuser rows). The corrected reverse query with `AND NOT r.rolsuper` returns exactly 2 rows per topology: `strikenova_staging_owner` into `strikenova_staging_migrator` and into `strikenova_staging_app`. Superusers are excluded from membership-edge interpretation and reviewed in the separate inventory.

### 3.2 Direct edges, grantors, and options

Topology A baseline (3 rows):

| Member | Granted role | ADMIN | INHERIT | SET | Grantor |
|---|---|---|---|---|---|
| `strikenova_staging_owner` | `neon_superuser` | false | true | true | `postgres` |
| `strikenova_staging_owner` | `strikenova_staging_app` | true | false | false | `postgres` |
| `strikenova_staging_owner` | `strikenova_staging_migrator` | true | false | false | `postgres` |

Topology B baseline (5 rows) adds:

| Member | Granted role | ADMIN | INHERIT | SET | Grantor |
|---|---|---|---|---|---|
| `strikenova_staging_owner` | `strikenova_staging_ddl_owner` | true | false | false | `postgres` |
| `strikenova_staging_migrator` | `strikenova_staging_ddl_owner` | false | false | true | `postgres` |

Topology A has no DDL-owner role or DDL-owner membership. The recursive and outgoing effective-membership outputs agree with these direct edges; the Topology B recursive output also shows the two-hop display path `owner -> migrator -> ddl_owner` caused by the allowed membership rows, with `owner` not holding effective USAGE/SET on the migrator or runtime roles. The three-statement Topology B block captures every result set: the reverse check with `NOT r.rolsuper` returns only `strikenova_staging_owner` (member true, USAGE false, SET false, ADMIN true) and `strikenova_staging_migrator` (member true, USAGE false, SET true, ADMIN false), with superusers excluded; the effective check returns `migrator_is_member=true`, `migrator_can_set=true`, `migrator_can_administer=false`, `app_is_member=false`.

**Grantor limitation (not a pass for Neon):** PostgreSQL 16 records the bootstrap superuser (`postgres`) as grantor when a superuser issues `GRANT` without `GRANTED BY`. Creating a clean `GRANTED BY cloud_admin` row requires giving `cloud_admin` an ADMIN membership in each target role, which adds extra membership rows and cannot be removed without cascading the grant. This fixture therefore records `grantor=postgres`. Neon's documented `grantor=cloud_admin` rows are a provider-managed contract and remain unproven by this disposable fixture; the live Neon read-only check remains founder-only. Membership shape and ADMIN/SET/INHERIT options match the accepted topology apart from that grantor literal.

### 3.3 Negative controls (all detected)

Each control resets the fixture, injects one defect, runs the audit query, records the returned rows and `detected`, then restores the fixture.

| Control | Topology A | Topology B |
|---|---|---|
| Direct non-superuser membership into provisioning (`strikenova_staging_owner`) | Detected | Detected |
| Direct non-superuser membership into migrator | Detected | Detected |
| Direct non-superuser membership into app | Detected | Detected |
| Transitive path `intermediary_role -> bridge_role -> provisioning` | Detected | Detected |
| Transitive path `intermediary_role -> bridge_role -> migrator` | Detected | Detected |
| Transitive path `intermediary_role -> bridge_role -> app` | Detected | Detected |
| Direct path into Topology B DDL-owner | N/A | Detected |
| Transitive path into Topology B DDL-owner | N/A | Detected |
| Option mismatch: provisioning -> migrator with `SET TRUE` (expected `SET FALSE`) | Detected | Detected |

`all_negative_controls_detected` is true in both topologies; the script exits nonzero if any control is not detected.

## 4. B.4 results

### 4.1 Compliant baseline

The compliant fixture has two explicit schema ACL rows for `strikenova_staging_migrator` (USAGE and CREATE): the schema row is visible and both effective `migrator_can_use` and `migrator_can_create` values are true. The routine `migration_internal.acquire_lease()` is visible, owned by `strikenova_staging_migrator`, is `SECURITY DEFINER`, has `search_path=pg_catalog`, and has `migrator_can_execute=true`, `app_can_execute=false`, `provisioner_can_execute=false`.

### 4.2 Empty schema ACL

Using supported DDL (`REVOKE ALL ON SCHEMA migration_internal FROM ...`), `nspacl` becomes an empty array `[]`, not NULL. The corrected `LEFT JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner)))` query keeps one schema row visible with owner `strikenova_staging_migrator`; the raw ACL fields `grantee`, `grantor`, `privilege_type`, and `is_grantable` are NULL, and the effective privilege columns remain present. Because the fixture removed the migrator grants, the effective values are `migrator_can_use=false`, `migrator_can_create=false`, and all provisioner/app/PUBLIC values are false. The control executes the full committed B.4 schema block, including its two PUBLIC columns (`public_can_use=false`, `public_can_create=false`). The row-preservation requirement passes and the missing required privilege is detected (`fail_detected=true`). (The earlier report wrongly said migrator true/true for this empty-ACL case; the JSON was correct and the report is corrected here.)

### 4.3 Empty routine ACL

After revoking EXECUTE from PUBLIC and the migrator, `proacl` becomes `[]`. The corrected routine query keeps one `acquire_lease` row visible with owner, `is_security_definer=true`, and `routine_settings=['search_path=pg_catalog']`; raw ACL fields are NULL and `migrator_can_execute=false`, `app_can_execute=false`, `provisioner_can_execute=false`. Row preservation passes and the missing migrator EXECUTE is detected (`fail_detected=true`). (This also corrects the earlier report's mistaken true value.)

### 4.4 Negative control: missing migrator EXECUTE

A routine `migration_internal.neg_no_exec()` owned by `strikenova_staging_app` with no migrator grant remains visible in the routine query with `migrator_can_execute=false`; `detected=true`. The routine is dropped and the fixture restored afterwards.

### 4.5 NULL versus empty ACL

- A newly created function with no explicit grants has NULL `proacl`; the runbook query's `acldefault('f', owner)` fallback expands it to PUBLIC and owner EXECUTE (`probe_grantees=['PUBLIC','postgres']`). The routine row remains visible.
- A newly created schema with no explicit grants has NULL `nspacl`; the analogous `acldefault('n', owner)` expansion returns two rows for the owner (`schema_probe_acl_rows=2`, both grantee `postgres`).
- `SELECT * FROM aclexplode(NULL::aclitem[])` returns zero rows with no error.
- `SELECT * FROM aclexplode('{}'::aclitem[])` raises `ACL arrays must be one-dimensional`; the harness records the error and does not use that form as a fallback.

## 5. Positive block execution

All 29 fenced SQL blocks in Appendix B were executed against the isolated disposable fixtures:

- Topology A: 23 executed, 6 Topology-B-only placeholders skipped, 0 errors.
- Topology B: 29 executed, 0 errors.

Results are in `pgval/results_topoA.json` and `pgval/results_topoB.json`. Result rows are sorted deterministically. Extracted blocks and source line references are in `pgval/blocks_current.json`.

The runner uses an autocommit connection. A proof run executed a deliberately failing block (`SELECT * FROM pgval_deliberate_missing_table`, SQLSTATE `42P01`) followed by `SELECT 1 AS after_error, current_setting('server_version_num') AS version`; the first was recorded as `ok=false` with its error and the second returned `[[1, "160016"]]`. On an open connection, a SQL-block error is recorded in JSON, the runner exits nonzero, and later blocks are still attempted. A connection error or server-version mismatch before the block loop is recorded as fatal/connection error and exits nonzero without attempting later blocks.

## 6. B.5 evidence (preserved)

Seven executed negative controls per topology, all detected:

- Remove table SELECT default (1).
- Remove table INSERT default (2).
- Remove table UPDATE default (3).
- Remove table DELETE default (4).
- Remove sequence USAGE default (5).
- Remove all expected defaults after a fixture that had them (6).
- Fresh fixture created with `setup_db.py --no-defaults`, where defaults were never granted and no matching `pg_default_acl` entries exist (7).

The `remove_all_defaults` and `no_matching_entries` cases now have distinct preconditions. The NULL `defaclacl` row was not produced by supported DDL: the `null_acl_experiment` measured zero rows with NULL `defaclacl` values (grant-then-revoke did not yield a NULL row), which does not by itself prove a specific catalog row was removed; the separate `remove_all_defaults` control revokes all five expected grants and checks for an empty B.5 result. Direct catalog updates are prohibited. The `null_acl_experiment` is recorded with `executed_negative_control=false` and remains reasoned, not claimed as an executed control. Results are in `pgval/neg_results_topoA.json` and `pgval/neg_results_topoB.json`; the summary records all seven controls detected and `null_defaclacl_executed=false`.

## 7. Review corrections made in this harness

- Set `autocommit=True` for the block runner through the shared `common.conn()` helper; fixed the high-severity transaction-abort concern.
- Isolated Topology A and B fixtures sequentially so Topology B roles/memberships do not leak into Topology A.
- Replaced CWD-relative paths and hardcoded DSNs with script-relative paths and env-overridable, properly quoted connection settings.
- Removed fragile string replacement in DSN construction, unused connections/dead code, duplicate `rolname` metadata, inconsistent negative-control keys, the tautological effective-column field, and swallowed exceptions.
- Added direct and transitive negative controls for each protected role, a distinct no-defaults B.5 fixture, and assertion that all controls are detected.
- Changed the SonarCloud-flagged public `/tmp` default path to a private per-user directory and removed command-line path traversal sinks.
- Added a same-connection fixture guard to destructive setup/cleanup: server `data_directory` must equal `$HOME/.cache/pgval/data` and version must be 16.16, otherwise the script refuses to drop anything even if `PGHOST`/`PGPORT` point elsewhere.
- Revoked `REFERENCES` and `TRIGGER` as well as DML/TRUNCATE on all three Topology A tables to match the required restriction matrix.
- Made the B.4 schema control execute the full committed block including PUBLIC columns, and made the published reproduction loop return nonzero if any step fails.

## 8. Reproducibility

Harness entry point and exact commands: `pgval/README.md`. The loop runs each topology separately:

```bash
cd <repository root>
status=0
for TOPO in A B; do
  python3 pgval/setup_topo.py "$TOPO" || status=1
  python3 pgval/setup_db.py "$TOPO" || status=1
  python3 pgval/run_blocks.py "$TOPO" || status=1
  python3 pgval/neg_membership.py "$TOPO" || status=1
  python3 pgval/neg_empty_acl.py "$TOPO" || status=1
  python3 pgval/neg_b5.py "$TOPO" || status=1
  python3 pgval/cleanup.py || status=1
done
[ "$status" -eq 0 ]
```

All scripts resolve their own directory, so they work from any current working directory. The default socket directory is `$HOME/.cache/pgval/run` (mode 0700), overridable with `PGHOST`, `PGPORT`, and `PGUSER`. Destructive setup/cleanup verify on the same connection that the connected server's `data_directory` is `$HOME/.cache/pgval/data` and version is 16.16, and refuse otherwise.

## 9. Cleanup proof

`cleanup.py` first verifies on its own connection that the target is the disposable fixture cluster, then drops both fixture databases and all fixture roles, and queries `pg_database` and `pg_roles` to confirm none remain. Final output after both topology runs:

- `remaining databases: []`
- `remaining roles: []`
- `cleanup verified`

The script exits nonzero on any drop error or leftover fixture object.

## 10. Limitations

- Disposable PostgreSQL 16.16 fixture execution only. It does not prove Neon-managed role/grantor/membership semantics or the live staging catalog.
- The fixture records bootstrap superuser `postgres` as grantor; Neon's recorded grantor `cloud_admin` is not reproduced and remains unverified.
- The NULL `defaclacl` row is not producible via supported DDL; that branch remains reasoned, not executed.
- Fixture roles (`cloud_admin`, `neon_superuser`) approximate, but do not replicate, Neon's managed contracts.
- The live Neon catalog audit (C.2) remains founder-only and unverified.

## 11. Safety statement

No Neon, Render, provider, credential, staging or production operation was performed. No secrets, connection strings or personal data are stored in the harness or evidence. PR #191 remains OPEN / Draft / unmerged and was not modified with the Issue #193 harness or results.
