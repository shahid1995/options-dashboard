"""Re-encrypt every stored broker credential under the current key.

This is the second half of the TOKEN_ENCRYPTION_KEY rotation procedure
(see app/crypto.py). Rotation is safe only in this order:

1. Deploy code containing the multi-key read path to EVERY instance.
   An instance still running old code writes values under the old key
   only; those values are correct and decryptable during the window,
   but the job must not finish until they are gone (see "Why a second
   run is required" below).
2. Set TOKEN_ENCRYPTION_KEY to the NEW key and
   TOKEN_ENCRYPTION_KEY_PREVIOUS to a comma-separated list containing
   the OLD key. Restart. New values are written under the new key; old
   values still decrypt through the previous-key read path.
3. Run this job (default dry-run first, then --apply). It rewrites every
   stale value under the new key, verifies each rewrite by decrypting it
   back under the new key alone, and commits incrementally per row so
   an interrupted run can simply be re-run.
4. Only when the job reports ``stale_remaining=0`` everywhere, clear
   TOKEN_ENCRYPTION_KEY_PREVIOUS and restart. Never clear it before.

The job never prints a plaintext value, a ciphertext, a ciphertext
fingerprint, a key, or a connection string. Reports carry counts only,
so a report cannot be used to correlate stored values across runs.

Rows covered (verified against app/identity.py and every encrypt()
call site in app/ — these seven columns are the complete set):

- broker_connections: broker_api_key_encrypted,
  broker_api_secret_encrypted, broker_analytics_token_encrypted
- broker_tokens: broker_token_encrypted, broker_refresh_token_encrypted
- broker_authorizations: access_token_encrypted, refresh_token_encrypted

Concurrency (why a plain ORM update is not enough)
--------------------------------------------------
The first version of this job loaded rows, changed the objects, and
committed at the end of each table. If a user updated a credential
while the job held a stale copy, the job's commit overwrote the newer
credential with a re-encrypted copy of the old plaintext. That loss is
silent. Row locking on read does not fix it either: it only serializes
writers that also lock, and the application does not lock these rows
when it writes a credential.

This version prevents the loss with a conditional update per value::

    UPDATE <table> SET <column> = <new ciphertext>
    WHERE id = :id AND <column> = :exact value read

The database applies the write only if the stored value is still the
exact value the job read. If a user changed the credential in between,
the stored value differs, zero rows match, and the job counts the
value as     ``conflicts`` without touching it. The newer credential is
never overwritten. This works the same on PostgreSQL and SQLite: in
both, one UPDATE is atomic and the compare-and-swap happens inside
the statement, not between two reads.

Memory bound: snapshot and recount reads are paged (LIMIT/OFFSET
ordered by primary key, ``_BATCH_SIZE`` rows at a time; the recount
streams with ``yield_per``), so memory stays bounded by one batch of
ciphertexts regardless of table size. A row inserted behind the page
cursor during a run is missed by that run's rewrite pass but counted
by the recount and finished by the required re-run; it is never
corrupted, because every rewrite still pins the exact value read.

Per-value commits also bound the damage of a crash: each successful
rewrite is durable before the next value is processed. A crash loses
at most the value in flight, and a re-run finishes the rest. Two job
invocations running at once are safe for the same reason: both may
read the same stale value, but only the first conditional update
matches; the second matches zero rows and re-reads.

Why a second run is required after old instances stop
-----------------------------------------------------
Instances running new code write under the new key, so the job only
has to run once. Instances still running OLD code keep writing under
the old key during the window. Those writes are valid, but a job run
that finishes cannot see writes that happen after it finishes. The
operator sequence is therefore:

  deploy new code everywhere -> set new current + old previous ->
  run job --apply -> restart every instance (no old-code instance
  remains) -> run job --apply again -> zero stale -> clear previous.

The second run also proves the first result: it rewrites nothing and
exits 0. The report's ``conflicts`` count tells the operator whether a
competing write happened during a run; a non-zero conflict count is
not corruption, it means "run again after the writers settle".

A value that decrypts under no configured key (corrupt, or written
under a key that is no longer listed) is left untouched and counted as
undecryptable; the job still exits 1 so the operator must fix the key
list before clearing the previous key. Empty/NULL values are not stale.

Idempotent: values already under the current key are skipped, so
re-running after a partial failure finishes only what remains.

Rollback after the rotation was applied (read before operating)
----------------------------------------------------------------
The previous key was EXPOSED. It is treated as compromised and must
NEVER be restored as the current encrypting key, for any reason. To
roll back the application after values were rewritten under the new
key, roll forward to a fresh fallback key instead:

1. Stop writes. Take every instance out of service (or make it refuse
   new broker-credential writes). Note in-flight sessions and OAuth
   states: an instance restart drops in-memory sessions and unsigned
   memory caches; signed OAuth state expires within its 10-minute
   lifetime. Users simply sign in again. Never try to preserve a
   session across a key change by keeping the compromised key live.
2. Generate a FRESH fallback key (F). Configure every instance with
   TOKEN_ENCRYPTION_KEY=F and TOKEN_ENCRYPTION_KEY_PREVIOUS listing
   BOTH keys that may still encrypt stored values (the compromised old
   key and the new key from the failed rotation). The compromised key
   appears ONLY in the previous (decrypt-only) slot. Restart every
   instance; new writes go out under F.
3. Run this job (dry-run, then --apply). It rewrites every value not
   under F (values under either previous key included) under F, one
   conditional update per value, commit per value. A crash or a failed
   verification leaves some values stale; the exit code is 1 and the
   previous keys stay configured. Fix the cause and re-run. Nothing is
   half-rewritten in a way that loses a newer user value: a conflict
   means the stored value changed, the update matched zero rows, and
   the newer value stays.
4. Run --apply again after any interruption. Exit 0 (zero stale,
   zero undecryptable, zero conflicts) proves every stored value
   decrypts under F alone.
5. Verify with the F key alone (clear the previous list in a test
   configuration first, or rely on the job's is-current check): every
   credential must decrypt under F. Only then remove keys from
   TOKEN_ENCRYPTION_KEY_PREVIOUS, one at a time, starting with the
   compromised key. A key may be removed only when the job has exited
   0 with that key still listed and no instance can write under it
   any more (old-code instances write under their own configured
   current key: confirm none remains before removing the last
   previous key that such an instance could use).
6. Point of no application downgrade: once any value has been
   rewritten under a key that an older application version does not
   know as its current key, that older version cannot read it. There
   is no supported downgrade to a build whose single key differs
   from the current key, and no code path may resurrect the
   compromised key as current. Recovery after that point is always
   forward: pick the next fresh key, run the steps above, deploy a
   multi-key-aware build. An older build may be redeployed only if
   every stored value still decrypts under its key, which the job
   with that build's key set as current must prove first (zero
   stale, exit 0). Never assume it.

Ordering rule for removing a previous key: a key may leave the
previous list only after the job exits 0 with that key still listed
AND every instance that could write under it is stopped or already
switched. Removing it earlier makes values written under it
unreadable, and no later step can recover them.

Usage::

    python -m app.tools.rotate_token_encryption_key            # dry-run
    python -m app.tools.rotate_token_encryption_key --apply    # rewrite
"""

from __future__ import annotations

import argparse
import json
import sys

from cryptography.fernet import InvalidToken
from sqlalchemy import update

#: (table, primary-key column, (encrypted columns...)) — the complete
#: encrypted-credential inventory (seven columns, three tables).
_ROTATION_SURFACE = (
    ("broker_connections", "id", ("broker_api_key_encrypted", "broker_api_secret_encrypted", "broker_analytics_token_encrypted")),
    ("broker_tokens", "id", ("broker_token_encrypted", "broker_refresh_token_encrypted")),
    ("broker_authorizations", "id", ("access_token_encrypted", "refresh_token_encrypted")),
)


def _session_factory():
    """Session factory bound to the target-proven runtime engine.

    On PostgreSQL the runtime identity may only serve queries after the
    guarded configuration proof has run in this process (app.db installs
    that proof when the migration engine is built). A bare SessionLocal()
    in a fresh operator process is therefore refused by the engine's own
    guard, which is correct. This job proves the target first through the
    same path the migration CLI uses (app.migrate bootstrap-lease engine
    construction), then serves the runtime engine. On SQLite there is no
    such proof and the factory is returned unchanged.

    Identity separation is preserved: this job connects with the runtime
    identity (DATABASE_URL) and only UPDATEs credential columns. It runs
    no DDL and never assumes the owner or migrator role.
    """
    from app.db import SessionLocal, _migration_engine, engine

    if getattr(engine.dialect, "name", "") != "sqlite":
        _migration_engine().dispose()
    return SessionLocal


def _reencrypt_value(value: str) -> str | None:
    """Return a verified rewrite of one stale value, or None.

    The plaintext is held in memory only. The rewrite is proven to
    decrypt under the current key alone before it is returned.
    """
    from app.crypto import decrypt, encrypt, is_current_key_value

    try:
        plaintext = decrypt(value)
    except InvalidToken:
        return None
    rewritten = encrypt(plaintext)
    if not is_current_key_value(rewritten):
        return None
    if decrypt(rewritten) != plaintext:
        return None
    return rewritten


#: Row count per batch. Snapshot reads are paged with LIMIT/OFFSET
#: ordered by primary key, so a large table is processed in bounded
#: memory (one batch of ciphertexts at a time) instead of one full-table
#: snapshot. A row inserted after its batch position is missed by this
#: run and found by the recount/re-run; it is never corrupted.
_BATCH_SIZE = 500


def _scan(session_factory, *, apply: bool) -> dict:
    """Walk the rotation surface once. Returns the value-free report rows.

    Reads use short-lived queries with no long-held transaction. In apply
    mode each stale value is rewritten with ONE conditional UPDATE whose
    WHERE clause pins the primary key and the exact ciphertext just read
    (compare-and-swap). A competing user write changes the stored value,
    the update matches zero rows, and the newer credential survives;
    the value is counted as a conflict for the operator. Each successful
    rewrite commits immediately, so a crash loses at most one value in
    flight and a re-run resumes safely.
    """
    from app.crypto import is_current_key_value
    from app.identity import BrokerAuthorization, BrokerConnection, BrokerToken

    models = {
        "broker_connections": BrokerConnection,
        "broker_tokens": BrokerToken,
        "broker_authorizations": BrokerAuthorization,
    }
    tables: dict[str, dict] = {}
    db = session_factory()
    try:
        for table, pk_column, columns in _ROTATION_SURFACE:
            model = models[table]
            pk_attr = getattr(model, pk_column)
            stats = {
                "rows": 0,
                "values": 0,
                "already_current": 0,
                "stale": 0,
                "stale_remaining": 0,
                "undecryptable": 0,
                "conflicts": 0,
                "rewritten": 0,
            }
            # Paged snapshot: read (pk, columns...) in bounded batches
            # ordered by primary key. No ORM objects are held or
            # mutated, so nothing stale can be flushed back. Rows
            # inserted behind the page cursor are caught by the recount
            # below and by the required re-run; rows inserted ahead of
            # it are processed in this run like any other.
            offset = 0
            while True:
                batch = (
                    db.query(pk_attr, *[getattr(model, name) for name in columns])
                    .order_by(pk_attr)
                    .limit(_BATCH_SIZE)
                    .offset(offset)
                    .all()
                )
                if not batch:
                    break
                stats["rows"] += len(batch)
                offset += len(batch)
                for pk_value, *values in batch:
                    for column, value in zip(columns, values):
                        if not value:
                            continue
                        stats["values"] += 1
                        if is_current_key_value(value):
                            stats["already_current"] += 1
                            continue
                        stats["stale"] += 1
                        if not apply:
                            continue
                        rewritten = _reencrypt_value(value)
                        if rewritten is None:
                            stats["undecryptable"] += 1
                            continue
                        column_attr = getattr(model, column)
                        result = db.execute(
                            update(model.__table__)
                            .where(pk_attr == pk_value)
                            .where(column_attr == value)
                            .values({column: rewritten})
                        )
                        if result.rowcount == 1:
                            db.commit()
                            stats["rewritten"] += 1
                        elif result.rowcount == 0:
                            # Zero matched rows: a competing writer changed
                            # this value after the snapshot read. Do not
                            # retry blindly; the newer credential stays.
                            db.rollback()
                            stats["conflicts"] += 1
                        else:  # pragma: no cover - pk is unique by schema
                            db.rollback()
                            stats["conflicts"] += 1
                            stats["undecryptable"] += 1
                if len(batch) < _BATCH_SIZE:
                    break

            # Recount from stored state in a fresh read, so the report
            # proves what the database holds now, including any competing
            # write or newly inserted row that landed during this run.
            # Paged the same way as the snapshot (LIMIT/OFFSET by PK), so
            # the recount stays in bounded memory too; a stale value
            # inserted behind the page cursor is finished by the re-run.
            db.close()
            db = session_factory()
            remaining = 0
            recount_offset = 0
            while True:
                recount_batch = (
                    db.query(pk_attr, *[getattr(model, name) for name in columns])
                    .order_by(pk_attr)
                    .limit(_BATCH_SIZE)
                    .offset(recount_offset)
                    .all()
                )
                if not recount_batch:
                    break
                recount_offset += len(recount_batch)
                for _pk, *values_after in recount_batch:
                    for value_after in values_after:
                        if value_after and not is_current_key_value(value_after):
                            remaining += 1
                if len(recount_batch) < _BATCH_SIZE:
                    break
            stats["stale_remaining"] = remaining
            tables[table] = stats
        return tables
    except Exception:
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 - rollback is best-effort here
            pass
        raise
    finally:
        db.close()


def run(*, apply: bool, session_factory=None) -> tuple[dict, int]:
    """Run the scan. Returns (report, exit_code); 0 only if nothing stale.

    Exit 0 requires: zero stale values in stored state, zero
    undecryptable non-empty values seen, and zero conflicts. A conflict
    means a competing write landed during the run; exit non-zero and
    re-run after the writers settle. This is fail-closed on purpose:
    the operator clears the previous key only on an exit-0 report from
    a run with no old-code instance writing (see module docstring).
    """
    factory = session_factory or _session_factory()
    tables = _scan(factory, apply=apply)
    total_stale_remaining = sum(t["stale_remaining"] for t in tables.values())
    total_undecryptable = sum(t["undecryptable"] for t in tables.values())
    total_conflicts = sum(t["conflicts"] for t in tables.values())
    report = {
        "mode": "apply" if apply else "dry-run",
        "previous_keys_configured": _previous_key_count(),
        "tables": tables,
        "stale_remaining": total_stale_remaining,
        "undecryptable": total_undecryptable,
        "conflicts": total_conflicts,
        "safe_to_clear_previous_key": (
            total_stale_remaining == 0
            and total_undecryptable == 0
            and total_conflicts == 0
        ),
    }
    code = (
        0
        if (
            total_stale_remaining == 0
            and total_undecryptable == 0
            and total_conflicts == 0
        )
        else 1
    )
    return report, code


def _previous_key_count() -> int:
    try:
        from app.crypto import _configured_previous_keys

        return len(_configured_previous_keys())
    except Exception:
        return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.tools.rotate_token_encryption_key",
        description=(
            "Re-encrypt every stored broker credential under the current "
            "TOKEN_ENCRYPTION_KEY. Dry-run unless --apply is given."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually rewrite stale values (default: dry-run, no writes)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        report, code = run(apply=args.apply)
    except Exception as exc:  # noqa: BLE001 - sanitized boundary, below
        # Never echo exception text: a database/driver error can quote a
        # connection string. Type only.
        print(
            json.dumps(
                {"mode": "apply" if args.apply else "dry-run", "error": type(exc).__name__},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, sort_keys=True, default=str))
    return code


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
