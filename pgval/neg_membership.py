"""Issue #193 Workstream A: B.2 membership validation with negative controls.

PostgreSQL 16.16 disposable fixtures only. No Neon/Render/provider access.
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

def q(sql, db=DB):
    c = conn(db)
    try:
        cur = c.execute(sql)
        rows = cur.fetchall() if cur.description else []
        cols = [d.name for d in cur.description] if cur.description else []
        return cols, rows, None
    except Exception as e:
        return [], [], str(e)
    finally:
        c.close()

# Corrected reverse incoming-membership query (filters superusers)
REVERSE_SQL = """
SELECT r.rolname AS potential_member,
       g.rolname AS protected_role,
       pg_has_role(r.rolname, g.rolname, 'MEMBER') AS is_member,
       pg_has_role(r.rolname, g.rolname, 'USAGE') AS has_usage,
       pg_has_role(r.rolname, g.rolname, 'SET') AS can_set_role,
       pg_has_role(r.rolname, g.rolname, 'MEMBER WITH ADMIN OPTION') AS can_administer
FROM pg_roles r
CROSS JOIN pg_roles g
WHERE g.rolname IN ('strikenova_staging_owner','strikenova_staging_migrator','strikenova_staging_app')
  AND r.oid <> g.oid
  AND NOT r.rolsuper
  AND pg_has_role(r.rolname, g.rolname, 'MEMBER')
ORDER BY g.rolname, r.rolname;
"""

# Uncorrected (superusers included) for demonstration
REVERSE_UNFILTERED_SQL = REVERSE_SQL.replace("  AND NOT r.rolsuper\n", "")

DIRECT_SQL = """
SELECT r.rolname AS member, g.rolname AS granted_role,
       m.admin_option, m.inherit_option, m.set_option,
       m.grantor::regrole AS grantor
FROM pg_auth_members m
JOIN pg_roles r ON r.oid = m.member
JOIN pg_roles g ON g.oid = m.roleid
WHERE r.rolname IN ('strikenova_staging_owner','strikenova_staging_migrator','strikenova_staging_app')
   OR g.rolname IN ('strikenova_staging_owner','strikenova_staging_migrator','strikenova_staging_app')
ORDER BY member, granted_role;
"""

SUPERUSER_CHECK_SQL = """
SELECT r.rolname, g.rolname,
       pg_has_role(r.rolname, g.rolname, 'MEMBER') AS implicit_member
FROM pg_roles r CROSS JOIN pg_roles g
WHERE r.rolsuper AND g.rolname IN ('strikenova_staging_owner','strikenova_staging_migrator','strikenova_staging_app')
ORDER BY r.rolname, g.rolname;
"""

SUPERUSER_INV_SQL = """
SELECT rolname, rolsuper FROM pg_roles
WHERE rolname IN ('postgres','cloud_admin','neon_superuser','strikenova_staging_owner',
                  'strikenova_staging_migrator','strikenova_staging_app','strikenova_staging_ddl_owner')
ORDER BY rolname;
"""

results = {"topology": TOPO, "database": DB}

# Server proof
v, n = server_version()
results["server_version"] = v
results["server_version_num"] = n
assert int(n) == 160016, f"expected 160016 got {n}"

reset()

# 1. Superuser inventory
cols, rows, err = q(SUPERUSER_INV_SQL)
results["superuser_inventory"] = {"cols": cols, "rows": [list(r) for r in rows], "error": err}

# 2. Demonstrate implicit superuser membership (pg_has_role returns true)
cols, rows, err = q(SUPERUSER_CHECK_SQL)
results["superuser_implicit_membership"] = {"cols": cols, "rows": [list(r) for r in rows], "error": err}

# 3. Direct edges baseline
cols, rows, err = q(DIRECT_SQL)
results["direct_edges_baseline"] = {"cols": cols, "rows": [list(r) for r in rows], "error": err}

# 4. Reverse incoming (uncorrected) - shows superusers
cols, rows, err = q(REVERSE_UNFILTERED_SQL)
results["reverse_incoming_unfiltered"] = {"cols": cols, "rows": [list(r) for r in rows], "error": err}

# 5. Reverse incoming (corrected) - excludes superusers
cols, rows, err = q(REVERSE_SQL)
results["reverse_incoming_corrected"] = {"cols": cols, "rows": [list(r) for r in rows], "error": err}

# 6. Negative controls
neg = {}
# 6.1 unexpected direct non-superuser membership into provisioning
reset()
# inject: grant migrator to app? We need a non-superuser role that becomes member of protected.
# Use an intermediary non-superuser role granted membership into provisioning.
c = conn(DB)
c.execute("CREATE ROLE intermediary_role NOLOGIN NOSUPERUSER")
c.execute("GRANT strikenova_staging_owner TO intermediary_role")
c.close()
cols, rows, err = q(REVERSE_SQL)
injected_rows = [list(r) for r in rows]
neg["direct_into_provisioning"] = {
    "injected": "GRANT strikenova_staging_owner TO intermediary_role",
    "reverse_rows": injected_rows,
    "detected": any(r[0] == "intermediary_role" for r in rows),
}
reset()

# 6.2 unexpected direct into migrator
reset()
c = conn(DB)
c.execute("CREATE ROLE intermediary_role NOLOGIN NOSUPERUSER")
c.execute("GRANT strikenova_staging_migrator TO intermediary_role")
c.close()
cols, rows, err = q(REVERSE_SQL)
neg["direct_into_migrator"] = {
    "injected": "GRANT strikenova_staging_migrator TO intermediary_role",
    "reverse_rows": [list(r) for r in rows],
    "detected": any(r[0] == "intermediary_role" for r in rows),
}
reset()

# 6.3 unexpected direct into app
reset()
c = conn(DB)
c.execute("CREATE ROLE intermediary_role NOLOGIN NOSUPERUSER")
c.execute("GRANT strikenova_staging_app TO intermediary_role")
c.close()
cols, rows, err = q(REVERSE_SQL)
neg["direct_into_app"] = {
    "injected": "GRANT strikenova_staging_app TO intermediary_role",
    "reverse_rows": [list(r) for r in rows],
    "detected": any(r[0] == "intermediary_role" for r in rows),
}
reset()

# 6.4 transitive path into protected identity
reset()
c = conn(DB)
c.execute("CREATE ROLE intermediary_role NOLOGIN NOSUPERUSER")
# intermediary -> app -> ? make app a member of migrator? Instead: intermediary member of app, and app already... 
# Better: create path intermediary_role -> some_role -> protected. Use: grant app to intermediary, then grant migrator to app (unexpected).
c.execute("GRANT strikenova_staging_app TO intermediary_role")
c.execute("GRANT strikenova_staging_migrator TO strikenova_staging_app")
c.close()
cols, rows, err = q(REVERSE_SQL)
neg["transitive_into_migrator"] = {
    "injected": "intermediary_role -> app -> migrator",
    "reverse_rows": [list(r) for r in rows],
    "detected": any(r[0] == "intermediary_role" and r[1] == "strikenova_staging_migrator" for r in rows),
}
reset()

# 6.5 unexpected membership path into Topology B DDL-owner
if TOPO == "B":
    reset()
    c = conn(DB)
    c.execute("CREATE ROLE intermediary_role NOLOGIN NOSUPERUSER")
    c.execute(f"GRANT {DDL_OWNER} TO intermediary_role")
    c.close()
    cols, rows, err = q(REVERSE_SQL)
    # DDL-owner is not in protected list; check via separate query
    cols2, rows2, err2 = q(f"""
        SELECT r.rolname, pg_has_role(r.rolname, '{DDL_OWNER}', 'MEMBER') AS m
        FROM pg_roles r WHERE r.rolname='intermediary_role';
    """)
    neg["into_ddl_owner"] = {
        "injected": f"GRANT {DDL_OWNER} TO intermediary_role",
        "has_role_member": [list(r) for r in rows2],
        "detected": any(r[1] is True for r in rows2),
    }
    reset()

# 6.6 unexpected option combination / grantor
reset()
c = conn(DB)
# re-grant provisioning->migrator with wrong options (SET TRUE) using cloud_admin
ca = conn(DB, user="cloud_admin")
try:
    ca.execute("REVOKE strikenova_staging_migrator FROM strikenova_staging_owner")
except Exception:
    pass
ca.execute("GRANT strikenova_staging_migrator TO strikenova_staging_owner WITH INHERIT FALSE, SET TRUE, ADMIN TRUE")
ca.close()
# check direct edge options
cols, rows, err = q(DIRECT_SQL)
bad = [list(r) for r in rows if r[0]=="strikenova_staging_owner" and r[1]=="strikenova_staging_migrator"]
neg["option_mismatch_grantor"] = {
    "injected": "provisioning->migrator with SET TRUE (should be SET FALSE)",
    "edge": bad,
    "detected": any(r[4] is True for r in bad),  # set_option true
}
reset()

results["negative_controls"] = neg

# Final compliant baseline restored
reset()
cols, rows, err = q(REVERSE_SQL)
results["final_baseline_reverse"] = {"cols": cols, "rows": [list(r) for r in rows], "error": err}

out_path = os.path.join(os.path.dirname(__file__), f"neg_membership_topo{TOPO}.json")
with open(out_path, "w") as f:
    json.dump(results, f, indent=1, default=str)
print("SAVED", out_path)
print("superuser implicit rows:", len(results["superuser_implicit_membership"]["rows"]))
print("corrected reverse rows:", len(results["reverse_incoming_corrected"]["rows"]))
print("neg controls:", {k: v.get("detected") for k,v in neg.items()})
