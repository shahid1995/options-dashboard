"""Issue #193 Workstream A: B.2 membership validation with negative controls.

PostgreSQL 16.16 disposable fixture only. No Neon/Render/provider access.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import conn, server_version

if len(sys.argv) != 2 or sys.argv[1] not in ("A", "B"):
    raise SystemExit("usage: neg_membership.py A|B")

TOPO = sys.argv[1]
DB_BY_TOPO = {"A": "staging_topo_a", "B": "staging_topo_b"}
OUT_BY_TOPO = {
    "A": "neg_membership_topoA.json",
    "B": "neg_membership_topoB.json",
}
DB = DB_BY_TOPO[TOPO]
DDL_OWNER = "strikenova_staging_ddl_owner"
OUT_PATH = os.path.join(HERE, OUT_BY_TOPO[TOPO])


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


def q(sql, db=DB):
    with conn(db) as c:
        try:
            cur = c.execute(sql)
            rows = cur.fetchall() if cur.description else []
            cols = [d.name for d in cur.description] if cur.description else []
            return cols, rows, None
        except Exception as e:
            return [], [], str(e)


def _sort_rows(rows):
    return sorted(
        (list(r) for r in rows),
        key=lambda r: json.dumps(r, sort_keys=True, default=str),
    )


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

REVERSE_DDL_OWNER_SQL = """
SELECT r.rolname AS potential_member,
       g.rolname AS protected_role,
       pg_has_role(r.rolname, g.rolname, 'MEMBER') AS is_member,
       pg_has_role(r.rolname, g.rolname, 'USAGE') AS has_usage,
       pg_has_role(r.rolname, g.rolname, 'SET') AS can_set_role,
       pg_has_role(r.rolname, g.rolname, 'MEMBER WITH ADMIN OPTION') AS can_administer
FROM pg_roles r
CROSS JOIN pg_roles g
WHERE g.rolname = 'strikenova_staging_ddl_owner'
  AND r.oid <> g.oid
  AND NOT r.rolsuper
  AND pg_has_role(r.rolname, g.rolname, 'MEMBER')
ORDER BY g.rolname, r.rolname;
"""

# Uncorrected (superusers included) for the PostgreSQL 16 demonstration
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
ORDER BY member, granted_role, grantor;
"""

SUPERUSER_CHECK_SQL = """
SELECT r.rolname AS member_role, g.rolname AS granted_role,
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
results["superuser_inventory"] = {"cols": cols, "rows": _sort_rows(rows), "error": err}

# 2. Demonstrate implicit superuser membership (pg_has_role returns true)
cols, rows, err = q(SUPERUSER_CHECK_SQL)
results["superuser_implicit_membership"] = {
    "cols": cols,
    "rows": _sort_rows(rows),
    "error": err,
}

# 3. Direct edges baseline
cols, rows, err = q(DIRECT_SQL)
results["direct_edges_baseline"] = {
    "cols": cols,
    "rows": _sort_rows(rows),
    "error": err,
}

# 4. Reverse incoming (uncorrected) - shows superusers
cols, rows, err = q(REVERSE_UNFILTERED_SQL)
results["reverse_incoming_unfiltered"] = {
    "cols": cols,
    "rows": _sort_rows(rows),
    "error": err,
}

# 5. Reverse incoming (corrected) - excludes superusers
cols, rows, err = q(REVERSE_SQL)
results["reverse_incoming_corrected"] = {
    "cols": cols,
    "rows": _sort_rows(rows),
    "error": err,
}

neg = {}


def _create_two_roles(c):
    c.execute("CREATE ROLE intermediary_role NOLOGIN NOSUPERUSER")
    c.execute("CREATE ROLE bridge_role NOLOGIN NOSUPERUSER")


def inject_direct(target, reverse_sql):
    reset()
    with conn(DB) as c:
        _create_two_roles(c)
        c.execute(f"GRANT {target} TO intermediary_role")
    cols, rows, err = q(reverse_sql)
    return cols, _sort_rows(rows), err


def inject_transitive(target, reverse_sql):
    reset()
    with conn(DB) as c:
        _create_two_roles(c)
        c.execute("GRANT bridge_role TO intermediary_role")
        c.execute(f"GRANT {target} TO bridge_role")
    cols, rows, err = q(reverse_sql)
    return cols, _sort_rows(rows), err


protected = [
    ("provisioning", "strikenova_staging_owner"),
    ("migrator", "strikenova_staging_migrator"),
    ("app", "strikenova_staging_app"),
]

for label, target in protected:
    cols, rows, err = inject_direct(target, REVERSE_SQL)
    rows = [r for r in rows if r[0] == "intermediary_role"]
    neg[f"direct_into_{label}"] = {
        "injected": f"GRANT {target} TO intermediary_role",
        "cols": cols,
        "reverse_rows": rows,
        "error": err,
        "detected": any(r[0] == "intermediary_role" and r[1] == target for r in rows),
    }

for label, target in protected:
    cols, rows, err = inject_transitive(target, REVERSE_SQL)
    rows = [r for r in rows if r[0] == "intermediary_role"]
    neg[f"transitive_into_{label}"] = {
        "injected": f"intermediary_role -> bridge_role -> {target}",
        "cols": cols,
        "reverse_rows": rows,
        "error": err,
        "detected": any(r[0] == "intermediary_role" and r[1] == target for r in rows),
    }

if TOPO == "B":
    cols, rows, err = inject_direct(DDL_OWNER, REVERSE_DDL_OWNER_SQL)
    rows = [r for r in rows if r[0] == "intermediary_role"]
    neg["into_ddl_owner_direct"] = {
        "injected": f"GRANT {DDL_OWNER} TO intermediary_role",
        "cols": cols,
        "reverse_rows": rows,
        "error": err,
        "detected": any(r[1] == DDL_OWNER for r in rows),
    }
    cols, rows, err = inject_transitive(DDL_OWNER, REVERSE_DDL_OWNER_SQL)
    rows = [r for r in rows if r[0] == "intermediary_role"]
    neg["into_ddl_owner_transitive"] = {
        "injected": f"intermediary_role -> bridge_role -> {DDL_OWNER}",
        "cols": cols,
        "reverse_rows": rows,
        "error": err,
        "detected": any(r[1] == DDL_OWNER for r in rows),
    }

# Unexpected option combination
reset()
with conn(DB) as c:
    c.execute("REVOKE strikenova_staging_migrator FROM strikenova_staging_owner")
    c.execute(
        "GRANT strikenova_staging_migrator TO strikenova_staging_owner "
        "WITH INHERIT FALSE, SET TRUE, ADMIN TRUE"
    )
cols, rows, err = q(DIRECT_SQL)
bad = [
    list(r)
    for r in rows
    if r[0] == "strikenova_staging_owner" and r[1] == "strikenova_staging_migrator"
]
if not any(r[4] is True for r in bad):
    raise RuntimeError("option_mismatch_set_true injection did not take effect")
neg["option_mismatch_set_true"] = {
    "injected": "provisioning->migrator with SET TRUE (SET FALSE required)",
    "cols": cols,
    "edge": bad,
    "error": err,
    "detected": any(r[4] is True for r in bad),
}
reset()

results["negative_controls"] = neg
all_detected = all(control["detected"] for control in neg.values())
results["all_negative_controls_detected"] = all_detected

# Final compliant baseline restored
cols, rows, err = q(REVERSE_SQL)
results["final_baseline_reverse"] = {
    "cols": cols,
    "rows": _sort_rows(rows),
    "error": err,
}

with open(OUT_PATH, "w", encoding="utf-8") as f:
    json.dump(results, f, indent=1, sort_keys=True, default=str)
print("SAVED", OUT_PATH)
print("superuser implicit rows:", len(results["superuser_implicit_membership"]["rows"]))
print("corrected reverse rows:", len(results["reverse_incoming_corrected"]["rows"]))
print("neg controls:", {k: v.get("detected") for k, v in neg.items()})
if not all_detected:
    raise SystemExit(1)
