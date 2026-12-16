"""Extract Appendix B SQL blocks from the runbook into blocks.json.

Usage:
    python3 extract_blocks.py [runbook_path] [output_path]
Defaults:
    runbook_path = ../reports/staging-credential-rotation-runbook-2026-12-15.md
    output_path   = blocks_current.json
"""
import json, re, sys, os

def main():
    runbook = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(__file__), "..", "reports",
        "staging-credential-rotation-runbook-2026-12-15.md")
    out = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        os.path.dirname(__file__), "blocks_current.json")
    with open(runbook) as f:
        lines = f.readlines()

    # Find Appendix B section
    start = None
    for i, l in enumerate(lines):
        if l.startswith("## Appendix B"):
            start = i
            break
    if start is None:
        raise SystemExit("Appendix B not found")

    # Find end (next ## Appendix or EOF)
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## Appendix C"):
            end = i
            break

    blocks = []
    i = start
    while i < end:
        if lines[i].strip().startswith("```sql"):
            sql_start = i + 1
            j = i + 1
            buf = []
            while j < end and not lines[j].strip().startswith("```"):
                buf.append(lines[j])
                j += 1
            sql = "".join(buf).rstrip("\n")
            if sql.strip():
                blocks.append({"start_line": sql_start + 1, "sql": sql})
            i = j + 1
        else:
            i += 1

    with open(out, "w") as f:
        json.dump(blocks, f, indent=1)
    print(f"extracted {len(blocks)} blocks -> {out}")

if __name__ == "__main__":
    main()
