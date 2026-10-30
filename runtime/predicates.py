"""Filter extraction and constraint solving for FakeNex's cohort completion (pure functions, no I/O).

`extract` turns the conjunctive filters of a SQL query (WHERE and JOIN ... ON, per scope: main query, CTEs, subqueries) into
`Pred` objects bound to the base tables of the schema. Only conditions that can be satisfied by construction are extracted:
`column <op> constant` with optional wrappers (lower/upper/trim/coalesce/cast, year(), date(), substr(col,1,n)), IN, BETWEEN,
LIKE, regexp_like, IS [NOT] NULL. Anything else (OR, NOT of other things, column-to-column comparisons, functions that cannot
be inverted) is ignored: the query still runs, it just gets no help for that condition.
"""
import datetime as dt
import dataclasses
import math
import re
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

NUMERIC = {"integer", "bigint", "double", "real"}
IDENTITY_COLUMNS = {"patient_ref", "episode_ref"}


@dataclass(frozen=True)
class Pred:
    table: str
    column: str
    op: str          # eq ne in nin ge gt le lt like regex isnull notnull
    value: object = None
    ci: bool = False  # the column was wrapped in lower()/upper(): string comparisons ignore case
    alias: str = ""   # which instance of the table (alias + scope) the filter belongs to: a self-join has two instances
    neg: str = ""     # non-empty: the filter belongs to a negated group (NOT EXISTS / NOT IN / anti-join): the patient must have NO row satisfying all of them

    def key(self):
        return "%s.%s %s %r%s%s" % (self.table, self.column, self.op, self.value if not isinstance(self.value, (list, tuple)) else tuple(self.value),
                                    " ci" if self.ci else "", " !" + self.neg if self.neg else "")


class NotConst(Exception):
    pass


class Implausible(Exception):
    """The filters ask for something that cannot exist (a 30000-year-old patient, year 9999999...): nothing must be generated."""


MAX_AGE = 120
YEAR_RANGE = (1880, 2100)
MAX_FLOAT = 1e7  # lab / vital / quantity values above this are not clinical data


# ------------------------------------------------------------------ constants
def _add_months(d, months):
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return d.replace(year=y, month=m, day=day)


def _shift(base, n, unit):
    unit = unit.lower().rstrip("s")
    try:
        if unit == "day":
            return base + dt.timedelta(days=n)
        if unit == "week":
            return base + dt.timedelta(weeks=n)
        if unit == "hour":
            return base + dt.timedelta(hours=n)
        if unit == "minute":
            return base + dt.timedelta(minutes=n)
        if unit == "month":
            return _add_months(base, n)
        if unit == "year":
            return _add_months(base, 12 * n)
    except (OverflowError, ValueError):
        raise Implausible("date out of range (%s %s from %s)" % (n, unit, base.date()))
    raise NotConst(unit)


def parse_dt(text):
    text = text.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise NotConst(text)


def const(node, now):
    """Python value of a constant expression, or NotConst."""
    if isinstance(node, exp.Paren):
        return const(node.this, now)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.name
        txt = node.name
        return float(txt) if any(c in txt for c in ".eE") else int(txt)
    if isinstance(node, exp.Neg):
        v = const(node.this, now)
        if isinstance(v, (int, float)):
            return -v
        raise NotConst("neg")
    if isinstance(node, exp.Cast):
        v = const(node.this, now)
        to = node.args["to"].this
        if to in (exp.DataType.Type.DATE, exp.DataType.Type.TIMESTAMP, exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.DATETIME) and isinstance(v, str):
            d = parse_dt(v)
            return d.replace(hour=0, minute=0, second=0, microsecond=0) if to == exp.DataType.Type.DATE else d
        return v
    if isinstance(node, exp.CurrentDate):
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if isinstance(node, (exp.CurrentTimestamp, exp.CurrentDatetime)):
        return now
    if isinstance(node, exp.DateAdd):
        base, n = const(node.this, now), const(node.expression, now)
        unit = node.args.get("unit")
        if not isinstance(base, dt.datetime) or not isinstance(n, int) or unit is None:
            raise NotConst("dateadd")
        return _shift(base, n, unit.name)
    if isinstance(node, (exp.Sub, exp.Add)):
        left, right = const(node.this, now), node.expression
        if isinstance(right, exp.Interval) and isinstance(left, dt.datetime):
            n = const(right.this, now)
            n = int(n)
            return _shift(left, -n if isinstance(node, exp.Sub) else n, right.args["unit"].name)
    raise NotConst(type(node).__name__)


# ------------------------------------------------------------------ column resolution
def _resolve(col, scope, columns):
    if col.table:
        src = scope.sources.get(col.table)
        if isinstance(src, exp.Table) and src.name in columns and col.name in columns[src.name]:
            return src.name, col.name
        return None
    bases = [s for s in scope.sources.values() if isinstance(s, exp.Table) and s.name in columns]
    others = [s for s in scope.sources.values() if not isinstance(s, exp.Table)]
    hits = [s.name for s in bases if col.name in columns[s.name]]
    return (hits[0], col.name) if len(hits) == 1 and not others else None


def _unwrap(node):
    """(column_node, kind, n) for a possibly wrapped column; kind is id, date, year, month or substr."""
    if isinstance(node, exp.Column):
        return node, "id", None
    if isinstance(node, exp.Paren):
        return _unwrap(node.this)
    if isinstance(node, (exp.Lower, exp.Upper, exp.Trim)):
        return _unwrap(node.this)
    if isinstance(node, exp.Coalesce):
        return _unwrap(node.this)
    if isinstance(node, exp.Cast):
        to = node.args["to"].this
        if to == exp.DataType.Type.DATE:
            c = _unwrap(node.this)
            return (c[0], "date", None) if c and c[1] == "id" else None
        if to in (exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT):
            return _unwrap(node.this)
        return None
    if isinstance(node, exp.Date):
        c = _unwrap(node.this)
        return (c[0], "date", None) if c and c[1] == "id" else None
    if isinstance(node, exp.Year):
        c = _unwrap(node.this)
        return (c[0], "year", None) if c and c[1] == "id" else None
    if isinstance(node, exp.Substring):
        c = _unwrap(node.this)
        try:
            start = int(node.args["start"].name)
            length = int(node.args["length"].name)
        except Exception:
            return None
        return (c[0], "substr", length) if c and c[1] == "id" and start == 1 else None
    return None


# ------------------------------------------------------------------ predicate construction
def _day(d):
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def _compare(table, column, ctype, kind, n, op, val):
    """Preds for `wrapped(column) op val`."""
    temporal = ctype in ("date",) or ctype.startswith("timestamp")
    if kind == "id":
        if isinstance(val, str) and temporal:
            try:
                val = parse_dt(val)
            except NotConst:
                return []
        if isinstance(val, str) and ctype in NUMERIC:
            try:
                val = float(val) if "." in val else int(val)
            except ValueError:
                return []
        return [Pred(table, column, op, val)]
    if kind == "date":
        if not isinstance(val, dt.datetime):
            return []
        d0, d1 = _day(val), _day(val) + dt.timedelta(days=1)
        return {"eq": [Pred(table, column, "ge", d0), Pred(table, column, "lt", d1)], "ge": [Pred(table, column, "ge", d0)],
                "gt": [Pred(table, column, "ge", d1)], "le": [Pred(table, column, "lt", d1)], "lt": [Pred(table, column, "lt", d0)]}.get(op, [])
    if kind == "year":
        if not isinstance(val, int):
            return []
        if not YEAR_RANGE[0] <= val <= YEAR_RANGE[1]:
            raise Implausible("year %s is out of range" % val)
        y0, y1 = dt.datetime(val, 1, 1), dt.datetime(val + 1, 1, 1)
        return {"eq": [Pred(table, column, "ge", y0), Pred(table, column, "lt", y1)], "ge": [Pred(table, column, "ge", y0)],
                "gt": [Pred(table, column, "ge", y1)], "le": [Pred(table, column, "lt", y1)], "lt": [Pred(table, column, "lt", y0)]}.get(op, [])
    if kind == "substr":
        return [Pred(table, column, "like", val + "%")] if op == "eq" and isinstance(val, str) and len(val) == n else []
    return []


_OPS = {exp.EQ: "eq", exp.NEQ: "ne", exp.GT: "gt", exp.GTE: "ge", exp.LT: "lt", exp.LTE: "le"}
_FLIP = {"gt": "lt", "ge": "le", "lt": "gt", "le": "ge", "eq": "eq", "ne": "ne"}


def _conjuncts(node):
    if node is None:
        return
    if isinstance(node, exp.And):
        yield from _conjuncts(node.left)
        yield from _conjuncts(node.right)
    elif isinstance(node, exp.Paren) and isinstance(node.this, exp.And):
        yield from _conjuncts(node.this)
    else:
        yield node


def _has_case(node):
    while isinstance(node, (exp.Paren, exp.Lower, exp.Upper, exp.Trim, exp.Coalesce, exp.Cast)):
        if isinstance(node, (exp.Lower, exp.Upper)):
            return True
        node = node.this
    return False


def _age_target(expr, scope, columns, now):
    """(table, column, reference datetime, at_event) when `expr` is an age in years: date_diff('year', col, ref) or year(ref) - year(col).
    The reference may be another date column (age at diagnosis / admission): then it is approximated by today and at_event is True."""
    def ref_of(node):
        if isinstance(node, exp.Column):
            r = _resolve(node, scope, columns)
            return (now, True) if r and r[1] != "birth_date" else None
        return const(node, now), False

    try:
        if isinstance(expr, exp.DateDiff) and expr.args.get("unit") is not None and expr.args["unit"].name.upper().startswith("YEAR") \
                and isinstance(expr.expression, exp.Column):
            col, ref = expr.expression, ref_of(expr.this)
        elif isinstance(expr, exp.Sub) and isinstance(expr.this, exp.Year) and isinstance(expr.expression, exp.Year) \
                and isinstance(expr.expression.this, exp.Column):
            col, ref = expr.expression.this, ref_of(expr.this.this)
        else:
            return None
    except NotConst:
        return None
    if ref is None:
        return None
    r = _resolve(col, scope, columns)
    return (r[0], r[1], ref[0], ref[1]) if r and r[1] == "birth_date" and isinstance(ref[0], dt.datetime) else None


def _age_preds(table, column, ref, at_event, op, n):
    """Preds on the date column that make `age op n` true (age in whole years at `ref`). For an age at an event, the event lies in the
    data window (at most DATA_YEARS before today), so "older than n at the event" is guaranteed by being older than n + DATA_YEARS today."""
    if isinstance(n, bool) or not isinstance(n, (int, float)):
        return []
    n = math.floor(n)
    up = DATA_YEARS if at_event else 0
    born = lambda k: _shift(ref, -k, "year")
    return {"gt": lambda: [Pred(table, column, "le", born(n + 1 + up))], "ge": lambda: [Pred(table, column, "le", born(n + up))],
            "lt": lambda: [Pred(table, column, "gt", born(n))], "le": lambda: [Pred(table, column, "gt", born(n + 1))],
            "eq": lambda: [Pred(table, column, "gt", born(n + 1 + up)), Pred(table, column, "le", born(n))]}.get(op, lambda: [])()


def _span_target(expr, scope, columns, ctypes):
    """(table, end_column, start_column, unit) for date_diff('unit', start_col, end_col) over two temporal columns of one table instance."""
    if not (isinstance(expr, exp.DateDiff) and expr.args.get("unit") is not None
            and isinstance(expr.this, exp.Column) and isinstance(expr.expression, exp.Column)):
        return None
    end, start = _resolve(expr.this, scope, columns), _resolve(expr.expression, scope, columns)
    if not end or not start or end[0] != start[0] or expr.this.table != expr.expression.table:
        return None
    ct = ctypes[end[0]]
    if not all(c == "date" or c.startswith("timestamp") for c in (ct[end[1]], ct[start[1]])):
        return None
    return end[0], end[1], start[1], expr.args["unit"].name.lower().rstrip("s")


def _preds_of(node, scope, columns, ctypes, now):
    state = {"ci": False}
    out = _preds_raw(node, scope, columns, ctypes, now, state)
    if state["ci"]:
        out = [dataclasses.replace(p, ci=True) if p.op in ("eq", "ne", "in", "nin", "like", "nlike", "regex", "nregex") else p for p in out]
    tagged = []
    for p in out:
        alias = ""
        for col in node.find_all(exp.Column):
            r = _resolve(col, scope, columns)
            if r and r == (p.table, p.column):
                alias = "%s@%x" % (col.table, id(scope))
                break
        tagged.append(dataclasses.replace(p, alias=alias))
    return tagged


def _preds_raw(node, scope, columns, ctypes, now, state):
    def target(expr):
        u = _unwrap(expr)
        if not u:
            return None
        r = _resolve(u[0], scope, columns)
        if r:
            state["ci"] = _has_case(expr)
        return (r[0], r[1], u[1], u[2]) if r else None

    try:
        if isinstance(node, tuple(_OPS)):
            op = _OPS[type(node)]
            sp = _span_target(node.left, scope, columns, ctypes)
            if sp and op != "ne":
                n = const(node.right, now)
                return [Pred(sp[0], sp[1], "span", (sp[2], sp[3], op, n))] if isinstance(n, (int, float)) and not isinstance(n, bool) else []
            sp = _span_target(node.right, scope, columns, ctypes)
            if sp and op != "ne":
                n = const(node.left, now)
                return [Pred(sp[0], sp[1], "span", (sp[2], sp[3], _FLIP[op], n))] if isinstance(n, (int, float)) and not isinstance(n, bool) else []
            a = _age_target(node.left, scope, columns, now)
            if a:
                return _age_preds(*a, op, const(node.right, now))
            a = _age_target(node.right, scope, columns, now)
            if a:
                return _age_preds(*a, _FLIP[op], const(node.left, now))
            t, v, flipped = target(node.left), None, False
            if t:
                v = const(node.right, now)
            else:
                t = target(node.right)
                if not t:
                    return []
                v, op, flipped = const(node.left, now), _FLIP[op], True
            return _compare(t[0], t[1], ctypes[t[0]][t[1]], t[2], t[3], op, v)
        if isinstance(node, exp.Between):
            a = _age_target(node.this, scope, columns, now)
            if a:
                return _age_preds(*a, "ge", const(node.args["low"], now)) + _age_preds(*a, "le", const(node.args["high"], now))
            t = target(node.this)
            if not t:
                return []
            lo, hi = const(node.args["low"], now), const(node.args["high"], now)
            ct = ctypes[t[0]][t[1]]
            return _compare(t[0], t[1], ct, t[2], t[3], "ge", lo) + _compare(t[0], t[1], ct, t[2], t[3], "le", hi)
        if isinstance(node, exp.In):
            t = target(node.this)
            if not t or t[2] != "id" or not node.expressions:
                return []
            ct = ctypes[t[0]][t[1]]
            vals = [const(e, now) for e in node.expressions]
            if ct in NUMERIC:
                vals = [float(v) if isinstance(v, str) and "." in v else int(v) if isinstance(v, str) else v for v in vals]
            return [Pred(t[0], t[1], "in", tuple(vals))]
        if isinstance(node, (exp.Like, exp.ILike)):
            t = target(node.this)
            pat = const(node.expression, now)
            op = "nlike" if node.args.get("negate") else "like"  # sqlglot parses x NOT LIKE y as Like(negate=True)
            return [Pred(t[0], t[1], op, pat)] if t and t[2] == "id" and isinstance(pat, str) else []
        if isinstance(node, exp.RegexpLike):
            t = target(node.this)
            pat = const(node.expression, now)
            return [Pred(t[0], t[1], "regex", pat)] if t and t[2] == "id" and isinstance(pat, str) else []
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
            t = target(node.this)
            return [Pred(t[0], t[1], "isnull")] if t and t[2] == "id" else []
        if isinstance(node, exp.Not):
            inner = node.this.this if isinstance(node.this, exp.Paren) else node.this
            if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
                t = target(inner.this)
                return [Pred(t[0], t[1], "notnull")] if t and t[2] == "id" else []
            if isinstance(inner, exp.In):
                t = target(inner.this)
                if t and t[2] == "id" and inner.expressions:
                    return [Pred(t[0], t[1], "nin", tuple(const(e, now) for e in inner.expressions))]
            if isinstance(inner, (exp.Like, exp.ILike)):
                t = target(inner.this)
                pat = const(inner.expression, now)
                return [Pred(t[0], t[1], "nlike", pat)] if t and t[2] == "id" and isinstance(pat, str) else []
            if isinstance(inner, exp.RegexpLike):
                t = target(inner.this)
                pat = const(inner.expression, now)
                return [Pred(t[0], t[1], "nregex", pat)] if t and t[2] == "id" and isinstance(pat, str) else []
    except (NotConst, KeyError, ValueError, AttributeError):
        return []
    return []


def _negation(sel):
    """Id of the NOT that wraps this subquery (NOT EXISTS (...) / x NOT IN (...)), else ''."""
    node = sel.parent
    while isinstance(node, (exp.Subquery, exp.Paren)):
        node = node.parent
    if isinstance(node, (exp.Exists, exp.In)) and isinstance(node.parent, exp.Not):
        return "n%x" % id(node.parent)
    return ""


def _or_branches(node):
    node = node.this if isinstance(node, exp.Paren) else node
    if isinstance(node, exp.Or):
        yield from _or_branches(node.left)
        yield from _or_branches(node.right)
    else:
        yield node


def extract(tree, columns, ctypes, now):
    """(preds, tables, alts) for the whole query tree.

    `columns` = {table: [names]}, `ctypes` = {table: {col: type}}. `alts` lists, for every top-level OR, its extractable branches:
    a case only has to satisfy one branch of each OR, so each case is given one (alternating between them).
    """
    root = build_scope(tree)
    preds, tables, alts = [], set(), []
    if root is None:
        return preds, tables, alts
    for scope in root.traverse():
        for s in scope.sources.values():
            if isinstance(s, exp.Table) and s.name in columns:
                tables.add(s.name)
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        neg_scope = _negation(sel)
        where = list(_conjuncts(sel.args["where"].this)) if sel.args.get("where") else []
        # LEFT JOIN b ON <filters on b> ... WHERE b.col IS NULL is an anti-join: the ON filters on b are what the patient must NOT have
        anti = {}
        for j in sel.args.get("joins") or []:
            if j.args.get("side") == "LEFT" and isinstance(j.this, exp.Table):
                alias = j.this.alias_or_name
                if any(isinstance(c, exp.Is) and isinstance(c.expression, exp.Null) and isinstance(c.this, exp.Column) and c.this.table == alias for c in where):
                    anti[alias] = "a%x" % id(j)
        items = []  # (condition, neg group)
        for c in where:
            hit = [a for a in anti if any(col.table == a for col in c.find_all(exp.Column))]
            if hit and isinstance(c, exp.Is):
                continue  # the b.col IS NULL that defines the anti-join
            items.append((c, neg_scope))
        for j in sel.args.get("joins") or []:
            if j.args.get("on") is not None:
                alias = j.this.alias_or_name if isinstance(j.this, exp.Table) else None
                items += [(c, anti.get(alias, neg_scope)) for c in _conjuncts(j.args["on"])]
        produced = {}
        for c, neg in items:
            inner = c.this if isinstance(c, exp.Paren) else c
            if isinstance(inner, exp.Or) and neg:
                for k, b in enumerate(_or_branches(inner)):  # NOT (x OR y) = NOT x AND NOT y: each branch is forbidden on its own
                    try:
                        bp = [p for cc in _conjuncts(b) for p in _preds_of(cc, scope, columns, ctypes, now)]
                    except Implausible:
                        continue
                    for p in bp:
                        preds.append(dataclasses.replace(p, neg="%s.%d" % (neg, k)))
                        produced.setdefault(neg, set()).add(p.table)
            elif isinstance(inner, exp.Or):
                raw = []
                for b in _or_branches(inner):
                    try:
                        bp = [p for cc in _conjuncts(b) for p in _preds_of(cc, scope, columns, ctypes, now)]
                    except Implausible:
                        bp = None  # an impossible alternative (e.g. a date in year 30000)
                    raw.append(bp)
                alts.append(raw)
            else:
                try:
                    ps = _preds_of(c, scope, columns, ctypes, now)
                except Implausible:
                    if neg:
                        continue  # forbidding something impossible is trivially satisfied
                    raise
                for p in ps:
                    preds.append(dataclasses.replace(p, neg=neg) if neg else p)
                    if neg:
                        produced.setdefault(neg, set()).add(p.table)
        # a negated scope without filters on a table ("NOT IN (SELECT patient_ref FROM exitus)") forbids every row of that table
        for neg in {n for _, n in items if n} | ({neg_scope} if neg_scope else set()) | set(anti.values()):
            bases = [s.name for name, s in scope.sources.items() if isinstance(s, exp.Table) and s.name in columns
                     and (neg in anti.values() and name in anti or neg == neg_scope)]
            for t in bases:
                if t not in produced.get(neg, set()):
                    preds.append(Pred(t, "patient_ref", "any", neg=neg))
    preds = list(dict.fromkeys(preds))
    check_plausible(preds, ctypes, now)
    kept = []
    for raw in alts:  # a branch is checked together with the common filters: "sex = 1 AND (parto OR neumonia)" keeps only neumonia
        branches, dropped = [], False
        for bp in raw:
            try:
                if bp is None:
                    raise Implausible("impossible alternative")
                check_plausible(preds + bp, ctypes, now)
            except Implausible:
                dropped = True
                continue
            if bp:
                branches.append(tuple(dict.fromkeys(bp)))
        if branches:
            kept.append(tuple(branches))
        elif dropped:
            raise Implausible("every alternative of an OR asks for impossible values")
    return preds, tables, list(dict.fromkeys(kept))


def check_plausible(preds, ctypes, now):
    """Raises Implausible when the filters cannot describe real clinical data: dates outside YEAR_RANGE, an age above MAX_AGE (or a
    birth date in the future), absurd magnitudes in lab / vital values."""
    negs = [p for p in preds if p.neg]
    preds = [p for p in preds if not p.neg]  # what the patient must NOT have never needs to be possible
    for p in preds:
        if p.op == "span":
            days = abs(p.value[3]) * {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}.get(p.value[1], 1)
            if days > 3650:
                raise Implausible("%s.%s: a span of %s %ss is not a clinical duration" % (p.table, p.column, p.value[3], p.value[1]))
            op, n = p.value[2], p.value[3]
            if (op == "lt" and n <= 0) or (op in ("le", "eq") and n < 0):
                raise Implausible("%s: %s cannot end before %s starts (negative duration)" % (p.table, p.column, p.value[0]))
            continue
        dts = [v for v in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)) if isinstance(v, dt.datetime)]
        if dts and ((p.op in ("ge", "gt", "eq") and dts[0] > now) or (p.op == "in" and all(v > now for v in dts))):
            raise Implausible("%s.%s: asks for dates after today (%s): no patients from the future" % (p.table, p.column, dts[0].date()))
        for v in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)):
            if isinstance(v, dt.datetime) and not YEAR_RANGE[0] <= v.year <= YEAR_RANGE[1]:
                raise Implausible("%s.%s: date %s is out of range" % (p.table, p.column, v.date()))
            if isinstance(v, (int, float)) and not isinstance(v, bool) and ctypes.get(p.table, {}).get(p.column) in ("double", "real") and abs(v) > MAX_FLOAT:
                raise Implausible("%s.%s: value %s is not a clinical magnitude" % (p.table, p.column, v))
    by_table = {}
    for p in preds:
        if p.column == "birth_date":
            by_table.setdefault(p.table, []).append(p)
    for table, ps in by_table.items():
        lo, hi = _add_months(now, -12 * MAX_AGE), now
        for p in ps:
            vals = [x for x in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)) if isinstance(x, dt.datetime)]
            if not vals:
                continue
            if p.op in ("ge", "gt"):
                lo = max(lo, vals[0])
            elif p.op in ("le", "lt"):
                hi = min(hi, vals[0])
            elif p.op == "eq":
                lo, hi = max(lo, vals[0]), min(hi, vals[0])
            elif p.op == "in" and not any(_add_months(now, -12 * MAX_AGE) <= x <= now for x in vals):
                raise Implausible("%s.birth_date: no value implies an age between 0 and %d" % (table, MAX_AGE))
        if lo > hi:
            raise Implausible("%s: the filters imply an age above %d years or a birth date in the future" % (table, MAX_AGE))
    _check_measures(preds)
    _check_sex_age(preds, now)
    _check_contradictions(preds, negs)


def _check_contradictions(preds, negs):
    """Filters that cannot all hold (code = 'A' AND code NOT LIKE 'A%', start >= 2026-05 AND start < 2026-04, "has X AND has no X"): nothing to generate."""
    groups = {}
    for p in preds:
        if p.op != "span":
            groups.setdefault((p.table, p.alias, p.column), []).append(p)
    for (table, _, column), ps in groups.items():
        explicit = [p for p in ps if p.op in ("eq", "in")]
        if explicit:
            vals = set(explicit[0].value if explicit[0].op == "in" else (explicit[0].value,))
            if not any(all(satisfies(p, v, "varchar" if isinstance(v, str) else "double") for p in ps) for v in vals):
                raise Implausible("%s.%s: the filters contradict each other" % (table, column))
        try:
            lo, hi = _bounds(ps)
        except TypeError:
            continue
        if lo and hi and (lo[0] > hi[0] or (lo[0] == hi[0] and (lo[1] or hi[1]))):
            raise Implausible("%s.%s: the range is empty" % (table, column))
    positive = {(p.table, p.column, p.op, p.value if not isinstance(p.value, list) else tuple(p.value)) for p in preds}
    by_group = {}
    for p in negs:
        by_group.setdefault((p.neg, p.table), []).append(p)
    for (_, table), ps in by_group.items():
        keys = [(p.table, p.column, p.op, p.value if not isinstance(p.value, list) else tuple(p.value)) for p in ps if p.op != "any"]
        if keys and len(keys) == len(ps) and all(k in positive for k in keys):
            raise Implausible("%s: the patient must have and not have the same thing" % table)


# ------------------------------------------------------------------ physiology
# Absolute limits of what a living (or just deceased) patient can show: much wider than normal ranges, so rare extremes a clinician may
# legitimately look for (K 9, Na 105, T 33) are accepted, and impossible ones (creatinine < 0, K 50, T 60) are not.
LAB_LIMITS = {
    "LAB110": ("urea", 0, 1000), "LAB2467": ("creatinina sangre", 0, 40), "LABNASV": ("sodio, sangre", 80, 220),
    "LABRPAK": ("potasio, sangre", 0.5, 15), "LAB2422": ("glucosa", 0, 3000),
    "LAB2405": ("alat alanin aminotransferasa", 0, 50000), "LAB2404": ("asa aspartat aminotransferasa", 0, 50000),
    "LAB2407": ("bilirrubina adulto total", 0, 80), "LAB1782": ("albumina", 0, 100), "LAB2575": ("pcr", 0, 1000),
    "LAB3040": ("procalcitonina serum", 0, 1000), "LABRPALAC": ("lactato, sangre", 0, 40), "LABHBST": ("hemoglobina sangre", 0, 30),
    "LAB1300": ("leucocitos recuento", 0, 1000), "LAB1301": ("plaquetas recuento", 0, 5000),
    "LAB1100": ("tiempo de protombina segundos", 0, 300), "LAB1101": ("tiempo de tromboplastina parcial", 0, 500),
    "LAB1102": ("fibrinogeno", 0, 12), "LAB1173": ("inr", 0, 30), "LABDDCC": ("dimero d cuantitativo", 0, 200000),
    "LABTROPSU": ("troponina alta sensibilidad", 0, 200000), "LABNTBNPU": ("nt-probnp plasma", 0, 300000),
    "LABHG3": ("hemoglobina glicada ifcc", 0, 250), "LAB3070": ("ph arterial", 6.3, 8.0),
    "LAB3071": ("pco2 sangre arterial", 5, 250), "LAB3072": ("po2 sangre arterial", 0, 800),
    "LAB3073": ("bicarbonato actual, sangre arterial", 0, 80),
}
RC_LIMITS = {
    "FC": ("frecuencia cardíaca", 0, 350), "TAS": ("tensión arterial sistólica", 0, 350), "TAD": ("tensión arterial diastólica", 0, 250),
    "TEMP": ("temperatura", 10, 47), "PULSIOX": ("saturación de oxígeno (pulsioximetría)", 0, 100), "FR": ("frecuencia respiratoria", 0, 100),
    "FIO2": ("fracción inspirada de oxígeno", 21, 100), "PESO": ("peso", 0.3, 600),
}
MEASURE_TABLES = {"labs": ("lab_sap_ref", "lab_descr", LAB_LIMITS), "rc": ("rc_sap_ref", "rc_descr", RC_LIMITS)}


def _feasible(preds, lo, hi):
    """Is there a value in [lo, hi] that satisfies every numeric predicate?"""
    for p in preds:
        vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
        if p.op in ("eq", "in"):
            if not any(isinstance(v, (int, float)) and lo <= v <= hi for v in vals):
                return False
        elif p.op in ("gt", "ge") and isinstance(p.value, (int, float)):
            if p.value > hi or (p.op == "gt" and p.value == hi):
                return False
            lo = max(lo, p.value)
        elif p.op in ("lt", "le") and isinstance(p.value, (int, float)):
            if p.value < lo or (p.op == "lt" and p.value == lo):
                return False
            hi = min(hi, p.value)
    return lo <= hi


def _check_measures(preds):
    """Lab results and vital signs: physiologically impossible values (negative creatinine, K 50, T 60 ºC, SBP < 0) are rejected."""
    groups = {}
    for p in preds:
        if p.table in MEASURE_TABLES:
            groups.setdefault((p.table, p.alias), []).append(p)
    for (table, _), ps in groups.items():
        code_col, descr_col, limits = MEASURE_TABLES[table]
        nums = [p for p in ps if p.column == "result_num"]
        if not nums:
            continue
        ids = [p for p in ps if p.column in (code_col, descr_col)]
        known = [k for k, (descr, _lo, _hi) in limits.items()
                 if ids and all(satisfies(p, k if p.column == code_col else descr, "varchar")
                                or (p.column == descr_col and satisfies(p, descr.capitalize(), "varchar")) for p in ids)]
        if known:
            if not any(_feasible(nums, limits[k][1], limits[k][2]) for k in known):
                names = ", ".join(sorted({limits[k][0] for k in known}))
                raise Implausible("%s.result_num: impossible value for %s" % (table, names))
        elif not _feasible(nums, 0, float("inf")):
            raise Implausible("%s.result_num: lab results and vital signs cannot be negative" % table)


# ------------------------------------------------------------------ sex / age vs diagnosis
# (ICD-10 prefixes, sexes that can have them, (min age, max age) at diagnosis). The data window is about 9 years long (2018 to
# today), so the age at diagnosis of a patient is at most 9 years below the age today.
DX_RULES = [
    (("O", "Z3A", "Z33", "Z34", "Z35", "Z36", "Z37", "Z39"), {2, 3, -1}, (9, 60), "embarazo / parto"),
    (("C51", "C52", "C53", "C54", "C55", "C56", "C57", "C58", "N70", "N71", "N72", "N73", "N74", "N75", "N76", "N77", "N80", "N81", "N82",
      "N83", "N84", "N85", "N86", "N87", "N88", "N89", "N90", "N91", "N92", "N93", "N94", "N95", "N96", "N97", "N98", "D25", "D26", "D27"),
     {2, 3, -1}, (0, MAX_AGE), "patología genital femenina"),
    (("C60", "C61", "C62", "C63", "N40", "N41", "N42", "N43", "N44", "N45", "N46", "N47", "N48", "N49", "N50", "N51", "N52", "N53", "D29"),
     {1, 3, -1}, (0, MAX_AGE), "patología genital masculina"),
    (("C61", "N40"), {1, 3, -1}, (25, MAX_AGE), "próstata"),
    (("G30",), None, (30, MAX_AGE), "enfermedad de Alzheimer"),
    (("P", "Z38"), None, (0, 1), "patología perinatal"),
]
DATA_YEARS = 9


def _code_examples(p, rng):
    vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
    if p.op in ("eq", "in"):
        return [str(v).upper() for v in vals]
    if p.op == "like":
        head = re.split(r"[%_]", p.value, 1)[0]
        return [head.upper()] if head else []
    if p.op == "regex":
        out = {regex_example(p.value, rng) for _ in range(8)}
        return [x.upper() for x in out if x]
    return []


def _check_sex_age(preds, now):
    import random as _random
    sex = [p for p in preds if p.table == "demographics" and p.column == "sex"]
    allowed_sex = {s for s in (1, 2, 3, -1) if all(satisfies(p, s, "integer") for p in sex)}
    births = [p for p in preds if p.column == "birth_date" and isinstance(p.value, dt.datetime)]
    blo, bhi = _add_months(now, -12 * MAX_AGE), now
    for p in births:
        if p.op in ("ge", "gt"):
            blo = max(blo, p.value)
        elif p.op in ("le", "lt"):
            bhi = min(bhi, p.value)
        elif p.op == "eq":
            blo, bhi = max(blo, p.value), min(bhi, p.value)
    age_min, age_max = (now - bhi).days / 365.25, (now - blo).days / 365.25  # age today
    rng = _random.Random(7)
    for p in preds:
        if p.table not in ("diagnostics", "health_issues") or p.column != "code":
            continue
        examples = _code_examples(p, rng)
        if not examples:
            continue
        reasons = []
        for code in examples:
            why = None
            for prefixes, sexes, (amin, amax), name in DX_RULES:
                if not code.startswith(prefixes):
                    continue
                if sexes is not None and not (allowed_sex & sexes):
                    why = "%s en %s" % (name, "hombres" if allowed_sex <= {1} else "mujeres")
                elif age_max < amin or age_min - DATA_YEARS > amax:
                    why = "%s con una edad de %d-%d años" % (name, int(age_min), int(age_max))
                if why:
                    break
            if why is None:
                break  # at least one matching code is possible
            reasons.append(why)
        else:
            raise Implausible("%s.code: %s no es posible" % (p.table, reasons[0]))


# ------------------------------------------------------------------ satisfaction and solving
def _like_regex(pattern):
    return re.compile("^" + "".join(".*" if ch == "%" else "." if ch == "_" else re.escape(ch) for ch in pattern) + "$", re.S)


def _to_dt(v):
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    if isinstance(v, str):
        return parse_dt(v)
    raise NotConst(v)


def satisfies(pred, value, ctype):
    op, pv = pred.op, pred.value
    if op == "any":
        return True  # "any row of the table" (a negated group without filters)
    if op == "isnull":
        return value is None
    if op == "notnull":
        return value is not None
    if value is None:
        return False
    if pred.ci and isinstance(value, str):
        value = value.lower()
        if isinstance(pv, str) and op in ("eq", "ne", "like", "nlike"):
            pv = pv.lower()
        elif op in ("in", "nin"):
            pv = tuple(x.lower() if isinstance(x, str) else x for x in pv)
    flags = re.I if pred.ci else 0
    try:
        if op in ("ge", "gt", "le", "lt", "eq", "ne", "in", "nin") and (ctype == "date" or ctype.startswith("timestamp") or isinstance(pv, dt.datetime)):
            v = _to_dt(value)
            if op in ("in", "nin"):
                inset = [_to_dt(x) for x in pv]
                return (v in inset) == (op == "in")
            pv = _to_dt(pv)
            if ctype == "varchar":  # date stored as text: compare at day precision
                v = _day(v)
        else:
            v = value
        if op == "eq":
            return v == pv
        if op == "ne":
            return v != pv
        if op == "in":
            return v in pv
        if op == "nin":
            return v not in pv
        if op == "ge":
            return v >= pv
        if op == "gt":
            return v > pv
        if op == "le":
            return v <= pv
        if op == "lt":
            return v < pv
        if op == "like":
            return bool(_like_regex(pv).match(str(v)))
        if op == "nlike":
            return not _like_regex(pv).match(str(v))
        if op == "regex":
            return re.search(pv, str(v), flags) is not None
        if op == "nregex":
            return re.search(pv, str(v), flags) is None
    except (NotConst, TypeError, re.error):
        return False
    return False


def regex_example(pattern, rng):
    """A string matching a simple regex (alternations, classes, groups, quantifiers), or None."""
    def alt(p):
        out, depth, cur, cls = [], 0, "", False
        for i, ch in enumerate(p):
            if ch == "[" and (i == 0 or p[i - 1] != "\\"):
                cls = True
            elif ch == "]" and cls:
                cls = False
            if not cls and ch == "(" and (i == 0 or p[i - 1] != "\\"):
                depth += 1
            elif not cls and ch == ")" and (i == 0 or p[i - 1] != "\\"):
                depth -= 1
            if ch == "|" and depth == 0 and not cls:
                out.append(cur)
                cur = ""
            else:
                cur += ch
        out.append(cur)
        return out

    def build(p):
        p = rng.choice(alt(p))
        res, i = "", 0
        while i < len(p):
            ch, atom = p[i], None
            if ch in "^$":
                i += 1
                continue
            if ch == "\\" and i + 1 < len(p):
                nxt = p[i + 1]
                atom = {"d": "1", "w": "a", "s": " ", "D": "a", "W": "a", "S": "a"}.get(nxt, nxt)
                i += 2
            elif ch == "[":
                j = p.index("]", i + 1)
                body = p[i + 1:j]
                atom = ("a" if body.startswith("^") else body[0]) if body else "a"
                i = j + 1
            elif ch == "(":
                depth, j = 1, i + 1
                while j < len(p) and depth:
                    depth += (p[j] == "(") - (p[j] == ")")
                    j += 1
                inner = p[i + 1:j - 1]
                if inner.startswith("?:"):
                    inner = inner[2:]
                atom = build(inner)
                i = j
            elif ch == ".":
                atom, i = "a", i + 1
            else:
                atom, i = ch, i + 1
            q = p[i] if i < len(p) else ""
            if q and q in "*?":
                atom, i = "", i + 1
            elif q == "+":
                i += 1
            elif q == "{":
                j = p.index("}", i)
                lo = p[i + 1:j].split(",")[0]
                atom, i = atom * int(lo or 1), j + 1
            res += atom
        return res

    try:
        example = build(pattern)
        return example if re.search(pattern, example) else None
    except (ValueError, IndexError, re.error):
        return None


def _num(v, ctype, rng_value):
    if ctype in ("integer", "bigint"):
        return int(round(rng_value))
    return round(rng_value, 2)


def _bounds(preds):
    lo = hi = None
    for p in preds:
        if p.op in ("ge", "gt") and (lo is None or p.value > lo[0] or (p.value == lo[0] and p.op == "gt")):
            lo = (p.value, p.op == "gt")
        if p.op in ("le", "lt") and (hi is None or p.value < hi[0] or (p.value == hi[0] and p.op == "lt")):
            hi = (p.value, p.op == "lt")
    return lo, hi


def candidates(preds, ctype, template, rng):
    """Candidate values for one column, best first; the caller keeps the first that satisfies every predicate."""
    out = []
    temporal = ctype == "date" or ctype.startswith("timestamp") or any(isinstance(p.value, dt.datetime) for p in preds)
    for p in preds:
        if p.op == "eq":
            out.append(p.value)
        elif p.op == "in":
            out += rng.sample(list(p.value), len(p.value))
    if any(p.op == "isnull" for p in preds):
        out.append(None)
    lo, hi = _bounds(preds)
    if (lo or hi) and temporal:
        a = lo[0] if lo else None
        b = hi[0] if hi else None
        cap = dt.datetime.now().replace(microsecond=0) - dt.timedelta(days=1)  # never invent a date in the future
        if b is None and a is not None and a < cap:
            b = cap
        elif a is None and b is not None and b > cap:
            b = cap
        if a is not None and b is not None and b > a:
            v = a + (b - a) * rng.uniform(0.1, 0.9)
        elif a is not None:
            v = a + dt.timedelta(days=rng.uniform(0, 300), hours=rng.uniform(0, 8))
        elif b is not None:
            v = b - dt.timedelta(days=rng.uniform(1, 300), hours=rng.uniform(0, 8))
        else:
            v = None
        if v is not None:
            v = v.replace(microsecond=0)
            if ctype == "date" or ctype == "varchar":
                v = _day(v)
            elif v.hour in (0,) and ctype.startswith("timestamp"):
                v = v + dt.timedelta(hours=rng.randint(8, 17), minutes=rng.randint(0, 59))
            out.append(v)
    elif lo or hi:
        a = lo[0] if lo else None
        b = hi[0] if hi else None
        if a is not None and b is not None and b >= a:
            v = a + (b - a) * rng.uniform(0.15, 0.85)
        elif a is not None:
            v = a + max(abs(a) * 0.05, 1.0 if ctype in ("integer", "bigint") else 0.5) * rng.uniform(0.15, 1.0)
        else:
            v = b - max(abs(b) * 0.05, 1.0 if ctype in ("integer", "bigint") else 0.5) * rng.uniform(0.15, 1.0)
        out += [_num(None, ctype, v), _num(None, ctype, v) + (1 if ctype in ("integer", "bigint") else 0.01), _num(None, ctype, v) - (1 if ctype in ("integer", "bigint") else 0.01)]
    for p in preds:
        if p.op == "like":
            m = re.fullmatch(r"([^%_]*)%", p.value)
            if m and isinstance(template, str) and len(template) > len(m.group(1)):
                out.append(m.group(1) + template[len(m.group(1)):])  # keep the template's tail: '2024-03%' -> '2024-03-12'
            out.append(re.sub(r"[%_]", lambda mm: "" if mm.group() == "%" else "x", p.value))
        elif p.op == "regex":
            for _ in range(4):
                ex = regex_example(p.value, rng)
                if ex is not None:
                    out.append(ex)
                    break
    if any(p.op == "notnull" for p in preds) and template is None:
        out.append(1 if ctype in NUMERIC else "x")
    out.append(template)
    if isinstance(template, str):
        out += [template + "x", "x" + template]
    elif isinstance(template, (int, float)) and not isinstance(template, bool):
        out += [template + 1, template + 2]
    if any(p.op in ("ne", "nin", "nlike", "nregex") for p in preds):
        out.append("N/A")  # last resort for "not X" on a text column
    return out


def solve(preds, ctype, template, rng):
    """(True, value) with a value satisfying every predicate on the column, else (False, None)."""
    for c in candidates(preds, ctype, template, rng):
        if all(satisfies(p, c, ctype) for p in preds):
            return True, c
    return False, None
