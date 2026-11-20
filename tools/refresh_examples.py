"""Replace the *Example rows* tables of a context document with rows of FakeNex output (maintainers' tool).

    python tools/refresh_examples.py --context context_2026-09-09.txt --data out [--rows 5] [--seed 7]

``--data`` must be FakeNex output (synthetic): never point this tool at extracts of a real database, the rows are
copied into the document as they are. For every table with a ``<table>.csv``, the first markdown table after the
section's "Example rows" line is replaced by ``--rows`` rows taken at random (seeded) from the CSV, in file order;
"|" and line breaks in cells are escaped and cells longer than 80 characters are cut.
"""
import argparse
import csv
import random
import re
import sys
from pathlib import Path

MAX_CELL = 80


def _cell(v):
    v = v.replace("\r", " ").replace("\n", " ").replace("|", "/")
    return v if len(v) <= MAX_CELL else v[:MAX_CELL - 1] + "…"


def _rows(path, n, rng):
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        header = next(r)
        rows = list(r)
    pick = sorted(rng.sample(range(len(rows)), min(n, len(rows))))
    return header, [rows[i] for i in pick]


def refresh(context, data, n=5, seed=7):
    data = Path(data)
    lines = Path(context).read_text(encoding="utf-8").split("\n")
    out, table, state, done = [], None, "", []
    for line in lines:
        m = re.match(r"^###\s+([A-Za-z0-9_]+)\s*$", line)
        if m:
            table, state = m.group(1), ""
        elif table and "Example rows" in line:
            state = "wait"
        elif state == "wait" and line.startswith("|"):
            csv_path = data / (table + ".csv")
            if not csv_path.is_file():
                state = ""
            else:
                header, rows = _rows(csv_path, n, random.Random("%s:%s" % (seed, table)))
                out.append("| " + " | ".join(header) + " |")
                out.append("| " + " | ".join("---" for _ in header) + " |")
                for row in rows:
                    out.append("| " + " | ".join(_cell(c) for c in row) + " |")
                done.append(table)
                state = "skip"
                continue
        elif state == "skip":
            if line.startswith("|"):
                continue
            state = ""
        out.append(line)
    Path(context).write_text("\n".join(out), encoding="utf-8")
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--context", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--rows", type=int, default=5)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    done = refresh(a.context, a.data, a.rows, a.seed)
    print("example rows refreshed for %d tables" % len(done))
    return 0


if __name__ == "__main__":
    sys.exit(main())
