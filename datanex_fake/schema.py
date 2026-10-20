"""Reads table/column definitions straight from the DataNex context file."""
import re
from collections import OrderedDict
from pathlib import Path

TEXT_TABLES = {"clinical_reports_gestor"}  # phase 2 (free text)


def parse_schema(context_path):
    """Return OrderedDict table -> list of (column, type, key)."""
    lines = Path(context_path).read_text(encoding="utf-8").splitlines()
    in_tables = False
    cur, state = None, 0
    schema = OrderedDict()
    for line in lines:
        if line.startswith("## Tables"):
            in_tables = True
            continue
        if not in_tables:
            continue
        m = re.match(r"^###\s+(\S+)\s*$", line)
        if m:
            cur, state = m.group(1).strip("`"), 0
            continue
        if cur is None:
            continue
        if state == 0 and line.startswith("| Column"):
            state = 1
            schema[cur] = []
            continue
        if state == 1:
            if line.startswith("|---"):
                continue
            if not line.startswith("|"):
                state = 2
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            schema[cur].append((cells[0].strip("`"), cells[1], cells[2] if len(cells) > 2 else ""))
    return schema


def tabular_schema(context_path):
    return OrderedDict((t, c) for t, c in parse_schema(context_path).items() if t not in TEXT_TABLES)


def base_type(t):
    t = t.lower()
    if t.startswith("timestamp"):
        return "timestamp"
    if t in ("integer", "bigint"):
        return "int"
    if t in ("double", "real"):
        return "float"
    return t.split("(")[0]
