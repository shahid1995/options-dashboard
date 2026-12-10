"""Re-encrypt every stored broker credential under the current key.

This is the second half of the TOKEN_ENCRYPTION_KEY rotation procedure
(see app/crypto.py). Rotation is safe only in this order:

1. Deploy code containing the multi-key read path.
2. Set TOKEN_ENCRYPTION_KEY to the NEW key and
   TOKEN_ENCRYPTION_KEY_PREVIOUS to a comma-separated list containing
   the OLD key. Restart. New values are written under the new key; old
   values still decrypt through the previous-key read path.
3. Run this job (default dry-run first, then --apply). It rewrites every
   stale value under the new key, verifies each rewrite by decrypting it
   back under the new key alone, and commits incrementally per table so
   an interrupted run can simply be re-run.
4. Only when the job reports ``stale_remaining=0`` everywhere, clear
   TOKEN_ENCRYPTION_KEY_PREVIOUS and restart. Never clear it before.

The job never prints a plaintext value, a ciphertext, a key, or a
connection string. Reports carry counts and SHA-256 fingerprints of the
stored ciphertext strings only (see app.crypto.fingerprint); a
fingerprint identifies a stored value without revealing it.

Rows covered:

- broker_connections: broker_api_key_encrypted,
  broker_api_secret_encrypted, broker_analytics_token_encrypted
- broker_tokens: broker_token_encrypted, broker_refresh_token_encrypted
- broker_authorizations: access_token_encrypted, refresh_token_encrypted

A value that decrypts under no configured key (corrupt, or written under
a key that is no longer listed) is left untouched and counted as
undecryptable; the job still exits 1 so the operator must fix the key
list before clearing the previous key. Empty/NULL values are not stale.

Idempotent: values already under the current key are skipped, so
re-running after a partial failure finishes only what remains.

Usage::

    python -m app.tools.rotate_token_encryption_key            # dry-run
    python -m app.tools.rotate_token_encryption_key --apply    # rewrite
"""

from __future__ import annotations

import argparse
import json
import sys

from cryptography.fernet import InvalidToken

#: (table, (columns...)) — every encrypted broker-credential column.
_ROTATION_SURFACE = (
    ("broker_connections", ("broker_api_key_encrypted", "broker_api_secret_encrypted", "broker_analytics_token_encrypted")),
    ("broker_tokens", ("broker_token_encrypted", "broker_refresh_token_encrypted")),
    ("broker_authorizations", ("access_token_encrypted", "refresh_token_encrypted")),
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
    """
    from app.db import SessionLocal, _migration_engine, engine

    url = engine.url.render_as_string(hide_password=False) if hasattr(engine, "url") else ""
    if not str(url).startswith("sqlite"):
        proof = _migration_engine()
        try:
            pass
        finally:
            proof.dispose()
    return SessionLocal


def _scan(session_factory, *, apply: bool) -> dict:
    """Walk the rotation surface once. Returns the value-free report rows.

    Each stale value is decrypted (old or new key), re-encrypted under the
    current key, and verified by decrypting under the current key alone
    before the row is marked dirty. Expected plaintext equality is checked
    in memory only; nothing about the value is returned or printed.
    Commits happen once per table, only in apply mode.
    """
    from app.crypto import decrypt, encrypt, fingerprint, is_current_key_value
    from app.identity import BrokerAuthorization, BrokerConnection, BrokerToken

    models = {
        "broker_connections": BrokerConnection,
        "broker_tokens": BrokerToken,
        "broker_authorizations": BrokerAuthorization,
    }
    tables: dict[str, dict] = {}
    db = session_factory()
    try:
        for table, columns in _ROTATION_SURFACE:
            model = models[table]
            rows = db.query(model).all()
            stats = {
                "rows": len(rows),
                "values": 0,
                "already_current": 0,
                "stale": 0,
                "stale_remaining": 0,
                "undecryptable": 0,
                "rewritten": 0,
            }
            fingerprints: list[str] = []
            for row in rows:
                for column in columns:
                    value = getattr(row, column, None)
                    if not value:
                        continue
                    stats["values"] += 1
                    if is_current_key_value(value):
                        stats["already_current"] += 1
                        continue
                    stats["stale"] += 1
                    try:
                        plaintext = decrypt(value)
                    except InvalidToken:
                        stats["undecryptable"] += 1
                        continue
                    if not apply:
                        continue
                    rewritten = encrypt(plaintext)
                    # Verify under the current key alone before writing.
                    if not is_current_key_value(rewritten):
                        stats["undecryptable"] += 1
                        continue
                    if decrypt(rewritten) != plaintext:
                        stats["undecryptable"] += 1
                        continue
                    setattr(row, column, rewritten)
                    stats["rewritten"] += 1
                    fingerprints.append(fingerprint(rewritten))
            if apply:
                # Re-count after the rewrite from stored state, so the
                # report proves what is in the database now, not what the
                # in-memory objects claim.
                db.commit()
                db.expire_all()
                rows_after = db.query(model).all()
                remaining = 0
                for row_after in rows_after:
                    for column in columns:
                        value_after = getattr(row_after, column, None)
                        if value_after and not is_current_key_value(value_after):
                            remaining += 1
                stats["stale_remaining"] = remaining
            else:
                stats["stale_remaining"] = stats["stale"] - stats["undecryptable"]
            tables[table] = stats
            if fingerprints:
                tables[table]["fingerprints"] = fingerprints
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

    Exit 0 requires every non-empty value to decrypt under the current
    key alone after this run completes.
    """
    factory = session_factory or _session_factory()
    tables = _scan(factory, apply=apply)
    total_stale_remaining = sum(t["stale_remaining"] for t in tables.values())
    total_undecryptable = sum(t["undecryptable"] for t in tables.values())
    report = {
        "mode": "apply" if apply else "dry-run",
        "previous_keys_configured": _previous_key_count(),
        "tables": tables,
        "stale_remaining": total_stale_remaining,
        "undecryptable": total_undecryptable,
        "safe_to_clear_previous_key": total_stale_remaining == 0,
    }
    code = 0 if (total_stale_remaining == 0 and total_undecryptable == 0) else 1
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
