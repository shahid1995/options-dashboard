# StrikeNova — Data

**Status:** Canonical · **Owner:** Founder · **Last reviewed:** 2026-09-28

---

## 1. Schema authority

**Alembic is the sole schema authority** ([`DECISIONS.md`](DECISIONS.md)
ADR-002). All DDL flows through `backend/alembic/versions/`. Application code
and tests never issue ad-hoc DDL; existing migrations are never edited to
satisfy tests. SQLAlchemy models (`backend/app/models.py`) mirror the migrated
schema.

## 2. Environments

| Environment | Database | Driver | Notes |
|---|---|---|---|
| Local development | SQLite (`sqlite://` / file) | built-in | Default when `DATABASE_URL` unset; zero external services |
| CI | PostgreSQL 16.16 (pinned service container) | `postgresql+psycopg` | `PostgreSQL compatibility` and Issue #145 application-integration gates |
| Production (accepted target) | **Neon PostgreSQL 16** (ADR-019) | `postgresql+psycopg` | Neon project/provisioning-membership artifacts are recorded; guarded application-database readiness and cutover are not certified by this record |
| Production (historical) | CockroachDB Cloud (retired) | `cockroachdb+psycopg` | Retired by ADR-019; evidence retained as historical record, not active target |

Portability is an invariant ([`INVARIANTS.md`](INVARIANTS.md) §6): engine
construction is `DATABASE_URL`-driven (`backend/app/db.py`), and no
production code path may depend on a single vendor dialect where portability
exists today. **Neon PostgreSQL is the accepted strategic production database
(ADR-019); CockroachDB is retired.** The `strikenova-production` Neon project
and its provisioning-membership artifacts are recorded as observed in
[`DECISIONS.md`](DECISIONS.md). Their existence does not establish completed
application role/privilege verification, lease bootstrap, data carry-over or
production cutover; those remain separate founder-controlled readiness gates.
No document may present production readiness or cutover as complete without
fresh evidence.

## 3. Data domains

| Domain | Models | Notes |
|---|---|---|
| Identity | `User`, `UserSession` (`app/identity.py`) | Sessions hashed (`hash_session_id`), durable, revocable, TTL'd |
| Broker BYOB | `BrokerConnection`, `BrokerAuthorization`, `BrokerToken` | Encrypted credentials; connection-ownership resolution path |
| Paper trading | positions, executions, journal, templates (`app/models.py`) | Server-authoritative balances and P&L |
| Market data | option chains, candles, Greeks, GEX snapshots/history | Tier-1 backfill + live ingestion (Phases 7.x) |
| Broker sync | `app/broker_sync/` | Ingestion pipeline models |
| Migration serialization | `migration_internal.migration_lease`, `migration_internal.lease_protocol`, four `SECURITY DEFINER` lease functions | ADR-017 PostgreSQL row-lock lease. Schema, tables and functions are owned by the migration identity; PUBLIC and the runtime role hold no schema USAGE/CREATE, table or function privileges, and no global default privilege grants them access. `migration_internal` contains no application data. |
| Durable jobs | `BackgroundJob` (`background_jobs`, `app/models.py`) | Day 47 queue domain: idempotency key (unique), status, attempt count, lease owner/expiry, run-after, dead-letter reason. One row per idempotency key; terminal rows re-armed in place; `DEAD_LETTERED` rows retained for inspection. While a job runs, the worker's heartbeat extends `lease_expires_at` by the effective lease every ~lease/3 via the ownership-checked `renew_lease` (separate session per renewal); both RUNNING-exit transitions (success/failure) persist through the serialization-retry boundary on fresh sessions. Schema owned by Alembic (`d47aa0000001`) |
| Historical data governance | `HistoricalDatasetGovernance`, `HistoricalIngestionRun` | Day 48 catalog/manifest for provenance, source entitlement, usage, redistribution, immutability, recomputation dependencies, completeness/checkpoint snapshots and retention policy. Policy snapshots are append-only audit context; current catalog state remains editable by controlled administration. |
| Templates | `StrategyTemplate` (+legs) | User-owned reusable strategy blueprints |

## 4. Conventions

- **Timestamps:** market-data timestamps are **naive IST (Asia/Kolkata)** —
  IST market context with IST storage — standardized per
  `docs/PHASE_7_24_4_TIMEZONE_STANDARDIZATION.md` and converted at ingestion
  boundaries by `app/utils/market_time.py::to_ist_naive()` (the single
  canonical conversion, so the database never stores UTC market data). This
  covers candle `open_time` (NIFTY, option, Greeks and GEX) and, since Day 49,
  `IVObservation.observed_at`; the point-in-time contract
  (`options-dashboard-project/docs/POINT_IN_TIME_DATASET_CONTRACT.md`)
  normalizes through the same function. No naive `datetime.now()` in
  production paths. Scoped exception: the Day 47 job-scheduling fields
  (`available_at`, `lease_expires_at`, `started_at`, `completed_at`,
  `created_at`, `updated_at` on `background_jobs`) deliberately store and
  compare naive UTC so claim/retry semantics are identical across SQLite,
  PostgreSQL and CockroachDB — see `_utcnow_naive` in `app/models.py`.
- **GEX conventions:** sign, flip/wall, and aggregation definitions are owned
  by `docs/GEX_V1_0_SPEC.md`.
- **Secrets at rest:** broker tokens Fernet-encrypted (`app/crypto.py`);
  session identifiers hashed; never logged in full.
- **Alembic contract tests** guard migration behavior in CI
  (`test_day5_alembic_authority.py`, postgres/migration suites — see
  [`TESTING.md`](TESTING.md)).

## 5. Production privilege models and operational status

The accepted strategic production database is Neon PostgreSQL 16 (ADR-019).
The `strikenova-production` project and its Neon provisioning-membership
artifacts are recorded as observed in the ADR-017/018 amendment in
[`DECISIONS.md`](DECISIONS.md). Their existence is **not** evidence that the
production application database has completed its guarded bootstrap, role and
privilege verification, data carry-over, runtime connectivity checks or
production cutover. Those are separate founder-controlled readiness steps.
This section distinguishes the historical privilege snapshot below from the
accepted Topology B creator-role model; it is not a live production-state
attestation.

### 5.1 Historical Topology A privilege snapshot (2026-09-26)

The following records the earlier migrator-creator configuration observed on
2026-09-26. It is retained as historical evidence and must not be used as the
Topology B operating procedure.

**Identities at the time of that snapshot.**

| Role | Login | Purpose | Privileges |
|---|---|---|---|
| `strikenova_production_app` | yes | Serves application traffic | DML only: SELECT / INSERT / UPDATE / DELETE; no CREATE, DDL, memberships or admin |
| `strikenova_prod_migrator` | yes | Migration identity and object creator in Topology A | Schema CREATE+USAGE on `public`; DML on application tables; no cluster attributes |
| `strikenova_prod_runtime` | no | Historical ownership-only role | Owned the application tables in that snapshot |
| `strikenova_prod_admin` | yes | Historical break-glass identity | Cluster admin; retained for recovery only |

**Topology A default-privilege snapshot.** At that time, the two recorded
`pg_default_acl` entries in database `strikenova` were bound to the
migrator because the migrator itself created application objects:

```sql
ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO strikenova_production_app;
ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_migrator IN SCHEMA public
    GRANT USAGE ON SEQUENCES TO strikenova_production_app;
```

These commands describe **Topology A only**. They are not the correct
creator-role binding for Topology B and must not be copied into a Topology B
provisioning or verification procedure.

### 5.2 Accepted Topology B creator-role model

In Topology B, the migration connection authenticates as
`strikenova_prod_migrator`, but application DDL runs inside the guarded
`SET ROLE strikenova_prod_ddl_owner` window. PostgreSQL therefore records
`strikenova_prod_ddl_owner` as the creator of application tables and
sequences. Default privileges must be bound to that **actual object creator**,
not merely to the login used to establish the migration connection.

The Topology B defaults are schema-scoped and grant only the runtime DML and
sequence usage required by the application:

```sql
ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_ddl_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO strikenova_production_app;
ALTER DEFAULT PRIVILEGES FOR ROLE strikenova_prod_ddl_owner IN SCHEMA public
    GRANT USAGE ON SEQUENCES TO strikenova_production_app;
```

The roles are distinct:

- `strikenova_prod_ddl_owner`: `NOLOGIN`; owns and creates application
  objects inside the verified DDL window.
- `strikenova_prod_migrator`: `LOGIN`; performs guarded migration and
  startup orchestration and has the verified `SET`-only membership needed
  to enter the DDL-owner window.
- `strikenova_production_app`: `LOGIN`; serves application traffic with
  DML-only privileges.
- `strikenova_prod_owner`: elevated Neon provisioning identity; it is not
  the DDL owner and must never be used as an application or migration
  credential.

For the selected topology, provisioning sequence, verifier matrix and exact
role relationships, follow
[`docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md`](docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md)
§5.1 and §8.1–§8.2. Do not install global default ACLs. The default-privilege
creator must always match the role that actually creates the objects:
`strikenova_prod_migrator` in Topology A, or
`strikenova_prod_ddl_owner` in Topology B. A change of creator role requires
reapplying and verifying the defaults for the new creator; privileges do not
follow a role change automatically (Invariant 6f, ADR-018).

### 5.3 Migration serialization

The ADR-017/018 lease uses the separate `migration_internal` schema and the
versioned lease protocol described in the implementation runbook. The lease
serializes participating migration operations; it does not itself stop an
already-running application replica or other external writer. In Topology B,
the migration identity establishes the guarded operation and the application
DDL runs as `strikenova_prod_ddl_owner` inside the verified role window.

`python -m app.migrate` is the only supported PostgreSQL migration path; a
bare `alembic upgrade head` fails closed. Use the runbook for the exact
operator sequence. This document does not authorize production provisioning,
migration, backfill, role changes or cutover.

## 6. Historical data architecture

The Phase 7.x record (persistence foundation, backfill orchestrators, Greeks
reconstruction, coverage audits) lives in `options-dashboard-project/docs/` —
evidence of completed work, not open tasks.

Day 48 adds a governance catalog alongside the existing raw/model/analytics
tables. `HistoricalDatasetGovernance` records source and source-reference
metadata, entitlement/license/usage/redistribution status, tier, immutability,
recomputation dependencies and retention policy. `HistoricalIngestionRun`
snapshots those policy decisions for each acquisition and derives its
checkpoint and completeness metrics from the run-scoped `IngestionCheckpoint`
and `IngestionLog` rows that acquisition produced, without replacing those
records. `DataCompleteness` is cumulative and carries no run identity, so it
is not a source of per-run manifest metrics; a run with no run-scoped evidence
of its own reports `UNKNOWN` completeness rather than being reported complete.
A manifest's `expected_records` and `actual_records` cover the same population:
the work declared by that run's checkpoints and the rows fetched by the
operations that publish exactly those pipelines. Rows fetched by an operation
with no declared expectation (contract metadata, NIFTY candles) are not counted
as actual, though their operations still decide completeness.

Raw market observations remain the recomputation source. Current upstream
entitlement and redistribution status is intentionally `REVIEW_REQUIRED` unless
an explicit governance decision changes it; API availability is not treated as
proof of either. The durable `HISTORICAL_INGESTION` job path gates acquisition
on those recorded rights before anything is fetched, under `DECISIONS.md`
ADR-020. Other existing acquisition paths (the admin `POST
/api/v1/admin/acquisition/run` route and the `run_backfill.py` CLI) acquire
directly through `BackfillOrchestrator` and are outside that rights gate;
they are recorded as known limitations / open follow-ups, not as compliant
paths. Retention execution is dry-run-first, allow-listed and disabled in the
catalog by default; raw-tier deletion is not executable through the Day 48
service.
