import json, psycopg

blocks = json.load(open('pgval/blocks_current.json'))
OWNER_ROLE_VALUE = "strikenova_staging_ddl_owner"

def conn(db):
    return psycopg.connect(f"host=/tmp/pgsock port=54321 dbname={db} user=postgres")

results = {}
for db in ["staging_topo_a","staging_topo_b"]:
    results[db] = {}
    c = conn(db)
    for b in blocks:
        sql = b['sql']
        if db == "staging_topo_b":
            sql = sql.replace("<exact STRIKENOVA_OWNER_ROLE value>", OWNER_ROLE_VALUE)
        if "<exact STRIKENOVA_OWNER_ROLE value>" in sql:
            results[db][b['start_line']] = {"skipped": "topology-B-only placeholder not substituted (topo A)"}
            continue
        try:
            cur = c.execute(sql)
            rows = cur.fetchall()
            cols = [d.name for d in cur.description] if cur.description else []
            results[db][b['start_line']] = {"ok": True, "cols": cols, "rowcount": len(rows), "rows": [list(r) for r in rows]}
        except Exception as e:
            results[db][b['start_line']] = {"ok": False, "error": str(e)}
    c.close()

json.dump(results, open('pgval/results_run1.json','w'), indent=1, default=str)
for db in results:
    oks = sum(1 for v in results[db].values() if v.get('ok'))
    errs = sum(1 for v in results[db].values() if v.get('ok') is False)
    skips = sum(1 for v in results[db].values() if 'skipped' in v)
    print(db, "ok", oks, "errors", errs, "skipped", skips, "total", len(results[db]))
