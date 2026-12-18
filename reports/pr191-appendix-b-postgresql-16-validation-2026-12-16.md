# PR #191 — Appendix B PostgreSQL 16.16 validation record

**Evidence date:** 2026-12-16  
**Evidence record first committed at:** `48d2a313c3c3ba62310e690925c7ed95153797dd`  
**Base:** `e5e151e01b398d750c7b66f577a90d127d82f5ed`  
**Original execution record:** [PR #191 evidence comment #7769562187](https://github.com/shahid1995/options-dashboard/pull/191#issuecomment-7769562187)  
**New B.5 run:** Appendix B SQL from runbook head `cfdc1bda5b6f3283fad9f95304f1559de2d362be`; its SQL content was verified byte-identical at final evidence head `48d2a313c3c3ba62310e690925c7ed95153797dd`.

## 1. Evidence provenance and status

This file preserves two separate evidence sets. Sections 1–9 normalize the earlier disposable PostgreSQL report published in PR comment #7769562187, which tested the then-current runbook head `988c12d27f25e8764e48458a6f90905101e0438f`. Section 10 records a new disposable PostgreSQL 16.16 execution of the corrected Appendix B SQL. That B.5 validation was run from the runbook content at head `cfdc1bda5b6f3283fad9f95304f1559de2d362be`; the final evidence-record commit `48d2a313c3c3ba62310e690925c7ed95153797dd` did not change the runbook, and the Appendix B SQL was confirmed byte-identical.

The new harness and per-block JSON files were kept in the agent's working tree under `pgval/` and are **not committed**. The earlier `/tmp/pgtest` artifacts are also not committed. This file is a sanitized evidence summary, not raw PostgreSQL logs and not a live Neon audit. It does not make the run independently reproducible from the repository alone.

## 2. Server and environment proof

- `SELECT version()` reported: `PostgreSQL 16.16 (Ubuntu 16.16-1.pgdg24.04+1) on x86_64-pc-linux-gnu, compiled by gcc 13.3.0, 64-bit`.
- `SHOW server_version_num` reported: `160016`.
- Disposable local server: `127.0.0.1:54321`, Unix socket `/tmp/pgsock`.
- Disposable databases: `staging_topo_a` and `staging_topo_b`.
- The report states the server/data directory was workspace-local and ephemeral. Neon, staging and production were not accessed.
- Fixture roles included the staging owner, migrator, app, a NOLOGIN DDL-owner for Topology B, and fixture membership roles `cloud_admin` / `neon_superuser`.

## 3. Appendix B block execution inventory

| Block | Appendix section | Topology A | Topology B |
|---:|---|---|---|
| B.1 | B.1 Role attributes | Executed | Executed |
| B.2 | B.1 Role attributes | Not applicable — Topology B only | Executed |
| B.3 | B.2 Membership/inheritance | Executed | Executed |
| B.4 | B.2 Membership/inheritance | Executed | Executed |
| B.5 | B.2 Membership/inheritance | Executed | Executed |
| B.6 | B.2 Membership/inheritance | Executed | Executed |
| B.7 | B.2 Membership/inheritance | Executed | Executed |
| B.8 | B.2 Membership/inheritance | Not applicable — Topology B only | Executed |
| B.9 | B.3 Object ownership | Executed | Executed |
| B.10 | B.3 Object ownership | Executed | Executed |
| B.11 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.12 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.13 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.14 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.15 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.16 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.17 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.18 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.19 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.20 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.21 | B.4 Table/view/column/sequence privileges | Not applicable — Topology B only | Executed |
| B.22 | B.4 Table/view/column/sequence privileges | Not applicable — Topology B only | Executed |
| B.23 | B.4 Table/view/column/sequence privileges | Executed | Executed |
| B.24 | B.4 Table/view/column/sequence privileges | Not applicable — Topology B only | Executed |
| B.25 | B.4 Table/view/column/sequence privileges | Not applicable — Topology B only | Executed |
| B.26 | B.5 Default privileges | Executed | Executed |
| B.27 | B.6 Effective privileges | Executed | Executed |
| B.28 | B.6 Effective privileges | Executed | Executed |

**Totals reported:** Topology A — 22 executed, 6 Topology-B-only blocks skipped as not applicable; Topology B — 28 executed; zero SQL execution errors reported.

Topology-B-only skips on A: B.2, B.8, B.21, B.22, B.24 and B.25. The report states these require the exact `STRIKENOVA_OWNER_ROLE` value and are meaningful only for Topology B.

## 4. Positive result summary

The execution report records these representative compliant results:

- B.17: the migrator has USAGE and CREATE on `migration_internal`; provisioning owner, runtime app and PUBLIC have neither; runtime app cannot CREATE on `public`.
- B.23: `acquire_lease` is owned by the migrator, is SECURITY DEFINER, has `search_path=pg_catalog`, and grants effective EXECUTE only to the migrator.
- B.26: the fixture output was reported as containing no default-ACL grants beyond the then-documented ADR-018 set. This block's NULL/missing-default interpretation is corrected in the current runbook: the four expected table DML defaults and the expected sequence USAGE default must each be explicitly present; NULL or absent expected defaults fail.
- B.18/B.19: PUBLIC has CONNECT and TEMPORARY only and no CREATE; database owner is the staging provisioning identity.

These are fixture results, not proof of the live Neon role contract.

## 5. Negative controls

The PR comment records two newly reproduced, transactional negative controls on the disposable PostgreSQL 16.16 environment. The report says each mutation was rolled back and the fixture restored.

1. **Unauthorized schema CREATE:** grant CREATE on schema `public` to `strikenova_staging_app`; B.22 returned `app_can_create = true`. The audit detected the violation.
2. **Lease routine without SECURITY DEFINER:** create `migration_internal.neg_no_secdef()` without SECURITY DEFINER; B.23 returned `is_security_definer = false`. The audit detected the violation.

These controls show detection for those two specific conditions only. They do not establish that every privilege violation or Neon-specific rule has been tested.

## 6. ACL handling

The execution report records:

- `aclexplode(NULL::aclitem[])` returns zero rows.
- `aclexplode('{}'::aclitem[])` errors with `ACL arrays must be one-dimensional`.
- The runbook uses `acldefault(...)` where PostgreSQL's built-in object defaults must be expanded and does not use the invalid zero-dimensional empty ACL-array fallback.

**Default-privilege contract:** a zero-row result or NULL `defaclacl` does not prove the ADR-018 defaults exist. For the expected creator role in schema `public`, the runtime app must explicitly receive SELECT/INSERT/UPDATE/DELETE on future tables and USAGE on future sequences, with no grant option. Any missing expected privilege is a failure. See B.5 in the current runbook.

## 7. What this validation establishes — and does not establish

It establishes that the reported SQL blocks were executed against a disposable PostgreSQL 16.16 fixture for the two documented topology shapes, with the execution counts above, and that the two named negative controls were detected.

It does **not** establish:

- that the SQL has been executed against Neon;
- that Neon-managed `cloud_admin` / `neon_superuser` behavior, grants or role-membership semantics match the fixture;
- that the live staging project, branch, endpoint, roles, memberships, ACLs, ownership or default privileges match either fixture;
- that every possible privilege defect is detected;
- that the original temporary harness can be rerun from this repository.

Live Neon catalog evidence remains a separate founder-authorized read-only gate. Do not connect to Neon or run this audit against staging or production as part of this evidence record.

## 8. Original temporary artifacts (not committed)

The original report identified these temporary paths:

- `/tmp/pgtest/blocks.json` — 28 extracted Appendix B blocks with source line references.
- `/tmp/pgtest/results.json` — per-block positive-run status, columns and rows or error.
- `/tmp/pgtest/run_blocks.py`, `setup_topo.py`, `setup_db.py` — harness scripts.
- Workspace-local PostgreSQL data directory: `.local-pg/data`.

Those files were not committed. The original result JSON reportedly contains the positive run; the negative controls above were reproduced separately and recorded in the PR comment.

**Reproduction requirement:** before relying on this record for final acceptance, a verification agent should recreate the disposable PostgreSQL 16.16 fixtures from the current runbook, run all applicable blocks, and test that missing expected default ACLs fail B.5: remove each expected grant, remove all expected defaults, and test the no-matching-`pg_default_acl`-row case. A catalog row whose `defaclacl` value is NULL cannot be produced by supported DDL and is therefore not an executable acceptance test; it remains an explicitly reasoned-only branch, not an executed pass. Preserve the new harness and sanitized per-block outputs as reviewable artifacts. Do not use Neon or a persistent database for this reproduction.

## 9. Evidence links

- [PR #191 PostgreSQL evidence comment](https://github.com/shahid1995/options-dashboard/pull/191#issuecomment-7769562187)
- [PR #191](https://github.com/shahid1995/options-dashboard/pull/191)
- [PostgreSQL 16 privilege documentation](https://www.postgresql.org/docs/16/ddl-priv.html)
- [PostgreSQL 16 privilege inquiry functions](https://www.postgresql.org/docs/16/functions-info.html)

---

## 10. Newly executed validation (this mission)

**Evidence date:** 2026-12-16  
**Tested PR head:** `cfdc1bda5b6f3283fad9f95304f1559de2d362be`  
**Base:** `e5e151e01b398d750c7b66f577a90d127d82f5ed`  
**Server:** PostgreSQL 16.16 (Ubuntu 16.16-1.pgdg24.04+1), `server_version_num = 160016`  
**Socket:** `/tmp/pgsock`, port `54321` (disposable local server; data dir `.local-pg/data`)  
**Databases:** `staging_topo_a`, `staging_topo_b` (disposable, recreated for this run)  
**Harness:** `pgval/` in the working tree (untracked; outside committed application code)
**Runbook SQL stability:** Appendix B SQL is byte-identical between the tested head `cfdc1bda5b6f3283fad9f95304f1559de2d362be` and the commit that adds this section; the fixtures were recreated from the current runbook.

This section records a **new, independent execution** performed during this mission. It is distinct from the previously reported evidence in sections 1–9 (which transcribed PR comment #7769562187 for head `988c12d...`). The prior evidence is preserved above and is not overwritten.

### 10.1 Server proof

- `SELECT version()` → `PostgreSQL 16.16 (Ubuntu 16.16-1.pgdg24.04+1) on x86_64-pc-linux-gnu, compiled by gcc (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0, 64-bit`.
- `SHOW server_version_num` → `160016`.
- The server is the bundled disposable PostgreSQL 16.16 on a Unix socket under `/tmp/pgsock`. It is not Neon, not staging, and not production. No remote database was contacted.

### 10.2 Block execution matrix (new run)

All 28 Appendix B blocks were executed against the disposable fixtures created by `pgval/setup_topo.py` + `pgval/setup_db.py` (roles, databases, schemas, objects, memberships, default privileges). Zero SQL execution errors.

| Block | Section | Topology A | Topology B |
|---:|---|---|---|
| B.1 | Role attributes | Executed | Executed |
| B.2 | Role attributes (Topology B only) | Skipped (N/A) | Executed |
| B.3 | Membership/inheritance | Executed | Executed |
| B.4 | Membership/inheritance | Executed | Executed |
| B.5 | Membership/inheritance | Executed | Executed |
| B.6 | Membership/inheritance | Executed | Executed |
| B.7 | Membership/inheritance | Executed | Executed |
| B.8 | Membership/inheritance (Topology B only) | Skipped (N/A) | Executed |
| B.9 | Object ownership | Executed | Executed |
| B.10 | Object ownership | Executed | Executed |
| B.11–B.20 | Table/view/column/sequence privileges | Executed | Executed |
| B.21 | Table/view/column/sequence privileges (Topology B only) | Skipped (N/A) | Executed |
| B.22 | Table/view/column/sequence privileges (Topology B only) | Skipped (N/A) | Executed |
| B.23 | Table/view/column/sequence privileges | Executed | Executed |
| B.24 | Table/view/column/sequence privileges (Topology B only) | Skipped (N/A) | Executed |
| B.25 | Table/view/column/sequence privileges (Topology B only) | Skipped (N/A) | Executed |
| B.26 | Default privileges (B.5) | Executed | Executed |
| B.27 | Effective privileges | Executed | Executed |
| B.28 | Effective privileges | Executed | Executed |

**Totals (new run):** Topology A — 22 executed, 6 Topology-B-only blocks skipped as not applicable; Topology B — 28 executed; 0 errors. Topology-B-only skips on A: B.2, B.8, B.21, B.22, B.24, B.25 (require the exact `STRIKENOVA_OWNER_ROLE` value).

### 10.3 B.5 positive results (new run)

Both fixtures contain exactly the five required explicit grants, attached to the correct creator role in schema `public`, with no grant option, no global default, no PUBLIC grant, no unexpected grantee, and no excess privilege.

Topology A (creator `strikenova_staging_migrator`):

| owner_role | schema | object_type | grantee | privilege | grantable |
|---|---|---|---|---|---|
| strikenova_staging_migrator | public | r | strikenova_staging_app | SELECT | false |
| strikenova_staging_migrator | public | r | strikenova_staging_app | INSERT | false |
| strikenova_staging_migrator | public | r | strikenova_staging_app | UPDATE | false |
| strikenova_staging_migrator | public | r | strikenova_staging_app | DELETE | false |
| strikenova_staging_migrator | public | S | strikenova_staging_app | USAGE | false |

Topology B (creator `strikenova_staging_ddl_owner`):

| owner_role | schema | object_type | grantee | privilege | grantable |
|---|---|---|---|---|---|
| strikenova_staging_ddl_owner | public | r | strikenova_staging_app | SELECT | false |
| strikenova_staging_ddl_owner | public | r | strikenova_staging_app | INSERT | false |
| strikenova_staging_ddl_owner | public | r | strikenova_staging_app | UPDATE | false |
| strikenova_staging_ddl_owner | public | r | strikenova_staging_app | DELETE | false |
| strikenova_staging_ddl_owner | public | S | strikenova_staging_app | USAGE | false |

Result: **fixture PASS** for both topologies (disposable PostgreSQL 16.16 only; not live Neon).

### 10.4 B.5 negative-control results (new run)

Starting from a compliant fixture, each of the seven executed violations below was introduced separately, the unchanged B.5 query was run, and the fixture was restored before the next case. In every executed case the missing required grant is identifiable from the output and the documented Fail criterion is triggered. The NULL `defaclacl` branch is a reasoned (not executed) case: supported DDL did not produce a NULL row; see the note below.

Topology A (creator `strikenova_staging_migrator`):

| Case | B.5 rows | Missing required grant(s) | Fail triggered |
|---|---:|---|---|
| Remove table SELECT default | 4 | SELECT | Yes |
| Remove table INSERT default | 4 | INSERT | Yes |
| Remove table UPDATE default | 4 | UPDATE | Yes |
| Remove table DELETE default | 4 | DELETE | Yes |
| Remove sequence USAGE default | 4 | USAGE | Yes |
| Remove all expected defaults | 0 | SELECT, INSERT, UPDATE, DELETE, USAGE | Yes |
| No matching `pg_default_acl` entries | 0 | all five | Yes |

Topology B (creator `strikenova_staging_ddl_owner`): identical results — each single removal leaves 4 rows with the corresponding grant missing; full removal and no-entry fixtures produce 0 rows.

NULL `defaclacl` note: supported DDL (`ALTER DEFAULT PRIVILEGES ... GRANT/REVOKE`) did not produce a NULL `defaclacl` row in either topology. Revoking all privileges for an object type removes the `pg_default_acl` row entirely (0 rows), which the B.5 query reports as zero rows → Fail. No system-catalog mutation was performed to manufacture a NULL. The B.5 query uses `LEFT JOIN LATERAL aclexplode(d.defaclacl)`, so a hypothetical NULL row would be retained with NULL grantee/privilege columns and could not satisfy any of the five required grants → Fail. `aclexplode(NULL::aclitem[])` was verified to return 0 rows; `aclexplode('{}'::aclitem[])` raises `ACL arrays must be one-dimensional`.

### 10.5 Regression controls (new run)

- Unauthorized CREATE on `public` granted to the runtime app: `has_schema_privilege(app, public, CREATE)` → `true` (detected); restored to `false`.
- Lease routine created without `SECURITY DEFINER`: `prosecdef` → `false` (detected); routine dropped.
- `aclexplode(NULL::aclitem[])` → 0 rows; `aclexplode('{}'::aclitem[])` → error `ACL arrays must be one-dimensional`.
- **Membership evidence qualification:** B.1–B.3 blocks executed with zero SQL errors, but the earlier interpretation of the reverse `pg_has_role(..., 'MEMBER')` output is withdrawn. PostgreSQL 16 treats a superuser in the member argument as a member of every role for this function, even without a `pg_auth_members` grant. Therefore the appearance of `cloud_admin` and `postgres` in the earlier reverse-query output is not evidence of actual membership edges. The retained evidence summary does not contain the complete direct-edge rows/options or the fixture's `rolsuper` values needed to distinguish every returned row. This run therefore does **not** establish a PASS for the reverse incoming-membership contract or prove the absence of an unexpected non-superuser path. The earlier claim that no unexpected effective admin path remained in the fixture is withdrawn pending a corrected fixture run.

### 10.6 Limitations (new run)

- This is disposable PostgreSQL 16.16 fixture execution, not live Neon validation. It does not prove Neon-managed role/grantor/membership semantics or the live staging catalog.
- The fixture roles (`cloud_admin`, `neon_superuser`) approximate but do not replicate Neon's managed contracts.
- No NULL `defaclacl` row was producible via supported DDL; that specific branch of the Fail criterion is reasoned from query structure plus the verified `aclexplode(NULL)` behavior, not from a live NULL row.
- The original `/tmp/pgtest` harness is not committed; the new harness lives in `pgval/` (untracked) and is reproducible via `setup_topo.py` + `setup_db.py` + `run_blocks.py` + `negtest.py`.

### 10.7 Post-review correction status (after the recorded execution)

A subsequent CodeRabbit review identified two SQL-audit defects and one stale
status statement in the runbook. The runbook was corrected at commit
`4add896098613357ed8ec9f12b25a617216ad1a7`:

- B.2 now separates the superuser inventory from membership edges and excludes
  `rolsuper = true` roles from the reverse `pg_has_role(..., 'MEMBER')`
  membership result. PostgreSQL 16 treats a superuser as a member of every
  role for that function even without a membership grant.
- B.4 now uses `LEFT JOIN LATERAL aclexplode(...)` for the migration-control
  schema and routine checks where the parent schema/routine must remain visible
  even when its explicit ACL array is empty.
- The Appendix B introduction now correctly states that seven B.5 negative
  controls per topology were executed, including both missing-default cases;
  only the NULL `defaclacl` row remains reasoned rather than directly executed.

These corrections were made **after** the disposable execution recorded in
sections 10.1–10.6. At that time the revised B.2 and B.4 queries had not yet
been executed; the prior B.1–B.3 execution count was not evidence that the
corrected membership semantics passed. The B.5 seven-case execution remains
applicable to the B.5 SQL because that SQL was not changed by this correction.
The corrected B.2/B.4 validation is now delivered separately in Issue #193 /
PR #194; its disposable fixture results and limitations do not change the
historical provenance above and do not prove live Neon state. Neon and live
staging remain untouched.

- The B.2 reverse incoming-membership interpretation is withdrawn because PostgreSQL 16's `pg_has_role(..., 'MEMBER')` includes superuser semantics; the execution evidence does not preserve the complete direct membership rows/options or `rolsuper` values needed to independently assert that check passed.
- The corrected B.2 non-superuser incoming query, separate superuser inventory, and B.4 empty-ACL-preserving LEFT JOINs were added to the runbook after this execution. They were **not executed** in the original run documented above. A later independent run from committed artifacts is recorded in the separate Issue #193 / PR #194 deliverable (`reports/pr193-appendix-b-validation-2026-12-16.md`, `pgval/`); it used isolated disposable PostgreSQL 16.16 fixtures, records the local grantor limitation (`postgres`, not Neon's `cloud_admin`), and does not prove live Neon or staging catalog state. The seven B.5 negative controls remain evidence for the B.5 SQL tested at the recorded runbook head; no B.5 query change was made in the later review corrections.
