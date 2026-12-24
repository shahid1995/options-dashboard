"""Provision objects for one disposable Topology A or B database.

Usage: setup_db.py A|B [--no-defaults]
Run setup_topo.py A|B first; this script does not recreate the topology
database. --no-defaults creates the fixture without ALTER DEFAULT PRIVILEGES
so the no-matching-pg_default_acl-entry negative control has a distinct
precondition.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import conn

args = sys.argv[1:]
if not args or args[0] not in ("A", "B") or any(a != "--no-defaults" for a in args[1:]):
    raise SystemExit("usage: setup_db.py A|B [--no-defaults]")

TOPO = args[0]
NO_DEFAULTS = "--no-defaults" in args[1:]
DB = {"A": "staging_topo_a", "B": "staging_topo_b"}[TOPO]
DDL_OWNER = "strikenova_staging_ddl_owner"
MIGRATOR = "strikenova_staging_migrator"
APP = "strikenova_staging_app"
OWNER = "strikenova_staging_owner"


def run():
    with conn("postgres") as admin:
        admin.execute(f"ALTER DATABASE {DB} OWNER TO {OWNER}")

    with conn(DB) as c:
        public_owner = MIGRATOR if TOPO == "A" else DDL_OWNER
        c.execute(f"ALTER SCHEMA public OWNER TO {public_owner}")

        c.execute(f"GRANT CREATE ON DATABASE {DB} TO {MIGRATOR}")
        c.execute(f"GRANT CONNECT ON DATABASE {DB} TO {APP}, {MIGRATOR}")
        c.execute(f"GRANT USAGE ON SCHEMA public TO {MIGRATOR}, {APP}")
        if TOPO == "B":
            c.execute(f"GRANT CREATE, USAGE ON SCHEMA public TO {DDL_OWNER}")
        else:
            c.execute(f"GRANT CREATE ON SCHEMA public TO {MIGRATOR}")
        c.execute(f"REVOKE CREATE ON SCHEMA public FROM {APP}")
        c.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

        # migration_internal schema, owned by the migrator in both topologies
        c.execute(f"SET ROLE {MIGRATOR}")
        c.execute("CREATE SCHEMA migration_internal")
        c.execute("RESET ROLE")
        c.execute(f"ALTER SCHEMA migration_internal OWNER TO {MIGRATOR}")
        c.execute(f"GRANT USAGE, CREATE ON SCHEMA migration_internal TO {MIGRATOR}")
        c.execute(f"REVOKE ALL ON SCHEMA migration_internal FROM PUBLIC, {APP}")
        if TOPO == "B":
            c.execute(f"REVOKE ALL ON SCHEMA migration_internal FROM {DDL_OWNER}")

        # lease tables and lease function
        c.execute(f"SET ROLE {MIGRATOR}")
        c.execute(
            """CREATE TABLE migration_internal.migration_lease (
        lease_id int PRIMARY KEY,
        owner_token text,
        expires_at timestamptz
    )"""
        )
        c.execute(
            """CREATE TABLE migration_internal.lease_protocol (
        installed_version int PRIMARY KEY,
        bootstrap_state text,
        barrier_state text
    )"""
        )
        c.execute("INSERT INTO migration_internal.lease_protocol VALUES (1,'ready','open')")
        c.execute(
            """CREATE FUNCTION migration_internal.acquire_lease() RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$ SELECT 1; $$"""
        )
        c.execute(
            "REVOKE ALL ON FUNCTION migration_internal.acquire_lease() FROM PUBLIC"
        )
        c.execute(
            f"GRANT EXECUTE ON FUNCTION migration_internal.acquire_lease() TO {MIGRATOR}"
        )
        c.execute("RESET ROLE")

        # application tables, created by the topology's creator identity
        creator = MIGRATOR if TOPO == "A" else DDL_OWNER
        c.execute(f"SET ROLE {creator}")
        c.execute(
            """CREATE TABLE public.positions (
        id serial PRIMARY KEY,
        user_id int,
        qty int
    )"""
        )
        c.execute(
            """CREATE TABLE public.paper_orders (
        id serial PRIMARY KEY,
        user_id int,
        amount numeric
    )"""
        )
        c.execute(
            """CREATE TABLE public.strategy_leg_exposures (
        id serial PRIMARY KEY,
        leg text
    )"""
        )
        c.execute("RESET ROLE")

        if TOPO == "A":
            # Topology A restrictions on migrator-owned tables and sequences
            c.execute(
                f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER "
                f"ON public.positions FROM {MIGRATOR}"
            )
            c.execute(
                f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER "
                f"ON public.paper_orders FROM {MIGRATOR}"
            )
            c.execute(
                f"REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER "
                f"ON public.strategy_leg_exposures FROM {MIGRATOR}"
            )
            seq = "public.strategy_leg_exposures_id_seq"
            c.execute(f"REVOKE ALL ON SEQUENCE {seq} FROM {MIGRATOR}")
            c.execute(f"GRANT USAGE ON SEQUENCE {seq} TO {MIGRATOR}")
            c.execute(
                f"GRANT SELECT ON public.positions, public.paper_orders TO {MIGRATOR}"
            )
            c.execute(
                f"GRANT SELECT, INSERT ON public.strategy_leg_exposures TO {MIGRATOR}"
            )
            c.execute(
                f"GRANT USAGE ON SEQUENCE public.positions_id_seq, public.paper_orders_id_seq TO {MIGRATOR}"
            )
        else:
            # Topology B explicit grants from the DDL owner to the migrator
            c.execute(
                f"GRANT SELECT ON public.positions, public.paper_orders TO {MIGRATOR}"
            )
            c.execute(
                f"GRANT SELECT, INSERT ON public.strategy_leg_exposures TO {MIGRATOR}"
            )
            c.execute(
                f"GRANT USAGE ON SEQUENCE public.strategy_leg_exposures_id_seq TO {MIGRATOR}"
            )

        # runtime application matrix
        for table in ("positions", "paper_orders", "strategy_leg_exposures"):
            c.execute(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO {APP}"
            )
        for seq in (
            "positions_id_seq",
            "paper_orders_id_seq",
            "strategy_leg_exposures_id_seq",
        ):
            c.execute(f"GRANT USAGE ON SEQUENCE public.{seq} TO {APP}")

        if not NO_DEFAULTS:
            c.execute(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {creator} IN SCHEMA public "
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP}"
            )
            c.execute(
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {creator} IN SCHEMA public "
                f"GRANT USAGE ON SEQUENCES TO {APP}"
            )

    # Bootstrap membership artifact. In PostgreSQL 16 a superuser-issued GRANT
    # without GRANTED BY records the bootstrap superuser (postgres) as grantor;
    # Neon's recorded grantor cloud_admin is not reproduced by this fixture.
    targets = [MIGRATOR, APP]
    if TOPO == "B":
        targets = [DDL_OWNER, MIGRATOR, APP]
    with conn(DB, user="cloud_admin") as ca:
        for target in targets:
            ca.execute(
                f"GRANT {target} TO {OWNER} WITH INHERIT FALSE, SET FALSE, ADMIN TRUE"
            )
        ca.execute(
            f"GRANT neon_superuser TO {OWNER} WITH INHERIT TRUE, SET TRUE, ADMIN FALSE"
        )
        if TOPO == "B":
            ca.execute(
                f"GRANT {DDL_OWNER} TO {MIGRATOR} WITH INHERIT FALSE, SET TRUE, ADMIN FALSE"
            )

    print("setup done", DB, TOPO, "defaults" if not NO_DEFAULTS else "no-defaults")


if __name__ == "__main__":
    run()
