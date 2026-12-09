# Point-in-Time Dataset Contract (Day 49)

## Purpose

Backtesting and historical research must evaluate a simulated decision at an explicit market-data timestamp without allowing observations from the future into the feature set.

The governing invariant is:

> For decision timestamp T, a point observation may be used when its observation timestamp is <= T. Interval-derived market bars may be used only after the interval has completed.

## Timestamp semantics

StrikeNova historical market-data candles are persisted as **naive IST (Asia/Kolkata)** timestamps. The public PIT interface therefore accepts either a naive datetime (interpreted as IST) or a timezone-aware timestamp, which is normalized through `app.utils.market_time.to_ist_naive()`. IV observations are normalized to the same canonical naive-IST representation when persisted. A Day 49 Alembic migration converts pre-Day-49 naive-UTC IV rows to that canonical IST representation before the new contract is used.

### Migration sequencing (Day 49 IV timestamp normalization)

`d49aa0000001_normalize_iv_observation_timestamps_to_ist` rewrites *legacy*
naive-UTC `iv_observations.observed_at` values into the canonical naive-IST
representation. Because the application writes canonical naive IST, the
migration must run **before** any Day-49 application code writes an IV row —
otherwise a freshly written IST row would be shifted a second time (+05:30).

The supported deployment path already guarantees that ordering:

- `init_db()` runs from the FastAPI lifespan and calls
  `_run_alembic_migrations()` (`alembic upgrade head`) as its **first** step,
  before the app serves requests and before the background GEX-capture loop
  starts, so a process cannot write application data before the chain is at
  head.
- For every non-SQLite target, participating migration operations execute
  under the ADR-017 transactional lease (`app/db.py::_execute_serialized`),
  so only one process runs the migration chain at a time. The lease serializes
  migrations; it does **not** stop an already-running older application
  replica or an external writer from inserting rows while the migration runs.
  The startup ordering protects the new process from writing before its own
  migration; it is not a cluster-wide writer fence. (Review 4853428169:
  "holding the lease" must never be read as "writers are stopped" — the
  stop-and-drain steps below remain mandatory regardless of lease state.)
- `d49aa0000001` is a forward-only revision in the Alembic chain; later
  revisions (including `d50aa0000001`) follow it. Its `downgrade()` raises
  deliberately, but that does **not** make a multi-revision downgrade an
  atomic refusal: on SQLite, a later revision's downgrade may already have
  committed before Alembic reaches `d49aa0000001` and raises. Do not issue a
  downgrade target below `d49aa0000001`; it can leave a partially downgraded
  database. Recovery is from a verified pre-migration backup, not by
  re-upgrading and assuming later data was preserved.

**Operational prerequisite (must hold):** the revision is applied by the
application startup path. On PostgreSQL the supported operator command is
`python -m app.migrate upgrade head` (a bare `alembic upgrade head` fails
closed there); SQLite may still use the bare Alembic command
out-of-band *before* any process running Day-49 code writes IV observations.
No supported workflow performs `alembic stamp` past this revision or an
intervening downgrade.

For an existing shared database, Day 49 requires a **stop-and-restart**
deployment, not a rolling deployment: stop and drain all old application
replicas and external writers before the rewrite, verify a pre-migration backup
is restorable, keep every writer stopped through migration and verification,
and start only the new canonical-naive-IST writer generation afterwards.
An old replica can continue writing despite the migration lease; any naive-UTC
IV row it inserts after the rewrite would violate the canonical timestamp
contract. Follow the mandatory pre-flight in
`docs/ADR-017-018-IMPLEMENTATION-RUNBOOK.md` §§5.4 and 5.6. If writer
exclusion and verified backup/restore cannot be established, do not run the
migration.

### Feature time vs processing time

For raw market data, the source observation timestamp is the feature-availability boundary:

- `NiftyCandle.open_time` plus its interval-completion boundary; the latest
  fully completed bar at or before T is selected
- `OptionCandle.open_time` plus its interval-completion boundary; the latest
  fully completed bar at or before T is selected
- `IVObservation.observed_at`

For derived historical datasets, the source market timestamp remains the PIT boundary:

- `OptionGreeks.open_time`
- `HistoricalGexSnapshot.open_time`

The later `calculated_at` field is provenance for when StrikeNova reconstructed the derived row; it is **not** treated as market-information availability. Otherwise a backtest would incorrectly become dependent on when an offline reconstruction job happened to run.

## Boundary rule

The comparison is inclusive:

`observation_timestamp <= decision_timestamp`

Therefore:

- observation exactly at T → allowed;
- observation after T → forbidden;
- a missing/invalid decision timestamp → rejected.

## Labels vs features

Forward outcomes are labels, not features. A research/backtest pipeline may deliberately query future market observations to calculate a label after selecting the PIT feature set, but those rows must never enter the PIT feature interface.

The PIT dataset interface contains feature reads only; it deliberately does not expose a "future outcome" method.

## Interval support

Interval-derived market bars (NIFTY candles, option candles, and the derived
Greeks/GEX rows computed from them) carry an explicit `interval`. The PIT
interface maps every **persisted** candle interval to its completion duration:

| Interval | Completion duration |
|---|---|
| `1min` | 60 s |
| `3min` | 180 s |
| `5min` | 300 s |
| `15min` | 900 s |
| `30min` | 1800 s |
| `1hour` | 3600 s |
| `1day` | 86400 s |

These are exactly the repository's persisted-interval contract —
`VALID_INTERVALS` in `app/services/nifty_candles.py`,
`app/services/option_candles.py` and `app/routers/candles.py`. Any other
interval is rejected with `ValueError` at the PIT boundary rather than being
silently assumed to be three minutes. (`day` is retained only as a legacy
alias for `1day`.)

Day 49's **consumers** are deliberately 3-minute-only — `GexResearchEngine`
and `GexAnalyticsEngine` both pin `DEFAULT_INTERVAL = "3min"` and expose no
interval selector — but the PIT interface itself is interval-generic, so
already-persisted `1hour`/`1day` data cannot raise a spurious `ValueError` if a
future consumer requests it.

## Initial supported datasets

Day 49 establishes one server-side interface for:

- NIFTY candles;
- option candles;
- IV observations;
- reconstructed option Greeks;
- reconstructed historical GEX.

Additional datasets must adopt the same contract before they become backtest features.

## Security / integrity requirements

- - The cutoff is mandatory at the PIT interface.
- Callers do not supply SQL predicates themselves.
- A future observation inserted into the database must remain invisible to an earlier PIT query.
- Exact-boundary observations remain visible.
- Timezone normalization happens at the PIT boundary rather than being reimplemented by individual consumers.

## Non-goals

This contract does not change live/paper execution, mutate production data, or create a second payoff/risk implementation. The existing shared strategy/risk calculation layer remains authoritative for strategy mathematics.


## Strategy/risk/scenario integration seam

The backend now exposes `build_point_in_time_strategy_inputs()` as the decision-bounded input seam for a historical strategy evaluation. It deliberately stops at market inputs; it does not reimplement payoff or scenario mathematics.

The repository's existing authoritative calculation modules remain the shared engines:

- `frontend/lib/calculations/strategyCalculator.js`
- `frontend/lib/calculations/scenario.js`
- `frontend/lib/calculations/greekAnalytics.js`
- `frontend/lib/calculations/gexAnalytics.js`

A future backtest runner must consume the PIT strategy-input bundle and pass only that decision-bounded market state into those existing engines. Creating a second Python payoff/risk/scenario implementation would violate the existing architecture.

The current repository does not yet have a server-side backtest runner or server-side strategy evaluator, so Day 49 establishes the safe input seam without inventing a duplicate calculation engine.
