# pgval — Issue #193 PostgreSQL 16.16 Appendix B validation harness

Reproducible, committed harness for independently validating the corrected
PostgreSQL 16.16 Appendix B B.2 (membership) and B.4 (empty-ACL) audit
queries in PR #191.

## Prerequisites

- PostgreSQL 16.16 server (`server_version_num = 160016`). The harness does
  not install or start a server.
- The server must listen on a Unix socket in a private per-user directory,
  for example `$HOME/.cache/pgval/run`, port `54321`. Create that
  directory with mode `0700` before starting the server. Override the
  connection settings with `PGHOST`, `PGPORT`, and `PGUSER`. The default
  socket directory is `$HOME/.cache/pgval/run`. Destructive setup and cleanup
  verify on the same connection that the server's `data_directory` is
  `$HOME/.cache/pgval/data` (and server version 16.16) and refuse otherwise.
- Python 3 with `psycopg` (3.x) installed.
- The runbook at `../reports/staging-credential-rotation-runbook-2026-12-15.md`
  (PR #191 head `314c87a6f7e004df433a24e58044bd96e00c3e63`).

Example local server setup (synthetic role names only; the bootstrap superuser
is `postgres` and the server listens only on the local socket):

```bash
SOCKDIR="$HOME/.cache/pgval/run"
install -d -m 700 "$SOCKDIR"
initdb -D "$HOME/.cache/pgval/data" -U postgres --auth=trust --encoding=UTF8 --locale=C
pg_ctl -D "$HOME/.cache/pgval/data" -l "$HOME/.cache/pgval/server.log" \
  -o "-k $SOCKDIR -p 54321 -h ''" start
```

No Neon, Render, staging, production or provider access is used. All
credentials are synthetic local roles. All scripts resolve their paths
relative to `pgval/`, so they work from any current working directory.

## Reproduction

Run each topology separately because PostgreSQL roles are cluster-global and
the two topologies have different role graphs:

```bash
cd <repository root>

# Version proof (must report server_version_num 160016)
python3 -c "import sys; sys.path.insert(0,'pgval'); from common import server_version; print(server_version())"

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

Expected results:

- `run_blocks.py`: Topology A `23 ok, 0 errors, 6 skipped, 29 total`;
  Topology B `29 ok, 0 errors, 0 skipped, 29 total`.
- `neg_membership.py`: every negative control is `detected: true`.
- `neg_empty_acl.py`: empty-ACL rows stay visible with NULL ACL fields, and
  missing migrator privileges are detected.
- `neg_b5.py`: all seven executed negative controls trigger; the NULL
  `defaclacl` row remains reasoned and is not claimed as executed.
- `cleanup.py`: exits 0 only when no fixture databases or roles remain.

The driver connects with `autocommit=True`, so a SQL-block error on an open
connection does not abort later blocks. A connection error or server-version
mismatch stops before the block loop. Any fatal, connection, or SQL-block
error is written to the result JSON and the process exits nonzero. Block
result rows are sorted lexicographically for stable output.

## Outputs

- `blocks_current.json` — 29 extracted Appendix B SQL blocks with source line refs.
- `results_topoA.json`, `results_topoB.json` — per-topology positive block results.
- `neg_membership_topoA.json`, `neg_membership_topoB.json` — B.2 superuser/membership evidence + negative controls.
- `neg_empty_acl_topoA.json`, `neg_empty_acl_topoB.json` — B.4 empty-ACL evidence + negative controls.
- `neg_results_topoA.json`, `neg_results_topoB.json` — B.5 negative controls (preserved).

## Notes

- Each topology fixture is isolated: `setup_topo.py A` creates only the
  Topology A role graph and database; `setup_topo.py B` drops it and creates
  only the Topology B graph and database. No Topology B membership leaks into
  Topology A results.
- `cloud_admin` is a SUPERUSER in the fixture to reproduce PostgreSQL 16
  superuser implicit-membership semantics. It is filtered out by the corrected
  reverse incoming-membership query (`NOT r.rolsuper`).
- In PostgreSQL 16 a superuser-issued `GRANT` without `GRANTED BY` records the
  bootstrap superuser (`postgres`) as grantor. This fixture therefore records
  `postgres` as grantor, not Neon's documented `cloud_admin`; grantor identity
  is not proven for Neon and remains a live-provider check.
- No system catalogs are mutated. Empty ACLs are produced via supported DDL
  (`REVOKE ... FROM ...`), which yields an empty array `[]`, not NULL.
- `setup_topo.py <T>` must run first; `setup_db.py --no-defaults` does not
  recreate the database. It creates the fixture with defaults never granted,
  the distinct precondition for the `no_matching_entries` B.5 control,
  separate from `remove_all_defaults`.
