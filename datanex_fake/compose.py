"""Build the final tables of any schema described in the context document.

``compose`` turns the spec (``spec.parse_spec``) into ``{table: [row dict, ...]}`` for the writer:

* **Simulator tables** (engine ``auto``): a table the clinical simulator knows (``sim_model.SIM_COLUMNS``), or one whose
  directive is ``sim(<table>)``, takes the simulator's rows. Each column comes from the simulator column of the same name,
  or from the one named by a ``sim(column)`` rule; the simulator always wins for the columns it knows. Columns it does not
  know are filled row by row from their rules. When nothing is renamed or added the simulator's rows are passed through
  unchanged, so the default DataNex document produces exactly the files of release 1.0.0.
* **Rule tables**: every other table (and every table with engine ``generic``) is generated from its directive and its
  column rules (``rules.py``), parents before children.

All rule draws use their own random generator (``Random(f"{seed}:rules")``): adding a rule never changes the simulator's
random stream, and the same document and seed always give the same files.

``spec_is_native(spec)`` tells, from the document alone, whether it describes exactly the simulator's DataNex tables
(same names and columns, nothing renamed or added). Only then do the DataNex-specific parts run: the full cross-table
validator, the check of the versioned text and the query-driven cohort completion.
"""
import random
from collections import OrderedDict

from . import rules as R
from .schema import TEXT_TABLES, base_type
from .sim_model import SIM_COLUMNS

MAX_UNIQUE_TRIES = 1000


class ComposeError(ValueError):
    """The document cannot be turned into tables (unknown parent, cycle, bad sim() target...)."""


def is_tabular(tspec):
    """False for the free-text tables (phase 2, not written as CSV); same split as ``schema.tabular_schema``."""
    return tspec.name not in TEXT_TABLES


def _rule(c):
    try:
        return R.parse_rule(c.rule)
    except R.RuleError as exc:
        raise ComposeError("%s: %s" % (c.name, exc)) from exc


def sim_source(tspec, engine="auto"):
    """Name of the simulator table feeding ``tspec``, or None when it is generated from its rules."""
    if engine != "auto":
        return None
    d = R.parse_directive(tspec.directive)
    if d is not None and d.kind == "sim":
        src = d.source or tspec.name
        if src not in SIM_COLUMNS:
            raise ComposeError("%s: sim(%s) is not a simulator table" % (tspec.name, src))
        return src
    if d is None and tspec.name in SIM_COLUMNS:
        return tspec.name
    return None


def column_source(tspec, col, source):
    """For a simulator table: the simulator column feeding ``col``, or None when ``col`` comes from its rule."""
    r = _rule(col)
    known = SIM_COLUMNS[source]
    if r is not None and r.term == "sim":
        src = r.args[0] if r.args else col.name
        if src not in known:
            raise ComposeError("%s.%s: sim(%s) is not a column of the simulator's %s" % (tspec.name, col.name, src, source))
        return src
    if r is None and col.name in known:
        return col.name
    return None  # no simulator column, or an explicit rule that replaces it


def spec_is_native(spec):
    """True when the tabular tables are exactly the simulator's, with the same columns and no rename or extra column."""
    tabular = [t for t in spec.values() if is_tabular(t)]
    if {t.name for t in tabular} != set(SIM_COLUMNS):
        return False
    for t in tabular:
        if sim_source(t) != t.name or set(t.names) != set(SIM_COLUMNS[t.name]):
            return False
        for c in t.columns:
            if column_source(t, c, t.name) != c.name:
                return False
    return True


def needs_simulator(spec, engine="auto"):
    return engine == "auto" and any(sim_source(t, engine) for t in spec.values() if is_tabular(t))


# --------------------------------------------------------------------------------------------------------- the engine

class _Ctx:
    def __init__(self, rng, tables, n_patients):
        self.rng = rng
        self.tables = tables  # name -> rows already built (simulator or rules)
        self.n_patients = n_patients
        self.seq = {}


def _raw(row, name):
    """A simulator row's value for column ``name`` (Python-keyword columns are stored as ``name_``)."""
    if name in row:
        return row[name]
    return row.get(name + "_")


def _pk_map(spec):
    """column name -> table, for single-column primary keys (used to resolve default references)."""
    out = {}
    for t in spec.values():
        pks = t.primary_keys
        if len(pks) == 1 and pks[0] not in out:
            out[pks[0]] = t.name
    return out


def _default_directive(tspec, spec, pkmap):
    """Default for a rules table without a directive: per(best parent, 0..3) or rows=100."""
    best, best_shared = None, 0
    for c in tspec.columns:
        if c.key.upper() == "FK" and c.name in pkmap and pkmap[c.name] != tspec.name:
            parent = spec[pkmap[c.name]]
            shared = len(set(parent.names) & set(tspec.names))
            if shared > best_shared:
                best, best_shared = parent.name, shared
    if best:
        return R.Directive("per", parent=best, lo=0, hi=3, text="(default)")
    return R.Directive("rows", n=100, text="(default)")


def _examples(tspec, col):
    vals = [v for v in tspec.examples.get(col.name, []) if v.strip() != ""]
    return vals


class _ColumnPlan:
    """How one rules column is filled; built once per table."""

    def __init__(self, tspec, col, spec, pkmap, parent, engine):
        self.col = col
        self.name = col.name
        self.family = base_type(col.type)
        r = _rule(col)
        if r is not None and r.term == "sim":  # outside a simulator table: the fallback of "sim or <rule>", else default
            r = r.fallback
        self.rule = r
        self.examples = _examples(tspec, col)
        self.kind, self.arg = self._resolve(tspec, spec, pkmap, parent)

    def _resolve(self, tspec, spec, pkmap, parent):
        r = self.rule
        if r is not None:
            return r.term, r.args
        pks = tspec.primary_keys
        if pks == [self.name] and self.family in ("int", "varchar"):
            return "seq", [1]
        if parent is not None and self.name in spec[parent].names:
            return "parent", [self.name]
        if self.name in pkmap and pkmap[self.name] != tspec.name:
            return "ref", ["%s.%s" % (pkmap[self.name], self.name)]
        if self.examples:
            return "examples", []
        return "type", []

    def deps(self):
        """Columns of the same row this column needs first."""
        return [self.arg[0]] if self.kind == "after" else []

    def ref_tables(self):
        if self.kind == "ref":
            return [self.arg[0].split(".", 1)[0]]
        return []


def _value(plan, ctx, row, parent_row, parent_name, n):
    rng = ctx.rng
    r = plan.rule
    if r is not None and r.null and rng.random() < r.null:
        return None
    k, a = plan.kind, plan.arg
    if k in ("null", "llm"):  # llm: filled later by datanex_fake.text.generic
        return None
    if k == "const":
        v = a[0]
    elif k == "seq":
        key = id(plan)
        cur = ctx.seq.get(key, a[0])
        ctx.seq[key] = cur + 1
        v = cur if plan.family == "int" else "%s%06d" % (plan.name.upper()[:3], cur)
    elif k == "enum":
        vals, weights = a
        v = rng.choices(vals, weights=weights)[0]
    elif k == "int":
        v = rng.randint(a[0], a[1])
    elif k == "float":
        v = rng.uniform(a[0], a[1])
        if a[2] is not None:
            v = round(v, a[2])
    elif k == "normal":
        v = rng.gauss(a[0], a[1])
        if a[2] is not None:
            v = round(v, a[2])
    elif k in ("date", "timestamp"):
        lo, hi = a
        span = (hi - lo).total_seconds()
        v = lo + R.dt.timedelta(seconds=rng.uniform(0, span)) if span > 0 else lo
        v = v.replace(microsecond=0)
        if k == "date" or plan.family == "date":
            v = v.date()
    elif k == "after":
        base = row.get(a[0]) if a[0] in row or parent_row is None else _raw(parent_row, a[0])
        if base is None:
            return None
        if isinstance(base, R.dt.date) and not isinstance(base, R.dt.datetime):
            base = R.dt.datetime(base.year, base.month, base.day)
        v = (base + R.dt.timedelta(seconds=rng.uniform(a[1], a[2]))).replace(microsecond=0)
    elif k == "pattern":
        v = R.pattern_value(a[0], rng)
    elif k == "examples":
        if not plan.examples:
            v = R.type_default(plan.family, rng, n)
        else:
            v = rng.choice(plan.examples)
    elif k == "parent":
        if parent_row is None:
            raise ComposeError("%s: parent(%s) in a table without rows=per(...)" % (plan.name, a[0]))
        v = _raw(parent_row, a[0])
    elif k == "ref":
        table, col = a[0].split(".", 1)
        if table == parent_name and parent_row is not None:
            v = _raw(parent_row, col)
        else:
            rows = ctx.tables.get(table)
            if not rows:
                return None
            v = _raw(rows[rng.randrange(len(rows))], col)
    else:  # "type"
        v = R.type_default(plan.family, rng, n)
    v = R.coerce(v, plan.family)
    if v is not None and r is not None and plan.family in ("int", "float"):
        if r.min is not None and v < r.min:
            v = type(v)(r.min)
        if r.max is not None and v > r.max:
            v = type(v)(r.max)
    return v


def _order(plans):
    """Columns in an order where every after(col) comes after col."""
    done, out = set(), []
    pending = list(plans)
    while pending:
        progressed = False
        for p in list(pending):
            if all(d in done or d not in {q.name for q in plans} for d in p.deps()):
                out.append(p)
                done.add(p.name)
                pending.remove(p)
                progressed = True
        if not progressed:
            raise ComposeError("circular after() between columns %s" % [p.name for p in pending])
    return out


def _fill_row(plans, ctx, base, parent_row, parent_name, n, uniques):
    row = dict(base)
    for p in plans:
        tries = 0
        while True:
            v = _value(p, ctx, row, parent_row, parent_name, n)
            if p.rule is None or not p.rule.unique or v is None or v not in uniques[p.name]:
                break
            tries += 1
            if tries >= MAX_UNIQUE_TRIES:
                raise ComposeError("%s: cannot draw a unique value after %d tries" % (p.name, MAX_UNIQUE_TRIES))
        if p.rule is not None and p.rule.unique and v is not None:
            uniques[p.name].add(v)
        row[p.name] = v
    return row


PARENT = "\x00parent"  # key of the parent row in rows built with track=True (never written: the writers pick schema columns)


def compose(spec, sim_tables, seed, n_patients, engine="auto", track=False):
    """Return OrderedDict table -> rows for every tabular table of ``spec`` (document order).

    ``sim_tables``: the simulator's ``sim.t`` (or None when ``needs_simulator`` is False). ``track``: rows of
    ``rows=per(...)`` tables keep a reference to their parent row under ``PARENT`` (used by the online growth,
    ``datanex_fake.gengrow``).
    """
    if engine not in ("auto", "generic"):
        raise ComposeError("engine must be 'auto' or 'generic'")
    tabular = OrderedDict((n, t) for n, t in spec.items() if is_tabular(t))
    pkmap = _pk_map(tabular)
    ctx = _Ctx(random.Random("%s:rules" % seed), OrderedDict(), n_patients)

    # 1. simulator tables
    for name, t in tabular.items():
        src = sim_source(t, engine)
        if src is None:
            continue
        rows = (sim_tables or {}).get(src, [])
        mapping = [(c, column_source(t, c, src)) for c in t.columns]
        identity = all(s == c.name for c, s in mapping)
        if identity:
            ctx.tables[name] = rows
            continue
        plans = [_ColumnPlan(t, c, tabular, pkmap, None, engine) for c, s in mapping if s is None]
        plans = _order(plans)
        uniques = {p.name: set() for p in plans}
        out = []
        for i, sr in enumerate(rows):
            base = {c.name: _raw(sr, s) for c, s in mapping if s is not None}
            out.append(_fill_row(plans, ctx, base, None, None, i, uniques))
        ctx.tables[name] = out

    # 2. rules tables, parents first
    todo = OrderedDict()
    for name, t in tabular.items():
        if name in ctx.tables:
            continue
        d = R.parse_directive(t.directive) if t.directive else None
        if d is not None and d.kind == "sim":
            d = d.fallback  # generic engine: the fallback of "sim or <directive>", else the default directive
        if d is None:
            d = _default_directive(t, tabular, pkmap)
        if d.kind == "per" and d.parent not in tabular:
            raise ComposeError("%s: rows=per(%s): no such table" % (name, d.parent))
        parent = d.parent if d.kind == "per" else None
        plans = _order([_ColumnPlan(t, c, tabular, pkmap, parent, engine) for c in t.columns])
        deps = set([parent] if parent else [])
        for p in plans:
            deps.update(x for x in p.ref_tables() if x in tabular and x != name)
        todo[name] = (t, d, plans, deps)

    while todo:
        ready = [n for n, (_, _, _, deps) in todo.items() if all(x in ctx.tables for x in deps)]
        if not ready:
            # break reference-only cycles: build the first table whose parent (if any) is ready
            ready = [n for n, (_, d, _, _) in todo.items() if d.kind != "per" or d.parent in ctx.tables][:1]
            if not ready:
                raise ComposeError("circular rows=per(...) between tables %s" % list(todo))
        for name in ready:
            t, d, plans, _ = todo.pop(name)
            uniques = {p.name: set() for p in plans}
            out = []
            if d.kind in ("rows", "patients"):
                n = d.n if d.kind == "rows" else n_patients
                for i in range(n):
                    out.append(_fill_row(plans, ctx, {}, None, None, i, uniques))
            else:
                for prow in ctx.tables[d.parent]:
                    if d.p < 1.0 and ctx.rng.random() >= d.p:
                        continue
                    for _ in range(ctx.rng.randint(d.lo, d.hi)):
                        row = _fill_row(plans, ctx, {}, prow, d.parent, len(out), uniques)
                        if track:
                            row[PARENT] = prow
                        out.append(row)
            ctx.tables[name] = out
    return OrderedDict((n, ctx.tables[n]) for n in tabular)


def directive_of(tspec):
    """The table's effective generation directive for the rule engine (the fallback of ``sim or ...``), or None."""
    d = R.parse_directive(tspec.directive) if tspec.directive else None
    if d is not None and d.kind == "sim":
        d = d.fallback
    return d


def root_table(spec):
    """The table that plays the patient: the one with ``rows=patients`` and a one-column primary key, else the first
    table without a parent that has one; None when there is none."""
    tabular = [t for t in spec.values() if is_tabular(t)]
    for t in tabular:
        d = directive_of(t)
        if d is not None and d.kind == "patients" and len(t.primary_keys) == 1:
            return t.name
    for t in tabular:
        d = directive_of(t)
        if (d is None or d.kind != "per") and len(t.primary_keys) == 1:
            return t.name
    return None


def parent_of(spec):
    """{table: parent table of its rows=per(...) directive, or None}."""
    out = {}
    for t in spec.values():
        d = directive_of(t)
        out[t.name] = d.parent if d is not None and d.kind == "per" else None
    return out


# ------------------------------------------------------------------------------------------- writer and checks glue

class SimTables:
    """What ``writer.write_all`` needs from a simulator: ``t`` (rows per table), ``cfg`` and ``mod_count``."""

    def __init__(self, tables, cfg, mod_count):
        self.t, self.cfg, self.mod_count = tables, cfg, mod_count


def spec_schema(spec):
    """``schema.tabular_schema``-shaped view of the spec: OrderedDict table -> [(column, type, key)]."""
    return OrderedDict((t.name, [(c.name, c.type, c.key) for c in t.columns]) for t in spec.values() if is_tabular(t))


class Report:
    def __init__(self):
        self.errors, self.notes = [], []

    def render(self):
        lines = ["generic checks: %d errors" % len(self.errors)]
        lines += ["  ERROR " + e for e in self.errors[:50]]
        lines += ["  " + n for n in self.notes]
        return "\n".join(lines)


def check_generic(out_dir, spec):
    """Structural checks of the CSVs of any spec: header, value types, unique single-column primary keys, and that every
    ``ref(table.column)`` / ``parent(column)`` value exists in the referenced table."""
    import csv
    import re
    from pathlib import Path
    rx = {"int": re.compile(r"^-?\d+$"), "float": re.compile(r"^-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$"),
          "date": re.compile(r"^\d{4}-\d{2}-\d{2}$"), "timestamp": re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")}
    rep = Report()
    data = {}
    for t in spec.values():
        if not is_tabular(t):
            continue
        p = Path(out_dir) / (t.name + ".csv")
        with open(p, newline="", encoding="utf-8") as fh:
            r = csv.reader(fh)
            header = next(r, [])
            rows = list(r)
        if header != t.names:
            rep.errors.append("%s: header %s != spec %s" % (t.name, header, t.names))
            continue
        cols = {h: [row[i] for row in rows] for i, h in enumerate(header)}
        data[t.name] = cols
        for c in t.columns:
            f = base_type(c.type)
            bad = [v for v in cols[c.name] if v != "" and f in rx and not rx[f].match(v)]
            if bad:
                rep.errors.append("%s.%s: %d values are not %s (e.g. %r)" % (t.name, c.name, len(bad), f, bad[0]))
        pks = t.primary_keys
        if len(pks) == 1:
            vals = [v for v in cols[pks[0]] if v != ""]
            if len(vals) != len(set(vals)):
                rep.errors.append("%s.%s: primary key has %d repeated values" % (t.name, pks[0], len(vals) - len(set(vals))))
        rep.notes.append("%-28s %9d rows" % (t.name, len(rows)))
    for t in spec.values():
        if t.name not in data:
            continue
        d = R.parse_directive(t.directive) if t.directive else None
        if d is not None and d.kind == "sim":
            d = d.fallback
        parent = d.parent if d is not None and d.kind == "per" else None
        for c in t.columns:
            r = _rule(c)
            if r is not None and r.term == "sim":
                r = r.fallback
            target = None
            if r is not None and r.term == "ref":
                target = r.args[0].split(".", 1)
            elif r is not None and r.term == "parent" and parent:
                target = [parent, r.args[0]]
            if not target or target[0] not in data or target[1] not in data[target[0]]:
                continue
            known = set(data[target[0]][target[1]])
            missing = sum(1 for v in data[t.name][c.name] if v != "" and v not in known)
            if missing:
                rep.errors.append("%s.%s: %d values not found in %s.%s" % (t.name, c.name, missing, target[0], target[1]))
    return rep
