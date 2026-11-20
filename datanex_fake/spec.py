"""The full generation spec read from the context document: columns, rules, table directives and example rows.

``schema.parse_schema`` reads only (column, type, key). This module reads everything FakeNex needs to build a database
from the context document alone, so that anyone can describe their own warehouse in one markdown file and regenerate.
Inside each ``### <table>`` section of the ``## Tables`` chapter:

* **Column table** (the first table whose header starts with ``| Column``): ``| Column | Type | Key | Description |``
  and, optionally, a ``Synthetic`` column holding the generation rule of each column (see ``rules.py``). The position of
  ``Synthetic`` is found by its header, so its order among the other columns does not matter.
* **Table directive** (optional): a line ``**Synthetic table:** <directive>`` anywhere in the section before the column
  table, for example ``**Synthetic table:** rows=per(episodes, 0..12)`` or ``**Synthetic table:** sim(demographics)``.
* **Example rows** (optional): the first markdown table after a line containing ``Example rows``. Its header must use the
  column names; its cells are synthetic example values that the ``examples`` rule samples from.

Nothing else in the document is read here, so the free text, caveats and SQL patterns stay as they are.
"""
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

DIRECTIVE_RE = re.compile(r"^\s*(?:>\s*)?\*\*Synthetic table:\*\*\s*(.*?)\s*$")


@dataclass
class ColumnSpec:
    name: str
    type: str
    key: str = ""
    description: str = ""
    rule: str = ""  # the raw Synthetic cell ("" = default)


@dataclass
class TableSpec:
    name: str
    columns: list = field(default_factory=list)  # [ColumnSpec]
    directive: str = ""  # the raw text after **Synthetic table:** ("" = default)
    examples: dict = field(default_factory=dict)  # column -> [example cell, ...] (strings, "" = NULL)

    def column(self, name):
        for c in self.columns:
            if c.name == name:
                return c
        return None

    @property
    def names(self):
        return [c.name for c in self.columns]

    @property
    def primary_keys(self):
        return [c.name for c in self.columns if c.key.upper() == "PK"]


def _cells(line):
    """Cells of one markdown table row, stripped; backticks around a whole cell are removed."""
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    return [c.strip() for c in inner.split("|")]


def _split_rule_aware(line):
    """Like _cells, but a "|" inside parentheses (enum(a|b)) does not split the cell."""
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    out, cur, depth, prev = [], [], 0, ""
    for ch in inner:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        escaped, prev = prev == "\\", ch
        if ch == "|" and depth == 0 and not escaped:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur).strip())
    return out


def _unquote(cell):
    """Strip one pair of backticks and undo the GFM pipe escape (``\\|`` -> ``|``)."""
    cell = cell.strip()
    if len(cell) >= 2 and cell[0] == "`" and cell[-1] == "`":
        cell = cell[1:-1]
    return cell.replace("\\|", "|")


def parse_spec(context_path):
    """Return OrderedDict table -> TableSpec for every ``### <table>`` of the ``## Tables`` chapter (document order).

    The same tables, columns, types and keys as ``schema.parse_schema``, plus rules, directive and examples.
    """
    lines = Path(context_path).read_text(encoding="utf-8").splitlines()
    specs = OrderedDict()
    in_tables = False
    cur = None
    state = "pre"  # pre -> cols -> post -> ex_wait -> ex -> done
    header = []
    rule_idx = None
    for line in lines:
        if line.startswith("## Tables"):
            in_tables = True
            continue
        if not in_tables:
            continue
        if line.startswith("## "):
            break
        m = re.match(r"^###\s+(\S+)\s*$", line)
        if m:
            cur = TableSpec(m.group(1).strip("`"))
            state, header, rule_idx = "pre", [], None
            continue
        if cur is None:
            continue
        if state == "pre":
            d = DIRECTIVE_RE.match(line)
            if d:
                cur.directive = d.group(1).strip().strip("`")
                continue
            if line.startswith("| Column"):
                header = [h.lower() for h in _cells(line)]
                rule_idx = header.index("synthetic") if "synthetic" in header else None
                specs[cur.name] = cur
                state = "cols"
            continue
        if state == "cols":
            if line.startswith("|---") or line.startswith("| ---"):
                continue
            if not line.startswith("|"):
                state = "post"
                continue
            cells = _split_rule_aware(line) if rule_idx is not None else _cells(line)
            name = _unquote(cells[0])
            typ = cells[1] if len(cells) > 1 else ""
            key = cells[2] if len(cells) > 2 else ""
            descr = cells[3] if len(cells) > 3 and (rule_idx != 3) else ""
            if rule_idx is None:
                rule = ""
            elif rule_idx == len(header) - 1:  # Synthetic is the last column: take the last cell (robust to "|" earlier)
                rule = _unquote(cells[-1])
            else:
                rule = _unquote(cells[rule_idx]) if rule_idx < len(cells) else ""
            cur.columns.append(ColumnSpec(name, typ, key, descr, rule))
            continue
        if state == "post":
            if "Example rows" in line:
                state = "ex_wait"
            continue
        if state == "ex_wait":
            if line.startswith("|"):
                header = [_unquote(h) for h in _cells(line)]
                cur.examples = {h: [] for h in header}
                state = "ex"
            continue
        if state == "ex":
            if line.startswith("|---") or line.startswith("| ---"):
                continue
            if not line.startswith("|"):
                state = "done"
                continue
            cells = _cells(line)
            for h, v in zip(header, cells):
                cur.examples[h].append(v)
            continue
    return specs
