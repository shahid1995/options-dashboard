# ADR-017/018 implementation runbook — migration lease, identities and operator CLI

**Status:** implemented on `issue-145-fix` (PR #146, Draft), verified against a
disposable **PostgreSQL 16.16** instance and the SQLite suite.
**Design of record:** `docs/ADR-017-018-POSTGRES-LEASE-DESIGN.md` (PR #149,
commit `ae2226e`). This runbook describes the code as implemented, not the
retired renewal-thread design.

## 1. What changed

| Area | Before | Now |
| --- | --- | --- |
| Serialization | `app/_migration_lock.py`: expiring lease + background renewal thread, polled TTL | `app/_migration_lease.py`: PostgreSQL row-lock lease with a 256-bit owner token (only its SHA-256 stored), versioned `SECURITY DEFINER` functions, deployment barrier |
| Migration entry point | `alembic upgrade head` (guarded only by convention) | `python -m app.migrate upgrade head`; bare Alembic on PostgreSQL fails closed in `alembic/env.py` |
| Connection | Alembic opened its own connection | The lease and the Alembic DDL share **one physical connection and one transaction** |
| Identity | one URL, implicitly the runtime role | `STRIKENOVA_MIGRATION_DATABASE_URL` required on PostgreSQL and must differ from `DATABASE_URL` |
| Startup backfill | per-user commits on the runtime engine | one transaction per user on the migration identity, `enter` first, mandatory refresh before commit |
| Recovery | renewal thread, takeover flags | server-side transaction abort: a dead owner's row lock is released by PostgreSQL |

The renewal thread, `try_acquire`, `wait_for_release`, `_execute_serialized`
and `MIGRATION_LOCK_*` settings are deleted. Old-protocol tests
(`test_migration_rehearsal_postgres.py`, `test_migration_rehearsal_cockroachdb.py`,
`test_issue145_startup_concurrency.py`, `test_issue145_harness_safety.py`) and
the old behavioural workflow are removed; the new evidence is listed in §9.

## 2. Configuration contract

| Setting | Required | Default | Meaning |
| --- | --- | --- | --- |
| `DATABASE_URL` | yes | — | Serving identity (`strikenova_production_app`) |
| `STRIKENOVA_MIGRATION_DATABASE_URL` | **yes on PostgreSQL** | — | Migration identity (`strikenova_prod_migrator`). Startup and every CLI command fail closed without it |
| `STRIKENOVA_OWNER_ROLE` | no | **empty** (Topology A) | Topology B only: `NOLOGIN` object owner; the migrator then holds non-inherited `SET`-only membership. Set it to e.g. `strikenova_prod_ddl_owner` to activate Topology B |
| `STRIKENOVA_MIGRATOR_ROLE` | no | `strikenova_prod_migrator` | Migration/backfill login |
| `STRIKENOVA_RUNTIME_ROLE` | no | `strikenova_production_app` | Serving login; must have no migration access |
| `MIGRATION_LEASE_TTL_SECONDS` | no | `300` | Bound on recovery of an abandoned lease row (measured, §7) |
| `MIGRATION_LEASE_WAIT_SECONDS` | no | `180` | Monotonic admission budget across retryable SQLSTATEs |
| `MIGRATION_LEASE_LOCK_TIMEOUT_MS` | no | `10000` | Server-side `lock_timeout` per attempt |
| `MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS` | no | `150000` | Per-user backfill statement timeout |
| `STRIKENOVA_MIGRATION_TARGET_ALIASES` | no | empty | Explicit `hostA=hostB` route equivalence for one logical database (e.g. a Neon pooled route and its direct route). Empty means different hosts are different databases. A declaration cannot make two different Neon compute endpoints one target (§2.3) |

Validation is enforced at the settings boundary (positive, bounded integers;
statement timeout strictly below the TTL). Identities are compared after URL
normalization, so `postgres://`, `postgresql://` and `+psycopg` spellings of the
same endpoint are detected as equal and refused (`45004`).

### 2.1 Which topology is active

There is exactly one switch, and the default is Topology A:

| `STRIKENOVA_OWNER_ROLE` | Active topology | Who creates/owns application objects | Default privileges bound to |
| --- | --- | --- | --- |
| empty (default) | **Topology A** | the migration identity | `FOR ROLE <migrator> IN SCHEMA public` |
| set to a role name | **Topology B** | that `NOLOGIN` owner role, reached only through the `SET ROLE` window | `FOR ROLE <owner> IN SCHEMA public` |

In both topologies the runtime role receives DML and sequence `USAGE` on new
application objects through **schema-scoped** defaults (`IN SCHEMA public`). A
*global* default privilege would also cover `migration_internal` and is a
verification failure (`45004`). Neither topology grants the runtime role
anything beyond DML.

### 2.2 Where the runtime role is optional, and where it is mandatory

`STRIKENOVA_RUNTIME_ROLE` is **mandatory for a PostgreSQL application or
operator process**, and optional only inside one helper call:

| Boundary | Blank runtime role | Evidence |
| --- | --- | --- |
| `app.db._create_runtime_engine()` (the only PostgreSQL runtime engine, built at import time) | **Refused** with `45004`: `STRIKENOVA_RUNTIME_ROLE and STRIKENOVA_MIGRATOR_ROLE must both be configured on PostgreSQL` | `import app.db` with a PostgreSQL `DATABASE_URL` and a blank role raises; the same import succeeds with the role set |
| Guarded CLI (`python -m app.migrate`, every subcommand) | **Refused**, because `_bootstrap_engine()` imports `app.db`, which constructs the runtime engine | `bootstrap-lease refused (SQLSTATE 45004): STRIKENOVA_RUNTIME_ROLE and STRIKENOVA_MIGRATOR_ROLE must both be configured ...` |
| `bootstrap_lease(..., runtime_role="")` / `verify_installation()` | Accepted: the runtime-specific ACL cross-checks are skipped because no runtime identity is named | Documented in `docs/reviews/issue145-final-remediation/REVIEW_ACCEPTANCE_MIGRATION_IDENTITY_2026-11-22.md` |

The helper-level skip is a property of an explicit empty argument, not a
configuration a serving process can reach: the engine refuses first, so no
unverified identity can ever serve a query or run a migration through the
normal import path. No grant, revoke, role or privilege behaviour changes with
this section.

### 2.2 The two privilege models in detail

**Topology A (default) — the migrator owns, and its ordinary privileges are
revoked.** The migrator creates and owns `positions`, `paper_orders`,
`strategy_leg_exposures` and their sequences. Ownership alone would let the
migration identity write and delete anything it owns, so the guarded migration
applies the ADR §8.3 restrictions **inside the same protected DDL transaction**,
after Alembic and `RESET ROLE`, and before the pre-commit `enter`:

```sql
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.positions              FROM <migrator>;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.paper_orders           FROM <migrator>;
REVOKE UPDATE, DELETE, TRUNCATE          ON public.strategy_leg_exposures FROM <migrator>;
REVOKE ALL                               ON SEQUENCE public.strategy_leg_exposures_id_seq FROM <migrator>;
GRANT  USAGE                             ON SEQUENCE public.strategy_leg_exposures_id_seq TO   <migrator>;
```

PostgreSQL 16 **does** apply these revokes to the object owner's own ACL: after
the chain, `UPDATE public.positions` and `DELETE FROM public.strategy_leg_exposures`
fail `42501` **for the owning migrator**, while `SELECT` everywhere,
`INSERT` on `strategy_leg_exposures`, and sequence `USAGE` remain. The revokes
are re-applied on **every** later `upgrade head` (the code runs them inside the
same transaction as the DDL), so a subsequent migration cannot silently restore
the privileges.

What the revokes cannot remove is ownership itself. The owner always keeps
inherent object-definition powers — it can `ALTER` or `DROP` its own tables and
grant an ordinary privilege back to itself. Those are not ordinary DML
privileges and are deliberately **not** represented as such: the §8.3 revokes
bound accident, while ADR §8.4 and D-2 govern who owns the tables.

**Topology B — ownership is separated and reached only through `SET ROLE`.**
The `NOLOGIN` owner creates the objects inside the explicit window; the migrator
holds no inherited rights at all. Its privileges come from four explicit
grants and the effective matrix is identical to Topology A:

```sql
GRANT SELECT         ON public.positions              TO <migrator>;
GRANT SELECT         ON public.paper_orders           TO <migrator>;
GRANT SELECT, INSERT ON public.strategy_leg_exposures TO <migrator>;
GRANT USAGE          ON SEQUENCE public.strategy_leg_exposures_id_seq TO <migrator>;
```

The backfill never elevates: `RESET ROLE` happens before the post-migration
callback. The elevation exists only so Alembic's DDL can `ALTER` owner-owned
objects, and it is verified (`current_user`) at both ends.

### 2.3 How the two URLs are proven to target one logical database

The validator no longer stops at "the identities are different". ADR-018 §8.1
requires two *distinct, named* logins for *one* logical database, so
`assert_guarded_migration_configuration` checks five independent properties of
the parsed URLs and refuses (`45004`) anything it cannot prove:

1. **Dialect** — both `DATABASE_URL` and `STRIKENOVA_MIGRATION_DATABASE_URL`
   must be PostgreSQL. SQLite is not an alternative migration target, and
   CockroachDB is retired; either is refused rather than silently migrated.
   A PostgreSQL migration URL with a non-PostgreSQL runtime URL is refused too
   (it would have no proven target).
2. **Distinct login** — the usernames must differ. The same login with a
   different password is *not* identity separation and is refused.
3. **Same database name** — a different `database` component is refused.
4. **Same endpoint** — `host:port` must be identical after normalization
   (lower-cased host, trailing dot stripped, default port 5432). A different
   host is refused unless it is *declared* equivalent in
   `STRIKENOVA_MIGRATION_TARGET_ALIASES`. On a native Neon host both URLs must
   also name the same **compute endpoint**, which no declaration can override
   (below).
5. **The configured identities** — the migration URL login must be exactly
   `STRIKENOVA_MIGRATOR_ROLE` (a blank role name is refused), and the runtime
   URL login must be exactly `STRIKENOVA_RUNTIME_ROLE` when that is configured.
   "Different from the runtime login" is a weaker contract: an unrelated login,
   a shared admin login or a superuser that merely differs from the runtime
   role would satisfy separation while executing migrations as the wrong
   principal.

The parser also refuses two connection forms that would make a URL's text
diverge from the target it really reaches:

* any query parameter libpq merges into the connect arguments after the
  authority/path — `host`, `hostaddr`, `port`, `dbname`, `database`, `user`,
  `password`, `service`, `servicefile`, `passfile` — because `?user=` or
  `?dbname=` can authenticate as, or connect to, something other than the URL
  appears to name. Unrelated options (`sslmode`, `application_name`, …) are
  preserved;
* a comma-separated host list, because it is a libpq failover list and a later
  host may serve a cluster this check never proved.

Every URL that is blank, malformed, partial (no host, no database, no login)
or unparseable fails closed here, before an engine, a connection, a lease or
any DDL exists. Error text names only the setting and the failing attribute
(role, database name, ports); the URL and its password are never embedded.

On SQLite, a separate `STRIKENOVA_MIGRATION_DATABASE_URL` naming a *different*
file is refused (`45004`). The SQLite path hands Alembic the runtime engine, so
the only supported local arrangement is one database (single identity): the
configured migration target must resolve to the runtime SQLite file. A
migration must never silently apply to one file while the configured target is
another.

### 2.4 The live connection, not only the URL, must be the migrator

The URL contract proves what the configuration *asks for*. Three further
checks prove what the server *actually authenticated*:

* `_install_migration_identity_guard` registers a SQLAlchemy `connect`
  listener on the migration engine before its first connection. Every DBAPI
  connection therefore reads `session_user`, `current_user` and the session
  login's role attributes, and refuses (`45004`) while the connection is still
  being created when the login is not the configured migrator, when
  `current_user` differs, when the role is not a `LOGIN`, or when it carries
  `SUPERUSER`, `CREATEROLE`, `CREATEDB`, `BYPASSRLS` or `REPLICATION`.
  `lease.acquire()`, the DDL transaction, every backfill transaction and every
  pooled reconnect are covered, not one sampled connection.
* `_assert_migration_session_identity` runs before the §8.3 verification in
the DDL transaction (i.e. after `RESET ROLE`) and again before the startup
  backfill's first write. `session_user` cannot be changed by `SET ROLE` or an
  inherited membership, so a login that can *assume* the migrator is still
  refused.
* `bootstrap-lease` and `--close-barrier` extend `_assert_migrator_identity` to
  require both `session_user` and `current_user` to be the migrator.

Topology B's approved exception is preserved: inside the DDL window
`current_user` is the NOLOGIN owner, but `session_user` remains the migrator and
`_reset_owner_role` proves the window closed before verification and before the
backfill.

The runtime side is verified the same way. The runtime engine registers a
`connect` listener that reads `session_user`/`current_user` on **every** new
DBAPI connection, requires both to be `STRIKENOVA_RUNTIME_ROLE`, requires that
role to differ from the migrator, and refuses elevated attributes. The §8.3
runtime checks are then evaluated against that verified `session_user`, never
against the username declared in `DATABASE_URL`. This is what catches a URL
whose `?user=` parameter authenticates as the migrator while its authority
username still looks like the application.

The target proof is no longer one-time. After the first fully proven migration
connection, `_install_migration_identity_guard` records the restart-stable
cluster/database identity and every later migration connection re-reads and
must match it before it may execute a statement. A reconnect or failover whose
newly observed identity tuple differs from the proven one, whose identifier is
unreadable, or whose endpoint is outside the configured host-equivalence policy
is refused (`45004`) before the lease, DDL or backfill can use it, while a
reconnection after a restart of the *same* server is accepted. This is not a
universal guarantee that every copied or forked target can be distinguished
(see "What the server-side proof does and does not establish" below and
§10).

**Supported endpoint topology.** One PostgreSQL cluster, one database, two
logins. A second route to that same endpoint (the Neon pooled host
`ep-x-pooler.<region>.aws.neon.tech` versus the direct host
`ep-x.<region>.aws.neon.tech`) is accepted only when the pair is declared
explicitly, e.g.

```
STRIKENOVA_MIGRATION_TARGET_ALIASES=ep-x-pooler.eu.aws.neon.tech=ep-x.eu.aws.neon.tech
```

Declarations are validated, not trusted: both names must be literal hosts,
distinct, and the ports must match. A declaration alone is not proof, so after
the static check `_verify_logical_target` opens both URLs and compares what the
server reports, and refuses (`45004`) when they differ.

**Native Neon compute endpoints are checked statically.** Neon documents the
native hostname as `<endpoint-id>[-pooler].<region>.<cloud>.neon.tech`: the
first label is the *compute endpoint* identifier, a different compute or branch
has a different host, and the pooled and direct routes for one compute differ
only by the documented `-pooler` suffix. `_parse_migration_target` reads that
identifier (after the ordinary lower-case and trailing-dot normalization) and
`_assert_same_neon_compute_endpoint` refuses (`45004`) when the two URLs name
different compute endpoints, or when one is a native Neon host and the other is
not. The comparison is static: it happens in
`assert_guarded_migration_configuration`, before an engine, a connection, a
lease or any DDL exists. Every other documented way of naming the compute (the
query option, the database component and the password prefix) is decided in the
same static pass, described below.

The endpoint identifier is a **compute endpoint**, not a branch identifier and
not a project identifier, and it is not provider-verified: no Neon API is
queried, so it proves only what the documented hostnames say. It is also *not*
overridable by the alias policy — a declaration asserts that two hostnames are
two routes to one endpoint, so a declaration that would join two different
endpoint identifiers is refused rather than honoured. The documented
direct/pooled pair for one endpoint is still accepted only when declared,
exactly like any other different host. A host under `neon.tech` that does not
match the documented grammar is refused instead of being handed to the generic
alias policy, because an unreadable Neon identity is the case an alias could
otherwise paper over; hosts outside `neon.tech` keep the previous generic
policy unchanged.

Neon documents three ways to name a compute, and all three are decided
statically, before an engine, a connection, a lease or any DDL exists:

* **Query option** — `?options=endpoint=<id>` (deprecated former name
  `project=<id>`). The parser reads the `options` value: a value that disagrees
  with the hostname's endpoint, a malformed value, two conflicting values, or
  such an option on a non-Neon host is refused (`45004`). Ordinary runtime
  parameters carried in the same `options` string (`-c name=value`) cannot
  change the endpoint and are ignored. A URL that repeats the `options`
  parameter is refused (`45004`): SQLAlchemy represents the repetition as a
  tuple and the pinned psycopg renders that tuple into one Python-repr string
  (`options='(...)'`) instead of rejecting it, so no repeated value is a
  readable options command. Each repeated value is still read first, so a
  hidden, conflicting or malformed endpoint option is refused rather than
  silently accepted.
* **Database component** — `dbname=neondb options=endpoint=<id>`. libpq expands
  a `dbname` value into connection parameters only when it contains `=` or
  begins with a URI scheme, so exactly those values are parsed with libpq's own
  parser (`psycopg.conninfo.conninfo_to_dict`), never a substring guess.
  Ordinary database names — including dotted, dashed and underscored ones —
  are not parsed at all. A value that expands into `host`, `hostaddr`, `port`,
  `user`, `password`, `service`, `servicefile` or `passfile` is refused, as is
  an endpoint option that disagrees with the hostname, an ambiguous pair of
  endpoint options, or a value libpq cannot parse.
  With the pinned psycopg 3 the value is in fact passed through verbatim:
  psycopg builds one conninfo string (`make_conninfo`) and libpq's
  `expand_dbname` step is never used, so the form cannot currently route at
  all. The static check is therefore defence in depth and does not depend on
  that driver behaviour.
* **Password prefix** — `endpoint=<id>;<password>` (or `$`). The prefix is
  interpreted by Neon's proxy, not by libpq or psycopg: psycopg passes the
  password through untouched, so the application cannot see which compute the
  proxy would select. Neon also documents that the form downgrades
  authentication from SCRAM-SHA-256 to password authentication. It is refused
  outright on a native Neon host — even when the prefix names the hostname's
  endpoint — instead of being supported with weaker authentication. Use a plain
  password and select the compute with the hostname.

`sslsni=0` is not a routing input: it only stops libpq sending the SNI
extension, and the connect then still has to name the compute through one of
the options above, each of which must agree with the hostname (with no option
at all, Neon refuses the connection).

**The identity is restart-stable.** It is the tuple

```
(current_database(), pg_database.oid, pg_control_system().system_identifier)
```

All three values live in the data directory rather than in the server process,
so all three survive a PostgreSQL restart, crash recovery and a Neon compute
suspend/wake. `system_identifier` is the 64-bit value generated when a cluster
is initialized: it is identical for every connection to one cluster (primaries
and replicas), and a cluster initialized independently gets its own value.
It is not by itself a proof of a *different* cluster, because a physical copy
or copy-on-write fork of a data directory preserves it, so a copied target can
present the same identifier. It is readable without superuser on stock
PostgreSQL 16 because the function is created with the default function ACL,
which grants `EXECUTE` to `PUBLIC` (`=X/<owner>`), so both the runtime and the
migration LOGIN read it directly.

`pg_postmaster_start_time()` is deliberately **not** part of the identity. It
changes on every restart without changing the target, so using it as identity
can only reject a legitimate reconnection after a restart or a compute
suspend/wake. It is still read (canonical epoch microseconds, timezone-free)
as a diagnostic: a restart observed between the two preflight connections is
logged and does not change the verdict. `tests/test_issue145_pg_restart.py`
proves this against a real server process restart on an unchanged data
directory.

**What the server-side proof does and does not establish.** What it proves is
*equality of an observed signature*: two connections (and every later
reconnection) report the same `current_database()`, `pg_database.oid` and
`pg_control_system().system_identifier`, subject to the host policy above.
What it refuses is a connection whose observed signature differs, whose
identifier cannot be read, or whose endpoint is outside the configured
equivalence policy — each before any protected work. What it does **not**
establish is the identity of a provider project or branch: the tuple is not a
Neon branch, project or compute-endpoint identifier. Neon branches are
copy-on-write forks, so a branch shares its parent's `system_identifier` and
database OIDs; the same is true of a physical copy. A route that the operator
permits (the same hostname, or a declared alias) and that presents the same
database name, OID and identifier therefore has an *indistinguishable*
signature, and these checks cannot prove it is the original target.
Endpoint separation consequently rests on the *static* checks above — an
undeclared different host, and any different Neon compute endpoint even with a
declaration, is refused before any connection is opened. The application
queries no provider API, so nothing here proves that a route terminates at the
same project or branch. There is no implicit `-pooler` equivalence (the
documented direct/pooled pair still needs a declaration) and no wildcard.

**When the identifier is unreadable, the check fails closed.** PostgreSQL
documents that a hardened installation may revoke `EXECUTE` on
`pg_control_system()`. Without it the only remaining evidence is restart-unsafe,
so the connection is refused (`45004`) with the exact remedy rather than
accepted on a weaker comparison: grant `EXECUTE` on `pg_control_system()` to
the runtime and migration logins. That is one function privilege which stock
PostgreSQL 16 already grants to `PUBLIC`; no administrative or superuser
privilege is required or introduced. Unexpected database errors (anything other
than `42501`/`42883`) also fail closed.

This connection-time proof runs in `_migration_engine()`, so every caller
(`app.migrate` commands, startup migration, tests) fails before
`lease.acquire()` if the target cannot be established.

## 3. Transaction and connection boundaries

* **Lease + DDL:** one connection, one transaction. `acquire` → `enter` on the
  same `Connection`, then Alembic runs with `attributes["connection"]` and
  `transaction_per_migration=False`; `env.py` refuses any PostgreSQL
  connection that did not arrive through the lease.
* **Ownership:** the lease row lock itself. A live owner cannot be stolen from
  while its transaction is open; a crashed owner is aborted by PostgreSQL.
  The `expires_at` column only tells a *new* process whether it may take over
  an abandoned row.
* **Backfill:** user enumeration is committed first; each user then gets its
  own transaction whose first statement is `enter_lease`, followed by the
  idempotent exposure writes and a mandatory ownership refresh immediately
  before `COMMIT`. Any ownership error rolls back that user only. Backfill
  always runs as the migration identity: in Topology B the `RESET ROLE`
  happens before the post-migration callback, so the backfill is never
  elevated.
* **Barrier:** `close_barrier` takes the protocol row lock, records the owner
  fingerprint it observed, sets `barrier_state='closed'`, and refuses new
  admission with `45004`. An already-admitted owner keeps working.
* **Timeouts:** `lock_timeout` bounds each lock acquisition. `statement_timeout`
  bounds each *statement*, **not** the whole multi-statement transaction; a
  per-user transaction may contain several statements that each fit the
  timeout. The TTL does **not** bound the duration of an active transaction: a
  running user transaction keeps the lease row lock and its own locks past
  `expires_at` while a statement is still executing, or blocked on a lock.
  The mandatory pre-commit `enter` refresh fails once ownership has expired,
  so the transaction cannot *commit* as owner after expiry; PostgreSQL rolls
  it back. Until that transaction actually ends, a new process's
  `lease_acquire` waits for the row lock, so TTL expiry alone does not admit
  it. When a timeout fires, PostgreSQL rolls that user's transaction back, the
  remaining users are not attempted, and the lease is released; users already
  committed stay committed. Supported recovery for a wedged or long-running
  statement is to let it finish, cancel the backend (`pg_cancel_backend`) when
  that is safe, or terminate it (`pg_terminate_backend`) as an operator
  action; the lease then becomes acquirable. There is no background renewal
  thread.
* **Cleanup:** a failure before acquisition (preflight or `acquire`) attempts
  no release because ownership was never taken, but still disposes the
  migration engine. After acquisition, release runs in its own short
  transaction exactly once; a cleanup failure is logged and never hides the
  original exception, and engine disposal still runs in the outer `finally`
  even when `release` itself raises.

## 4. Operator CLI

```
python -m app.migrate upgrade head                  # only supported migration path
python -m app.migrate bootstrap-lease               # verify (default; never writes a version)
python -m app.migrate bootstrap-lease --verify      # explicit verification
python -m app.migrate bootstrap-lease --close-barrier
python -m app.migrate bootstrap-lease --upgrade-protocol 2
python -m app.migrate status                        # read-only snapshot
```

* `--verify` prints `state before` / report / `state after`. On a valid install
  all three show the same `installed_version`; a mismatch is reported and
  refused, never repaired. **It is not a read-only status command:** when the
  barrier is closed, this verification path may reopen admission. Use
  `python -m app.migrate status` to inspect the barrier without changing
  admission. Do not run `--verify` merely to inspect a closed barrier; invoke
  it only when intentionally reopening after quiescence and completion of
  the protected change.
* `--upgrade-protocol N` is the only path that may change `installed_version`,
  and only for the declared authorized transition. A direct
  `UPDATE migration_internal.lease_protocol SET installed_version = …` is not a
  supported upgrade.
* `--close-barrier` records the live owner and blocks admission. Use the
  read-only `status` command while the barrier must remain closed. Reopening
  is a deliberate `--verify` operation, permitted only after the live owner
  has quiesced and the protected change has completed.
* Interrupting any command rolls the open transaction back; `status` and
  `--verify` hold the lease row lock briefly and release it on commit.
* `upgrade head` applies the **schema only**: the Alembic chain and the §8.3
  topology/privilege step, in the one leased transaction. The startup exposure
  backfill is not a CLI step. Application startup runs it through
  `app.db.init_db(post_migration_callback=run_startup_backfill)`, one protected
  transaction per user under the same lease (§3). The split is deliberate:
  `upgrade head` is the bootstrap step of §5.1 and §5.4 and must work on an
  empty database, where the runtime grants the backfill needs do not exist
  yet; the backfill is idempotent and lease-guarded, so a schema-only CLI run
  followed by a normal application start reaches the committed state a startup
  migration produces. An operator who needs the backfill applied runs the
  application (or `python -c 'from app.db import init_db; init_db()'` for a
  one-shot pass) — never a second, unbackfilled migration path.

CLI and startup use the **migration** identity, never the runtime identity.

## 5. Runbooks

### 5.1 Empty database (first bootstrap)

1. Provision roles and their prerequisites (out of band, an admin identity
   that is never used by the application):
   * **Topology B** — create `strikenova_prod_ddl_owner` (`NOLOGIN`),
     `strikenova_prod_migrator` (`LOGIN`) and `strikenova_production_app`
     (`LOGIN`). The DDL owner is a separate role from the Neon provisioning
     identity `strikenova_prod_owner` (see §8.2); never reuse the provisioning
     role as the object owner.
     * The migrator needs `CREATE` on the database (or database ownership) so
       `bootstrap-lease` can create the `migration_internal` schema. On a
       database owned by an administrator:
       `GRANT CREATE ON DATABASE <db> TO strikenova_prod_migrator`.
     * The owner needs `CREATE` and `USAGE` on schema `public` so the guarded
       DDL can create application objects there:
       `GRANT CREATE, USAGE ON SCHEMA public TO strikenova_prod_ddl_owner`
       (executed by the schema owner or a superuser; PostgreSQL refuses it
       otherwise).
     * Grant the owner to the migrator with all three options the verifier
       asserts:
       `GRANT strikenova_prod_ddl_owner TO strikenova_prod_migrator WITH INHERIT FALSE, SET TRUE, ADMIN FALSE`.
       `INHERIT TRUE` would hand the owner's privileges to the backfill
       identity and is refused.
     * Set `STRIKENOVA_OWNER_ROLE=strikenova_prod_ddl_owner`.
   * **Topology A** (default) — create only `strikenova_prod_migrator`
     (`LOGIN`) and `strikenova_production_app` (`LOGIN`); leave
     `STRIKENOVA_OWNER_ROLE` **empty**. The migrator owns the database and
     every object it creates.
2. Set `DATABASE_URL` (runtime) and `STRIKENOVA_MIGRATION_DATABASE_URL`
   (migrator) to the same host/port/database with distinct logins (§2.3). If
   the provider exposes a second route to the same endpoint, declare it in
   `STRIKENOVA_MIGRATION_TARGET_ALIASES`; otherwise the second URL is refused.
3. Grant the runtime role `USAGE` on schema `public` and make sure it has no
   `CREATE` there: `GRANT USAGE ON SCHEMA public TO
   strikenova_production_app; REVOKE CREATE ON SCHEMA public FROM
   strikenova_production_app;`. Its table and sequence privileges come only
   from the defaults in the next sentence.

   PostgreSQL 15+ no longer grants `CREATE` on `public` to `PUBLIC`, but a
   database upgraded from an earlier major version can still carry that
   inherited grant. Inspect and remove it when present (as the schema owner):
   `REVOKE CREATE ON SCHEMA public FROM PUBLIC;`. Verify the runtime role's
   **effective** privilege, which includes anything inherited through
   `PUBLIC`: `SELECT has_schema_privilege('strikenova_production_app',
   'public', 'CREATE');` must return `false`. The guarded upgrade enforces the
   same effective check and refuses to migrate otherwise.

   Create the schema-scoped default privileges for the **actual object
   creator** in `public`. Apply exactly one of the following creator-specific
   pairs; do not apply both to compensate for an incorrect role selection.

   **Topology B** — the DDL owner creates application objects inside the
   verified `SET ROLE` window:

   ```sql
   ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_ddl_owner IN SCHEMA public
       GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO strikenova_production_app;
   ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_ddl_owner IN SCHEMA public
       GRANT USAGE ON SEQUENCES TO strikenova_production_app;
   ```

   **Topology A** — the migrator itself creates application objects:

   ```sql
   ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_migrator IN SCHEMA public
       GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO strikenova_production_app;
   ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_migrator IN SCHEMA public
       GRANT USAGE ON SEQUENCES TO strikenova_production_app;
   ```

   The migration identity and the object creator are different in Topology B.
   Bind the defaults to the DDL owner, not to the login that opened the
   migration connection. Do **not** create a global (`ALTER DEFAULT
   PRIVILEGES` without `IN SCHEMA`) entry.
4. `python -m app.migrate bootstrap-lease` — creates the schema, tables,
   functions and protocol row, verifies catalog shape, schema/table/function
   ACLs and default ACLs, then sets `bootstrap_state='ready'`.
5. `python -m app.migrate upgrade head` — lease + full Alembic chain in one
   transaction; in Topology B the DDL runs inside a verified
   `SET ROLE strikenova_prod_ddl_owner` / `RESET ROLE` window, in Topology A there
   is no role window and the §8.3 restrictions (§2.2) are applied before the
   transaction commits. No manual revoke step is needed, and re-running the
   command re-applies them.
6. Apply the ADR-018 §8.3 grants to the runtime role and start the app.

On a genuinely empty database the migrator must not assume the runtime grants
exist yet; the startup backfill only becomes possible after step 6.

### 5.2 Existing installation

Use `status` for read-only inspection before, during and after a change.
`--verify` verifies the installation and may reopen a closed barrier; it is
therefore an admission-changing operation, not a status probe. Run it on a
closed barrier only when reopening is intended and the required quiescence and
change-completion checks have passed. If verification reports a catalog or ACL
problem, stop: no automatic repair is performed by design. Re-run
`bootstrap-lease` only when the installation is genuinely absent.

**A database migrated by the pre-lease (legacy bare-Alembic) path is not
adoptable in place.** `bootstrap-lease` refuses (`45004`) with "partial or
out-of-order installation detected" when `public.alembic_version` already
exists, and that check covers `alembic_version` deliberately: from the catalog,
a database whose Alembic chain already ran without a lease looks exactly like a
lease installation performed out of order (Alembic first, bootstrap second),
which is the condition the guard exists to stop. Because the two states cannot
be told apart from the server, the fail-closed answer is to refuse.

Operational consequence: an existing PostgreSQL database that was migrated by
bare `alembic upgrade head` cannot be bootstrapped, adopted or verified by the
guarded CLI, and no in-place recovery exists. Dropping `public.alembic_version`
or the schema to get past the check is **not** a supported recovery — the
Alembic chain would then try to create objects that already exist. The
supported route for such a database is a new, empty database bootstrapped per
§5.1 with the existing data carried over through a reviewed data-only
migration. This is recorded as a known limitation in §10.

### 5.3 Protocol upgrade and barrier

1. `bootstrap-lease --close-barrier`; confirm the reported
   `lease_row_lock`/owner fingerprint.
2. Inspect with the read-only `python -m app.migrate status` command and wait
   for the live owner to finish (quiescence). Keep the barrier closed; do not
   use `--verify` as an inspection step.
3. Run `bootstrap-lease --upgrade-protocol N` while admission remains closed;
   both `state before` and `state after` are printed.
4. After the protocol upgrade has completed, use `status` to confirm the
   barrier/owner state, then deliberately run `bootstrap-lease --verify` to
   verify and reopen admission. Resume workers only after the reopened state
   is confirmed.
5. Cancellation: nothing is committed until the protocol row transaction
   commits, so an interrupted upgrade leaves the previous version installed;
   inspect with `status` and retry only after reconciling the state.

### 5.4 Deployment ordering (availability)

1. For migrations that are compatible with the currently running writer,
   bootstrap (once), then `upgrade head`, apply the ADR-018 runtime grants,
   and then start/roll instances. During an ordinary rolling deploy, existing
   instances may keep serving while new instances wait on the migration lease
   (bounded by `MIGRATION_LEASE_WAIT_SECONDS`) or fail closed with
   `45002`/`45004`.
2. **Day 49 IV timestamp normalization is not a rolling-deploy migration.**
   Before applying `d49aa0000001`, stop and drain every old application writer
   and any external writer, verify the pre-migration backup is restorable, and
   keep all writers stopped throughout the rewrite. Do not leave an older
   replica serving or inserting naive-UTC IV rows. Start only the new
   canonical-naive-IST writer generation after the migration and its
   verification complete. The detailed mandatory pre-flight is §5.6.
3. The startup backfill of a fresh instance runs under the migrator identity
   after `RESET ROLE`; the runtime role never performs it.

### 5.5 Recovery

| Situation | Behavior |
| --- | --- |
| Process dies holding the lease | PostgreSQL aborts its transaction; the next admission takes the row after `expires_at`, no manual cleanup |
| Process dies mid-backfill | Its user transaction rolls back; that user is retried on the next startup; already committed users are not duplicated |
| Admission times out | `LeaseError` with the last SQLSTATE (`55P03` under contention); platform restart policy applies |
| Barrier left closed | Read-only `status` reports `barrier_state=closed`; use `--verify` only when intentionally reopening after quiescence and completion of the protected change |
| Runtime role tries migration DDL/functions | `42501` (no `USAGE` on `migration_internal`, no EXECUTE) |
| Bootstrap half-finished | `bootstrap_state <> 'ready'` → `45005`; re-run bootstrap in a known-empty state |
| Downgrade target below `d49aa0000001` | Unsupported. The d49 downgrade raises, but on SQLite a later revision (for example d50) may already have been downgraded/committed before Alembic reaches d49; the command is not an atomic preflight refusal and may leave partial state. Do not run it. Recovery is from a verified pre-migration backup, not by re-upgrading and assuming later data was preserved (§5.6, §10). |

### 5.6 Forward-only data migrations (`d49aa0000001`, IV timestamp normalization)

`iv_observations.observed_at` was written as naive UTC before Day 49 and is
written as naive IST afterwards. `d49aa0000001` rewrites the historical rows
once. A naive datetime carries no provenance, so the migration cannot tell a
pre-candidate UTC row from a candidate-written IST row: running it twice, or
running it while an older writer is still inserting, silently shifts timestamps
by 5h30m. The migration is therefore **forward-only** and its correctness rests
on ordering, which is an operator check rather than a code guarantee.

Downgrade is refused (`NotImplementedError`), and that refusal is the accepted
policy, not a gap: inverting the rewrite would corrupt every row written after
the upgrade, and it still could not distinguish those rows. Recovery is
backup-restore (§5.5, §10), never `alembic downgrade`.

Pre-flight, all of which must hold before this revision is applied to a shared
database (a docstring or this section cannot enforce any of them):

1. `alembic_version` is below `d49aa0000001`, and no instance running this
   candidate's writer has ever written to the database.
2. Every writer is stopped for the migration — no overlapping old replicas, no
   rolling deploy in which a previous version keeps inserting UTC rows.
3. A pre-migration backup exists and has been verified restorable in a separate
   database; the restore path is the only recovery.
4. The migration runs through the ADR-017 lease path (`init_db()` / `upgrade
   head`), not an ad-hoc `psql` statement, so the migrator identity and the
   barrier apply.
5. After the upgrade, the new writer is the only writer; there is no supported
   way to run old and new writers concurrently against one database.

On a fresh, lease-bootstrapped database these conditions hold trivially (there
is nothing to rewrite). They matter only for an existing installation, which is
why in-place adoption of a pre-lease database remains refused.

## 6. SQLSTATE contract (as implemented)

| SQLSTATE | Meaning | Retryable by the lease client |
| --- | --- | --- |
| `45001` | Owner mismatch (token/fingerprint) | no |
| `45002` | Lease held by a live owner / no owner to enter | yes (until the wait budget) |
| `45004` | Configuration refused: ids equal/missing, barrier closed, unguarded path | no (barrier: fail fast) |
| `45005` | Lease/protocol row missing, bootstrap not ready | no |
| `45006` | Protocol version unsupported by this build | no |
| `55P03` | `lock_timeout` on the row lock | yes |
| `40001` / `40P01` | Serialization failure / deadlock | yes |

## 7. Measured backfill timing and derived values

Measured on a disposable PostgreSQL 16.16 instance
(`test_measure_per_user_backfill_timing`, 50 synthetic users × 2 positions,
idempotent upserts inside a per-user transaction with `enter` and a pre-commit
refresh). Two runs are on record and both are **synthetic/single-host**; neither
is a Neon or production performance result:

| Measurement | p50 | p99 | max | Source |
| --- | --- | --- | --- | --- |
| Historical (earlier revision) | 4.9 ms | 35.3 ms | 35.3 ms | earlier local run, recorded in PR #146 |
| Current implementation | 6.0 ms | 18.2 ms | 18.2 ms | local disposable 16.16 run of this revision |

```
per-user backfill over 50 users: p50=6.0ms p99=18.2ms max=18.2ms
ttl=300s statement_timeout=150000ms
```

The derivation below uses the **slower** of the two (35.3 ms), so the defaults
stay conservative regardless of which measurement is cited.

Derivation:

* **TTL 300 s**: ≈ 8 500 × the slower measured p99 (35.3 ms). It only decides
  when a *new* process may take over a row left by a crashed or vanished owner;
  the server must still release that owner's row lock, and an active transaction
  can hold locks past the TTL (§3). A wide margin costs nothing at normal scale
  while keeping takeover after a crash bounded to minutes.
* **Statement timeout 150 s**: ≈ 4 250 × the slower measured p99 for one user.
  The configuration validator enforces it **strictly below** the TTL
  (`MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS < MIGRATION_LEASE_TTL_SECONDS ×
  1000`): equality and larger values are refused at the settings boundary. The
  timeout applies to each statement, not to the whole transaction; the
  pre-commit `enter` refresh guarantees a user cannot **commit** after expiry.
  It does not cap how long an active transaction may keep its locks, so a
  wedged statement is recovered by cancel/terminate rather than by waiting for
  the TTL (§3). It is large enough for a slower production host or a user with
  many positions.
* **Wait 180 s / lock timeout 10 s**: the wait budget must exceed a normal
  full-chain migration on this chain (~20 s observed end to end on the test
  instance, including backfill) with headroom for platform cold starts; the
  lock timeout keeps each attempt cheap so the retry loop stays responsive.

These are *measured defaults for discussion*, not a production sizing claim:
the measurement is synthetic and single-host. Re-measure on the target
instance class before enabling a real cutover.

## 8. Privilege boundary

* `migration_internal` schema ACL: PUBLIC has neither `USAGE` nor `CREATE`, and
  the runtime role has neither effectively (`has_schema_privilege`), checked
  through `pg_namespace.nspacl` with `aclexplode(...)` and
  `acldefault('n', nspowner)` so an untouched schema is judged on its implicit
  ACL as well. The runtime role is also required to be neither a superuser nor
  a member of the schema owner, so an inherited path cannot grant access.
* `migration_lease` / `lease_protocol` table privileges: owner only.
* Functions: EXECUTE to the migrator only; no PUBLIC; `SECURITY DEFINER` with
  `SET search_path = pg_catalog`.
* Runtime role: no direct or transitive membership in migrator/owner; no
  ownership of migration objects; no `CREATE` on schema `public`.
* Migrator: in Topology B `SET`-only membership in the owner role, no
  `INHERIT`, no superuser, and no default privileges of its own; in Topology A
  it owns the application objects it creates **and** holds only the §8.3
  restricted ordinary privileges on them (`SELECT` on `positions` and
  `paper_orders`, `SELECT`+`INSERT` on `strategy_leg_exposures`, sequence
  `USAGE` only).
* Default ACLs are inspected globally (`pg_default_acl`) and for
  `migration_internal`; a global default that would grant PUBLIC or the runtime
  role access to the schema is a verification failure.

Prohibited operations were proven to raise `42501`: direct DML on the lease
  tables, `SELECT` from the schema, `EXECUTE` of the lease functions,
  `SET ROLE` into the owner from the runtime identity, `ALTER`/`DROP`/`TRUNCATE`
  of application tables, and `CREATE TABLE` in schema `public`.

Negative controls (`test_schema_acl_verification_positive_and_negative_controls`)
prove the verifier fails closed: a valid installation passes, granting PUBLIC
`USAGE` or `CREATE` on `migration_internal` makes `bootstrap-lease --verify` fail
with `45004`, granting the runtime role `USAGE` fails the same way, and after
revoking each grant the installation verifies again with an unchanged protocol
version and no residual PUBLIC entries.

### 8.1 Application privilege matrix is enforced, not just tested

`verify_application_privileges` (in `app/_migration_lease.py`) is the
read-only, fail-closed verifier for the application objects. It never grants,
revokes or repairs. It runs in two places:

* inside the protected DDL transaction, **after** the Alembic chain and the
topology step (`apply_migrator_privilege_restrictions` in Topology A,
`apply_migrator_backfill_grants` in Topology B) and **before** the pre-commit
`enter` — so a wrong matrix aborts the whole migration and nothing commits;
* again at the start of the startup backfill, before the first write, so the
backfill can never begin on an installation whose matrix is wrong.

It reads the catalogs and the effective-privilege functions (never the
statements the code issued) and refuses with `45004` when any of these fail:

| Check | Topology A | Topology B |
| --- | --- | --- |
| Ownership of `positions`, `paper_orders`, `strategy_leg_exposures` | the migrator | the NOLOGIN owner |
| Role attributes | no SUPERUSER, CREATEROLE, CREATEDB, BYPASSRLS or REPLICATION on any identity; the migrator and the runtime are LOGIN roles | same, plus the owner is NOLOGIN |
| Owner role | absent (a membership row is a failure) | exists, NOLOGIN, no elevated attributes |
| Migrator membership | none at all | exactly one row to the owner: `INHERIT FALSE, SET TRUE, ADMIN FALSE` |
| Incoming membership (who may *become* an identity) | no role is a member of the migrator | same, and the migrator is the owner role's only member; any other member of either role is a failure, except the exact Neon bootstrap row (§8.2) |
| Runtime incoming membership | no role is a member of the runtime | identical, except the exact Neon bootstrap row (§8.2) |
| Neon bootstrap membership | — | only `strikenova_prod_owner` → the owner role, the migrator and the runtime, grantor `cloud_admin`, `ADMIN TRUE`, `SET FALSE`, `INHERIT FALSE`; any other grantor, grantee, target role or option is a failure (§8.2) |
| Migrator table matrix (`has_table_privilege`, one privilege at a time) | `SELECT` on `positions`/`paper_orders`; `SELECT, INSERT` on `strategy_leg_exposures`; no `UPDATE`/`DELETE`/`TRUNCATE`/`REFERENCES`/`TRIGGER` anywhere | identical |
| Migrator sequence | `USAGE` true, `SELECT` false, `UPDATE` false | identical |
| Column-level privileges (`has_column_privilege`) | every forbidden column-grantable privilege (`SELECT`, `INSERT`, `UPDATE`, `REFERENCES`) is refused when it exists only at column level; a `GRANT UPDATE (col)` or `GRANT REFERENCES (col)` is a bypass of the table matrix | identical |
| Runtime matrix | `SELECT/INSERT/UPDATE/DELETE` on all three; no `TRUNCATE`, `REFERENCES` or `TRIGGER` | identical |
| Runtime sequence / schema | sequence `USAGE` true, `SELECT` false, `UPDATE` false; no `USAGE`/`CREATE` on `migration_internal`, no table or function privilege there; no effective `CREATE` on schema `public` | identical |
| Runtime membership | no membership at all (not only not migrator/owner): any granted role is an unreviewed privilege path | identical |
| Owner membership | — | none at all, and `pg_has_role(owner, migrator, 'MEMBER')` false; no effective `USAGE`/`CREATE`/`EXECUTE` on `migration_internal` |
| Default ACLs | bound to the actual creator (`migrator` in A, `owner` in B), `IN SCHEMA public`, table `SELECT/INSERT/UPDATE/DELETE` + sequence `USAGE` for the runtime role; no `<global>` entry and nothing to PUBLIC | identical |

The two enforcement points are the reason the aliasing/`SET ROLE` ordering is
documented in §2.2: Topology B's four grants are installed inside the verified
owner window before `RESET ROLE`, so the backfill's effective identity is the
restricted migrator by construction, not by provisioning luck.

Topology A's restriction step revokes `REFERENCES` and `TRIGGER` as well as
the ordinary `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE` set, so the verifier's
stricter matrix and what the migration actually installs converge instead of
diverging.

Negative controls in the integration suite deliberately install each invalid
state (superuser migrator, excessive `UPDATE`/`DELETE`, sequence `SELECT`,
sequence `UPDATE` for the runtime, `INHERIT TRUE` membership, `LOGIN` owner,
runtime `CREATE` on `public`, runtime `CREATEDB`/`CREATEROLE`/`BYPASSRLS`,
owner `CREATEROLE`/`CREATEDB`, owner or runtime membership of an intermediate
role, a transitive path into `migration_internal`, a revoked runtime default
privilege, an excess runtime default (`TRUNCATE`, `REFERENCES`/`TRIGGER` on
future tables; `SELECT`/`UPDATE` on future sequences), excess privileges on
the existing exposure sequence, an unexpected incoming member of the migrator,
an unexpected incoming member of the owner, an unexpected incoming member of
the runtime, a column-level `UPDATE` or `REFERENCES` grant to the migrator, and
a NOLOGIN migration identity) and assert `45004` with the specific message. A
dedicated group of controls covers the Neon bootstrap exception (§8.2): the
exact rows are accepted in both topologies, and a wrong grantor, a wrong
grantee, a target outside the topology, `ADMIN FALSE`, `SET TRUE`,
`INHERIT TRUE`, a duplicated required membership and a missing required
membership are each refused. The valid Topology A
and Topology B installations pass. `test_bad_privilege_matrix_aborts_the_guarded_upgrade`
and `test_guarded_upgrade_refuses_runtime_public_create` prove the enforcement
path itself refuses an installation the DDL cannot repair (the superuser case
is now refused one step earlier, by the connection-identity guard, and the test
asserts that earlier refusal). PostgreSQL refuses
the direct `GRANT <migrator> TO <owner>` cycle (the migrator is already a member
of the owner), which is why the owner's `pg_has_role(..., 'MEMBER')` check is
defence-in-depth and the constructible case is tested through an intermediate
role.

The connection-identity controls run the real `python -m app.migrate upgrade
head` with a wrong migration URL — the admin/superuser login, an unrelated
login, and a login granted membership in the migrator — and assert `45004`
**plus** that the lease generation/owner, `alembic_version` and the application
data are byte-for-byte unchanged, so the refusal is proven to happen before
lease acquisition, DDL or backfill rather than merely somewhere in the run. A
URL naming the migrator while that role is `SUPERUSER` is refused by the
connection guard; a login holding `SET TRUE` membership is refused even after
it issues `SET ROLE` to the migrator, because `session_user` remains unapproved.

The privilege model itself remains bounded: the verifier reads what
PostgreSQL reports *now*, so a role that could grant itself privileges later
(superuser, CREATEROLE, or Topology A ownership of the objects) is refused
rather than reasoned about.

### 8.2 Neon bootstrap membership compatibility

#### Identities

Five roles are involved and they are not interchangeable. In particular, the
Neon provisioning identity `strikenova_prod_owner` is a `LOGIN` role with
elevated attributes and owns the database; the Topology B object owner is the
separate `NOLOGIN` role `strikenova_prod_ddl_owner`.

| Identity | Actual role | Attributes observed | Purpose |
| --- | --- | --- | --- |
| Project superuser | `cloud_admin` | superuser; grantor of the bootstrap rows | Neon internal provisioning; the only role that may revoke the rows |
| Provisioning identity | `strikenova_prod_owner` | `LOGIN`, `CREATEROLE`, `CREATEDB`, `REPLICATION`, `BYPASSRLS`; database owner | Neon project provisioning; grantee of the bootstrap rows. Never an application or migration credential |
| Topology B object owner | `strikenova_prod_ddl_owner` | `NOLOGIN`, no elevated attributes | Owns application objects and default privileges; reached only through the migrator's `SET ROLE` window |
| Migration identity | `strikenova_prod_migrator` | `LOGIN` | Guarded migrations, `bootstrap-lease`, startup backfill |
| Runtime identity | `strikenova_production_app` | `LOGIN` | Application serving; DML only |

`strikenova_prod_owner` is **not** `NOLOGIN`, is **not** the DDL owner, and must
never be configured as `DATABASE_URL`, `STRIKENOVA_MIGRATION_DATABASE_URL` or
any other application credential, in Render or anywhere else. The §8.1
role-attribute check covers the active topology's three identities; `cloud_admin`
and `strikenova_prod_owner` are outside that topology and are deliberately not
attribute-checked, which is exactly why their credentials must never be used by
the application.

#### Rows

Neon's project provisioning creates every role with an additional membership
row of its own provisioning identity in that role. On
`strikenova-production` (`strikenova`, PostgreSQL 16.16) the rows are:

| Grantee | Role | Grantor | `INHERIT` | `SET` | `ADMIN` |
| --- | --- | --- | --- | --- | --- |
| `strikenova_prod_owner` | `strikenova_prod_ddl_owner` | `cloud_admin` | false | false | true |
| `strikenova_prod_owner` | `strikenova_prod_migrator` | `cloud_admin` | false | false | true |
| `strikenova_prod_owner` | `strikenova_production_app` | `cloud_admin` | false | false | true |

**Why they exist.** Neon creates roles with its provisioning identity and
records that identity as an `ADMIN` member of every role it creates, so it can
manage those roles later. The rows are granted by `cloud_admin`, the project's
only superuser, and only `cloud_admin` may revoke them. Neither the migrator
nor the runtime credential -- and therefore neither the application nor its
migration path -- can remove them: the revoke fails with `42501 permission
denied to revoke privileges granted by role "cloud_admin"`. Before this
amendment the §8.1 incoming-membership check treated them as unexpected
members, so every startup and guarded upgrade refused (`45004`) and
`bootstrap-lease` could never reach a verified installation.

**Why the exact row is accepted.** `INHERIT FALSE` gives the grantee none of
the role's privileges and `SET FALSE` denies `SET ROLE`, so the row conveys no
inherited privilege and no object-ownership path. Those two options are what
make the row compatible with the application's privilege model; `ADMIN TRUE`
is a separate permission and is discussed below. The verifier therefore
accepts a row only when every part of it is exact:

* grantee `strikenova_prod_owner` (the provisioning identity, no other role);
* grantor `cloud_admin` (the project superuser, no other grantor);
* target one of the active topology's own roles -- `STRIKENOVA_OWNER_ROLE` when
  set, the migration identity and the runtime identity;
* `ADMIN TRUE`, `SET FALSE`, `INHERIT FALSE`.

Everything else fails closed with `45004` and the row's actual shape: a
different grantor, a different grantee, a target outside the topology,
`ADMIN FALSE`, `SET TRUE`, `INHERIT TRUE`, a second row for the same pair, or
any other membership of the provisioning identity. The last one is checked
explicitly: the exception covers the provisioning identity's memberships *in*
the topology's roles, and its own outgoing membership list is bounded to
exactly those rows, so an `ADMIN` membership of a team role or
`pg_read_all_data` is still a refusal even though no per-role incoming check
would see it.

**What `ADMIN TRUE` actually allows.** `ADMIN TRUE` is not inert: it authorizes
the grantee to grant membership in the target role to other identities (and to
revoke the memberships it granted). It gives the grantee no inherited privilege
on application objects and no `SET ROLE` path, because `INHERIT` and `SET` are
both false, but the grantee can hand the role to a login it controls, and that
login then holds whatever options the new grant specifies. That is precisely
why the exception is bound to the named provisioning identity, the named
grantor and the topology's own roles, and why every other membership of that
identity is refused. `ADMIN TRUE` together with `SET TRUE` or `INHERIT TRUE`,
or an `ADMIN` membership of any other role, remains a verification failure; the
exception is not a general allowance for provisioning administrators, and it
does not make the accepted row powerless.

**Verification is a point-in-time check, not an ongoing control.** The verifier
reads the membership graph during the guarded `upgrade`, after Alembic DDL and
the topology step, inside the lease-protected transaction and before commit.
The startup backfill path verifies the graph again before its first write. It does not prevent `strikenova_prod_owner` —
or anyone else holding `ADMIN` on those roles — from changing the graph
afterwards; a membership added after verification is not blocked by this code.
Such a row is caught at the next verification and fails closed with `45004`,
and the operator query below is the detection tool between deployments. The
real control is credential custody: the provisioning identity's credential is
never used by the application and never placed in Render or a migration URL.
It is an operator-held, elevated provisioning credential and must be protected
as one.

**Why this does not authorize application use of the provisioning identity.**
The application never authenticates as `strikenova_prod_owner`. That role is a
`LOGIN` role with `CREATEROLE`, `CREATEDB`, `REPLICATION` and `BYPASSRLS`, and
it owns the database, which makes it more dangerous than a `NOLOGIN` role, not
less. It is therefore never configured in any `STRIKENOVA_*` URL, must never be
configured in Render, and its credential is held only by the provisioning
operator. The identity checks are unchanged and still bind the migration and
runtime URLs to `strikenova_prod_migrator` and `strikenova_production_app`. The
accepted rows are the provisioning identity's memberships *in* the topology's
roles, not the topology's roles' membership in it. The migrator's single `SET`-only
membership in the DDL owner, the runtime's absence of any membership, the
owner's absence of any outgoing membership and every role-attribute, schema,
table, sequence, column and default-ACL check above are all still required.

**Operator verification.** Read the membership graph directly:

```sql
SELECT grantee.rolname AS grantee,
       target.rolname  AS target,
       grantor.rolname AS grantor,
       m.inherit_option, m.set_option, m.admin_option
FROM pg_auth_members m
JOIN pg_roles target  ON target.oid  = m.roleid
JOIN pg_roles grantee ON grantee.oid = m.member
JOIN pg_roles grantor ON grantor.oid = m.grantor
WHERE target.rolname IN ('strikenova_prod_ddl_owner',
                         'strikenova_prod_migrator',
                         'strikenova_production_app')
   OR grantee.rolname = 'strikenova_prod_owner'
ORDER BY target.rolname, grantee.rolname, grantor.rolname;
```

The expected result is exactly four rows: the migrator's
`INHERIT FALSE, SET TRUE, ADMIN FALSE` membership of the DDL owner, and the
three provisioning rows above with `INHERIT FALSE, SET FALSE, ADMIN TRUE`.
A row on a role outside the active topology is a refusal, so a Topology A
deployment (no `STRIKENOVA_OWNER_ROLE`) would be refused while Neon's
provisioning row on the DDL owner still exists; production runs Topology B.
Any additional row is a refusal. In the guarded migration path,
`verify_application_privileges` runs after Alembic DDL and the topology step,
inside the lease-protected transaction and before its final lease refresh and
commit. A mismatch fails closed with `45004`; the transaction rolls back and
the lease is released. After the guarded migration succeeds, the startup
backfill path verifies the graph again before enumerating users and before its
first per-user backfill write. A refusal prevents those backfill writes.

## 9. Evidence

| Suite | Scope | Result |
| --- | --- | --- |
| `tests/test_issue145_application_integration.py` | real PG 16.16: concurrent `init_db()`, single connection, killed worker, injected failure, CLI, barrier, protocol, expiry, privileges, both ownership topologies, the Topology A §8.3 matrix and its restricted backfill, schema-ACL positive/negative controls, timing, **the §8.1 application privilege verifier (both topologies plus its negative/positive controls, including every default-privilege overgrant direction and excess privileges on the existing exposure sequence)**, **incoming membership and NOLOGIN controls**, **the Neon bootstrap membership exception (the exact rows accepted in both topologies; wrong grantor, wrong grantee, unapproved target role, `ADMIN FALSE`, `SET TRUE`, `INHERIT TRUE`, an extra incoming member beside the rows, a duplicated and a missing required membership all refused)**, **the actual-connection identity controls (superuser admin login, unrelated login, migrator-member login, superuser migrator role) with unchanged lease/version/data**, **deterministic, restart-stable `system_identifier` target identity, with an unreadable identifier refused and named with its exact grant (unexpected errors fail closed too)**, **a deterministic two-process contention proof that pauses the first worker inside its first protected per-user backfill transaction (database trigger on an advisory lock) and observes the second worker queued on the admission guard with no lease row lock**, **the runtime principal read from the live connection and a `?user=` URL that authenticates as the migrator refused**, **column-level `UPDATE`/`REFERENCES` bypasses refused in both topologies and aborting the guarded upgrade**, **the lease/control protocol mirror mismatch refused without repair**, **a URL-encoded `%40` password accepted on the guarded path**, **a new migration connection pointed at another database refused before it can run a statement**, **every new runtime connection compared with the startup-proven target identity and refused when it differs**, **a timezone-independent diagnostic postmaster epoch (UTC and Asia/Kolkata agree) that is proven absent from the target identity**, **the actual lease-row lock proven with `SELECT … FOR UPDATE NOWAIT` (SQLSTATE 55P03) while worker A is paused, with a negative control after release**, **an inherited `PUBLIC` CREATE on `public` refused and then accepted once revoked** | 115 passed (local PG 16.16; also the CI floor) |
| `tests/test_issue145_pg_restart.py` | **real restart of a self-provisioned PostgreSQL 16.16 cluster** (not a simulated signature change). (1) *Existing process, pre-restart proof:* startup preflight publishes `_RUNTIME_TARGET_SIGNATURE` once; a runtime engine with the application's listener and pool options (`pool_size=5`, `max_overflow=10`, `pool_timeout=30`, `pool_recycle=1800`, `pool_pre_ping=True`) is created and holds one pooled connection; the server is restarted; the **same engine object** is checked out again with no dispose, no `_migration_engine()`/`_verify_logical_target()` and no restart of application startup (both are replaced by fail-fast stubs). `pool_pre_ping` must replace the terminated pooled DBAPI connection (backend PID changes, a new `connect` event fires), the runtime listener must accept it, `SELECT 1` must work, `_RUNTIME_TARGET_SIGNATURE` must stay the *same object and value*, the identity must be unchanged and the postmaster start time must have changed. The test also records the identity the guard itself computes on the reconnection, so the comparison input is observed rather than assumed. (2) *New connection, re-proven target:* a new preflight and a new runtime connection are accepted after the restart, and the start time is asserted absent from the identity. (3) *Negative controls:* a different database in the same cluster and a second cluster with the same database name are still refused, and a revoked `pg_control_system()` after a restart fails closed with the grant and publishes nothing. Requires `ISSUE145_PG_BINDIR`; creates and owns its own scratch cluster and never restarts the CI/admin cluster | 45 passed (CI PostgreSQL 16.16) |
| `tests/test_migration_serialization.py` | DB-free protocol/config/retirement contract, the timeout-below-TTL rule and its boundaries, finite/positive wait validation, no attempt past the admission deadline, no SQL after a checkout consumes the budget, bounded backoff for very high attempt counts, unchanged fast 55P03 retry, pre-acquisition cleanup, unconditional engine disposal when `release` raises, SQLite URI identity (`mode=memory`, `mode=rwc`, `uri=true`, unsupported modes), connection query/host-list override refusal, disposable-harness endpoint preservation (authority and query-form host/port) and service refusal, and the **JUnit-XML CI gate** (authoritative counts, fabricated-log controls, malformed/inconsistent reports, failures/errors/skips, rc and minimum) | 104 passed (file) |
| `tests/test_db_migration.py`, `test_alembic_*.py`, `test_day5_alembic_authority.py`, `test_migration_identity_separation.py`, `test_leg_exposure.py` | SQLite chain, FK behavior, identity separation (**including the 16-target §8.1 URL contract: accepted pair, same-login, different database, different endpoint, declared alias, alias port mismatch, Neon pooled route, SQLite and CockroachDB migration targets, blank/malformed URLs, malformed alias configuration, no-password-in-errors, and the configured-identity binding — migration login must be `STRIKENOVA_MIGRATOR_ROLE`, runtime login must be `STRIKENOVA_RUNTIME_ROLE` when set, blank role name refused, unset runtime role not constrained**), **the Neon compute-endpoint contract: one host accepted, the documented direct/pooled pair accepted only with its declaration, two different endpoint identifiers refused even with an alias and even when one server signature is mocked, a Neon/non-Neon mixed pair refused, malformed Neon-looking hosts refused instead of alias-handled, host case/trailing-dot normalization, `options=endpoint=` matching/conflicting/malformed/ambiguous and on a non-Neon host, the unchanged generic alias policy, **Neon's other documented routing inputs (password prefix refused with `;` and `$` separators, including a matching one, and the deprecated `project` spelling; query `project` matching/conflicting; database-component endpoint option matching/conflicting/ambiguous, `host`/`port`/`user`/`password`/`service` parameters refused, an unparseable connection-string value refused, and punctuated database names not parsed at all; generic PostgreSQL hosts keep the previous policy; repeated `options` parameters refused on native Neon hosts only after every value is read independently - matching plus conflicting ids, two ids, identical repetition, a hidden malformed declaration, a hidden selector behind `-c`, and the deprecated `project` spelling - with SQLAlchemy's tuple representation and psycopg's tuple rendering asserted directly), and every refusal asserted to open no engine, connection or server-side proof**, exposure idempotency | 287 passed (current CI regression suite result) |
| `PostgreSQL compatibility` suite (9 modules: compatibility, importer, failure injection, large rehearsal, hardening, Day 5/6) | disposable PG 16.16 schemas built only through `python -m app.migrate upgrade head` | 123 passed |
| `.github/workflows/issue145-application-pg16.yml` (`application-integration`) | the integration and regression suites above on a pinned `postgres@sha256:3950ad…` 16.16 service, exact `server_version_num = 160016` gate, evidence upload, cleanup | see PR #161 checks |
| `.github/workflows/postgres-compatibility.yml` (`postgres-compatibility`) | the 9-module compatibility suite on the same pinned `postgres@sha256:3950ad…` 16.16 **service container**, `server_version_num = 160016` gate, JUnit gate for the compatibility suite (minimum 123 passes), evidence upload, cleanup | see PR #161 checks |
| `.github/workflows/strikenova-status-gate.yml` (`status-gate`) | **no PostgreSQL service and no database suite**: verifies the status tracker, master plan and execution protocol exist and that the tracker's recorded master-plan SHA matches the plan's current Git revision | see PR #161 checks |
| `.github/workflows/issue145-application-pg16.yml` (`restart-runtime-reconnect`) | **isolated restart job, no `services:` block**, so it never restarts or mutates the shared service container: fetches the SHA-256-pinned 16.16 PGDG build for Ubuntu 24.04, matches `postgres --version` against a 16.16 version pattern anchored to whitespace or end-of-line (the exact pattern is quoted below the table), fails when `ISSUE145_PG_BINDIR` is unset, runs `tests/test_issue145_pg_restart.py`, and gates its JUnit XML with a minimum of 5 passes — a skip fails the job | see PR #161 checks |
| `scripts/pytest_gate.py` | gates **all five** suites independently: integration, migration/SQLite regression, disposable PostgreSQL support, PostgreSQL 16.16 restart/reconnection, and PostgreSQL compatibility. The JUnit XML report and the recorded pytest exit status are authoritative; the text log is diagnostic only. The job fails on a missing or non-zero recorded exit status, a missing/malformed JUnit report (including a DOCTYPE), an inconsistent report (counter/summary vs testcases), any failure, error or skip, and fewer passes than the declared minimum. The minimums are floors, not exact counts, so a suite that silently stops collecting is still caught by the structure checks | 115 / 287 / 111 / 45 / 123 minimums respectively (integration / regression / support / restart / compatibility); negative controls in `TestPytestGate` |

The gate arguments are quoted here rather than in the table, because a
Markdown table treats `|` as a cell separator even inside a code span:

```text
--suite "integration|issue145-application.xml|issue145-application.rc"
--suite "regression|issue145-regression.xml|issue145-regression.rc"
--suite "support|issue145-support.xml|issue145-support.rc"
--suite "restart|issue145-restart.xml|issue145-restart.rc"
--suite "compatibility|postgres-compatibility.xml|postgres-compatibility.rc"
```

Each is an argument to `scripts/pytest_gate.py`. The `postgres --version`
pattern used by the restart job is quoted in point 2 below for the same reason.

Three evidence classes are kept distinct:

1. **PostgreSQL service-container database gates.** Two workflows run their
   suites against a GitHub Actions `services:` PostgreSQL they cannot restart:
   `application-integration` (`.github/workflows/issue145-application-pg16.yml`:
   the integration and regression suites on the pinned
   `postgres@sha256:3950ad…` 16.16 service, gated on
   `server_version_num = 160016`) and `PostgreSQL compatibility`
   (`.github/workflows/postgres-compatibility.yml`: the compatibility suite on
   the same pinned 16.16 service, also gated on
   `server_version_num = 160016`).
2. **Separately provisioned PostgreSQL restart/reconnection test**
   (`restart-runtime-reconnect`). It has no `services:` block and owns the
   binaries and data directory it restarts:

   ```
   ISSUE145_PG_BINDIR=<16.16 bin> python -m pytest -q tests/test_issue145_pg_restart.py
   ```

   The job fetches the SHA-256-pinned 16.16 PGDG build for Ubuntu 24.04 and
   matches `postgres --version` against
   `^postgres \(PostgreSQL\) 16\.16([[:space:]]|$)` — 16.16 followed by
   whitespace or end-of-line, so a distribution suffix after the version
   (e.g. `(Ubuntu 16.16-1.pgdg24.04+1)`) is accepted — fails if
   `ISSUE145_PG_BINDIR` is unset, and gates the JUnit report (`restart|5|…`),
   so a skipped or silently uncollected test fails the job. The module creates
   its own `initdb` cluster in a temporary directory and restarts only that
   server; `ISSUE145_PG_ADMIN_URL` is not used by it.
3. **The non-database `StrikeNova Status Gate`**
   (`.github/workflows/strikenova-status-gate.yml`). It validates repository
   governance only: that the status tracker, the master plan and the execution
   protocol files exist, and that the tracker's recorded master-plan SHA
   matches the plan's current Git revision. It runs no PostgreSQL service and
   no database test suite, so it is **not** a database gate and must not be
   counted as one.

Local provenance is separate from all three classes: the suites were also run
locally against PGDG 16.16 server binaries extracted into the workspace (the
container socket was unavailable in that environment), invoked exactly as the
workflows invoke them, with `--junitxml` plus the recorded pytest exit status
passed to `scripts/pytest_gate.py`.

## 10. Known limitations

* **`d49aa0000001` has no downgrade.** That revision normalizes
  `iv_observations.observed_at` from legacy naive-UTC to canonical naive-IST.
  The correction cannot be reversed safely: rows written after the migration
  already carry canonical IST values and are indistinguishable from
  pre-migration rows, so a blind reverse conversion would corrupt them. Its
  `downgrade()` therefore raises instead of passing silently, which also means
  `alembic downgrade` to *any* revision below it fails (Alembic aborts the
  chain at the first revision that refuses). Recovery from a bad upgrade is a
  pre-migration backup restore, not a downgrade. The refusal is covered by
  `tests/test_alembic_migrations.py::test_day49_migration_downgrade_is_refused`.

* **No in-place adoption of a pre-lease database.** `bootstrap-lease` refuses a
  database where `public.alembic_version` already exists, because that state is
  indistinguishable from an out-of-order (Alembic-before-bootstrap) install.
  A database created by the legacy bare-`alembic upgrade head` path therefore
  needs a fresh database bootstrapped under the lease (§5.1) and a data-only
  carry-over; removing `alembic_version` to satisfy the check is not a
  supported recovery (§5.2).

* Concurrent first installation on a genuinely empty database is exercised with
  sequential cold starts plus a dedicated bootstrap-contention test; a
  simultaneous two-process first-ever bootstrap is not claimed as proven.
* The two-process startup proof (§9) is deterministic for *contention*: the
  test pauses the first worker **inside its first per-user backfill
  transaction**, after `enter` and after it has attempted real writes, and
  observes the second worker waiting for admission; releasing the pause lets
  both finish. It is not a stress test and does not claim to measure
  throughput or a real deployment's timing. It asserts the advisory guard
  lock specifically — `lease_enter_v1` takes `pg_advisory_xact_lock` before
  the lease row `FOR UPDATE`, so a queued second worker never reaches the row
  lock. The test deliberately does not claim row-lock contention.
* The endpoint-equivalence proof covers same-host URLs, explicitly declared
aliases and — on native Neon hosts — one compute endpoint only, and
comma-separated migration host lists are refused
rather than proven host by host. After preflight, every new migration
  connection re-checks the proven identity, so a reconnect whose observed
  signature differs, whose identifier is unreadable, or whose endpoint is
  outside the configured host-equivalence policy is refused before it can run a
  protected statement. That refusal is bounded by what the signature can prove:
  a target reached through the same permitted hostname or a declared alias that
  also preserves the database name, `pg_database` OID and `system_identifier`
  (a physical copy, or a copy-on-write fork) presents an indistinguishable
  signature and is therefore not detected. The identity is proven by the
  cluster's `system_identifier` plus the database name and `pg_database` OID,
  all of which survive a restart; the postmaster start time is diagnostic and
  is never compared as identity. A revoked or absent `pg_control_system()`
  fails closed with the one grant that restores it — there is no weaker
  fallback to accidentally accept. `system_identifier` does not distinguish
  Neon branches
  (a branch is a copy-on-write fork of the same cluster, so it shares the
  identifier and database OIDs); branch and endpoint separation is enforced by
  the static host/alias check together with the Neon compute-endpoint
  identifier parsed from the hostname, and no provider API is queried, so
  nothing here proves that a pooled route terminates at the same *project*
  rather than a same-named cluster. The endpoint identifier is documented
  hostname text, not a provider-verified fact, and it is not a branch id.
  Neon's database-field and password-prefix endpoint forms are handled
  statically (validated or refused) and their provider-side precedence was not
  exercised against a live Neon compute: no Neon API, project lookup or
  connection was used. A repeated `options` query parameter is refused rather
  than interpreted, so psycopg's tuple rendering was measured locally (pinned
  3.3.9) but Neon's proxy was never asked what it would make of such a string.
* The real-restart proof (`tests/test_issue145_pg_restart.py`) runs in its own
  isolated CI job (`restart-runtime-reconnect`) with its own 16.16 binaries and
  data directory, because the PostgreSQL the two service-container suites use is
  a service container they cannot restart and must not disturb. The proof is a
  real server process restart on an unchanged data directory — the same
  identity-invalidation event a Neon compute suspend/wake or provider failover
  produces — but **no live Neon suspend/wake, branch fork, TLS or failover was
  tested**. `system_identifier` does not distinguish Neon branches, so branch
  separation rests on the static host/alias and Neon compute-endpoint check,
  not on this proof. The
  reconnection proof is also single-node and local to the job: it shows that
  the application's own pool and connect listener accept the restarted server
  against the pre-restart reference, not that a specific provider's proxy
  preserves the connection semantics.
* The compatibility and importer rehearsals build their schema as Topology A
  and perform the data import as the migration identity; they do not re-prove
  the runtime-identity boundary (that lives in the integration suite).
* Topology A revokes the migrator's ordinary table/sequence privileges (§2.2)
  and PostgreSQL 16 applies them to the owner's own ACL. Inherent ownership
  powers remain: the migrator can still `ALTER`/`DROP` its own objects or
  grant a privilege back, which is why ownership separation (Topology B) and
  ADR §8.4/D-2 still matter. This is a real limitation of the Topology A
  model, not of the revoke statements.
* The TTL/timing measurement is synthetic and single-host (§7).
* No production/Neon/Render change is part of this work: no live roles, grants,
  environment variables or cutover were touched.
* The unrelated Pylint workflow still fails on its own `actions/setup-python@v3`
  setup on Ubuntu 24.04; it is not repaired here.
