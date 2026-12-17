"""Drop disposable test databases and roles created by this harness."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import assert_disposable_fixture, conn

DBS = ["staging_topo_a", "staging_topo_b"]
ROLES = [
    "bridge_role",
    "intermediary_role",
    "cloud_admin",
    "neon_superuser",
    "strikenova_staging_owner",
    "strikenova_staging_migrator",
    "strikenova_staging_app",
    "strikenova_staging_ddl_owner",
]


def main():
    errors = []
    with conn("postgres") as c:
        assert_disposable_fixture(c)
        for db in DBS:
            try:
                c.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
                print("dropped db", db)
            except Exception as e:
                errors.append(f"db drop error {db}: {e}")
                print(errors[-1])
        for role in ROLES:
            try:
                c.execute(f"DROP ROLE IF EXISTS {role}")
                print("dropped role", role)
            except Exception as e:
                errors.append(f"role drop error {role}: {e}")
                print(errors[-1])

    with conn("postgres") as c:
        remaining_dbs = [
            r[0]
            for r in c.execute(
                "SELECT datname FROM pg_database WHERE datname = ANY(%s) ORDER BY 1",
                (DBS,),
            ).fetchall()
        ]
        remaining_roles = [
            r[0]
            for r in c.execute(
                "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) ORDER BY 1",
                (ROLES,),
            ).fetchall()
        ]
    print("remaining databases:", remaining_dbs)
    print("remaining roles:", remaining_roles)
    if errors or remaining_dbs or remaining_roles:
        return 1
    print("cleanup verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
