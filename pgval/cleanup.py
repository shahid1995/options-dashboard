"""Drop disposable test databases and roles created by this harness."""
import os, sys
sys.path.insert(0, os.path.dirname(__file__))
from common import conn

for db in ["staging_topo_a", "staging_topo_b"]:
    try:
        c = conn("postgres")
        c.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
        c.close()
        print("dropped db", db)
    except Exception as e:
        print("db drop error", db, e)

roles = ["intermediary_role", "cloud_admin", "neon_superuser",
         "strikenova_staging_owner", "strikenova_staging_migrator",
         "strikenova_staging_app", "strikenova_staging_ddl_owner"]
c = conn("postgres")
for r in roles:
    try:
        c.execute(f"DROP ROLE IF EXISTS {r}")
        print("dropped role", r)
    except Exception as e:
        print("role drop error", r, e)
c.close()
print("cleanup done")
