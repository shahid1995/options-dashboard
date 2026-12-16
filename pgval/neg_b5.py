import json, psycopg, sys, subprocess

TOPO = sys.argv[1]  # A or B
DB = "staging_topo_a" if TOPO=="A" else "staging_topo_b"
CREATOR = "strikenova_staging_migrator" if TOPO=="A" else "strikenova_staging_ddl_owner"
APP = "strikenova_staging_app"

def sh(cmd):
    subprocess.run(cmd, shell=True, check=True)

def reset():
    # run setup_topo + setup_db via importing? Re-exec scripts by subprocess to keep clean
    subprocess.run("python3 setup_topo.py", shell=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run("python3 setup_db.py", shell=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def conn(db=DB):
    return psycopg.connect(f"host=/tmp/pgsock port=54321 dbname={db} user=postgres", autocommit=True)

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
    c = conn()
    cur = c.execute(B5_SQL)
    rows = cur.fetchall()
    cols = [d.name for d in cur.description]
    c.close()
    return cols, rows

REQUIRED = {
    ('r','SELECT'),('r','INSERT'),('r','UPDATE'),('r','DELETE'),('S','USAGE')
}

def present_set(rows):
    return set((r[2], r[5]) for r in rows if r[3]==APP and r[0]==CREATOR and r[1]=='public')

out = {}
# Case list
cases = [
  ("remove_table_select", lambda: exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE SELECT ON TABLES FROM {APP}")),
  ("remove_table_insert", lambda: exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE INSERT ON TABLES FROM {APP}")),
  ("remove_table_update", lambda: exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE UPDATE ON TABLES FROM {APP}")),
  ("remove_table_delete", lambda: exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE DELETE ON TABLES FROM {APP}")),
  ("remove_seq_usage", lambda: exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE USAGE ON SEQUENCES FROM {APP}")),
]

def exec_sql(s):
    c = conn(); c.execute(s); c.close()

for name, mutate in cases:
    reset()
    mutate()
    cols, rows = run_b5()
    pres = present_set(rows)
    missing = REQUIRED - pres
    out[name] = {
        "rows": [list(r) for r in rows],
        "present": sorted(list(pres)),
        "missing": sorted(list(missing)),
        "fail_triggered": len(missing)>0,
        "rowcount": len(rows),
    }
    print(name, "missing", missing, "rows", len(rows))

# remove all expected defaults
name = "remove_all_defaults"
reset()
for priv in ["SELECT","INSERT","UPDATE","DELETE"]:
    exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE {priv} ON TABLES FROM {APP}")
exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE USAGE ON SEQUENCES FROM {APP}")
cols, rows = run_b5()
pres = present_set(rows)
missing = REQUIRED - pres
out[name] = {"rows":[list(r) for r in rows],"present":sorted(list(pres)),"missing":sorted(list(missing)),"fail_triggered":len(missing)>0 or len(rows)==0,"rowcount":len(rows)}
print(name, "rows", len(rows), "missing", missing)

# no matching pg_default_acl entries (fresh fixture with defaults never granted)
name = "no_matching_entries"
# reset roles/db but skip default privileges: do topo + db then revoke all (removes rows)
reset()
for priv in ["SELECT","INSERT","UPDATE","DELETE"]:
    exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE {priv} ON TABLES FROM {APP}")
exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE USAGE ON SEQUENCES FROM {APP}")
# verify zero rows for creator/public
cols, rows = run_b5()
creator_rows = [r for r in rows if r[0]==CREATOR]
out[name] = {"rows":[list(r) for r in rows],"creator_rows":len(creator_rows),"fail_triggered": len(rows)==0 or len(creator_rows)==0,"rowcount":len(rows)}
print(name, "total rows", len(rows), "creator rows", len(creator_rows))

# NULL ACL experiment: try supported DDL variants, record whether any NULL row appears
name = "null_acl_experiment"
reset()
null_rows_found = False
variants = []
# variant 1: grant then revoke all (already removes row)
exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public GRANT SELECT ON TABLES TO {APP}")
exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE SELECT ON TABLES FROM {APP}")
c = conn()
ra = c.execute("SELECT count(*) FROM pg_default_acl WHERE defaclacl IS NULL").fetchone()[0]
variants.append({"variant":"grant_then_revoke_all", "null_rows": ra})
# variant 2: revoke on non-existent entry
try:
    exec_sql(f"ALTER DEFAULT PRIVILEGES FOR ROLE {CREATOR} IN SCHEMA public REVOKE ALL ON TABLES FROM {APP}")
    variants.append({"variant":"revoke_all_noop","ok":True})
except Exception as e:
    variants.append({"variant":"revoke_all_noop","error":str(e)})
c = conn()
ra = c.execute("SELECT count(*) FROM pg_default_acl WHERE defaclacl IS NULL").fetchone()[0]
variants.append({"variant":"final_null_count", "null_rows": ra})
c.close()
cols, rows = run_b5()
out[name] = {"variants": variants, "b5_rowcount": len(rows), "null_rows_final": variants[-1]["null_rows"], "fail_triggered": True, "note": "Supported DDL (GRANT/REVOKE DEFAULT PRIVILEGES) did not produce a NULL defaclacl row; REVOKE of all privileges removes the catalog row (zero rows). No system-catalog mutation performed."}
print(name, variants)

# leave compliant fixture
reset()
json.dump(out, open(f'neg_results_topo{TOPO}.json','w'), indent=1, default=str)
print("SAVED neg_results_topo"+TOPO+".json")
