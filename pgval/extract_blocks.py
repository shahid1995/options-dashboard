"""Extract Appendix B SQL blocks from the runbook into blocks_current.json.

Paths are fixed relative to this script so the harness works from any current
working directory. No command-line path arguments are accepted.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
RUNBOOK = os.path.join(
    HERE, "..", "reports", "staging-credential-rotation-runbook-2026-12-15.md"
)
OUTPUT = os.path.join(HERE, "blocks_current.json")


def main():
    with open(RUNBOOK, encoding="utf-8") as f:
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

    with open(OUTPUT, "w", encoding="utf-8") as f:
        json.dump(blocks, f, indent=1)
    print(f"extracted {len(blocks)} blocks -> {OUTPUT}")


if __name__ == "__main__":
    main()
