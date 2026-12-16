# Issue #193 — PostgreSQL 16.16 Appendix B B.2/B.4 validation record

**Evidence date:** 2026-12-16
**Issue:** https://github.com/shahid1995/options-dashboard/issues/193
**Related PR:** https://github.com/shahid1995/options-dashboard/pull/191
**Validated PR #191 head:** `1c8b8a0259a578abbbc8e04779f001aadc521c21`
**Base:** `e5e151e01b398d750c7b66f577a90d127d82f5ed`
**Harness:** `pgval/` (committed in this PR)

## 1. Server proof

- `SELECT version()` → `PostgreSQL 16.16 (Ubuntu 16.16-1.pgdg24.04+1) on x86_64-pc-linux-gnu, compiled by gcc (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0, 64-bit`
- `SHOW server_version_num` → `160016`
- Disposable local server: Unix socket `/tmp/pgsock`, port `54321`. No Neon, Render, staging or production database was accessed. Synthetic local roles only.

## 2. Scope and method

Workstream A — B.2 membership validation (both Topology A and Topology B):
- Direct `pg_auth_members` edges with grantor and ADMIN/SET/INHERIT options.
- Recursive transitive membership.
- Outgoing effective membership via `pg_has_role`.
- Reverse incoming membership (corrected query with `NOT r.rolsuper`).
- Separate superuser inventory via `pg_roles.rolsuper`.
- Reproduction of PostgreSQL 16 superuser implicit-membership behavior.
- Negative controls: unexpected direct non-superuser membership into provisioning, migrator, app; transitive path; Topology B DDL-owner path; option/combination mismatch.

Workstream B — B.4 empty-ACL validation (both topologies):
- Empty explicit schema ACL on `migration_internal` (supported DDL only).
- Empty explicit routine ACL on `migration_internal.acquire_lease`.
- Negative control: routine where migrator EXECUTE is absent (routine remains visible, effective check false).
- NULL vs empty ACL distinction.

Workstream C — B.5 evidence preserved (see section 6).

## 3. B.2 results

### 3.1 Superuser implicit-membership reproduction

`pg_has_role(superuser_role, protected_role, 'MEMBER')` returns `true` for the
fixture superuser (`cloud_admin`) against all three protected roles, even though
no corresponding `pg_auth_members` row exists. The fixture records 6 such
implicit rows (2 protected roles × ... recorded in `neg_membership_topo*.json`
under `superuser_implicit_membership`).

The corrected reverse incoming-membership query adds `AND NOT r.rolsuper` and
excludes these 6 rows. After filtering, the reverse query returns 2 rows per
topology (the legitimate non-superuser incoming members), not 8.

### 3.2 Separate superuser inventory

`pg_roles.rolsuper` correctly identifies `cloud_admin` (and `postgres` if
present) as superusers. `strikenova_staging_owner`, `strikenova_staging_migrator`,
`strikenova_staging_app` and `strikenova_staging_ddl_owner` all have
`rolsuper = false`. The local fixture's `postgres` superuser is not represented
as proof that Neon staging has a `postgres` superuser; the live Neon contract
(`cloud_admin`) remains an external provider contract and is explicitly
unverified.

### 3.3 Direct edges

Direct `pg_auth_members` rows, grantors and ADMIN/SET/INHERIT options are
captured in `neg_membership_topo*.json` under `direct_edges_baseline`. These
are evaluated against the exact ADR-017/018 accepted topology.

### 3.4 Negative controls (all detected)

| Control | Topology A | Topology B |
|---|---|---|
| Unexpected direct non-superuser membership into provisioning | Detected | Detected |
| Unexpected direct non-superuser membership into migrator | Detected | Detected |
| Unexpected direct non-superuser membership into app | Detected | Detected |
| Unexpected transitive path into protected identity | Detected | Detected |
| Unexpected membership path into Topology B DDL-owner | N/A | Detected |
| Unexpected option combination (SET TRUE where SET FALSE required) | Detected | Detected |

Each control: compliant baseline preserved, one defect injected, unchanged
audit query executed, actual output recorded, documented failure condition
triggered, fixture restored before next case.

## 4. B.4 results

### 4.1 Empty schema ACL

Using supported DDL (`REVOKE ALL ON SCHEMA migration_internal FROM ...`),
the explicit ACL becomes an empty array `[]` (not NULL). The corrected query
uses `LEFT JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner)))`
and preserves the schema row:
- Schema row present: yes (both topologies).
- Schema owner visible: yes (`strikenova_staging_migrator`).
- Raw ACL grantee/privilege fields: NULL (empty expansion, 0 rows).
- Effective checks visible: migrator USAGE/CREATE, provisioner and app USAGE/CREATE
  (migrator true/true; app false/false; provisioner false/false).
- nspacl raw: `[]`.

### 4.2 Empty routine ACL

Same method on `migration_internal.acquire_lease`. The corrected query preserves
the routine row:
- Routine present: yes (both topologies).
- Routine owner visible: `strikenova_staging_migrator`.
- `is_security_definer`: true.
- `routine_settings`: `search_path=pg_catalog` (visible).
- Raw ACL grantee: NULL (empty expansion).
- Effective migrator EXECUTE: true; app: false; provisioner: false.
- proacl raw: `[]`.

### 4.3 Negative control (missing migrator EXECUTE)

A routine owned by `strikenova_staging_app` with no grant to the migrator was
created in `migration_internal`. The corrected routine query kept the routine
visible and reported `migrator_can_execute = false`. The documented failure
condition (expected migrator EXECUTE absent) is triggered. The defect routine
was dropped and the fixture restored.

### 4.4 NULL vs empty ACL

- A NULL `proacl` (produced by creating a function with no explicit grants)
  causes `acldefault('f', owner)` to expand, which includes `PUBLIC EXECUTE`.
  This is distinct from an empty array.
- An empty array `[]` (produced by `REVOKE ALL`) expands to zero rows; the
  routine/schema row is preserved by the `LEFT JOIN`.
- `aclexplode(NULL::aclitem[])` returns 0 rows (verified).
- `aclexplode('{}'::aclitem[])` raises `ACL arrays must be one-dimensional`
  (verified; not used as a fallback).
- The runbook uses `acldefault(...)` for NULL ACLs, never `'{}'::aclitem[]`.

## 5. Positive block execution

All 29 fenced SQL blocks in Appendix B were executed against the disposable
fixtures:

- Topology A: 23 executed, 6 Topology-B-only skipped, 0 errors.
- Topology B: 29 executed, 0 errors.

(Prior evidence counted 28 blocks; the runbook actually contains 29 fenced SQL
blocks — the additional one is the Topology-B-only role-attributes block. This
is a correction of the earlier count, not a new query.)

Results: `pgval/results_final.json`.

## 6. B.5 evidence (preserved)

The earlier B.5 validation (7 executed negative controls per topology) is
preserved and not overwritten:

- Remove table SELECT/INSERT/UPDATE/DELETE default (4 cases).
- Remove sequence USAGE default.
- Remove all expected defaults.
- No matching `pg_default_acl` entries.

All detected. The NULL `defaclacl` row was not producible via supported DDL
(removing all privileges removes the catalog row entirely → 0 rows). That
branch remains reasoned, not directly executed. `pgval/neg_b5.py` re-runs these
controls; results in `pgval/neg_results_topo{A,B}.json`.

The corrected B.2/B.4 execution does not prove B.5; B.5 evidence is preserved
with its limitations stated.

## 7. Reproducibility

Harness path: `pgval/` (committed). Entry point: `pgval/README.md`.

Reproduction commands:

```bash
cd pgval
python3 setup_topo.py && python3 setup_db.py
python3 run_blocks.py            # positive (0 errors)
python3 neg_membership.py A     # and B
python3 neg_empty_acl.py A      # and B
python3 neg_b5.py A             # and B
python3 cleanup.py
```

## 8. Cleanup proof

After `cleanup.py`: no `staging_topo_*` databases and no test roles remain
(`cloud_admin`, `neon_superuser`, `strikenova_staging_*`, `intermediary_role`
all dropped). Verified by querying `pg_database` and `pg_roles`.

## 9. Limitations

- Disposable PostgreSQL 16.16 fixture execution only. Does not prove
  Neon-managed role/grantor/membership semantics or the live staging catalog.
- Fixture roles (`cloud_admin`, `neon_superuser`) approximate but do not
  replicate Neon's managed contracts.
- NULL `defaclacl` row not producible via supported DDL; reasoned case only.
- The live Neon catalog audit (C.2) remains founder-only and unverified.

## 10. Safety statement

No Neon, Render, provider, credential, staging or production operation was
performed. No secrets, connection strings or personal data are stored in the
harness or evidence. PR #191 remains OPEN / Draft / unmerged and was not
modified.
