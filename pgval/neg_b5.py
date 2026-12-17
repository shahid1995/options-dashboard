import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import conn

if len(sys.argv) != 2 or sys.argv[1] not in ("A", "B"):
    raise SystemExit("usage: neg_b5.py A|B")

TOPO = sys.argv[1]
DB_BY_TOPO = {"A": "staging_topo_a", "B": "staging_topo_b"}
OUT_BY_TOPO = {"A": "neg_results_topoA.json", "B": "neg_results_topoB.json"}
DB = DB_BY_TOPO[TOPO]
CREATOR = "strikenova_staging_migrator" if TOPO == "A" else "strikenova_staging_ddl_owner"
APP = "strikenova_staging_app"
OUT_PATH = os.path.join(HERE, OUT_BY_TOPO[TOPO])


def reset(with_defaults=True):
    subprocess.run(
        [sys.executable, os.path.join(HERE, "setup_topo.py"), TOPO],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=HERE,
    )
    cmd = [sys.executable, os.path.join(HERE, "setup_db.py"), TOPO]
    if not with_defaults:
        cmd.append("--no-defaults")
    subprocess.run(
        cmd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=HERE,
    )


B5_SQL = """
SELECT d.defaclrole::regrole AS owner_role,
       n.nspname AS schema_name,
       d.defaclobjtype AS object_type,
       CASE WHEN a.grantee = 0::oid
            THEN 'PUBLIC'
            ELSE a.grantee::regrole::text END AS grantee,
       a.grantor::regrole AS grantor,
       a.privilege_type,
       a.is_grantable
FROM pg_default_acl d
LEFT JOIN LATERAL aclexplode(d.defaclacl) AS a ON true
LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
WHERE n.nspname IS NULL
   OR (n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname::text !~ '^pg_(toast_)?temp_[0-9]+$');
"""


def run_b5():
    with conn(DB) as c:
        cur = c.execute(B5_SQL)
        rows = cur.fetchall()
        cols = [d.name for d in cur.description]
    rows = sorted(
        (list(r) for r in rows),
        key=lambda r: json.dumps(r, sort_keys=True, default=str),
    )
    return cols, rows


REQUIRED = {
    ("r", "SELECT"),
    ("r", "INSERT"),
    ("r", "UPDATE"),
    ("r", "DELETE"),
    ("S", "USAGE"),
}


def present_set(rows):
    return set(
        (r[2], r[5])
        for r in rows
        if r[3] == APP and r[0] == CREATOR and r[1] == "public"
    )


def exec_sql(sql):
    with conn(DB) as c:
        c.execute(sql)


out = {}
cases = [
    (
        "remove_table_select",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE SELECT ON TABLES FROM {APP}",
    ),
    (
        "remove_table_insert",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE INSERT ON TABLES FROM {APP}",
    ),
    (
        "remove_table_update",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE UPDATE ON TABLES FROM {APP}",
    ),
    (
        "remove_table_delete",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE DELETE ON TABLES FROM {APP}",
    ),
    (
        "remove_seq_usage",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE USAGE ON SEQUENCES FROM {APP}",
    ),
]

for name, sql in cases:
    reset()
    exec_sql(sql)
    cols, rows = run_b5()
    pres = present_set(rows)
    missing = REQUIRED - pres
    out[name] = {
        "cols": cols,
        "rows": rows,
        "present": sorted(list(pres)),
        "missing": sorted(list(missing)),
        "fail_triggered": len(missing) > 0,
        "rowcount": len(rows),
    }
    print(name, "missing", missing, "rows", len(rows))

# Remove all expected defaults from a fixture that had them.
name = "remove_all_defaults"
reset(with_defaults=True)
for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
    exec_sql(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public "
        f"REVOKE {priv} ON TABLES FROM {APP}"
    )
exec_sql(
    f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public "
    f"REVOKE USAGE ON SEQUENCES FROM {APP}"
)
cols, rows = run_b5()
pres = present_set(rows)
missing = REQUIRED - pres
out[name] = {
    "precondition": "fixture created with defaults, then all five grants revoked",
    "cols": cols,
    "rows": rows,
    "present": sorted(list(pres)),
    "missing": sorted(list(missing)),
    "fail_triggered": len(missing) > 0 and len(rows) == 0,
    "rowcount": len(rows),
}
print(name, "rows", len(rows), "missing", missing)

# Fresh fixture with defaults never granted (distinct precondition).
name = "no_matching_entries"
reset(with_defaults=False)
cols, rows = run_b5()
creator_rows = [r for r in rows if r[0] == CREATOR]
out[name] = {
    "precondition": "fresh fixture created with setup_db.py --no-defaults",
    "cols": cols,
    "rows": rows,
    "creator_rows": len(creator_rows),
    "fail_triggered": len(rows) == 0 or len(creator_rows) == 0,
    "rowcount": len(rows),
}
print(name, "total rows", len(rows), "creator rows", len(creator_rows))

# NULL defaclacl experiment. Supported DDL does not produce a NULL row.
name = "null_acl_experiment"
reset()
variants = []
exec_sql(
    f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public "
    f"GRANT SELECT ON TABLES TO {APP}"
)
exec_sql(
    f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public "
    f"REVOKE SELECT ON TABLES FROM {APP}"
)
with conn(DB) as c:
    null_rows = c.execute(
        "SELECT count(*) FROM pg_default_acl WHERE defaclacl IS NULL"
    ).fetchone()[0]
variants.append({"variant": "grant_then_revoke_all", "null_rows": null_rows})

try:
    exec_sql(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public "
        f"REVOKE ALL ON TABLES FROM {APP}"
    )
    variants.append({"variant": "revoke_all_noop", "ok": True})
except Exception as e:
    variants.append({"variant": "revoke_all_noop", "error": str(e)})

with conn(DB) as c:
    final_null_rows = c.execute(
        "SELECT count(*) FROM pg_default_acl WHERE defaclacl IS NULL"
    ).fetchone()[0]
variants.append({"variant": "final_null_count", "null_rows": final_null_rows})
cols, rows = run_b5()
out[name] = {
    "executed_negative_control": False,
    "variants": variants,
    "cols": cols,
    "rows": rows,
    "b5_rowcount": len(rows),
    "null_rows_final": final_null_rows,
    "reason": (
        "Supported DDL (GRANT/REVOKE DEFAULT PRIVILEGES) did not produce a NULL "
        "defaclacl row; revoking all privileges removes the catalog row. "
        "The NULL-row branch remains reasoned, not directly executed. "
        "No system-catalog mutation was performed."
    ),
}
print(name, variants)

# Leave compliant fixture.
reset(with_defaults=True)

control_names = [name for name, _ in cases] + [
    "remove_all_defaults",
    "no_matching_entries",
]
all_triggered = all(out[name]["fail_triggered"] for name in control_names)
out["_summary"] = {
    "executed_negative_controls": control_names,
    "all_negative_controls_detected": all_triggered,
    "null_defaclacl_executed": False,
}

with open(OUT_PATH, "w", encoding="utf-8") as f:
    json.dump(out, f, indent=1, sort_keys=True, default=str)
print("SAVED", OUT_PATH)
if not all_triggered:
    raise SystemExit(1)
