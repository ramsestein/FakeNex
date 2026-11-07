"""Reads table/column definitions straight from the DataNex context file.

``context_2026-09-09.txt`` is the schema source of truth: nothing here is hard-coded per table. Under its ``## Tables``
heading every table is a ``### <name>`` section whose first markdown table, the one whose header row starts with
``| Column``, lists ``| Column | Type | Key | Description |``. That is what ``parse_schema`` reads; the "Example rows"
tables further down each section are ignored. Today it yields 31 tables, 30 tabular ones plus the text table
``clinical_reports_gestor`` (types ``integer``, ``bigint``, ``double``, ``real``, ``varchar``, ``date``, ``timestamp(3)``,
and ``row(...)`` / ``array(row(...))`` in the text table).

Consumers: ``cli`` / ``writer`` (column order, names and formats of the CSVs), ``validate`` (headers and value formats),
``trino_export`` / ``trino_check`` (Parquet and Hive types), tests. Regenerating the context file and rerunning is
enough to pick up a schema change.
"""
import re
from collections import OrderedDict
from pathlib import Path

TEXT_TABLES = {"clinical_reports_gestor"}  # phase 2 (free text)


def parse_schema(context_path):
    """Return OrderedDict table -> list of (column, type, key).

    Order is the order of the sections in the file. column: name with backticks removed; type: the Type cell as written
    (e.g. "timestamp(3)"); key: the Key cell ("PK", "FK" or ""). Only the first three cells are used, so a "|" inside a
    description does no harm. Parsing starts at the first line beginning with "## Tables" and stops at the next level-2
    heading ("## ..."), so "### x" sections of later chapters are never read as tables (today "## Tables" is the last
    chapter). A section that repeats ``### <name>`` overwrites the earlier one. Types are not checked here; ``base_type``
    rejects an unknown one when the writer or the validator use it.
    """
    lines = Path(context_path).read_text(encoding="utf-8").splitlines()
    in_tables = False
    # state per section: 0 = before its column table, 1 = inside it, 2 = after it (the rest of the section is ignored)
    cur, state = None, 0
    schema = OrderedDict()
    for line in lines:
        if line.startswith("## Tables"):
            in_tables = True
            continue
        if not in_tables:
            continue
        if line.startswith("## "):  # the next chapter: the table definitions are over
            break
        m = re.match(r"^###\s+(\S+)\s*$", line)  # exactly three '#': "#### ..." sub-headings do not match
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
            if line.startswith("|---"):  # the markdown separator row
                continue
            if not line.startswith("|"):  # first non-table line (normally a blank line) ends the column table
                state = 2
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            schema[cur].append((cells[0].strip("`"), cells[1], cells[2] if len(cells) > 2 else ""))
    return schema


def tabular_schema(context_path):
    """``parse_schema`` without the free-text tables (``TEXT_TABLES``): the 30 tables the generator writes as CSV."""
    return OrderedDict((t, c) for t, c in parse_schema(context_path).items() if t not in TEXT_TABLES)


#: type families base_type can return; writer.fmt has a formatting rule for each (varchar / row / array -> str)
FAMILIES = ("timestamp", "int", "float", "date", "varchar", "row", "array")


def base_type(t):
    """Collapse a context type to the family the writer and validator format by; raise ValueError for an unknown type.

    "timestamp..." -> "timestamp"; integer / bigint -> "int"; double / real -> "float"; "date", "varchar..." (with or
    without a length), "row(...)" and "array(...)" -> the name before any "(". Any other type (e.g. boolean, smallint,
    decimal) raises ValueError, so a new type in the context file stops the writer and the validator instead of being
    written with ``str`` and never checked; supporting it means adding a family here, a rule in writer.fmt, a format in
    validate.py and a mapping in trino_export.py.
    """
    low = t.strip().lower()
    if low.startswith("timestamp"):
        return "timestamp"
    if low in ("integer", "bigint"):
        return "int"
    if low in ("double", "real"):
        return "float"
    fam = low.split("(")[0].strip()
    if fam in ("date", "varchar", "row", "array"):
        return fam
    raise ValueError("unsupported column type %r in the context file (known families: %s)" % (t, ", ".join(FAMILIES)))
