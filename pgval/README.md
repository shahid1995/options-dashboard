# pgval — Issue #193 PostgreSQL 16.16 Appendix B validation harness

Reproducible, committed harness for independently validating the corrected
PostgreSQL 16.16 Appendix B B.2 (membership) and B.4 (empty-ACL) audit
queries in PR #191.

## Prerequisites

- PostgreSQL 16.16 server reachable via Unix socket `/tmp/pgsock` port `54321`
  (or override with `PGHOST`/`PGPORT`/`PGUSER`/`PGDATABASE` env vars).
- Python 3 with `psycopg` (3.x) installed.
- The runbook at `../reports/staging-credential-rotation-runbook-2026-12-15.md`
  (PR #191 head `1c8b8a0259a578abbbc8e04779f001aadc521c21`).

No Neon, Render, staging, production or provider access is used. All
credentials are synthetic local roles.

## Reproduction (from repo root)

```bash
cd pgval
# 1. Version proof
python3 -c "import sys; sys.path.insert(0,'.'); from common import server_version; print(server_version())"

# 2. Provision disposable fixtures
python3 setup_topo.py
python3 setup_db.py

# 3. Run all 29 Appendix B blocks (positive)
python3 run_blocks.py
# -> results_run1.json (0 errors expected: A 23 ok + 6 skip; B 29 ok)

# 4. B.2 membership negative controls
python3 neg_membership.py A
python3 neg_membership.py B

# 5. B.4 empty-ACL controls
python3 neg_empty_acl.py A
python3 neg_empty_acl.py B

# 6. B.5 negative controls (preserved historical evidence)
python3 neg_b5.py A
python3 neg_b5.py B

# 7. Cleanup
python3 cleanup.py
```

## Outputs

- `blocks_current.json` — 29 extracted Appendix B SQL blocks with source line refs.
- `results_final.json` — per-block positive execution results.
- `neg_membership_topo{A,B}.json` — B.2 superuser/membership evidence + negative controls.
- `neg_empty_acl_topo{A,B}.json` — B.4 empty-ACL evidence + negative controls.
- `neg_results_topo{A,B}.json` — B.5 negative controls (preserved).

## Notes

- `cloud_admin` is a SUPERUSER in the fixture to reproduce PostgreSQL 16
  superuser implicit-membership semantics. It is filtered out by the corrected
  reverse incoming-membership query (`NOT r.rolsuper`).
- No system catalogs are mutated. Empty ACLs are produced via supported DDL
  (`REVOKE ... FROM ...`), which yields an empty array `[]`, not NULL.
- Cleanup drops all test databases and roles. Verify with `cleanup.py`.
