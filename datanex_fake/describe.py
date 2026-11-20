"""Draft the ``Synthetic`` rules of a context document from CSV extracts of a database.

    python -m datanex_fake.describe --context my_context.md --data extracts/ [--write] [--sim-or]

For every table of the document with a ``<table>.csv`` in ``--data`` it proposes a table directive (``rows=per(parent,
a..b)`` when every value of a column is the primary key of another table, else ``rows=N``) and one rule per column
(``seq``, ``parent``, ``ref``, ``enum`` with weights, ``int``/``float`` ranges, ``after`` for timestamps that follow
another one, ``timestamp`` ranges, ``pattern`` for codes, ``examples`` for free text, plus ``null=p``).

Without ``--write`` the proposal is printed; with it the ``Synthetic`` column and the ``**Synthetic table:**`` lines of
the document are filled in place (existing rules are kept unless ``--overwrite``). ``--sim-or`` writes
``sim or <rule>`` (used for FakeNex's own DataNex document, where the simulator fills the columns it knows).

Disclosure control, because the extracts may be real data: ranges are percentiles (p1..p99 by default), never the
minimum and maximum; an ``enum`` only lists values seen at least ``--min-count`` times (default 10) and is not proposed
when the rare values would be dropped for more than 5% of rows; free text is never copied (``examples`` uses the rows
already in the document). The proposal is a draft: review it before you publish the document.
"""
import argparse
import csv
import datetime as dt
import re
import sys
from collections import Counter, OrderedDict
from pathlib import Path

from .schema import base_type
from .spec import parse_spec

ENUM_MAX = 20
SHAPE_MAX = 24


def _read(path):
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        header = next(r, [])
        cols = {h: [] for h in header}
        for row in r:
            for h, v in zip(header, row):
                cols[h].append(v if v != "" else None)
    return header, cols


def _pct(sorted_vals, q):
    if not sorted_vals:
        return None
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _when(v):
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(v, f)
        except (TypeError, ValueError):
            pass
    return None


def _fmt_num(x):
    return ("%d" % x) if float(x).is_integer() else ("%g" % x)


def _decimals(vals):
    d = 0
    for v in vals[:2000]:
        if "." in v and "e" not in v.lower():
            d = max(d, len(v.split(".", 1)[1]))
    return min(d, 3)


def _shape(v):
    return re.sub(r"[A-Za-z]", "@", re.sub(r"\d", "#", v))


def _enum(values, min_count):
    c = Counter(values)
    if len(c) > ENUM_MAX:
        return None
    kept = [(v, n) for v, n in c.most_common() if n >= min_count]
    if not kept or sum(n for _, n in kept) < 0.95 * len(values):
        return None
    total = sum(n for _, n in kept)
    parts = []
    for v, n in kept:
        if "|" in v or ":" in v or ")" in v or ";" in v:
            return None  # cannot be written in enum(...)
        w = max(1, int(round(100.0 * n / total)))
        parts.append("%s:%d" % (v, w) if len(kept) > 1 else v)
    return "enum(%s)" % "|".join(parts)


def _offset(base, vals):
    """after(): offsets in hours (or days/minutes) between two timestamp columns, or None if not ordered."""
    diffs = [(b - a).total_seconds() for a, b in zip(base, vals) if a is not None and b is not None]
    if len(diffs) < 10 or sum(1 for d in diffs if d >= 0) < 0.95 * len(diffs):
        return None
    diffs.sort()
    lo, hi = max(0.0, _pct(diffs, 0.01)), _pct(diffs, 0.99)
    if hi > 400 * 86400:  # more than a year apart: two independent dates, not "B follows A"
        return None
    if hi > 240 * 3600:
        unit, k = "d", 86400
    elif hi < 2 * 3600:
        unit, k = "m", 60
    else:
        unit, k = "h", 3600
    return "%s..%s %s" % (_fmt_num(round(lo / k)), _fmt_num(max(round(lo / k), round(hi / k))), unit)


def propose(spec, data_dir, min_count=10, q=0.01):
    """Return OrderedDict table -> (directive, OrderedDict column -> rule) for the tables that have a CSV."""
    data_dir = Path(data_dir)
    loaded = OrderedDict()
    for name, t in spec.items():
        p = data_dir / (name + ".csv")
        if p.is_file():
            loaded[name] = _read(p)[1]
    pk_values = {}  # table -> (pk column, set of values) for single-column primary keys
    for name, cols in loaded.items():
        pks = spec[name].primary_keys
        if len(pks) == 1 and pks[0] in cols:
            pk_values[name] = (pks[0], set(v for v in cols[pks[0]] if v is not None))
    out = OrderedDict()
    for name, cols in loaded.items():
        t = spec[name]
        n = len(next(iter(cols.values()), []))
        # parent: the table with the most rows whose primary key covers every value of one of our columns
        cands = []
        for other, (col, vals) in pk_values.items():
            if other == name or col not in cols:
                continue
            mine = set(v for v in cols[col] if v is not None)
            if mine and mine <= vals and (len(vals) > len(mine) or t.primary_keys != [col]):
                cands.append((other, col))
        # the most specific candidate: the one that itself holds the keys of the others (care_levels has episode_ref)
        others = list(cands)  # list.sort() empties the list while it runs, so the key reads a copy
        cands.sort(key=lambda oc: (-sum(1 for o, c in others if o != oc[0] and c in loaded[oc[0]]),
                                   -len(pk_values[oc[0]][1])))
        parent, pcol = cands[0] if cands else (None, None)
        if parent:
            counts = Counter(v for v in cols[pcol] if v is not None)
            nparent = len(pk_values[parent][1])
            per = sorted(counts.values())  # parents that have rows
            share = len(per) / float(nparent)
            mean = sum(per) / float(len(per))
            lo = _pct(per, 0.05)
            hi = max(lo, int(round(2 * mean - lo)))
            directive = "rows=per(%s, %d..%d%s)" % (parent, lo, hi,
                                                    "" if share > 0.995 else ", p=%.3g" % share)
        else:
            directive = "rows=%d" % n
        rules = OrderedDict()
        ts_seen = []
        for c in t.columns:
            if c.name not in cols:
                continue
            vals = cols[c.name]
            nonnull = [v for v in vals if v is not None]
            fam = base_type(c.type)
            nullp = 1 - len(nonnull) / float(n) if n else 0
            rule = None
            if not nonnull:
                rules[c.name] = "null"
                continue
            if parent and c.name in spec[parent].names and c.name in loaded[parent]:
                rule = "parent(%s)" % c.name
            elif t.primary_keys == [c.name] and fam == "int" and len(set(nonnull)) == len(nonnull):
                rule = "seq(%s)" % _fmt_num(min(_num(v) for v in nonnull))
            elif t.primary_keys == [c.name] and len(set(nonnull)) >= 0.98 * len(nonnull):  # a key, give or take quirks
                shape = Counter(_shape(v) for v in nonnull).most_common(1)[0][0]
                rule = ("pattern(%s); unique" % shape) if "#" in shape and len(shape) <= SHAPE_MAX else "seq"
            else:
                mine = set(nonnull)
                for other, (col, pvals) in pk_values.items():
                    if other != name and col == c.name and mine <= pvals:
                        rule = "ref(%s.%s)" % (other, col)
                        break
            if rule is None:
                rule = _enum(nonnull, min_count) if fam in ("varchar", "int") else None
            if rule is None and fam in ("int", "float"):
                xs = sorted(x for x in (_num(v) for v in nonnull) if x is not None)
                lo, hi = _pct(xs, q), _pct(xs, 1 - q)
                if fam == "int":
                    rule = "int(%s..%s)" % (_fmt_num(lo), _fmt_num(hi))
                else:
                    d = _decimals(nonnull)
                    rule = "float(%s..%s, %d)" % (_fmt_num(round(lo, d)), _fmt_num(round(hi, d)), d)
            if rule is None and fam in ("timestamp", "date"):
                ws = [_when(v) for v in vals]
                for prev in reversed(ts_seen):
                    off = _offset([_when(v) for v in cols[prev]], ws)
                    if off:
                        rule = "after(%s, %s)" % (prev, off)
                        break
                if rule is None:
                    xs = sorted(w for w in ws if w is not None)
                    lo, hi = _pct(xs, q), _pct(xs, 1 - q)
                    f = "%Y-%m-%d" if fam == "date" else "%Y-%m-%d %H:%M:%S"
                    rule = "%s(%s..%s)" % ("date" if fam == "date" else "timestamp", lo.strftime(f), hi.strftime(f))
                ts_seen.append(c.name)
            if rule is None:
                shapes = Counter(_shape(v) for v in nonnull)
                shape, k = shapes.most_common(1)[0]
                if "#" in shape and len(shape) <= SHAPE_MAX and k >= 0.5 * len(nonnull) and len(set(nonnull)) > ENUM_MAX:
                    rule = "pattern(%s)" % shape
                else:
                    rule = "examples"
            if nullp >= 0.005 and not rule.startswith("parent("):
                rule += "; null=%s" % ("%.3f" % nullp).rstrip("0").rstrip(".")
            rules[c.name] = rule
        out[name] = (directive, rules)
    return out


# ------------------------------------------------------------------------------------------------- writing the rules

DIRECTIVE_LINE = "**Synthetic table:** `%s`"


def write_rules(context_path, proposal, sim_or=False, overwrite=False, dest=None):
    """Fill the Synthetic column and directive lines of the document with ``proposal`` (in place or to ``dest``)."""
    from .spec import DIRECTIVE_RE
    lines = Path(context_path).read_text(encoding="utf-8").split("\n")
    out, table, in_cols, header, has_directive = [], None, False, None, False

    def wrap(r):
        return ("sim or %s" % r) if sim_or and r and not r.startswith("sim") else r

    i = 0
    in_tables = False
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            in_tables = line.startswith("## Tables")
            table = None
        m = re.match(r"^###\s+([A-Za-z0-9_]+)\s*$", line) if in_tables else None
        if m:
            table, in_cols, has_directive = m.group(1), False, False
            out.append(line)
            i += 1
            continue
        if table in proposal and DIRECTIVE_RE.match(line):
            has_directive = True
            cur = DIRECTIVE_RE.match(line).group(1).strip("`")
            if overwrite or not cur:
                line = DIRECTIVE_LINE % wrap(proposal[table][0])
            out.append(line)
            i += 1
            continue
        if table in proposal and line.startswith("| Column |"):
            header = [h.strip() for h in line.strip().strip("|").split("|")]
            if "Synthetic" not in header:
                header.append("Synthetic")
                line = line.rstrip() + " Synthetic |"
                if i + 1 < len(lines) and (lines[i + 1].startswith("|---") or lines[i + 1].startswith("| ---")):
                    out.append(line)
                    out.append(lines[i + 1].rstrip() + "---|")
                    i += 2
                    in_cols = True
                    if not has_directive:
                        # the directive goes just before the column table
                        out.insert(len(out) - 2, DIRECTIVE_LINE % wrap(proposal[table][0]))
                        out.insert(len(out) - 2, "")
                        has_directive = True
                    continue
            in_cols = True
            out.append(line)
            i += 1
            continue
        if in_cols and table in proposal and line.startswith("|") and not line.startswith("|---"):
            cells = line.strip()[1:-1].split("|")
            name = cells[0].strip().strip("`")
            rule = wrap(proposal[table][1].get(name, "")).replace("|", "\\|")  # GFM: escaped pipe in a cell
            rule_cell = (" `%s` " % rule) if rule else " "
            if len(cells) < len(header):
                line = line.rstrip() + rule_cell + "|"
            elif overwrite or not cells[-1].strip():
                line = "|" + "|".join(cells[:-1]) + "|" + rule_cell + "|"
            out.append(line)
            i += 1
            continue
        if in_cols and not line.startswith("|"):
            in_cols = False
        out.append(line)
        i += 1
    Path(dest or context_path).write_text("\n".join(out), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datanex_fake.describe", description=__doc__.split("\n\n")[0])
    ap.add_argument("--context", required=True)
    ap.add_argument("--data", required=True, help="directory with one <table>.csv per table (header = column names)")
    ap.add_argument("--min-count", type=int, default=10, help="smallest count for a value to appear in an enum")
    ap.add_argument("--write", action="store_true", help="write the rules into the document")
    ap.add_argument("--overwrite", action="store_true", help="replace rules already in the document")
    ap.add_argument("--sim-or", action="store_true", help="write 'sim or <rule>' (FakeNex's own DataNex document)")
    a = ap.parse_args(argv)
    spec = parse_spec(a.context)
    prop = propose(spec, a.data, min_count=a.min_count)
    if not prop:
        print("no <table>.csv of the document found in %s" % a.data, file=sys.stderr)
        return 1
    if a.write:
        write_rules(a.context, prop, sim_or=a.sim_or, overwrite=a.overwrite)
        print("rules written for %d tables into %s; review them before publishing" % (len(prop), a.context))
        return 0
    for t, (d, rules) in prop.items():
        print("### %s\n**Synthetic table:** `%s`" % (t, d))
        for c, r in rules.items():
            print("  %-28s %s" % (c, r))
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
