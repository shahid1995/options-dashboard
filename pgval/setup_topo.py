"""Provision one disposable Topology A or Topology B fixture.

PostgreSQL roles are cluster-global, so only one topology's role graph may
exist at a time. Running this script drops both disposable databases and all
fixture roles, then creates the database and roles for the requested topology.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import assert_disposable_fixture, conn

if len(sys.argv) != 2 or sys.argv[1] not in ("A", "B"):
    raise SystemExit("usage: setup_topo.py A|B")

TOPO = sys.argv[1]
DB_BY_TOPO = {"A": "staging_topo_a", "B": "staging_topo_b"}
DB = DB_BY_TOPO[TOPO]
ALL_DBS = ("staging_topo_a", "staging_topo_b")
ALL_ROLES = [
    "bridge_role",
    "intermediary_role",
    "cloud_admin",
    "neon_superuser",
    "strikenova_staging_owner",
    "strikenova_staging_migrator",
    "strikenova_staging_app",
    "strikenova_staging_ddl_owner",
]

ROLE_SPECS = [
    ("cloud_admin", True, True, True, True, True, True),  # local superuser fixture
    ("neon_superuser", False, False, True, True, True, False),
    ("strikenova_staging_owner", False, True, True, True, True, True),  # LOGIN elevated
    ("strikenova_staging_migrator", False, False, False, True, False, False),
    ("strikenova_staging_app", False, False, False, True, False, False),
]
if TOPO == "B":
    ROLE_SPECS.append(
        ("strikenova_staging_ddl_owner", False, False, False, False, False, False)
    )

with conn("postgres") as c:
    assert_disposable_fixture(c)
    for db in ALL_DBS:
        c.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
    for role in ALL_ROLES:
        c.execute(f"DROP ROLE IF EXISTS {role}")
    c.execute(f"CREATE DATABASE {DB}")
    print("created", DB, "topology", TOPO)

    for name, superu, createrole, createdb, canlogin, inherit, bypassrls in ROLE_SPECS:
        attrs = [
            "SUPERUSER" if superu else "NOSUPERUSER",
            "CREATEROLE" if createrole else "NOCREATEROLE",
            "CREATEDB" if createdb else "NOCREATEDB",
            "LOGIN" if canlogin else "NOLOGIN",
            "INHERIT" if inherit else "NOINHERIT",
            "BYPASSRLS" if bypassrls else "NOBYPASSRLS",
            "REPLICATION" if name == "strikenova_staging_owner" else "NOREPLICATION",
        ]
        c.execute(f"CREATE ROLE {name} WITH " + " ".join(attrs))
        print("role", name, attrs)

print("roles created for topology", TOPO)
