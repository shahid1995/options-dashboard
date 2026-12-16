# PR #191 — Appendix B PostgreSQL 16.16 validation record

**Evidence date:** 2026-12-16  
**Tested PR head:** `988c12d27f25e8764e48458a6f90905101e0438f`  
**Base:** `e5e151e01b398d750c7b66f577a90d127d82f5ed`  
**Source execution record:** [PR #191 evidence comment #7769562187](https://github.com/shahid1995/options-dashboard/pull/191#issuecomment-7769562187)

## 1. Evidence provenance and status

This file durably records the sanitized PostgreSQL execution report published in the PR comment above. It is a transcription/normalization of that report, **not a new execution by this documentation edit**. The original harness and per-block JSON files were reported under `/tmp/pgtest`; those temporary files are not committed and are not available in this working session.

The PR comment is the primary preserved execution record. This file makes the test scope, matrix, negative controls and limitations discoverable in the repository. Do not represent this summary as raw PostgreSQL logs or as a live Neon audit.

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

**Reproduction requirement:** before relying on this record for final acceptance, a verification agent should recreate the disposable PostgreSQL 16.16 fixtures from the current runbook, run all applicable blocks, and specifically test that missing/NULL expected default ACLs fail B.5. Preserve the new harness and sanitized per-block outputs as reviewable artifacts. Do not use Neon or a persistent database for this reproduction.

## 9. Evidence links

- [PR #191 PostgreSQL evidence comment](https://github.com/shahid1995/options-dashboard/pull/191#issuecomment-7769562187)
- [PR #191](https://github.com/shahid1995/options-dashboard/pull/191)
- [PostgreSQL 16 privilege documentation](https://www.postgresql.org/docs/16/ddl-priv.html)
- [PostgreSQL 16 privilege inquiry functions](https://www.postgresql.org/docs/16/functions-info.html)
