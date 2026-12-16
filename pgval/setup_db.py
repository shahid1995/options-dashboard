import psycopg

def conn(db):
    return psycopg.connect(f"host=/tmp/pgsock port=54321 dbname={db} user=postgres", autocommit=True)

def run(db, topo):
    c = conn(db)
    # database owner
    c2 = conn("postgres")
    c2.execute(f"ALTER DATABASE {db} OWNER TO strikenova_staging_owner")
    c2.close()

    # public schema owner: in topo A, keep postgres-owned? Actually schema public owner is pg_database_owner by default in PG15+.
    # Let's set public schema owner to migrator (topo A) or ddl_owner (topo B). 
    owner = "strikenova_staging_migrator" if topo=="A" else "strikenova_staging_ddl_owner"
    c.execute(f"ALTER SCHEMA public OWNER TO {owner}")

    # migrator needs CREATE on db (for migration_internal). Grant.
    c.execute("GRANT CREATE ON DATABASE " + db + " TO strikenova_staging_migrator")
    # app connect
    c.execute("GRANT CONNECT ON DATABASE " + db + " TO strikenova_staging_app, strikenova_staging_migrator")
    # migrator CREATE on public? In topo B migrator uses SET ROLE ddl_owner for DDL; but needs USAGE. Grant USAGE.
    c.execute("GRANT USAGE ON SCHEMA public TO strikenova_staging_migrator, strikenova_staging_app")
    # ddl_owner create/usage on public (topo B)
    if topo=="B":
        c.execute("GRANT CREATE, USAGE ON SCHEMA public TO strikenova_staging_ddl_owner")
    else:
        c.execute("GRANT CREATE ON SCHEMA public TO strikenova_staging_migrator")
    # app no create on public
    c.execute("REVOKE CREATE ON SCHEMA public FROM strikenova_staging_app")
    # PUBLIC no create on public
    c.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

    # migration_internal schema (owned by migrator) - create as migrator
    c.execute("SET ROLE strikenova_staging_migrator")
    c.execute("CREATE SCHEMA migration_internal")
    c.execute("RESET ROLE")
    # owner of schema is migrator (since created as migrator). Ensure.
    c.execute("ALTER SCHEMA migration_internal OWNER TO strikenova_staging_migrator")
    # migrator USAGE+CREATE
    c.execute("GRANT USAGE, CREATE ON SCHEMA migration_internal TO strikenova_staging_migrator")
    # others: revoke
    c.execute("REVOKE ALL ON SCHEMA migration_internal FROM PUBLIC, strikenova_staging_app")
    if topo=="B":
        c.execute("REVOKE ALL ON SCHEMA migration_internal FROM strikenova_staging_ddl_owner")

    # lease tables
    c.execute("SET ROLE strikenova_staging_migrator")
    c.execute("""CREATE TABLE migration_internal.migration_lease (
        lease_id int PRIMARY KEY,
        owner_token text,
        expires_at timestamptz
    )""")
    c.execute("""CREATE TABLE migration_internal.lease_protocol (
        installed_version int PRIMARY KEY,
        bootstrap_state text,
        barrier_state text
    )""")
    c.execute("INSERT INTO migration_internal.lease_protocol VALUES (1,'ready','open')")
    c.execute("RESET ROLE")

    # SECURITY DEFINER function with search_path=pg_catalog
    c.execute("SET ROLE strikenova_staging_migrator")
    c.execute("""CREATE FUNCTION migration_internal.acquire_lease() RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$ SELECT 1; $$""")
    c.execute("REVOKE ALL ON FUNCTION migration_internal.acquire_lease() FROM PUBLIC")
    c.execute("GRANT EXECUTE ON FUNCTION migration_internal.acquire_lease() TO strikenova_staging_migrator")
    c.execute("RESET ROLE")

    # application tables
    creator = "strikenova_staging_migrator" if topo=="A" else "strikenova_staging_ddl_owner"
    if topo=="B":
        # migrator needs SET ROLE to ddl_owner. As postgres (superuser) can SET ROLE ddl_owner.
        c.execute("SET ROLE strikenova_staging_ddl_owner")
    else:
        c.execute("SET ROLE strikenova_staging_migrator")
    # create tables
    c.execute("""CREATE TABLE public.positions (
        id serial PRIMARY KEY,
        user_id int,
        qty int
    )""")
    c.execute("""CREATE TABLE public.paper_orders (
        id serial PRIMARY KEY,
        user_id int,
        amount numeric
    )""")
    c.execute("""CREATE TABLE public.strategy_leg_exposures (
        id serial PRIMARY KEY,
        leg text
    )""")
    c.execute("RESET ROLE")

    # Topology A restriction revokes on migrator-owned tables: apply revokes
    if topo=="A":
        c.execute("REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.positions FROM strikenova_staging_migrator")
        c.execute("REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.paper_orders FROM strikenova_staging_migrator")
        c.execute("REVOKE UPDATE, DELETE, TRUNCATE ON public.strategy_leg_exposures FROM strikenova_staging_migrator")
        seq = "public.strategy_leg_exposures_id_seq"
        c.execute(f"REVOKE ALL ON SEQUENCE {seq} FROM strikenova_staging_migrator")
        c.execute(f"GRANT USAGE ON SEQUENCE {seq} TO strikenova_staging_migrator")
        # migrator needs SELECT on positions/paper_orders and SELECT+INSERT on strategy_leg_exposures
        c.execute("GRANT SELECT ON public.positions, public.paper_orders TO strikenova_staging_migrator")
        c.execute("GRANT SELECT, INSERT ON public.strategy_leg_exposures TO strikenova_staging_migrator")
        # sequence usage on positions/paper_orders? they have serial; migrator needs usage for inserts? In topo A migrator restricted. Grant USAGE on their seqs? 
        c.execute("GRANT USAGE ON SEQUENCE public.positions_id_seq, public.paper_orders_id_seq TO strikenova_staging_migrator")
    else:
        # Topology B: migrator gets explicit grants from ddl_owner
        c.execute("GRANT SELECT ON public.positions, public.paper_orders TO strikenova_staging_migrator")
        c.execute("GRANT SELECT, INSERT ON public.strategy_leg_exposures TO strikenova_staging_migrator")
        c.execute("GRANT USAGE ON SEQUENCE public.strategy_leg_exposures_id_seq TO strikenova_staging_migrator")

    # app matrix: SELECT/INSERT/UPDATE/DELETE on all three; USAGE on sequences
    for t in ["positions","paper_orders","strategy_leg_exposures"]:
        c.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{t} TO strikenova_staging_app")
    for s in ["positions_id_seq","paper_orders_id_seq","strategy_leg_exposures_id_seq"]:
        c.execute(f"GRANT USAGE ON SEQUENCE public.{s} TO strikenova_staging_app")

    # default privileges: creator role grants app DML on future tables/seqs in public
    c.execute(f"ALTER DEFAULT PRIVILEGES FOR ROLE {creator} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO strikenova_staging_app")
    c.execute(f"ALTER DEFAULT PRIVILEGES FOR ROLE {creator} IN SCHEMA public GRANT USAGE ON SEQUENCES TO strikenova_staging_app")

    # composite type usage? skip (none created manually; positions rowtype exists). Grant USAGE to app? runbook says composite types audited. Leave default.

    # ownership of migration_internal tables already migrator.

    # membership / bootstrap rows (Neon artifact)
    # cloud_admin grants provisioning identity membership in ddl_owner (B), migrator, app
    # Use postgres superuser to insert into pg_auth_members? Can't directly. Use GRANT ... TO ... 
    # GRANT target TO grantee. We need grantor cloud_admin. As superuser (postgres), GRANT role TO member is recorded with grantor = current role (postgres), not cloud_admin.
    # To set grantor cloud_admin, connect as cloud_admin. cloud_admin is superuser so can grant.
    cc = conn(db)  # reopen? we are postgres. Let's open as cloud_admin for grants.
    # Actually we need to grant roles. Use a connection as cloud_admin.
    ca = psycopg.connect(f"host=/tmp/pgsock port=54321 dbname={db} user=cloud_admin", autocommit=True)
    # bootstrap: provisioning identity becomes member of ddl_owner (B), migrator, app
    targets = ["strikenova_staging_migrator","strikenova_staging_app"]
    if topo=="B":
        targets = ["strikenova_staging_ddl_owner","strikenova_staging_migrator","strikenova_staging_app"]
    for tgt in targets:
        ca.execute(f"GRANT {tgt} TO strikenova_staging_owner WITH ADMIN OPTION")
        # set inherit false, set false: ALTER? GRANT options INHERIT/SET/ADMIN. In PG16 GRANT role TO member WITH ... supports INHERIT, SET, ADMIN.
        # The above GRANT defaults: ADMIN TRUE, INHERIT TRUE, SET TRUE? Need to specify.
    ca.close()
    # Re-grant with explicit options: revoke then grant with options
    ca = psycopg.connect(f"host=/tmp/pgsock port=54321 dbname={db} user=cloud_admin", autocommit=True)
    for tgt in targets:
        try:
            ca.execute(f"REVOKE {tgt} FROM strikenova_staging_owner")
        except Exception:
            pass
        ca.execute(f"GRANT {tgt} TO strikenova_staging_owner WITH INHERIT FALSE, SET FALSE, ADMIN TRUE")
    # provisioning -> neon_superuser
    ca.execute("GRANT neon_superuser TO strikenova_staging_owner WITH INHERIT TRUE, SET TRUE, ADMIN FALSE")
    # Topo B: migrator SET-only membership in ddl_owner
    if topo=="B":
        # grant ddl_owner to migrator with INHERIT FALSE, SET TRUE, ADMIN FALSE
        # grantor should be? In real Neon, this grant is by provisioning or admin. For our fixture, use cloud_admin? The runbook says migrator-to-owner row grantor should match authorized provisioning path. Let's use cloud_admin as grantor.
        ca.execute("GRANT strikenova_staging_ddl_owner TO strikenova_staging_migrator WITH INHERIT FALSE, SET TRUE, ADMIN FALSE")
    ca.close()

    # migrator incoming: in topo B, no other members. Ensure no incoming to app/migrator except bootstrap.
    c.close()
    print("setup done", db, topo)

for db,topo in [("staging_topo_a","A"),("staging_topo_b","B")]:
    run(db,topo)
    print("OK", db)
