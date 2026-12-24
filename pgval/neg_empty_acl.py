"""Issue #193 Workstream B: B.4 empty-ACL validation with negative controls.

PostgreSQL 16.16 disposable fixture only.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import conn, server_version

if len(sys.argv) != 2 or sys.argv[1] not in ("A", "B"):
    raise SystemExit("usage: neg_empty_acl.py A|B")

TOPO = sys.argv[1]
DDL_OWNER = "strikenova_staging_ddl_owner"
if TOPO == "A":
    DB = "staging_topo_a"
    OUT_PATH = os.path.join(HERE, "neg_empty_acl_topoA.json")
else:
    DB = "staging_topo_b"
    OUT_PATH = os.path.join(HERE, "neg_empty_acl_topoB.json")


def reset():
    subprocess.run(
        [sys.executable, os.path.join(HERE, "setup_topo.py"), TOPO],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=HERE,
    )
    subprocess.run(
        [sys.executable, os.path.join(HERE, "setup_db.py"), TOPO],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=HERE,
    )


def q(sql, db=DB, user=None):
    with conn(db, user=user) as c:
        try:
            cur = c.execute(sql)
            rows = cur.fetchall() if cur.description else []
            cols = [d.name for d in cur.description] if cur.description else []
            return cols, rows, None
        except Exception as e:
            return [], [], str(e)


v, n = server_version()
assert int(n) == 160016, f"expected 160016 got {n}"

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
       has_schema_privilege('strikenova_staging_app', n.oid, 'CREATE') AS app_can_create,
       has_schema_privilege('public', n.oid, 'USAGE') AS public_can_use,
       has_schema_privilege('public', n.oid, 'CREATE') AS public_can_create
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

# The same query shape with a probe schema name, used only for NULL vs empty ACL.
SCHEMA_NULL_PROBE_SQL = SCHEMA_SQL.replace(
    "WHERE n.nspname = 'migration_internal'", "WHERE n.nspname = 'acl_null_probe'"
)

results = {"topology": TOPO, "database": DB, "server_version_num": n}

# Compliant baseline (uses the same B.4 query shapes)
reset()
cols, rows, err = q(SCHEMA_SQL)
baseline_schema = [list(r) for r in rows]
cols_r, rows_r, err_r = q(ROUTINE_SQL)
baseline_routine = [list(r) for r in rows_r]
results["compliant_baseline"] = {
    "schema_query_error": err,
    "schema_row_count": len(baseline_schema),
    "schema_migrator_can_use_values": sorted(set(r[6] for r in baseline_schema)),
    "schema_migrator_can_create_values": sorted(set(r[7] for r in baseline_schema)),
    "routine_query_error": err_r,
    "routine_row_count": len(baseline_routine),
    "routine_names": sorted(set(r[1] for r in baseline_routine)),
    "routine_migrator_can_execute_values": sorted(set(r[10] for r in baseline_routine)),
    "routine_app_can_execute_values": sorted(set(r[11] for r in baseline_routine)),
}

# Case 1: empty schema ACL
reset()
with conn(DB) as c:
    for sql in [
        "REVOKE ALL ON SCHEMA migration_internal FROM PUBLIC",
        "REVOKE ALL ON SCHEMA migration_internal FROM strikenova_staging_app",
        "REVOKE ALL ON SCHEMA migration_internal FROM strikenova_staging_migrator",
    ]:
        c.execute(sql)
    if TOPO == "B":
        c.execute(f"REVOKE ALL ON SCHEMA migration_internal FROM {DDL_OWNER}")
with conn(DB) as c:
    nspacl = c.execute(
        "SELECT nspacl FROM pg_namespace WHERE nspname='migration_internal'"
    ).fetchone()[0]
cols, rows, err = q(SCHEMA_SQL)
rows = [list(r) for r in rows]
schema_case = {
    "nspacl_raw": str(nspacl),
    "nspacl_is_empty_array": nspacl == [],
    "query_error": err,
    "row_count": len(rows),
    "rows": rows,
    "schema_row_present": any(r[0] == "migration_internal" for r in rows),
    "owner_visible": any(r[1] is not None for r in rows),
    "acl_fields_null": all(
        r[2] is None and r[3] is None and r[4] is None and r[5] is None for r in rows
    )
    if rows
    else False,
    "effective_columns_present": bool(rows)
    and all(
        all(isinstance(r[i], bool) for i in range(6, 14)) for r in rows
    ),
}
if rows:
    r0 = rows[0]
    schema_case.update(
        {
            "migrator_can_use": r0[6],
            "migrator_can_create": r0[7],
            "provisioner_can_use": r0[8],
            "provisioner_can_create": r0[9],
            "app_can_use": r0[10],
            "app_can_create": r0[11],
            "public_can_use": r0[12],
            "public_can_create": r0[13],
        }
    )
schema_case["fail_detected"] = bool(
    schema_case["schema_row_present"]
    and schema_case["acl_fields_null"]
    and schema_case.get("migrator_can_use") is False
    and schema_case.get("migrator_can_create") is False
)
results["empty_schema_acl"] = schema_case

# Case 2: empty routine ACL
reset()
with conn(DB) as c:
    c.execute("REVOKE ALL ON FUNCTION migration_internal.acquire_lease() FROM PUBLIC")
    c.execute(
        "REVOKE ALL ON FUNCTION migration_internal.acquire_lease() "
        "FROM strikenova_staging_migrator"
    )
with conn(DB) as c:
    proacl = c.execute(
        "SELECT proacl FROM pg_proc WHERE proname='acquire_lease'"
    ).fetchone()[0]
cols, rows, err = q(ROUTINE_SQL)
rows = [list(r) for r in rows]
routine_case = {
    "proacl_raw": str(proacl),
    "proacl_is_empty_array": proacl == [],
    "query_error": err,
    "row_count": len(rows),
    "rows": rows,
    "routine_present": any(r[1] == "acquire_lease" for r in rows),
    "acl_fields_null": all(
        r[6] is None and r[7] is None and r[8] is None and r[9] is None for r in rows
    )
    if rows
    else False,
    "effective_columns_present": bool(rows)
    and all(isinstance(r[10], bool) and isinstance(r[11], bool) for r in rows),
}
if rows:
    r0 = rows[0]
    routine_case.update(
        {
            "routine_owner": r0[3],
            "is_security_definer": r0[4],
            "routine_settings": str(r0[5]),
            "migrator_can_execute": r0[10],
            "app_can_execute": r0[11],
            "provisioner_can_execute": r0[12],
        }
    )
routine_case["fail_detected"] = bool(
    routine_case["routine_present"]
    and routine_case["acl_fields_null"]
    and routine_case.get("migrator_can_execute") is False
)
results["empty_routine_acl"] = routine_case

# Case 3: negative control - routine owned by app with missing migrator EXECUTE
reset()
with conn(DB) as c:
    c.execute(
        """CREATE FUNCTION migration_internal.neg_no_exec() RETURNS void
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$ SELECT 1; $$"""
    )
    c.execute(
        "ALTER FUNCTION migration_internal.neg_no_exec() OWNER TO strikenova_staging_app"
    )
    c.execute("REVOKE ALL ON FUNCTION migration_internal.neg_no_exec() FROM PUBLIC")
    c.execute(
        "REVOKE ALL ON FUNCTION migration_internal.neg_no_exec() "
        "FROM strikenova_staging_migrator"
    )
cols, rows, err = q(ROUTINE_SQL)
neg_rows = [list(r) for r in rows if r[1] == "neg_no_exec"]
results["negative_missing_migrator_execute"] = {
    "query_error": err,
    "routine_present": len(neg_rows) > 0,
    "row_count_for_routine": len(neg_rows),
    "migrator_can_execute_values": [r[10] for r in neg_rows],
    "detected": any(r[10] is False for r in neg_rows),
    "routine_visible_while_defect": len(neg_rows) > 0,
}
with conn(DB) as c:
    c.execute("DROP FUNCTION IF EXISTS migration_internal.neg_no_exec()")

# Case 4: NULL vs empty ACL distinction
reset()
with conn(DB) as c:
    c.execute(
        """CREATE FUNCTION migration_internal.null_acl_probe() RETURNS void
    LANGUAGE sql AS $$ SELECT 1; $$"""
    )
with conn(DB) as c:
    null_proacl = c.execute(
        "SELECT proacl FROM pg_proc WHERE proname='null_acl_probe'"
    ).fetchone()[0]
cols, rows, err = q(ROUTINE_SQL)
probe_rows = [list(r) for r in rows if r[1] == "null_acl_probe"]

with conn(DB) as c:
    c.execute("CREATE SCHEMA acl_null_probe")
with conn(DB) as c:
    null_nspacl = c.execute(
        "SELECT nspacl FROM pg_namespace WHERE nspname='acl_null_probe'"
    ).fetchone()[0]
cols_s, rows_s, err_s = q(SCHEMA_NULL_PROBE_SQL)
schema_probe_rows = [list(r) for r in rows_s if r[0] == "acl_null_probe"]

_, rows_null_explode, err_null_explode = q(
    "SELECT * FROM aclexplode(NULL::aclitem[])"
)
_, rows_empty_explode, err_empty_explode = q(
    "SELECT * FROM aclexplode('{}'::aclitem[])"
)

results["null_vs_empty"] = {
    "null_probe_proacl": str(null_proacl),
    "null_probe_proacl_is_None": null_proacl is None,
    "probe_routine_present": len(probe_rows) > 0,
    "probe_grantees": [r[6] for r in probe_rows],
    "null_probe_uses_acldefault_public_execute": any(
        r[6] == "PUBLIC" for r in probe_rows
    ),
    "null_probe_nspacl": str(null_nspacl),
    "null_probe_nspacl_is_None": null_nspacl is None,
    "schema_probe_present": len(schema_probe_rows) > 0,
    "schema_probe_acl_rows": len(schema_probe_rows),
    "schema_probe_grantees": [r[2] for r in schema_probe_rows],
    "aclexplode_null_row_count": len(rows_null_explode),
    "aclexplode_null_error": err_null_explode,
    "aclexplode_empty_row_count": len(rows_empty_explode),
    "aclexplode_empty_error": err_empty_explode,
    "note": (
        "NULL proacl/nspacl triggers acldefault(...) expansion; empty array [] "
        "produces zero ACL rows while the routine/schema row remains via LEFT JOIN."
    ),
}
with conn(DB) as c:
    c.execute("DROP FUNCTION IF EXISTS migration_internal.null_acl_probe()")
    c.execute("DROP SCHEMA acl_null_probe")

# Leave compliant fixture
reset()

results["all_negative_controls_detected"] = bool(
    results["negative_missing_migrator_execute"]["detected"]
    and schema_case["fail_detected"]
    and routine_case["fail_detected"]
)

with open(OUT_PATH, "w", encoding="utf-8") as f:
    json.dump(results, f, indent=1, sort_keys=True, default=str)
print("SAVED", OUT_PATH)
print(
    "empty_schema rows:",
    results["empty_schema_acl"]["row_count"],
    "present:",
    results["empty_schema_acl"]["schema_row_present"],
    "migrator_can_use:",
    results["empty_schema_acl"].get("migrator_can_use"),
)
print(
    "empty_routine rows:",
    results["empty_routine_acl"]["row_count"],
    "present:",
    results["empty_routine_acl"]["routine_present"],
    "migrator_can_execute:",
    results["empty_routine_acl"].get("migrator_can_execute"),
)
print("negative detected:", results["negative_missing_migrator_execute"]["detected"])
print("null probe proacl is None:", results["null_vs_empty"]["null_probe_proacl_is_None"])
if not results["all_negative_controls_detected"]:
    raise SystemExit(1)
