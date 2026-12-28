# ADR-017/018 — Disposable PostgreSQL 16.16 Backfill Measurement

**Status:** Evidence note for the default lease timings in
`options-dashboard-project/backend/app/config.py`.

**Scope:** This note records the synthetic measurement used to justify the
ADR-017 migration-lease default `MIGRATION_LEASE_TTL_SECONDS=300` and
`MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS=150000`. It is not a production
workload benchmark and does not authorize any Neon, Render, staging or
production operation.

## Measurement

The measurement is produced by
`options-dashboard-project/backend/tests/test_issue145_application_integration.py::test_measure_per_user_backfill_timing`
against the disposable PostgreSQL 16.16 service container in the
`issue145-application-pg16.yml` workflow. Tests never use provider
credentials.

| Property | Value |
|---|---|
| Database | Disposable PostgreSQL 16.16 CI container |
| Users | 50 |
| Positions per user | 2 |
| Per-user backfill p50 | 5.9 ms |
| Per-user backfill p99 | 15.1 ms |
| Per-user backfill maximum | 15.1 ms |
| `MIGRATION_LEASE_TTL_SECONDS` | 300 s |
| `MIGRATION_BACKFILL_STATEMENT_TIMEOUT_MS` | 150,000 ms |

The test prints the measured values and fails if the p99 is not safely below
the lease TTL.

## Limitations

- The workload is synthetic: 50 generated users with two positions each.
- The database runs in the CI service container with local loopback I/O.
- Hosted Neon latency, connection pooling, autoscaling, compute wake-up and
  production data volume are not represented.
- The result is evidence for the default timing margin only; it is not a
  capacity, throughput or production-readiness claim.
- Any change to the TTL or statement-timeout defaults requires fresh
  evidence and a justified design review.
