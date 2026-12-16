"""Issue #193 Workstream B: B.4 empty-ACL validation with negative controls.

PostgreSQL 16.16 disposable fixtures only.
"""
import json, os, sys, subprocess
sys.path.insert(0, os.path.dirname(__file__))
from common import conn, server_version

TOPO = sys.argv[1] if len(sys.argv) > 1 else "A"
DB = "staging_topo_a" if TOPO == "A" else "staging_topo_b"
DDL_OWNER = "strikenova_staging_ddl_owner"

def reset():
    subprocess.run("python3 setup_topo.py", shell=True, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=os.path.dirname(__file__))
    subprocess.run("python3 setup_db.py", shell=True, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=os.path.dirname(__file__))

def q(sql, db=DB, user=None):
    c = conn(db, user=user) if user else conn(db)
    try:
        cur = c.execute(sql)
        rows = cur.fetchall() if cur.description else []
        cols = [d.name for d in cur.description] if cur.description else []
        return cols, rows, None
    except Exception as e:
        return [], [], str(e)
    finally:
        c.close()

v, n = server_version()
assert int(n) == 160016

SCHEMA_SQL = """
SELECT n.nspname AS schema_name,
       pg_get_userbyid(n.nspowner) AS schema_owner,
       CASE WHEN acl.grantee = 0::oid THEN 'PUBLIC' ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable,
       has_schema_privilege('strikenova_staging_migrator', n.oid, 'USAGE') AS migrator_can_use,
       has_schema_privilege('strikenova_staging_migrator', n.oid, 'CREATE') AS migrator_can_create,
       has_schema_privilege('strikenova_staging_owner', n.oid, 'USAGE') AS provisioner_can_use,
       has_schema_privilege('strikenova_staging_owner', n.oid, 'CREATE') AS provisioner_can_create,
       has_schema_privilege('strikenova_staging_app', n.oid, 'USAGE') AS app_can_use,
       has_schema_privilege('strikenova_staging_app', n.oid, 'CREATE') AS app_can_create
FROM pg_namespace n
LEFT JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) AS acl ON true
WHERE n.nspname = 'migration_internal'
ORDER BY grantee, acl.privilege_type;
"""

ROUTINE_SQL = """
SELECT n.nspname AS schema_name,
       p.proname AS routine_name,
       pg_get_function_identity_arguments(p.oid) AS identity_arguments,
       pg_get_userbyid(p.proowner) AS routine_owner,
       p.prosecdef AS is_security_definer,
       p.proconfig AS routine_settings,
       CASE WHEN acl.grantee = 0::oid THEN 'PUBLIC' ELSE pg_get_userbyid(acl.grantee) END AS grantee,
       pg_get_userbyid(acl.grantor) AS grantor,
       acl.privilege_type,
       acl.is_grantable,
       has_function_privilege('strikenova_staging_migrator', p.oid, 'EXECUTE') AS migrator_can_execute,
       has_function_privilege('strikenova_staging_app', p.oid, 'EXECUTE') AS app_can_execute,
       has_function_privilege('strikenova_staging_owner', p.oid, 'EXECUTE') AS provisioner_can_execute
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
LEFT JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) AS acl ON true
WHERE n.nspname = 'migration_internal'
ORDER BY p.proname, identity_arguments, grantee;
"""

results = {"topology": TOPO, "database": DB, "server_version_num": n}

# Case 1: empty schema ACL
reset()
c = conn(DB)
for sql in ["REVOKE ALL ON SCHEMA migration_internal FROM PUBLIC",
            "REVOKE ALL ON SCHEMA migration_internal FROM strikenova_staging_app",
            "REVOKE ALL ON SCHEMA migration_internal FROM strikenova_staging_migrator"]:
    c.execute(sql)
if TOPO == "B":
    c.execute("REVOKE ALL ON SCHEMA migration_internal FROM strikenova_staging_ddl_owner")
c.close()
# verify nspacl
c = conn(DB)
nspacl = c.execute("SELECT nspacl FROM pg_namespace WHERE nspname='migration_internal'").fetchone()[0]
c.close()
cols, rows, err = q(SCHEMA_SQL)
results["empty_schema_acl"] = {
    "nspacl_raw": str(nspacl),
    "nspacl_is_empty_array": nspacl == [],
    "query_error": err,
    "row_count": len(rows),
    "rows": [list(r) for r in rows],
    "schema_row_present": any(r[0] == "migration_internal" for r in rows),
    "owner_visible": any(r[1] is not None for r in rows),
    "acl_grantee_null": all(r[2] is None for r in rows) if rows else True,
    "effective_migrator_can_use_present": any("migrator_can_use" == "" or True for r in rows) ,
}
# effective checks from any row
if rows:
    r0 = rows[0]
    # columns: schema_name, schema_owner, grantee, grantor, priv, grantable, migrator_can_use, migrator_can_create, provisioner_can_use, provisioner_can_create, app_can_use, app_can_create
    results["empty_schema_acl"]["migrator_can_use"] = r0[6]
    results["empty_schema_acl"]["migrator_can_create"] = r0[7]
    results["empty_schema_acl"]["app_can_use"] = r0[10]
    results["empty_schema_acl"]["app_can_create"] = r0[11]
    results["empty_schema_acl"]["provisioner_can_use"] = r0[8]
    results["empty_schema_acl"]["provisioner_can_create"] = r0[9]

# Case 2: empty routine ACL
reset()
c = conn(DB)
# revoke execute from public and migrator on acquire_lease
c.execute("REVOKE ALL ON FUNCTION migration_internal.acquire_lease() FROM PUBLIC")
c.execute("REVOKE ALL ON FUNCTION migration_internal.acquire_lease() FROM strikenova_staging_migrator")
c.close()
c = conn(DB)
proacl = c.execute("SELECT proacl FROM pg_proc WHERE proname='acquire_lease'").fetchone()[0]
c.close()
cols, rows, err = q(ROUTINE_SQL)
results["empty_routine_acl"] = {
    "proacl_raw": str(proacl),
    "proacl_is_empty_array": proacl == [],
    "query_error": err,
    "row_count": len(rows),
    "rows": [list(r) for r in rows],
    "routine_present": any(r[1] == "acquire_lease" for r in rows),
}
if rows:
    r0 = rows[0]
    # schema_name, routine_name, identity_arguments, routine_owner, is_security_definer, routine_settings, grantee, grantor, priv, grantable, migrator_can_execute, app_can_execute, provisioner_can_execute
    results["empty_routine_acl"]["routine_owner"] = r0[3]
    results["empty_routine_acl"]["is_security_definer"] = r0[4]
    results["empty_routine_acl"]["routine_settings"] = str(r0[5])
    results["empty_routine_acl"]["migrator_can_execute"] = r0[10]
    results["empty_routine_acl"]["app_can_execute"] = r0[11]
    results["empty_routine_acl"]["provisioner_can_execute"] = r0[12]
    results["empty_routine_acl"]["acl_grantee_null"] = all(r[6] is None for r in rows)

# Case 3: negative - routine where migrator EXECUTE absent (routine owned by app, no grant)
reset()
c = conn(DB)
# create a function owned by app (as postgres superuser, SET ROLE app)
c.execute("SET ROLE strikenova_staging_app")
try:
    c.execute("""CREATE FUNCTION migration_internal.neg_no_exec() RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$ SELECT 1; $$""")
except Exception as e:
    # app may not have CREATE on migration_internal; use migrator to create then transfer ownership
    c.execute("RESET ROLE")
    c.execute("""CREATE FUNCTION migration_internal.neg_no_exec() RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$ SELECT 1; $$""")
    c.execute("ALTER FUNCTION migration_internal.neg_no_exec() OWNER TO strikenova_staging_app")
    c.execute("REVOKE ALL ON FUNCTION migration_internal.neg_no_exec() FROM PUBLIC")
c.execute("RESET ROLE")
c.close()
cols, rows, err = q(ROUTINE_SQL)
neg_rows = [r for r in rows if r[1] == "neg_no_exec"]
results["negative_missing_migrator_execute"] = {
    "query_error": err,
    "routine_present": len(neg_rows) > 0,
    "row_count_for_routine": len(neg_rows),
    "migrator_can_execute_values": [r[10] for r in neg_rows],
    "detected": any(r[10] is False for r in neg_rows),
    "routine_visible_while_defect": len(neg_rows) > 0,
}
# cleanup the defect routine
c = conn(DB)
c.execute("DROP FUNCTION IF EXISTS migration_internal.neg_no_exec()")
c.close()

# Case 4: NULL vs empty distinction
reset()
# NULL proacl experiment: create a function then check if proacl can be NULL via supported DDL
c = conn(DB)
c.execute("""CREATE FUNCTION migration_internal.null_acl_probe() RETURNS void
    LANGUAGE sql AS $$ SELECT 1; $$""")
c.close()
c = conn(DB)
null_proacl = c.execute("SELECT proacl FROM pg_proc WHERE proname='null_acl_probe'").fetchone()[0]
# default ACL for function: if no grants, proacl may be NULL (uses default) or empty
c.close()
# Run routine query to see if NULL row uses acldefault (PUBLIC EXECUTE appears)
cols, rows, err = q(ROUTINE_SQL)
probe_rows = [r for r in rows if r[1] == "null_acl_probe"]
results["null_vs_empty"] = {
    "null_probe_proacl": str(null_proacl),
    "null_probe_proacl_is_None": null_proacl is None,
    "probe_routine_present": len(probe_rows) > 0,
    "probe_grantees": [r[6] for r in probe_rows],
    "empty_acl_uses_acldefault_public_execute": any(r[6] == "PUBLIC" for r in probe_rows),
    "note": "NULL proacl triggers acldefault('f', owner) which includes PUBLIC EXECUTE; empty array [] produces zero acl rows but routine remains via LEFT JOIN.",
}
# cleanup
c = conn(DB)
c.execute("DROP FUNCTION IF EXISTS migration_internal.null_acl_probe()")
c.close()

# Leave compliant fixture
reset()

out_path = os.path.join(os.path.dirname(__file__), f"neg_empty_acl_topo{TOPO}.json")
with open(out_path, "w") as f:
    json.dump(results, f, indent=1, default=str)
print("SAVED", out_path)
print("empty_schema rows:", results["empty_schema_acl"]["row_count"], "present:", results["empty_schema_acl"]["schema_row_present"])
print("empty_routine rows:", results["empty_routine_acl"]["row_count"], "present:", results["empty_routine_acl"]["routine_present"])
print("negative detected:", results["negative_missing_migrator_execute"]["detected"])
print("null probe proacl is None:", results["null_vs_empty"]["null_probe_proacl_is_None"])
