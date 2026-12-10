"""Guarded migration operator CLI (ADR-017 §9.2 and §13.3).

Supported commands::

    python -m app.migrate upgrade head
    python -m app.migrate bootstrap-lease
    python -m app.migrate bootstrap-lease --close-barrier
    python -m app.migrate bootstrap-lease --upgrade-protocol N
    python -m app.migrate status

``upgrade`` is the only supported PostgreSQL migration path: it acquires the
lease, runs Alembic inside the protected transaction and releases. A bare
``alembic upgrade head`` against PostgreSQL fails closed in ``alembic/env.py``
because there is no lease admission and no way to prove ownership.

``upgrade`` applies the **schema only** — the Alembic chain plus the
ADR §8.3 topology/privilege step, in one leased transaction. It deliberately
does not run the startup exposure backfill: application startup does that
through ``app.db.init_db(post_migration_callback=run_startup_backfill)``, one
protected transaction per user under the same lease (runbook §3). The split is
intentional and safe. ``upgrade head`` is the bootstrap step of runbook §5.1
and §5.4 and must work on an empty database, where the runtime grants the
backfill depends on do not exist yet. The backfill is idempotent and
lease-guarded, so a schema-only CLI run followed by a normal application start
reaches the committed state a startup migration would have produced; running
it from the CLI as well would only repeat that work on every operator
invocation.

``bootstrap-lease`` installs the protocol objects on a genuinely empty
database or verifies an existing installation. Verification never changes the
installed protocol version; only ``--upgrade-protocol`` may, and only for a
declared authorized source. ``status`` is read-only.

A database that was migrated by the pre-lease legacy path cannot be adopted
in place: ``bootstrap-lease`` refuses when ``public.alembic_version`` already
exists, because from the catalog that state is indistinguishable from an
out-of-order install. See the runbook §5.2 for the operational consequence.

No command here ever prints a raw owner token or a connection string.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys

#: A URL with a scheme — the only shape a setup error can carry credentials
#: in. It is redacted rather than withholding the whole message, because the
#: part of a settings failure that says *which* field is wrong is actionable
#: and sits outside the value.
#:
#: The match deliberately runs to the next *whitespace*, not to the first
#: quote, angle bracket or closing parenthesis. A password is not restricted to
#: URL-safe characters: it can contain a ``)`` or a ``'``. A match that stopped
#: at one of those would redact only the part before it and leave the rest of
#: the secret — an ``@`` and a host are not needed for that suffix to be
#: sensitive — on screen. There is no character inside a whitespace-delimited
#: token that can be *proven* not to be credential material, so the whole token
#: is treated as the URL and removed. A real URL cannot contain whitespace (it
#: must be percent-encoded), so nothing that is part of the value is left
#: behind.
_URL_LIKE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://\S*")


def _sanitized_setup_message(exc: BaseException, *, limit: int = 300) -> str:
    """The exception message with every URL (and so any credential) removed."""
    redacted = _URL_LIKE.sub("<url redacted>", str(exc))
    # Fail closed. The rewrite above removes every non-whitespace run that
    # starts with a scheme, so anything still presenting ``scheme://`` (for
    # example a token whose scheme letters were themselves consumed as part of
    # a preceding match) cannot be proven credential-free. Drop the rest of the
    # message rather than risk keeping a credential suffix.
    survivor = redacted.find("://")
    if survivor != -1:
        redacted = redacted[:survivor] + "<url redacted>"
    return redacted[:limit]


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _bootstrap_engine():
    """Engine for the migration identity (never the runtime identity).

    ``_migration_engine()`` parses configuration, builds the engine and opens
    connections to prove the target, so it can fail before a command runs at
    all. Such a failure can carry the connection URL: ``create_engine`` echoes
    the URL it could not parse, and a driver's connection error quotes the
    DSN it was handed. Letting it escape would contradict this module's
    promise that no command prints a connection string, so a setup failure is
    translated into the same typed, sanitized refusal the rest of the CLI
    uses: only the exception type and, when the driver provides it, the
    SQLSTATE are reported for an engine/driver error. An ``ImportError`` or a
    settings-validation ``ValueError`` cannot hand a driver a DSN and does say
    which module or field is wrong, so its message is kept — with any URL in it
    redacted, because settings validation echoes the value it rejected.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from app._migration_lease import LeaseError, SQLSTATE_CONFIG, sqlstate_of
    from app.db import _migration_engine

    try:
        return _migration_engine()
    except LeaseError:
        # Already a sanitized, typed refusal (identity, target or privilege).
        raise
    except (ImportError, ValueError) as exc:
        raise LeaseError(
            SQLSTATE_CONFIG,
            "cannot build the migration engine: "
            f"{type(exc).__name__}: {_sanitized_setup_message(exc)}",
        ) from None
    except (SQLAlchemyError, OSError) as exc:
        state = sqlstate_of(exc)
        detail = f"SQLSTATE {state}; " if state else ""
        raise LeaseError(
            SQLSTATE_CONFIG,
            "cannot build the migration engine: "
            f"{type(exc).__name__} ({detail}the exception message is withheld "
            "because it can contain the connection string)",
        ) from None


def cmd_upgrade(args: argparse.Namespace) -> int:
    if args.revision != "head":
        print(
            f"unsupported revision {args.revision!r}: only 'head' is supported "
            "by the guarded migration path",
            file=sys.stderr,
        )
        return 2
    from app.db import _run_alembic_migrations

    _run_alembic_migrations()
    # Deliberately path-neutral: ``_run_alembic_migrations`` skips the
    # distributed lease on SQLite (the single-process path has nothing to
    # arbitrate), so a message claiming the lease was acquired, entered,
    # committed and released would be false on that path. The lease's real
    # behaviour is asserted from database state in the PostgreSQL integration
    # tests, never from this line.
    print("migration upgrade head: OK")
    return 0


def _bootstrap_mode(args: argparse.Namespace) -> tuple[str, int | None]:
    """Resolve the operator's mode flag into exactly one bootstrap action.

    The three mode flags are mutually exclusive, and verification is also the
    documented default when no flag is given. ``--verify`` is therefore the
    explicit spelling of that default rather than a fourth behaviour; reading
    it here (instead of letting it fall through an ``else``) keeps the flag
    from being inert surface: it selects this function's return value, and
    ``tests/test_db_migration.py`` asserts the mapping for every input the
    parser can produce.
    """
    if args.verify:
        return "verify", None
    if args.close_barrier:
        return "close_barrier", None
    if args.upgrade_protocol is not None:
        return "upgrade", int(args.upgrade_protocol)
    return "verify", None


def cmd_bootstrap(args: argparse.Namespace) -> int:
    from app._migration_lease import bootstrap_lease, read_protocol_info

    mode, upgrade_to = _bootstrap_mode(args)
    engine = _bootstrap_engine()
    try:
        before = _safe_info(read_protocol_info, engine)
        if mode == "close_barrier":
            report = bootstrap_lease(engine, mode="close_barrier")
        elif mode == "upgrade":
            report = bootstrap_lease(engine, mode="upgrade", upgrade_to=upgrade_to)
        else:
            report = bootstrap_lease(engine, mode="verify")
        after = _safe_info(read_protocol_info, engine)
    finally:
        engine.dispose()

    print("state before: " + json.dumps(before, sort_keys=True, default=str))
    print("bootstrap-lease: " + json.dumps(report, sort_keys=True, default=str))
    print("state after:  " + json.dumps(after, sort_keys=True, default=str))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from app._migration_lease import read_protocol_info

    from sqlalchemy import text

    engine = _bootstrap_engine()
    try:
        info = read_protocol_info(engine)
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT owner_fingerprint, owner_role, acquired_at, expires_at, "
                    "released_at, generation, protocol_version "
                    "FROM migration_internal.migration_lease "
                    "WHERE lease_name = 'migration-lease'"
                )
            ).first()
            conn.commit()
    finally:
        engine.dispose()
    report = {
        "installed_version": info.installed_version,
        "min_supported_version": info.min_supported_version,
        "max_supported_version": info.max_supported_version,
        "barrier_state": info.barrier_state,
        "bootstrap_state": info.bootstrap_state,
        "lease_row": dict(row._mapping) if row is not None else None,
    }
    print(json.dumps(report, sort_keys=True, default=str))
    return 0


def _safe_info(reader, engine) -> dict | str:
    try:
        info = reader(engine)
    except Exception as exc:  # noqa: BLE001 - reporting only
        return f"unavailable ({type(exc).__name__})"
    return {
        "installed_version": info.installed_version,
        "min_supported_version": info.min_supported_version,
        "max_supported_version": info.max_supported_version,
        "barrier_state": info.barrier_state,
        "bootstrap_state": info.bootstrap_state,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.migrate",
        description="Guarded StrikeNova migration operator commands (ADR-017/018).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    upgrade = sub.add_parser("upgrade", help="run Alembic inside the ADR-017 lease")
    upgrade.add_argument("revision", help="only 'head' is supported")
    upgrade.set_defaults(func=cmd_upgrade)

    bootstrap = sub.add_parser(
        "bootstrap-lease",
        help="install or verify the migration lease, close the barrier, or upgrade the protocol",
        description=(
            "Install or verify the migration lease. --close-barrier closes the "
            "deployment barrier and leaves it closed; run bootstrap-lease again "
            "(the default --verify mode) to reopen it, which is required before "
            "'upgrade head' will run."
        ),
    )
    mode = bootstrap.add_mutually_exclusive_group()
    mode.add_argument(
        "--close-barrier",
        action="store_true",
        help=(
            "close the deployment barrier without waiting on a live owner; it "
            "stays closed, so re-run bootstrap-lease (--verify) to reopen it "
            "before 'upgrade head'"
        ),
    )
    mode.add_argument(
        "--upgrade-protocol",
        type=int,
        metavar="N",
        help=(
            "perform the one authorized protocol transition to N; refused "
            "unless this release declares the installed version an authorized "
            "source, and no release declares one yet"
        ),
    )
    mode.add_argument(
        "--verify",
        action="store_true",
        help="verify an existing installation (default; never changes a version column)",
    )
    bootstrap.set_defaults(func=cmd_bootstrap)

    status = sub.add_parser("status", help="read-only protocol and lease state")
    status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one command, sanitizing every failure at the boundary.

    ``LeaseError`` is already a typed, message-safe refusal. A raw
    ``SQLAlchemyError`` is not: ``cmd_upgrade`` reaches Alembic, which raises
    whatever the driver raised, and ``cmd_status`` reads the lease table with a
    statement that ``read_protocol_info`` does not cover, so either can raise
    where only ``LeaseError`` used to be expected. Letting it escape produced
    an unhandled traceback whose message can quote the DSN, contradicting this
    module's promise. The type and, when the driver provides one, the SQLSTATE
    are still reported — that is the part an operator needs — and the message
    is discarded rather than filtered because it cannot be proven
    credential-free.
    """
    _setup_logging()
    from sqlalchemy.exc import SQLAlchemyError

    from app._migration_lease import LeaseError, sqlstate_of

    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except LeaseError as exc:
        state = f" (SQLSTATE {exc.sqlstate})" if exc.sqlstate else ""
        print(f"{args.command} refused{state}: {exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        state = sqlstate_of(exc)
        detail = f" (SQLSTATE {state})" if state else ""
        print(
            f"{args.command} failed: {type(exc).__name__}{detail}; the "
            "exception message is withheld because it can contain a "
            "connection string",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print(
            f"{args.command} interrupted; the open transaction was rolled back "
            "and no committed state changed",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
