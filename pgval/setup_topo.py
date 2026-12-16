import psycopg

DSN = "host=/tmp/pgsock port=54321 dbname=postgres user=postgres"

def conn(db=None):
    dsn = DSN if db is None else DSN.replace("dbname=postgres", f"dbname={db}")
    return psycopg.connect(dsn, autocommit=True)

# Drop existing test dbs
for db in ["staging_topo_a","staging_topo_b"]:
    c = conn()
    c.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    c.execute(f"CREATE DATABASE {db}")
    c.close()
    print("created", db)

# Roles to (re)create (global). Drop first.
# Drop any leftover roles from prior test runs in this cluster (best-effort).
for _stray in ["intermediary_role","probe_owner","sn176_app","sn176_mig",
               "strikenova_prod_migrator","strikenova_prod_owner","strikenova_production_app"]:
    try:
        c = conn()
        c.execute(f"DROP ROLE IF EXISTS {_stray}")
        c.close()
    except Exception:
        pass

roles = [
    ("cloud_admin", True, True, True, True, True, True),  # superuser-ish
    ("neon_superuser", False, False, True, True, True, False),
    ("strikenova_staging_owner", False, True, True, True, True, True),  # LOGIN elevated
    ("strikenova_staging_migrator", False, False, False, True, False, False),
    ("strikenova_staging_app", False, False, False, True, False, False),
    ("strikenova_staging_ddl_owner", False, False, False, False, False, False),  # NOLOGIN
]
c = conn()
for name, superu, createrole, createdb, canlogin, inherit, bypassrls in roles:
    c.execute(f"DROP ROLE IF EXISTS {name}")
    attrs = []
    if superu: attrs.append("SUPERUSER")
    else: attrs.append("NOSUPERUSER")
    if createrole: attrs.append("CREATEROLE")
    else: attrs.append("NOCREATEROLE")
    if createdb: attrs.append("CREATEDB")
    else: attrs.append("NOCREATEDB")
    if canlogin: attrs.append("LOGIN")
    else: attrs.append("NOLOGIN")
    if inherit: attrs.append("INHERIT")
    else: attrs.append("NOINHERIT")
    if bypassrls: attrs.append("BYPASSRLS")
    else: attrs.append("NOBYPASSRLS")
    attrs.append("REPLICATION" if name in ("strikenova_staging_owner",) else "NOREPLICATION")
    c.execute(f"CREATE ROLE {name} WITH " + " ".join(attrs))
    print("role", name, attrs)
c.close()
print("roles created")
