"""Online cohort completion for databases described by another context document (not the DataNex model).

The DataNex warehouse grows with the clinical simulator (grow.py). A warehouse built from another context document
(docs/CONTEXT_SPEC.md) grows with the same rule engine that built it: when a query selects fewer than cohort.MIN_RESULTS
root entities (the "patients" of that database), cohort.Augmenter asks GenericGrower.grow for new ones that satisfy the
query's filters, and appends them to the warehouse before the query runs.

How a batch is made (GenericGrower.grow)
----------------------------------------
1. The filters come from predicates.extract, as for DataNex. Refused, with nothing written (GrowError, remembered by
   cohort): negated filters (NOT EXISTS / NOT IN / anti-joins), date spans and filters on identifier columns. OR
   alternatives are spread over the cases (case i takes branch i of each OR).
2. The root table is the table with ``rows=patients`` (else the first table without a parent that has a one-column
   primary key); its key plays the part of patient_ref. Every table on the path from the root to a filtered table is
   forced to give each parent at least one child row, so every candidate has rows where the filters apply.
3. compose.compose builds a small database from the document (engine generic, its own seed per batch, 4 x n candidate
   roots), remembering each row's parent.
4. For each candidate, one row per filtered table instance is chosen, deepest table first; a shallower table takes the
   ancestor of a row already chosen when it is on that row's path, so a JOIN on the shared keys still matches. The
   filtered columns of the chosen rows are then set with predicates.solve (the existing value is kept when it already
   satisfies them). A candidate whose filters cannot all be solved is dropped.
5. Identifiers are moved out of the base data's range: integer keys (the one-column primary keys and every column with
   the same name) become ID_BASE + batch x ID_BLOCK + value, text keys get "~g<batch>". References to tables outside the
   root's subtree (dictionaries) are re-drawn from the values already in the warehouse, so they keep joining.
6. The first n candidates are written as one ``grow_NNNN.parquet`` per table with grow.py's quotas, atomicity and clean-up
   (grow.check_quota / grow.cleanup with the root table as commit table); the root table's file is written last.

What it cannot do: the rows are as coherent as the document's rules (no clinical model), only positive filters are
forced, and a filter on a column computed from another one (after()) does not move that other column.
"""
import os
import random
from collections import OrderedDict
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

try:
    import grow as G
    import predicates as P
except ImportError:  # imported as part of a package
    from . import grow as G
    from . import predicates as P

from datanex_fake import rules as R
from datanex_fake.compose import PARENT, compose, is_tabular
from datanex_fake.spec import parse_spec

FORCED = "\x00forced"  # columns set by _force on a row (never re-drawn afterwards)
ID_BASE = G.ID_BASE
ID_BLOCK = G.ID_BLOCK
CANDIDATES = 4  # candidate roots generated per case wanted
REF_SAMPLE = 500  # values read from the warehouse per referenced dictionary column


class GenericGrower:
    """Grows a warehouse built from the context document ``context_path`` (see the module docstring)."""

    def __init__(self, context_path):
        self.spec = OrderedDict((n, t) for n, t in parse_spec(context_path).items() if is_tabular(t))
        self.parent = {}
        for t in self.spec.values():
            d = R.parse_directive(t.directive) if t.directive else None
            if d is not None and d.kind == "sim":
                d = d.fallback
            self.parent[t.name] = d.parent if d is not None and d.kind == "per" else None
        self.root = self._find_root()
        self.root_key = self.spec[self.root].primary_keys[0] if self.root else None
        self.int_keys, self.str_keys = set(), set()
        for t in self.spec.values():
            pks = t.primary_keys
            if len(pks) == 1 and self._in_subtree(t.name):
                (self.int_keys if t.column(pks[0]).type.lower() in ("integer", "bigint") else self.str_keys).add(pks[0])
        self.identity_columns = self.int_keys | self.str_keys

    # ------------------------------------------------------------------------------------------------ structure
    def _find_root(self):
        for t in self.spec.values():
            d = R.parse_directive(t.directive) if t.directive else None
            if d is not None and d.kind == "sim":
                d = d.fallback
            if d is not None and d.kind == "patients" and len(t.primary_keys) == 1:
                return t.name
        for t in self.spec.values():
            if self.parent[t.name] is None and len(t.primary_keys) == 1:
                return t.name
        return None

    def chain(self, table):
        """[table, its parent, ..., the root], or [] when ``table`` is not under the root."""
        out, cur, seen = [], table, set()
        while cur is not None and cur not in seen:
            seen.add(cur)
            out.append(cur)
            if cur == self.root:
                return out
            cur = self.parent.get(cur)
        return []

    def _in_subtree(self, table):
        return bool(self.chain(table))

    @property
    def usable(self):
        return self.root is not None

    # ------------------------------------------------------------------------------------------------ the batch
    def _batch_spec(self, tables):
        """A copy of the spec whose tables on the path root -> each filtered table give every parent a child row."""
        spec = OrderedDict()
        forced = set()
        for t in tables:
            forced.update(self.chain(t)[:-1])
        for name, t in self.spec.items():
            t2 = type(t)(name=t.name, columns=list(t.columns), directive=t.directive, examples=t.examples)
            d = R.parse_directive(t.directive) if t.directive else None
            if d is not None and d.kind == "sim":
                d = d.fallback
            if name == self.root:
                t2.directive = "rows=patients"
            elif name in forced and d is not None and d.kind == "per":
                lo = max(d.lo, 1)
                t2.directive = "rows=per(%s, %d..%d)" % (d.parent, lo, max(d.hi, lo))
            elif d is not None:
                t2.directive = d.text if d.text != "(default)" else ""
            spec[name] = t2
        return spec

    def _root_of(self, row):
        while PARENT in row:
            row = row[PARENT]
        return row

    def _ancestors(self, row):
        out = []
        while PARENT in row:
            row = row[PARENT]
            out.append(row)
        return out

    def grow(self, client, ctypes, preds, alts, n, seed, warehouse, log=print, deadline=None):
        """Append ``n`` new root entities satisfying the filters; same contract as grow.grow (returns {"patients",
        "rows", "dropped"}; raises GrowLimit / GrowTimeout / GrowError with nothing written)."""
        if not self.usable:
            raise G.GrowError("the document has no root table (rows=patients) to grow")
        G.cleanup(warehouse, log, commit=self.root)
        batch = G.check_quota(warehouse, commit=self.root)
        if any(p.neg for p in preds) or any(p.op == "span" for p in preds):
            raise G.GrowError("negated filters and date spans are not generated for this database")
        positive = [p for p in preds if p.op != "any"]
        if any(p.column in self.identity_columns for p in positive):
            raise G.GrowError("filter on an identifier")
        unknown = [p for p in positive if p.table not in self.spec or p.column not in self.spec[p.table].names]
        if unknown:
            raise G.GrowError("filter on a table or column of another schema")
        if not positive and not any(alts):
            raise G.GrowError("no filters to generate for")
        tables = {p.table for p in positive} | {p.table for alt in alts for br in alt for p in br}
        outside = [t for t in tables if not self._in_subtree(t)]
        if outside:
            raise G.GrowError("filters on tables that do not hang from %s: %s" % (self.root, ", ".join(sorted(outside))))
        G._check_deadline(deadline)
        rows = compose(self._batch_spec(tables), None, "grow:%s:%s" % (seed, batch), n * CANDIDATES,
                       engine="generic", track=True)
        rng = random.Random("%s:%s:force" % (seed, batch))
        by_root = {}  # id(root row) -> {table: [rows]}
        for name, rs in rows.items():
            if not self._in_subtree(name):
                continue
            for r in rs:
                by_root.setdefault(id(self._root_of(r)), {}).setdefault(name, []).append(r)
        kept, dropped = [], {}
        for i, root_row in enumerate(rows[self.root]):
            if len(kept) >= n:
                break
            G._check_deadline(deadline)
            case = list(positive)
            for alt in alts:
                if alt:
                    case += [p for p in alt[i % len(alt)] if p.column not in self.identity_columns]
            if self._force(root_row, by_root.get(id(root_row), {}), case, ctypes, rng):
                kept.append(root_row)
            else:
                dropped["filters not solvable"] = dropped.get("filters not solvable", 0) + 1
        if not kept:
            raise G.GrowError("no case could be generated" + (" (%s)" % ", ".join("%s %d" % kv for kv in dropped.items())
                                                               if dropped else ""))
        keep_ids = {id(r) for r in kept}
        out = OrderedDict()
        for name, rs in rows.items():
            if not self._in_subtree(name):
                continue
            out[name] = [r for r in rs if id(self._root_of(r)) in keep_ids]
        self._rekey(out, batch)
        self._redraw_refs(out, client)
        G._check_deadline(deadline, "about to write the batch")
        written = write_batch(warehouse, out, batch, self.root)
        return {"patients": len(kept), "rows": written, "dropped": dropped}

    def _force(self, root_row, subtree, case, ctypes, rng):
        """Choose one row per filtered table instance and set its filtered columns; False when it cannot be done."""
        groups = OrderedDict()
        for p in case:
            groups.setdefault((p.table, p.alias), []).append(p)
        order = sorted(groups, key=lambda k: -len(self.chain(k[0])))
        chosen = {}
        for table, alias in order:
            ps = groups[(table, alias)]
            cands = subtree.get(table, []) if table != self.root else [root_row]
            if not cands:
                return False
            pick = None
            for other in chosen.values():  # an ancestor of an already chosen row keeps the join on shared keys
                for a in self._ancestors(other):
                    if any(a is c for c in cands):
                        pick = a
                        break
                if pick is not None:
                    break
            if pick is None:
                good = [r for r in cands if all(P.satisfies(p, r.get(p.column), ctypes.get(table, {}).get(p.column, "varchar"))
                                                for p in ps)]
                pick = good[0] if good else cands[0]
            cols = OrderedDict()
            for p in ps:
                cols.setdefault(p.column, []).append(p)
            for col, cps in cols.items():
                ctype = ctypes.get(table, {}).get(col, "varchar")
                if all(P.satisfies(p, pick.get(col), ctype) for p in cps):
                    continue
                ok, value = P.solve(cps, ctype, pick.get(col), rng)
                if not ok:
                    return False
                pick[col] = value
                pick.setdefault(FORCED, set()).add(col)
            chosen[(table, alias)] = pick
        return True

    def _rekey(self, out, batch):
        base = ID_BASE + batch * ID_BLOCK
        for rs in out.values():
            for r in rs:
                for c in list(r):
                    if c in (PARENT, FORCED) or r[c] is None:
                        continue
                    if c in self.int_keys:
                        r[c] = base + int(r[c])
                    elif c in self.str_keys:
                        r[c] = "%s~g%d" % (r[c], batch)

    def _redraw_refs(self, out, client):
        """ref(table.column) to a table outside the root's subtree: values taken from the warehouse."""
        cache = {}
        for name, rs in out.items():
            for c in self.spec[name].columns:
                try:
                    rule = R.parse_rule(c.rule)
                except R.RuleError:
                    continue
                if rule is not None and rule.term == "sim":
                    rule = rule.fallback
                if rule is None or rule.term != "ref":
                    continue
                table, col = rule.args[0].split(".", 1)
                if self._in_subtree(table):
                    continue
                key = (table, col)
                if key not in cache:
                    try:
                        _, vals = client.query('SELECT DISTINCT "%s" FROM %s.%s WHERE "%s" IS NOT NULL LIMIT %d'
                                               % (col, G.SCHEMA, table, col, REF_SAMPLE))
                        cache[key] = [v[0] for v in vals]
                    except Exception:
                        cache[key] = []
                vals = cache[key]
                if not vals:
                    continue
                rng = random.Random("%s.%s" % key)
                for r in rs:
                    if r.get(c.name) is not None and c.name not in r.get(FORCED, ()):
                        r[c.name] = vals[rng.randrange(len(vals))]


def write_batch(warehouse, out, batch, commit):
    """One ``<table>/grow_NNNN.parquet`` per table with rows, ``commit`` last; all or nothing (as grow.Grower.write)."""
    wh = Path(warehouse)
    plan = []
    for t, rows in out.items():
        d = wh / t
        if not rows or not d.is_dir():
            continue
        files = G.parquet_files(d)
        if files:
            plan.append((t, rows, d, files[0]))
    if not any(t == commit for t, *_ in plan):
        raise G.GrowError("the batch has no %s rows to commit it" % commit)
    plan.sort(key=lambda x: x[0] == commit)
    written, tmp, renamed = {}, [], []
    try:
        for t, rows, d, first in plan:
            schema = pq.read_schema(first)
            data = [{f.name: G.coerce(r.get(f.name), f.type) for f in schema} for r in rows]
            part = d / (".tmp_grow_%04d.parquet" % batch)
            tmp.append((part, d / ("grow_%04d.parquet" % batch)))
            pq.write_table(pa.Table.from_pylist(data, schema=schema), part, compression="snappy")
            written[t] = len(rows)
        for part, final in tmp:
            os.replace(part, final)
            renamed.append(final)
    except BaseException:
        for part, final in tmp:
            for f in (part, final) if final in renamed else (part,):
                try:
                    f.unlink()
                except OSError:
                    pass
        raise
    return written
