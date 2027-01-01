# CONTEXT.md

> **Purpose:** Current repository and system context for AI-assisted engineering.
>
> This is a living map of the system. It is intentionally shorter than the detailed architecture, security, data, and testing documents.

## 1. Project

**StrikeNova** is a full-stack options-market analytics and paper-trading application.

The application provides market intelligence, options-chain analysis, quantitative analytics, strategy tooling, and server-authoritative paper trading.

## 2. Repository Layout

Primary application:

`options-dashboard-project/`

Main areas:

- `frontend/` — Next.js/React application
- `backend/` — FastAPI/Python application
- `docs/` — historical and supporting engineering documentation
- `.github/workflows/` — CI automation

Root control documents:

- `AI.md`
- `AGENTS.md`
- `PROJECT-CONTROL.md`
- `CONTEXT.md`
- `INVARIANTS.md`
- `DECISIONS.md`
- `ARCHITECTURE.md`
- `SECURITY.md`
- `DATA.md`
- `TESTING.md`
- `CHANGELOG.md`

## 3. Accepted Target Runtime Topology (Production Cutover Not Executed)

The accepted target topology is Production's intended end state. Production has **not** been cut over to Neon PostgreSQL 16 yet, and the production environment has not yet been qualified for that target. Hosted database certification, production role/privilege verification, application connectivity, backup/recovery qualification, Render configuration and deployment remain separate gates requiring their own evidence and founder authorization:

```
Browser
   |
   v
Vercel
   |
   v
Render
   |
   v
Neon PostgreSQL 16 (accepted target — ADR-019; cutover not executed)
```

- Frontend: Vercel
- Backend: Render
- Production database (accepted target): Neon PostgreSQL 16, fresh and empty (clean slate — no CockroachDB data carry-over, ADR-019). Existence of the Neon production project does not by itself prove schema, roles, app connectivity, backup/restore or cutover readiness.
- Local/default persistence may use SQLite when the configured database URL is absent.

Do not use historical Railway deployment descriptions, or CockroachDB as the current production target, as the current production topology.

## 4. Application Stack

Frontend:

- Next.js 14.2.x
- React 18.3.x
- JavaScript/JSX
- Vitest
- Recharts
- Axios

Backend:

- Python 3.13
- FastAPI
- Uvicorn
- SQLAlchemy
- Alembic
- Pydantic Settings
- PyJWT
- cryptography

## 5. Application Boundaries

### Identity

Identity/session and broker connectivity are separate concerns.

Core identity models include:

- `User`
- `UserSession`
- `BrokerConnection`
- `BrokerToken`

### Broker

StrikeNova follows the BYOB model. Broker connections are user-scoped and provider-specific behavior belongs behind the broker abstraction/adapter boundary.

### Paper Trading

Paper execution is server-authoritative. The backend owns execution state, fills, positions, orders, portfolio state, and related persistence.

### Quantitative Analytics

GEX and other quantitative calculations are governed by explicit conventions and tests.

Current GEX formula:

`raw_gex = gamma × open_interest × spot² × 0.01`

### Dashboard Analytics

`/dashboard` provides an Option Chain view and a Dashboard Analytics view.
Increment A analytics are a read-only frontend layer over the single
`useChainFeed` payload (ADR-022) using canonical `strikeGex`/`expiryGex`.

The top scenario matrix is a separate on-demand read (ADR-023):
`GET /chains/{symbol}/scenario-matrix` uses the caller's broker token for
Upstox V3 3-minute India VIX / option history, with no shared collection or
persistence. The frontend fetches it only while Dashboard Analytics is
active, keyed by symbol+expiry, with manual refresh only. Outbound matrix
attempts are capped by a process-local, bounded per-token (SHA-256
fingerprint) per-category budget that counts retries; a full tracker prunes
expired buckets and denies new buckets rather than evicting live windows;
exhaustion returns `unavailable` with reason `upstream_budget_exhausted`.
Async retry waits do not block the event loop by default, a zero or absent
`Retry-After` uses normal backoff, and `Retry-After` is clamped to the client
retry policy's `max_delay`.

The opening-to-live Greek block (ADR-024) is a separate on-demand read:
`GET /chains/NIFTY/opening-greeks` uses the caller's Upstox token for exact
09:15 first-candle opens and reconstructs opening Greeks with the existing model.
The backend returns per-contract inputs (no aggregates), caches successful
values per user/trade date only in process memory, and the frontend joins them
to at most two pair `useChainFeed` subscriptions (reusing the selected feed).
No collection, persistence, shared token, or GEX-loop extension is involved.

### Historical Data

Historical/capture pipelines are intentionally controlled and currently disabled by default where the relevant configuration flags are false.

## 6. Persistence

SQLAlchemy is the application ORM.

Alembic is the authoritative production schema migration mechanism.

Production persistence is Neon PostgreSQL 16 (accepted target, ADR-019; cutover not yet executed). SQLite is permitted for local/default operation where repository configuration selects it.

Do not use ad-hoc startup table creation as a substitute for production migrations.

## 7. Verification

Frontend:

- Vitest
- Next.js production build

Backend:

- pytest
- import/startup verification
- targeted domain/security/migration tests

GitHub Actions workflows are defined under the repository-root `.github/workflows/` directory.

Browser/runtime verification is required when the change affects rendered behavior, routing, interaction, authentication handoff, or runtime integration.

See `TESTING.md` for the authoritative verification strategy.

## 8. Current Control Model

- Founder: final product/architecture authority
- Obsidian Second Brain: durable knowledge/context authority
- GitHub: implementation/project authority
- Hermes / FreeBuff: execution agents

The current task contract comes from the GitHub Issue. Accepted architecture and invariants must be preserved unless explicitly changed.

## 9. Context Freshness

This document describes the current map, not historical evolution.

When it conflicts with current code or an accepted decision:

1. inspect the implementation;
2. inspect `INVARIANTS.md`;
3. inspect `DECISIONS.md`;
4. inspect `ARCHITECTURE.md);
5. update this document if the current map has materially changed.

Historical documents under `options-dashboard-project/docs/` remain evidence and should not be treated as current truth without confirmation.

## 10. Navigation Rule

Use this file to orient yourself. Do not turn it into a duplicate of the detailed documents.

For detail:

- architecture → `ARCHITECTURE.md`
- security → `SECURITY.md`
- data → `DATA.md`
- testing → `TESTING.md`
- decisions → `DECISIONS.md`
- invariants → `INVARIANTS.md`
- workflow → `PROJECT-CONTROL.md`
