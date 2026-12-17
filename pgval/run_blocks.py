"""Execute the extracted Appendix B SQL blocks against one topology fixture.

Every statement runs on an autocommit connection. A SQL error is recorded as
{"ok": false, "error": ...} and the runner continues with the next block; the
JSON file is always written, and the process exits 1 if the connection, the
server-version check, or any SQL block fails. Row order is sorted
lexicographically so repeated runs produce the same JSON.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from common import conn, server_version

BLOCKS_PATH = os.path.join(HERE, "blocks_current.json")
OWNER_ROLE_VALUE = "strikenova_staging_ddl_owner"


def load_blocks():
    with open(BLOCKS_PATH, encoding="utf-8") as f:
        return json.load(f)


def _sort_rows(rows):
    return sorted(
        (list(r) for r in rows),
        key=lambda r: json.dumps(r, sort_keys=True, default=str),
    )


def run_database(db, blocks, owner_role_value=OWNER_ROLE_VALUE):
    """Run blocks against db and return the per-block result mapping."""
    results = {}
    try:
        with conn(db) as c:
            for block in blocks:
                sql = block["sql"]
                if db == "staging_topo_b":
                    sql = sql.replace("<exact STRIKENOVA_OWNER_ROLE value>", owner_role_value)
                if "<exact STRIKENOVA_OWNER_ROLE value>" in sql:
                    results[block["start_line"]] = {
                        "skipped": "topology-B-only placeholder not substituted (topo A)"
                    }
                    continue
                try:
                    cur = c.execute(sql)
                    result_sets = []
                    while True:
                        rows = cur.fetchall() if cur.description else []
                        cols = [d.name for d in cur.description] if cur.description else []
                        result_sets.append(
                            {
                                "cols": cols,
                                "rowcount": len(rows),
                                "rows": _sort_rows(rows),
                            }
                        )
                        if not cur.nextset():
                            break
                    first = result_sets[0]
                    entry = {
                        "ok": True,
                        "cols": first["cols"],
                        "rowcount": first["rowcount"],
                        "rows": first["rows"],
                    }
                    if len(result_sets) > 1:
                        entry["result_sets"] = result_sets
                    results[block["start_line"]] = entry
                except Exception as e:
                    results[block["start_line"]] = {
                        "ok": False,
                        "error": str(e),
                        "sqlstate": getattr(e, "sqlstate", None),
                    }
    except Exception as e:
        results["connection_error"] = {
            "ok": False,
            "error": str(e),
            "sqlstate": getattr(e, "sqlstate", None),
        }
    return results


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("A", "B"):
        raise SystemExit("usage: run_blocks.py A|B")
    topo = sys.argv[1]
    if topo == "A":
        db = "staging_topo_a"
        out_path = os.path.join(HERE, "results_topoA.json")
    else:
        db = "staging_topo_b"
        out_path = os.path.join(HERE, "results_topoB.json")

    result = {"topology": topo, "database": db}
    fatal = None
    try:
        version_text, version_num = server_version()
        result["server_version"] = version_text
        result["server_version_num"] = version_num
        if int(version_num) != 160016:
            raise RuntimeError(f"expected server_version_num 160016, got {version_num}")
        blocks = load_blocks()
        result["blocks"] = run_database(db, blocks)
    except Exception as e:
        fatal = str(e)
        result["fatal_error"] = fatal
        result.setdefault("blocks", {})

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, sort_keys=True, default=str)

    blocks_result = result.get("blocks", {})
    oks = sum(1 for v in blocks_result.values() if v.get("ok") is True)
    errs = sum(1 for v in blocks_result.values() if v.get("ok") is False)
    skips = sum(1 for v in blocks_result.values() if "skipped" in v)
    print(
        f"{db}: ok {oks} errors {errs} skipped {skips} total {len(blocks_result)}"
    )
    return 1 if fatal or errs else 0


if __name__ == "__main__":
    raise SystemExit(main())
