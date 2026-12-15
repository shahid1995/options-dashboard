"""Re-encrypt every stored broker credential under the current key.

This is the second half of the TOKEN_ENCRYPTION_KEY rotation procedure
(see app/crypto.py). The order below is READER-FIRST and is mandatory:
an instance that cannot decrypt a value must never be served a value
written under a key or format it does not accept. Deploying the new
code and swapping the current key in one step is UNSAFE and prohibited.

Staged sequence (no step may be skipped or reordered):

1. DEPLOY READER-COMPATIBLE CODE, WRITES STILL LEGACY. Deploy the
   multi-key reader (accepts legacy and v2 reads) to EVERY instance,
   with the ORIGINAL current key unchanged and
   TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED still False (the default).
   While the gate is False, new writes stay in the legacy-compatible
   bare-Fernet format that a not-yet-upgraded reader sharing the same
   current key can still decrypt. Prove every serving instance runs
   the new code (version/build check) before proceeding. Now every
   reader accepts legacy and v2 formats.
2. STAGE THE NEW KEY AS DECRYPT-ONLY. On every instance, add the NEW
   key to TOKEN_ENCRYPTION_KEY_PREVIOUS (decrypt-only) while RETAINING
   the old key as TOKEN_ENCRYPTION_KEY (current). Restart/reload so the
   configuration is live everywhere. Every instance now accepts both
   keys for reading, and still writes under the old key only.
3. VERIFY BOTH-KEY READS. Confirm (job dry-run and/or health checks)
   that every instance accepts ciphertext under both keys before any
   promotion. Do not promote on assumption.
4. PROMOTE THE NEW KEY. Only now set TOKEN_ENCRYPTION_KEY to the new
   key and TOKEN_ENCRYPTION_KEY_PREVIOUS to the old key (decrypt-only).
   Restart/reload every instance. New writes go out under the new key;
   every reader still accepts old-key values through the previous-key
   path.
5. ENABLE V2 WRITES (optional, last). Only after ALL serving instances
   are proven to support v2 reads, set
   TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED=True. Until then writes stay
   legacy-format, which every reader (old and new) can decrypt under
   the accepted keys. Never enable this while a legacy (pre-v2) reader
   still serves.
6. RUN THIS JOB (dry-run first, then --apply). It rewrites every stale
   value, verifies each rewrite by decrypting it back under the new
   key alone, and commits incrementally per row so an interrupted run
   can simply be re-run. Rewrites are written in v2 format by this job
   (force_v2) — safe only because steps 1-4 proved every reader
   accepts both keys and both formats.
7. RESTART/RECONCILE OLD WRITERS, THEN FINAL SCAN + RECOUNT. Any
   instance that could still write under the old key (old code, or
   configuration not yet promoted) must be restarted/reconciled;
   run the job again and require its independent recount to report
   stale_remaining=0 (see "Why a second run is required" below).
8. CLEAR THE PREVIOUS KEY — only on an exit-0 report whose
   independent recount found zero stale values with that key still
   listed, and only once no instance can write under it. Restart to
   apply. Never clear it before.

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
value as ``conflicts`` without touching it. The newer credential is
never overwritten. This works the same on PostgreSQL and SQLite: in
both, one UPDATE is atomic and the compare-and-swap happens inside
the statement, not between two reads.

Memory bound: snapshot and recount reads are paged with KEYSET
pagination (``WHERE pk > :last_pk ORDER BY pk LIMIT _BATCH_SIZE``,
``_BATCH_SIZE`` rows at a time), so memory stays bounded by one batch of
ciphertexts regardless of table size, and inserts/deletes before the
cursor cannot shift the window and skip rows (OFFSET pagination could,
misleadingly reporting success). A row inserted behind the cursor
during the rewrite pass is not rewritten by that pass but IS counted
by the independent keyset recount, which starts again from the first
key, so ``stale_remaining`` cannot miss it; a re-run finishes it. Rows
inserted ahead of the cursor are processed in this run. Every rewrite
still pins the exact value read, so nothing is ever corrupted.

Performance penalty during the window: every read of a value written
under a previous key first pays a failed current-key derivation
(PBKDF2-HMAC-SHA256, 480,000 iterations; legacy derivations are cached
per key, each v2 salt is derived once) before the previous-key
derivation succeeds. Run this job promptly after configuring the
previous key (and the required second run promptly after old instances
stop) so the window — and its slower decrypts — stays short.

Per-value commits also bound the damage of a crash: each successful
rewrite is durable before the next value is processed. A crash loses
at most the value in flight, and a re-run finishes the rest. Two job
invocations running at once are safe for the same reason: both may
read the same stale value, but only the first conditional update
matches; the second matches zero rows and re-reads.

Why a second run is required after old instances stop
-----------------------------------------------------
Instances running new code write under the current (new) key, so the
job only has to run once. An instance still on pre-promotion
configuration keeps writing under its own current (old) key during
the window. Those writes are valid, but a job run that finishes
cannot see writes that happen after it finishes. The operator
sequence is therefore: staged promotion (steps 1-4 above) -> run
job --apply -> restart/reconcile every instance so no old-current
writer remains -> run job --apply again -> independent recount
zero stale -> clear previous.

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
   appears ONLY in the previous (decrypt-only) slot. Follow the same
   reader-first staging as the normal rotation if any instance cannot
   yet read every listed key. Restart every instance; new writes go
   out under F (legacy format while the v2-write gate is False).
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
   multi-key-aware build.

   KEY COMPATIBILITY IS NOT FORMAT COMPATIBILITY. is_current_key_value()
   (and this job's zero-stale recount) proves only that every value
   decrypts under the CURRENT key through the supported multi-format
   parser. That parser accepts BOTH the legacy bare-Fernet format and
   the v2 envelope, so a zero-stale result does NOT prove that a
   pre-v2 reader understands the stored formats. This job rewrites
   with force_v2=True, so after ANY rewrite a pre-v2 reader (the
   Day-35 build) cannot decrypt v2 envelopes even when its key is
   exactly the current key. A zero-stale current-key scan must NEVER
   be used to authorize redeploying a pre-v2 build after the job has
   written even one v2 value.

   The ONLY permitted pre-v2 rollback is BEFORE the v2 boundary is
   crossed — that is, before this job has rewritten even one value
   (equivalently: no v2 envelope exists in any of the seven columns
   AND every non-empty value is legacy bare-Fernet that decrypts
   under the older build's exact key). --apply moves whatever it
   rewrites across that boundary permanently: from the first
   rewritten value onward, downgrade to a pre-v2 build is prohibited
   and recovery is forward-only, with a multi-key/v2-aware build
   and a fresh fallback key (never the compromised key restored).
   The read-only preflight below (``--check-legacy-format``) proves
   this condition with counts only; a normal current-key-only scan
   cannot.

Ordering rule for removing a previous key: a key may leave the
previous list only after the job exits 0 with that key still listed
AND every instance that could write under it is stopped or already
switched. Removing it earlier makes values written under it
unreadable, and no later step can recover them.

Database identities (finding H)
------------------------------
This job uses TWO configured identities, and a shell running it needs
both available (PostgreSQL):

- TARGET PROOF uses the migrator identity
  (``STRIKENOVA_MIGRATION_DATABASE_URL``). :func:`app.db.prove_runtime_target`
  builds (and immediately disposes) a migration-identity engine, which
  installs and verifies the logical PostgreSQL target signature.
  That connection is proof-only for this job: it performs no DDL here
  and is never used to read or write credential rows. It is still
  required — ``assert_guarded_migration_configuration`` rejects a
  missing or same-as-runtime migration URL fail-closed.
- ROW READS AND CONDITIONAL UPDATES use the runtime identity
  (``DATABASE_URL``) through the runtime engine / ``SessionLocal``.
  This job performs DML only (SELECT + conditional UPDATE of the
  credential columns); it runs no DDL.

Runtime DML privileges do NOT imply migrator privileges. Column-level
grants, if used, must cover EVERY column this job touches — not only
the seven credential columns:

- SELECT on the primary key (``id``) of ``broker_connections``,
  ``broker_tokens`` and ``broker_authorizations``: the keyset-paged
  snapshot reads ``id`` plus the credential columns, ordered by ``id``
  (a grant limited to the seven credential columns alone cannot run
  the snapshot).
- SELECT on the seven credential columns (listed above).
- UPDATE on the seven credential columns.
- UPDATE on ``updated_at`` on ``broker_connections`` and
  ``broker_authorizations``: ``--apply`` sets ``updated_at`` on each
  rewritten row (Core UPDATEs do not fire the ORM ``onupdate``), so
  apply also needs UPDATE on those two timestamp columns.
  ``broker_tokens`` has no ``updated_at`` and needs none.

Simpler and recommended: grant table-level DML (SELECT/UPDATE on the
three tables) as documented for the runtime role in ``DATA.md``
("DML only: SELECT / INSERT / UPDATE / DELETE on all 53 tables").
Keep the runtime and migrator identities separate: the migrator
identity is the guarded owner-side identity used for schema work and
for the target proof above. Never substitute one for the other, and
never run this job with the migrator connection as the row-update
identity. On SQLite there is no target proof and the migration URL
is not consulted.

Dry-run classification (finding I)
---------------------------------
A dry-run performs NO writes but classifies every non-empty stale
value truthfully: it attempts a value-free decryption check (the
plaintext is not retained or logged) so undecryptable/malformed rows
are reported under ``undecryptable`` instead of being silently
counted as merely stale. ``safe_to_clear_previous_key`` is therefore
never certified from a dry-run that skipped decryption.

Pre-scan configuration validation (finding J)
--------------------------------------------
``run()`` validates the current key (and parses the previous-key
list) BEFORE scanning any row. A missing/invalid current key or a
malformed previous-key setting fails closed with a non-zero exit
and no report certifying safety — including on an empty database,
where per-value checks would never run. A configuration error is
never converted into a zero previous-key count.

Usage::

    python -m app.tools.rotate_token_encryption_key            # dry-run
    python -m app.tools.rotate_token_encryption_key --apply    # rewrite
    python -m app.tools.rotate_token_encryption_key --check-legacy-format
        # read-only: prove pre-v2 format compatibility (see above)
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
    public :func:`app.db.prove_runtime_target` helper (which reuses the
    same guarded construction the migration CLI uses), then serves the
    runtime engine. On SQLite there is no such proof and the factory is
    returned unchanged.

    Identity separation is preserved: this job connects with the runtime
    identity (DATABASE_URL) for row reads/updates — DML only, no DDL,
    never the owner/migrator role as the row identity. The migrator
    connection is additionally required for the target proof (see the
    module docstring, "Database identities").
    """
    from app.db import SessionLocal, engine, prove_runtime_target

    if getattr(engine.dialect, "name", "") != "sqlite":
        prove_runtime_target()
    return SessionLocal


def _reencrypt_value(value: str) -> str | None:
    """Return a verified rewrite of one stale value, or None.

    The plaintext is held in memory only. The rewrite is proven to
    decrypt under the current key alone before it is returned.

    Verification is deliberately a SINGLE current-key check: ``encrypt``
    writes under the current key only, and ``is_current_key_value``
    already proves the rewrite decrypts under the current key alone.
    The previous second ``decrypt(rewritten) != plaintext`` round-trip
    used the full multi-key decrypt, so it would have passed even for a
    value (incorrectly) encrypted under a previous key, while repeating
    the same PBKDF2 work; it was defence-in-depth only against a future
    weakening of ``is_current_key_value``. One current-key proof is the
    complete contract here.

    Rewrites use ``force_v2=True``: by the time this job runs, the
    staged sequence has proven every reader accepts both keys and both
    formats, so a v2 envelope is safe to write. Request paths never
    force v2 (see app/crypto.encrypt and the v2-write gate).

    A rewrite VERIFICATION failure (the rewritten value does not
    prove current-key) returns the empty string as a distinct
    sentinel. A decryption failure of the stored value itself
    returns None. The caller counts the two cases separately.
    """
    from app.crypto import decrypt, encrypt, is_current_key_value

    try:
        plaintext = decrypt(value)
    except InvalidToken:
        # Includes values whose payload is not text: decrypt() reports
        # those as InvalidToken, so one such row is counted
        # undecryptable here instead of aborting the whole scan.
        return None
    rewritten = encrypt(plaintext, force_v2=True)
    if not is_current_key_value(rewritten):
        # Verification failure: decrypted fine, but the rewrite does
        # not prove current-key. Distinct sentinel; see docstring.
        return ""
    return rewritten
#: so a large table is processed in bounded memory (one batch of
#: ciphertexts at a time) instead of one full-table snapshot, and
#: concurrent inserts/deletes before the cursor cannot shift the
#: window (as LIMIT/OFFSET could) and skip a row. A row inserted
#: behind the cursor is missed by the rewrite pass but counted by the
#: recount and finished by the required re-run; it is never corrupted.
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
                "    stale_remaining": 0,
                "undecryptable": 0,
                "write_verification_failed": 0,
                "conflicts": 0,
                "unexpected_matches": 0,
                "rewritten": 0,
            }
            # Keyset-paged snapshot: read (pk, columns...) in bounded
            # batches ordered by primary key, continuing from the last
            # processed key (WHERE pk > last_pk). Deterministic PK
            # ordering plus a key cursor means inserts/deletes before
            # the cursor cannot shift the window and skip a row the way
            # LIMIT/OFFSET could. No ORM objects are held or mutated, so
            # nothing stale can be flushed back. Rows inserted behind
            # the cursor are not rewritten by this pass but ARE counted
            # by the independent keyset recount below (which restarts
            # from the first key) and finished by the required re-run;
            # rows inserted ahead of the cursor are processed here.
            last_pk = None
            while True:
                query = db.query(
                    pk_attr, *[getattr(model, name) for name in columns]
                ).order_by(pk_attr)
                if last_pk is not None:
                    query = query.filter(pk_attr > last_pk)
                batch = query.limit(_BATCH_SIZE).all()
                if not batch:
                    break
                stats["rows"] += len(batch)
                last_pk = batch[-1][0]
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
                            # Truthful dry-run (finding I): classify the
                            # stale value WITHOUT writing. A value-free
                            # decryption probe distinguishes a decryptable
                            # previous-key value (would be rewritten)
                            # from an undecryptable/malformed one. The
                            # plaintext is not retained, logged or
                            # returned; only the counter outcome is kept.
                            # decrypt() also rejects non-UTF-8 payloads as
                            # InvalidToken, so those classify here too.
                            from app.crypto import decrypt as _crypto_decrypt

                            try:
                                _crypto_decrypt(value)
                            except InvalidToken:
                                stats["undecryptable"] += 1
                            continue
                        rewritten = _reencrypt_value(value)
                        if rewritten is None:
                            # Stored value could not decrypt: corrupt
                            # or previous-key-absent row.
                            stats["undecryptable"] += 1
                            continue
                        if rewritten == "":
                            # Decrypted fine but the rewrite did not
                            # verify under the current key -- a real
                            # write defect, not a corrupt row. Counted
                            # separately so the operator can tell
                            # them apart; the row stays stale and the
                            # recount keeps safe_to_clear False.
                            stats["write_verification_failed"] += 1
                            continue
                        column_attr = getattr(model, column)
                        update_values: dict = {column: rewritten}
                        # Set updated_at explicitly (unverified CodeRabbit
                        # finding): BrokerConnection and BrokerAuthorization
                        # declare onupdate on updated_at. A Core UPDATE does
                        # not fire ORM onupdate, so without this the column
                        # would silently keep its old value even though the
                        # row changed. Setting it here matches what an ORM
                        # write would record. BrokerToken has no such column
                        # and is left untouched.
                        if hasattr(model, "updated_at"):
                            from datetime import datetime, timezone

                            update_values["updated_at"] = datetime.now(timezone.utc)
                        result = db.execute(
                            update(model.__table__)
                            .where(pk_attr == pk_value)
                            .where(column_attr == value)
                            .values(update_values)
                        )
                        if result.rowcount is not None and result.rowcount < 0:
                            # Unknown rowcount (driver-dependent -1): do
                            # not guess. Commit the conditional update
                            # (its WHERE still pins pk + old value) and
                            # verify by re-reading the row below via the
                            # recount; a changed/missing value is then
                            # counted honestly instead of as an anomaly.
                            db.commit()
                            stats["rewritten"] += 1
                        elif result.rowcount == 1:
                            db.commit()
                            stats["rewritten"] += 1
                        elif result.rowcount == 0:
                            # Zero matched rows: a competing writer changed
                            # this value after the snapshot read. Do not
                            # retry blindly; the newer credential stays.
                            db.rollback()
                            stats["conflicts"] += 1
                        else:
                            # Unreachable by schema: the WHERE pins a unique
                            # primary key, so rowcount cannot exceed 1. If a
                            # driver/schema anomaly ever produced it, count it
                            # ONLY here -- a dedicated unexpected_matches
                            # counter, not conflicts (no competing write is
                            # proven) and not undecryptable (the value did
                            # decrypt) -- roll back, and fail closed via the
                            # exit-code rule in run().
                            db.rollback()
                            stats["unexpected_matches"] += 1
                if len(batch) < _BATCH_SIZE:
                    break

            # Recount from stored state in a fresh read, so the report
            # proves what the database holds now, including any competing
            # write or newly inserted row that landed during this run.
            # The recount independently re-walks the COMPLETE applicable
            # dataset with its own keyset cursor starting from the first
            # key (bounded memory, same batch size), so a stale row
            # inserted behind the rewrite cursor -- or any row the
            # rewrite pass somehow missed -- is still counted in
            # stale_remaining. safe_to_clear_previous_key therefore
            # cannot be true while such a row exists; the required
            # re-run (after old writers stop) finishes it.
            db.close()
            db = session_factory()
            remaining = 0
            recount_last_pk = None
            while True:
                recount_query = db.query(
                    pk_attr, *[getattr(model, name) for name in columns]
                ).order_by(pk_attr)
                if recount_last_pk is not None:
                    recount_query = recount_query.filter(
                        pk_attr > recount_last_pk
                    )
                recount_batch = recount_query.limit(_BATCH_SIZE).all()
                if not recount_batch:
                    break
                recount_last_pk = recount_batch[-1][0]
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
    # Pre-scan configuration validation (finding J): prove the current
    # key exists and the previous-key setting parses BEFORE touching any
    # row. On an empty database per-value checks would never run, so
    # without this boundary a missing current key could still produce
    # safe_to_clear_previous_key=true. Fail closed here instead; a
    # configuration error is never converted into a zero previous-key
    # count (see previous_count below, derived from the validated keys).
    from app.crypto import _configured_keys

    _configured_keys()  # raises ValueError (value-free) on bad config
    previous_count = len(_configured_keys()) - 1
    tables = _scan(factory, apply=apply)
    total_stale_remaining = sum(t["stale_remaining"] for t in tables.values())
    total_undecryptable = sum(t["undecryptable"] for t in tables.values())
    total_write_verification_failed = sum(
        t["write_verification_failed"] for t in tables.values()
    )
    total_conflicts = sum(t["conflicts"] for t in tables.values())
    total_unexpected = sum(t.get("unexpected_matches", 0) for t in tables.values())
    # safe_to_clear_previous_key is true only when the independent
    # complete recount found zero stale values AND no undecryptable,
    # conflict, or unexpected-match event occurred. It is never derived
    # from the rewrite pass alone, so a row inserted behind the keyset
    # cursor during the run still blocks clearing the previous key
    # (the recount counts it) until a re-run finishes it.
    safe = (
        total_stale_remaining == 0
        and total_undecryptable == 0
        and total_write_verification_failed == 0
        and total_conflicts == 0
        and total_unexpected == 0
    )
    report = {
        "mode": "apply" if apply else "dry-run",
        "previous_keys_configured": previous_count,
        "tables": tables,
        "stale_remaining": total_stale_remaining,
        "undecryptable": total_undecryptable,
        "write_verification_failed": total_write_verification_failed,
        "conflicts": total_conflicts,
        "unexpected_matches": total_unexpected,
        "safe_to_clear_previous_key": safe,
    }
    code = 0 if safe else 1
    return report, code


def _check_legacy_format(session_factory) -> dict:
    """Read-only pre-v2 downgrade preflight. Counts only, no writes.

    Proves the ONLY condition under which a pre-v2 (Day-35) reader may
    be redeployed: every non-empty value across all seven credential
    columns is legacy bare-Fernet (no ``v2:`` prefix, no unknown
    version) AND decrypts under the CURRENT key alone. A v2 envelope
    under the same key still fails: key compatibility is not format
    compatibility, and the ordinary ``is_current_key_value()`` recount
    accepts v2, so it can never prove this.

    Reads are keyset-paged like the rotation scan. The plaintext from
    the decryption probe is discarded immediately and never retained,
    logged, or returned; the report carries counts only.
    """
    from cryptography.fernet import InvalidToken as _InvalidToken

    from app.crypto import _configured_keys, _legacy_fernet_for
    from app.identity import BrokerAuthorization, BrokerConnection, BrokerToken

    current_key = _configured_keys()[0]
    legacy_fernet = _legacy_fernet_for(current_key)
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
                "legacy_compatible": 0,
                "v2_envelope": 0,
                "unknown_or_malformed": 0,
                "undecryptable": 0,
                "write_verification_failed": 0,
            }
            last_pk = None
            while True:
                query = db.query(
                    pk_attr, *[getattr(model, name) for name in columns]
                ).order_by(pk_attr)
                if last_pk is not None:
                    query = query.filter(pk_attr > last_pk)
                batch = query.limit(_BATCH_SIZE).all()
                if not batch:
                    break
                stats["rows"] += len(batch)
                last_pk = batch[-1][0]
                for _pk, *values in batch:
                    for value in values:
                        if not value:
                            continue
                        stats["values"] += 1
                        if value.startswith("v2:"):
                            stats["v2_envelope"] += 1
                            continue
                        version, sep, _rest = value.partition(":")
                        if sep and version.startswith("v") and version[1:].isdigit():
                            # A versioned envelope that is not exactly
                            # v2 (v2 handled above): unknown format,
                            # fail closed, never a pre-v2 pass.
                            stats["unknown_or_malformed"] += 1
                            continue
                        try:
                            legacy_fernet.decrypt(value.encode("utf-8"))
                        except (_InvalidToken, UnicodeEncodeError):
                            # InvalidToken: not a current-key legacy
                            # value. UnicodeEncodeError: not encodable
                            # text (e.g. lone surrogates) -- mirror
                            # is_current_key_value(): a per-value
                            # failure, counted undecryptable, never an
                            # abort of the whole preflight.
                            stats["undecryptable"] += 1
                            continue
                        stats["legacy_compatible"] += 1
                if len(batch) < _BATCH_SIZE:
                    break
            tables[table] = stats
        return tables
    finally:
        db.close()


def run_legacy_format_check(session_factory=None) -> tuple[dict, int]:
    """Run the pre-v2 downgrade preflight. Exit 0 only if fully compatible.

    Distinct from :func:`run`: this never writes, never rewrites, and
    its exit code certifies FORMAT compatibility for a pre-v2 reader,
    not safety to clear the previous key.
    """
    factory = session_factory or _session_factory()
    from app.crypto import _configured_keys

    _configured_keys()  # fail closed on bad key config before any row read
    tables = _check_legacy_format(factory)
    incompatible = sum(
        t["v2_envelope"] + t["unknown_or_malformed"] + t["undecryptable"]
        for t in tables.values()
    )
    total_values = sum(t["values"] for t in tables.values())
    total_legacy = sum(t["legacy_compatible"] for t in tables.values())
    compatible = incompatible == 0 and total_legacy == total_values
    report = {
        "mode": "legacy-format-check",
        "tables": tables,
        "values": total_values,
        "legacy_compatible": total_legacy,
        "incompatible": incompatible,
        "pre_v2_downgrade_permitted": compatible,
    }
    return report, 0 if compatible else 1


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
    parser.add_argument(
        "--check-legacy-format",
        action="store_true",
        help=(
            "read-only pre-v2 downgrade preflight: report whether EVERY "
            "non-empty value across all seven columns is legacy "
            "bare-Fernet decryptable under the current key (counts only, "
            "no writes). Exit 0 only if no v2 envelope, unknown format, "
            "or undecryptable value exists. This is NOT the ordinary "
            "current-key recount and does not authorize clearing keys."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.check_legacy_format:
            if args.apply:
                print(
                    json.dumps(
                        {"mode": "legacy-format-check", "error": "--apply conflicts with --check-legacy-format"},
                        sort_keys=True,
                    ),
                    file=sys.stderr,
                )
                return 1
            report, code = run_legacy_format_check()
        else:
            report, code = run(apply=args.apply)
    except Exception as exc:  # noqa: BLE001 - sanitized boundary, below
        # Never echo exception text: a database/driver error can quote a
        # connection string. Type only.
        print(
            json.dumps(
                {
                    "mode": "legacy-format-check"
                    if args.check_legacy_format
                    else ("apply" if args.apply else "dry-run"),
                    "error": type(exc).__name__,
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, sort_keys=True, default=str))
    return code


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
