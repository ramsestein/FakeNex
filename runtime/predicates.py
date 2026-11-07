"""Filter extraction, plausibility checks and constraint solving for FakeNex's cohort growth (pure functions, no I/O).

Where this module sits
----------------------
For every POST /v1/statement the proxy (runtime/sqlshim.py) hands the SQL to cohort.Augmenter.augment (runtime/cohort.py). cohort.py
parses it with sqlglot (Trino dialect), refuses some shapes on its own (HAVING / QUALIFY in any SELECT, a WHERE / ON that reads
report section text) and then calls `extract(tree, columns, ctypes, now)` from this module. `extract` returns the query's filters as
`Pred` objects. cohort.py then skips growth when there are neither Preds nor alts, when any Pred (OR branches included) other than
op "any" is on IDENTITY_COLUMNS, or when a Pred hits the double-encoded accent trap; otherwise it probes the real cohort size and,
below cohort.MIN_RESULTS distinct patients (10 at the time of writing; README.md and docs/SKILL.md still say 5), calls
grow.grow(...). grow.py groups the positive
Preds by table instance (grow.Keyer, from Pred.alias), steers the simulator with them, forces missing values with `solve` /
`satisfies` / `candidates` / `regex_example` from this module, and deletes the patient's rows that match a forbidden group
(grow.forbid_groups / Grower.enforce, which evaluate Preds with `satisfies`).

The Pred data model
-------------------
Pred(table, column, op, value, ci, alias, neg) is a frozen (hashable) dataclass; `extract` de-duplicates with dict.fromkeys.
  table   name of a base table of the schema (never the alias), e.g. "diagnostics".
  column  a column of that table. For op "span" it is the END column of the duration; for op "any" it is always "patient_ref".
  op / value:
    eq, ne           value is one scalar: str, int, float or datetime.datetime (dates are always naive datetimes; DATE gives 00:00).
    in, nin          value is a tuple of scalars (IN / NOT IN with a literal list).
    ge, gt, le, lt   value is one scalar (number, string or datetime).
    like, nlike      value is the LIKE pattern as written (% = any run, _ = one character; ESCAPE clauses are never extracted).
    regex, nregex    value is the regexp_like pattern as written; evaluated with Python re.search (unanchored, as in Trino).
    isnull, notnull  value is None.
    span             value is (start_column, unit, op, n) for date_diff(unit, start_column, column) <op> n on one row of one table
                     instance; unit is lower case and singular ("day", "hour", "second"...), op is eq, ge, gt, le or lt.
    any              value is None, only together with neg: the patient must have no row at all in that table (a negated scope
                     with nothing extractable on that table, e.g. NOT IN (SELECT patient_ref FROM exitus)).
  ci      True when the column side was wrapped in lower() / upper(): eq, ne, in, nin, like and nlike compare lower-cased values,
          regex and nregex use re.I. Other ops never get ci.
  alias   which INSTANCE of the table the filter belongs to: "<qualifier>@<hex id() of the sqlglot Scope>". The qualifier is the
          column's table qualifier exactly as written ("d" for d.code, "" for an unqualified column), so every scope and every
          alias is its own instance (self-joins, subqueries over the same table, INTERSECT / UNION branches). An unqualified
          column and a qualified one on the same table in the same scope also end up as two instances.
  neg     "" for a positive filter. Otherwise the id of a forbidden group: the generated patient must have NO row of that table
          that satisfies every Pred of the group. Ids are "n<hex>" (NOT EXISTS / NOT IN subquery: id() of the NOT node),
          "a<hex>" (anti-join: id() of the LEFT JOIN node) and "<id>.<k>" (branch k of an OR inside a negated scope).
          grow.forbid_groups keys the groups by (neg, table): a group that spans several tables is enforced table by table.
  Pred.key() is a printable canonical form (without alias; with ci and neg) that cohort.py uses for the growth seed and for its
  "already tried" memo, and grow.Grower.seeds as a cache key. Since neg ids come from id() of sqlglot nodes, the key() of a negated
  Pred differs between two parses of the same SQL.

Scopes, aliases and instances
-----------------------------
sqlglot's build_scope splits the statement into scopes: the main SELECT, each CTE, each derived table, each subquery (in WHERE, in
JOIN ... ON and in the SELECT list alike) and each branch of UNION / INTERSECT / EXCEPT. `extract` visits every SELECT scope and
reads its WHERE conjuncts and the ON conjuncts of all its joins (inner and outer). Columns are resolved per scope (`_resolve`): a
qualified column must name a base-table source of that scope; an unqualified one must exist in exactly one base table of the scope
and the scope must have no CTE / derived-table sources. Columns of CTEs, derived tables, UNNEST aliases and outer (correlated)
scopes are never resolved, so conditions on them are ignored. All scopes feed one flat list: filters in a CTE, a derived table, a
SELECT-list subquery or any set-operation branch (the right side of EXCEPT included) are positive filters of the same patient.

What becomes a Pred (one conjunct at a time, see _preds_raw)
------------------------------------------------------------
  column <op> constant or constant <op> column   =, <>, <, <=, >, >= (the operator is flipped when the column is on the right)
  column BETWEEN a AND b                          ge a + le b (a > b gives an empty range: Implausible, as in Trino)
  column IN (literals), column NOT IN (literals)  in / nin
  column LIKE p, column NOT LIKE p                like / nlike (sqlglot parses NOT LIKE as Like(negate=True))
  regexp_like(column, p), NOT regexp_like(...)    regex / nregex
  column IS NULL, column IS NOT NULL              isnull / notnull
  Column-side wrappers: lower / upper (-> ci), trim, coalesce(col, ...) (read as col), cast(col AS varchar / text), cast(col AS
  date) / date(col) (-> day ranges), year(col) (-> year ranges), substr(col, 1, n) = literal of length n (-> like 'literal%').
  Constants: string and number literals, DATE / TIMESTAMP literals ('YYYY-MM-DD', 'YYYY-MM-DD HH:MM:SS[.ffffff]'), current_date,
  current_timestamp / now(), date_add(unit, n, x), x +/- INTERVAL 'n' unit, for units minute, hour, day, week, month and year.
  Ages: date_diff('year', birth_date, ref) <op> n and year(ref) - year(birth_date) <op> n become bounds on birth_date; ref may be a
  constant or another date column (age at an event, approximated with DATA_YEARS).
  Durations: date_diff(unit, start, end) <op> n over two temporal columns with the same table and the same qualifier -> span.
Ignored (no Pred; the query still runs unchanged): column-to-column comparisons, functions that cannot be inverted (length, month,
date_trunc, arithmetic...), the date()/year()/substr() wrappers under IN / LIKE / regexp_like / IS NULL, IN (subquery) itself (the
subquery is a scope of its own), NOT of anything except IS NULL / IN (literals) / LIKE / regexp_like, LIKE ... ESCAPE, timestamp
literals in any other format or with a time zone, and conditions on columns that do not resolve.

ORs
---
An OR conjunct (parenthesised or not) is never flattened into AND. In a positive scope each top-level OR becomes one entry of
`alts`: a tuple of branches, each branch a tuple of the Preds of that branch's conjuncts. grow gives patient i branch i % len of
every OR. Branches with nothing extractable are left out (a patient needs to satisfy only one branch). ORs nested inside a branch
are ignored.

Negations -> forbidden groups
-----------------------------
  NOT EXISTS (subquery) and x NOT IN (subquery): `_negation` gives the subquery's own SELECT scope a group id; its WHERE / ON Preds
    carry neg = that id.
  LEFT JOIN b ON ... WHERE b.col IS NULL (anti-join): every ON conjunct of that join (including conditions on the preserved side)
    carries neg = the join's id; the defining b.col IS NULL is dropped.
  An OR inside a negated scope is split: branch k becomes its own group "<id>.<k>" (NOT (x OR y) = NOT x AND NOT y), without the
    other conjuncts of the scope.
  A negated scope (or anti-joined table) with no Pred on one of its base tables adds Pred(table, "patient_ref", "any", neg=id).
  Only a NOT directly around EXISTS / IN and only the subquery's own SELECT are recognised. NOT (EXISTS ...) with parentheses, a
  derived table / CTE / UNION / nested subquery inside the negated subquery, and an anti-join on a CTE or derived table leave the
  inner filters positive (README.md documents the CTE case).
  Column-to-column conditions (the correlation, e.g. d2.diag_date < d.diag_date) are dropped from a group as everywhere else, so a
  group forbids at least what the query forbids and often more.

Order of the work in extract
----------------------------
  1. Per scope: anti-join detection, collection of conjuncts (WHERE first, then every JOIN ... ON), Pred extraction. An Implausible
     raised by a positive conjunct propagates at once; in a negated conjunct it is swallowed (forbidding the impossible is free).
  2. "any" Preds for negated scopes / anti-joined tables without filters.
  3. De-duplication (dict.fromkeys keeps the first-seen order).
  4. check_plausible(preds): spans, future dates, YEAR_RANGE, MAX_FLOAT, the birth-date window (MAX_AGE), then _check_measures
     (LAB_LIMITS / RC_LIMITS and the sign rule), _check_sex_age (DX_RULES), _check_contradictions (per instance, and positive
     against negated).
  5. Every OR branch is checked together with the common Preds; impossible branches are dropped. When no branch with Preds
     survives and at least one branch was impossible, the whole query is Implausible, even if a branch with nothing
     extractable (e.g. "... OR length(x) = 5") was possible.

Exceptions
----------
  NotConst     internal: "not a constant this module can evaluate". Caught inside this module (the condition is ignored). Also
               raised by parse_dt / _to_dt, which grow.py calls directly; satisfies turns it into False.
  Implausible  the filters describe data that cannot exist (age above MAX_AGE, dates outside YEAR_RANGE or after `now`, absurd
               magnitudes, impossible sex / age for an ICD-10 prefix, impossible lab / vital values, negative durations,
               contradictions). Raised by extract / check_plausible and caught by cohort.Augmenter._augment, which then runs the
               query unchanged and generates nothing.
  Anything else that escapes (OverflowError from math.floor on an infinite age literal, RecursionError on OR / AND chains of about
  a thousand terms, KeyError raised later in grow for span units it does not know) is caught by cohort.Augmenter.augment's
  catch-all: the query still runs unchanged and the note is "error".

Solving (used by grow.py)
-------------------------
  satisfies(pred, value, ctype) evaluates one Pred on one Python value; candidates(...) proposes values for one column, best first;
  solve(...) returns the first candidate that satisfies every Pred of the column; regex_example builds a string for a simple regex.
"""
import datetime as dt
import dataclasses
import math
import re
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

# Trino data_type names (as information_schema.columns reports them) treated as numbers: a string literal compared with such a
# column is converted to int / float (_compare, the IN branch of _preds_raw), and the notnull fallback in candidates uses 1.
NUMERIC = {"integer", "bigint", "double", "real"}
# Not used in this module: cohort.py refuses to grow when any Pred other than op "any" is on one of these columns (a query by patient
# or episode id asks for specific people, not for a cohort). That test also matches IS [NOT] NULL on these columns, e.g.
# "l.episode_ref IS NOT NULL" or the "x.patient_ref IS NULL OR ..." of an outer join inside an OR.
IDENTITY_COLUMNS = {"patient_ref", "episode_ref"}


@dataclass(frozen=True)
class Pred:
    """One extracted filter: `table.column <op> value`, bound to one table instance (alias) and optionally to a forbidden group (neg).

    Field by field (see the module docstring for the full value model):
      table   base table name; column  a column of it ("patient_ref" for op "any", the end column for op "span");
      op      eq ne in nin ge gt le lt like nlike regex nregex isnull notnull span any;
      value   scalar, tuple (in / nin), (start_column, unit, op, n) for span, None for isnull / notnull / any;
      ci      lower()/upper() on the column side; alias  "<qualifier>@<scope id>"; neg  "" or the id of a forbidden group.
    frozen=True makes Preds hashable, so they can be de-duplicated with dict.fromkeys and used in sets.
    """
    table: str
    column: str
    op: str          # eq ne in nin ge gt le lt like nlike regex nregex isnull notnull span any (see the module docstring)
    value: object = None
    ci: bool = False  # the column was wrapped in lower()/upper(): string comparisons ignore case
    alias: str = ""   # which instance of the table (alias + scope) the filter belongs to: a self-join has two instances
    neg: str = ""     # non-empty: the filter belongs to a negated group (NOT EXISTS / NOT IN / anti-join): the patient must have NO row satisfying all of them

    def key(self):
        """Printable canonical form "table.column op repr(value)[ ci][ !neg]" (lists shown as tuples; alias left out).

        Used by cohort.py (sorted keys -> growth seed and the memo of filters that never reached MIN_RESULTS) and by
        grow.Grower.seeds (cache key). The neg id is part of the key and comes from id() of a sqlglot node, so it is not stable
        across parses of the same SQL.
        """
        return "%s.%s %s %r%s%s" % (self.table, self.column, self.op, self.value if not isinstance(self.value, (list, tuple)) else tuple(self.value),
                                    " ci" if self.ci else "", " !" + self.neg if self.neg else "")


class NotConst(Exception):
    """Internal signal: an expression is not a constant this module can evaluate (or a date string has an unknown format).

    Raised by const, _shift (unknown unit), parse_dt and _to_dt. _preds_raw and _age_target catch it and ignore the condition;
    satisfies catches it and returns False. It never reaches cohort.py from extract.
    """
    pass


class Implausible(Exception):
    """The filters ask for something that cannot exist (a 30000-year-old patient, year 9999999...): nothing must be generated.

    Raised by extract (through _compare, _shift, check_plausible and the OR handling) and caught by cohort.Augmenter._augment, which
    logs it and runs the user's query unchanged without generating patients. The message is shown in the Result note.
    """


MAX_AGE = 120  # oldest age accepted, in years: birth dates more than MAX_AGE years before `now` are rejected (check_plausible)
YEAR_RANGE = (1880, 2100)  # any datetime value outside these years (inclusive) is rejected, whatever the operator (upper bounds too)
MAX_FLOAT = 1e7  # lab / vital / quantity values above this are not clinical data


# ------------------------------------------------------------------ constants
def _add_months(d, months):
    """`d` moved by `months` calendar months (negative = back), keeping the time of day.

    The day is clamped to the length of the target month (Jan 31 + 1 month = Feb 28 or 29), with the Gregorian leap-year rule.
    Years are moved by passing 12 * n months. d.replace raises ValueError when the year leaves 1..9999; _shift turns that into
    Implausible.
    """
    m = d.month - 1 + months  # zero-based month count from January of d.year (may be negative or above 11)
    y = d.year + m // 12  # floor division also handles negative counts: -1 -> previous year
    m = m % 12 + 1  # back to 1..12
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return d.replace(year=y, month=m, day=day)


def _shift(base, n, unit):
    """`base` (a datetime) shifted by `n` units of `unit` (an SQL unit name: 'day', 'DAY', 'days', 'MONTH'...).

    Supported units: minute, hour, day, week (timedelta) and month, year (calendar months via _add_months). A trailing "s" is
    stripped, so plurals work. Results outside the datetime range raise Implausible (e.g. date_add('year', 99999999, current_date)
    or an age of 30000 years); any other unit (second, millisecond, quarter...) raises NotConst, so the condition is ignored.
    """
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
    except (OverflowError, ValueError):  # timedelta overflow or a year outside 1..9999
        raise Implausible("date out of range (%s %s from %s)" % (n, unit, base.date()))
    raise NotConst(unit)  # a unit this module does not shift by


def parse_dt(text):
    """Naive datetime for a date / timestamp string, or NotConst.

    Accepted (after stripping spaces): 'YYYY-MM-DD HH:MM:SS.ffffff', 'YYYY-MM-DD HH:MM:SS' and 'YYYY-MM-DD'. Strings without
    seconds ('2024-01-01 00:00'), with a 'T' separator or with a time zone ('... UTC') raise NotConst, so a literal in those
    formats makes the condition ignored. No time-zone handling: values are compared as wall-clock times.
    """
    text = text.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise NotConst(text)


def const(node, now):
    """Python value of a constant expression, or NotConst.

    `node` is any sqlglot expression; `now` is the naive datetime of the request (cohort.Augmenter passes datetime.now() of the
    server, without time zone, so current_date is the server's date, not necessarily the Trino session's).
    Handled node types and their values:
      Paren                  the inner value.
      Literal                string literal -> its text; number -> float when the text has '.', 'e' or 'E', else int.
      Neg                    minus a number (-30); anything else -> NotConst.
      Cast / TryCast         DATE / TIMESTAMP / TIMESTAMPTZ / DATETIME of a string -> datetime (DATE truncated to 00:00);
                             any other cast returns the inner value unchanged (CAST('5' AS integer) stays the string '5').
      CurrentDate            `now` at 00:00.
      CurrentTimestamp       `now` (sqlglot also parses now() as CurrentTimestamp); localtimestamp is not handled.
      DateAdd                date_add(unit, n, base): base must be a datetime, n an int literal; shifted with _shift.
      Sub / Add              datetime +/- INTERVAL 'n' unit; n goes through int() (INTERVAL '1.5' DAY raises ValueError, which
                             the callers catch). Other arithmetic falls through to NotConst.
    Implausible propagates from _shift when the shifted date leaves the calendar.
    """
    if isinstance(node, exp.Paren):
        return const(node.this, now)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.name
        txt = node.name
        return float(txt) if any(c in txt for c in ".eE") else int(txt)  # 1e400 becomes float('inf'), not an error
    if isinstance(node, exp.Neg):
        v = const(node.this, now)
        if isinstance(v, (int, float)):
            return -v
        raise NotConst("neg")
    if isinstance(node, exp.Cast):  # also TryCast, a subclass; DATE '...' and TIMESTAMP '...' literals parse as Cast too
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
    if isinstance(node, exp.DateAdd):  # Trino date_add('day', -30, current_date): this = base, expression = n, unit = Var
        base, n = const(node.this, now), const(node.expression, now)
        unit = node.args.get("unit")
        if not isinstance(base, dt.datetime) or not isinstance(n, int) or unit is None:
            raise NotConst("dateadd")
        return _shift(base, n, unit.name)
    if isinstance(node, (exp.Sub, exp.Add)):  # current_date - INTERVAL '30' DAY (sqlglot keeps the amount as a string literal)
        left, right = const(node.this, now), node.expression
        if isinstance(right, exp.Interval) and isinstance(left, dt.datetime):
            n = const(right.this, now)
            n = int(n)
            return _shift(left, -n if isinstance(node, exp.Sub) else n, right.args["unit"].name)
    raise NotConst(type(node).__name__)


# ------------------------------------------------------------------ column resolution
def _resolve(col, scope, columns):
    """(base_table, column) for an exp.Column inside `scope` (a sqlglot Scope), or None.

    `columns` is {table: [column names]} from information_schema. Qualified column (d.code): the qualifier must be a source of
    this very scope that is a base table (exp.Table) of the schema having that column; a qualifier naming a CTE, a derived table,
    an UNNEST alias or an outer scope (correlated reference) gives None. For a column written db.table.col only the table part is
    looked at. Unqualified column: exactly one base table of the scope must have it AND the scope must have no non-table source
    (CTE, derived table...), since the column could belong to that source; otherwise None. Only the table NAME is returned,
    never the alias: two instances of a table are told apart by Pred.alias, not here.
    """
    if col.table:
        src = scope.sources.get(col.table)  # keyed by alias (or by table name when there is no alias)
        if isinstance(src, exp.Table) and src.name in columns and col.name in columns[src.name]:
            return src.name, col.name
        return None
    bases = [s for s in scope.sources.values() if isinstance(s, exp.Table) and s.name in columns]
    others = [s for s in scope.sources.values() if not isinstance(s, exp.Table)]  # Scope objects: CTEs, derived tables...
    hits = [s.name for s in bases if col.name in columns[s.name]]
    return (hits[0], col.name) if len(hits) == 1 and not others else None


def _unwrap(node):
    """(column_node, kind, n) for a possibly wrapped column, or None when `node` is not a supported column expression.

    kind is "id" (the column itself, possibly under transparent wrappers), "date" (day precision), "year" or "substr" (n is the
    substring length; n is None for the other kinds). There is no "month" kind: month(col) is not supported and gives None.
    Transparent wrappers (kind of the inner expression kept): Paren, lower, upper, trim, coalesce (only its FIRST argument is
    followed; the fallback values are ignored, so coalesce(x, 0) > 5 is read as x > 5), cast to varchar / text.
    cast(col AS date) / try_cast(col AS date) and date(col) give "date"; year(col) gives "year"; substr(col, 1, n) with literal
    start 1 and literal length n gives "substr" (Trino substr is 1-based, so start 1 means a prefix). date / year / substr only
    apply directly over an "id" expression (year(date(x)) gives None). Any other cast or function gives None.
    """
    if isinstance(node, exp.Column):
        return node, "id", None
    if isinstance(node, exp.Paren):
        return _unwrap(node.this)
    if isinstance(node, (exp.Lower, exp.Upper, exp.Trim)):  # case handling is detected separately by _has_case
        return _unwrap(node.this)
    if isinstance(node, exp.Coalesce):  # node.this is the first argument; node.expressions (the fallbacks) are not looked at
        return _unwrap(node.this)
    if isinstance(node, exp.Cast):  # includes TryCast
        to = node.args["to"].this
        if to == exp.DataType.Type.DATE:
            c = _unwrap(node.this)
            return (c[0], "date", None) if c and c[1] == "id" else None
        if to in (exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT):
            return _unwrap(node.this)
        return None  # cast to integer / double / timestamp...: the comparison is not translated
    if isinstance(node, exp.Date):  # Trino date(x)
        c = _unwrap(node.this)
        return (c[0], "date", None) if c and c[1] == "id" else None
    if isinstance(node, exp.Year):
        c = _unwrap(node.this)
        return (c[0], "year", None) if c and c[1] == "id" else None
    if isinstance(node, exp.Substring):  # substr(x, s, n) and substring(x FROM s FOR n)
        c = _unwrap(node.this)
        try:
            start = int(node.args["start"].name)  # .name of a numeric Literal is its text; a missing length is None -> error
            length = int(node.args["length"].name)
        except Exception:
            return None
        return (c[0], "substr", length) if c and c[1] == "id" and start == 1 else None
    return None


# ------------------------------------------------------------------ predicate construction
def _day(d):
    """`d` truncated to 00:00:00 of its day (datetime in, datetime out)."""
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def _compare(table, column, ctype, kind, n, op, val):
    """Preds for `wrapped(column) op val`.

    `ctype` is the Trino type of the column ("varchar", "integer", "date", "timestamp(3)"...), `kind` / `n` come from _unwrap,
    `op` is eq / ne / ge / gt / le / lt (already flipped when the column was on the right) and `val` the Python constant.
      kind "id"      one Pred(op, val). A string compared with a date / timestamp column is parsed with parse_dt (unknown
                     formats -> no Pred); a string compared with a numeric column becomes int / float (not a number -> no Pred).
                     Datetime values on a varchar column (date(cr.creation_date) style) stay datetimes; satisfies handles them.
      kind "date"    date(col) op d, translated to bounds on the raw column with d0 = d at 00:00 and d1 = d0 + 1 day:
                     =  -> ge d0 and lt d1;  >= -> ge d0;  > -> ge d1;  <= -> lt d1;  < -> lt d0;  <> -> nothing.
      kind "year"    year(col) op y (y an int) with y0 = Jan 1 of y and y1 = Jan 1 of y + 1, same table as for "date";
                     a year outside YEAR_RANGE raises Implausible for every operator (also <, <= and <>).
      kind "substr"  substr(col, 1, n) = 'literal' with len(literal) == n -> like 'literal%' (other ops / lengths -> nothing).
                     The literal is used as a LIKE pattern as it is, so a '%' or '_' inside it acts as a wildcard.
    Returns a list (possibly empty) of Preds without alias / ci / neg (set later by _preds_of and extract).
    """
    temporal = ctype in ("date",) or ctype.startswith("timestamp")  # "timestamp(3)", "timestamp(3) with time zone"...
    if kind == "id":
        if isinstance(val, str) and temporal:
            try:
                val = parse_dt(val)
            except NotConst:
                return []
        if isinstance(val, str) and ctype in NUMERIC:
            try:
                val = float(val) if "." in val else int(val)  # "1e3" is neither: no Pred
            except ValueError:
                return []
        return [Pred(table, column, op, val)]
    if kind == "date":
        if not isinstance(val, dt.datetime):
            return []
        d0, d1 = _day(val), _day(val) + dt.timedelta(days=1)  # [d0, d1) is the whole day
        return {"eq": [Pred(table, column, "ge", d0), Pred(table, column, "lt", d1)], "ge": [Pred(table, column, "ge", d0)],
                "gt": [Pred(table, column, "ge", d1)], "le": [Pred(table, column, "lt", d1)], "lt": [Pred(table, column, "lt", d0)]}.get(op, [])
    if kind == "year":
        if not isinstance(val, int):
            return []
        if not YEAR_RANGE[0] <= val <= YEAR_RANGE[1]:
            raise Implausible("year %s is out of range" % val)
        y0, y1 = dt.datetime(val, 1, 1), dt.datetime(val + 1, 1, 1)  # [y0, y1) is the whole calendar year
        return {"eq": [Pred(table, column, "ge", y0), Pred(table, column, "lt", y1)], "ge": [Pred(table, column, "ge", y0)],
                "gt": [Pred(table, column, "ge", y1)], "le": [Pred(table, column, "lt", y1)], "lt": [Pred(table, column, "lt", y0)]}.get(op, [])
    if kind == "substr":
        return [Pred(table, column, "like", val + "%")] if op == "eq" and isinstance(val, str) and len(val) == n else []
    return []


# sqlglot comparison node -> Pred op code. Not / Like / In / Between / Is are handled by their own branches in _preds_raw.
_OPS = {exp.EQ: "eq", exp.NEQ: "ne", exp.GT: "gt", exp.GTE: "ge", exp.LT: "lt", exp.LTE: "le"}
# Operator seen from the other side: `5 < x` is `x > 5`. eq / ne are symmetric.
_FLIP = {"gt": "lt", "ge": "le", "lt": "gt", "le": "ge", "eq": "eq", "ne": "ne"}


def _conjuncts(node):
    """Yields the AND-ed terms of a condition: And chains (also parenthesised ones) are flattened, everything else is one term.

    `node` is a sqlglot condition or None (no WHERE / ON). An OR, a NOT or any other node is yielded whole. The recursion follows
    the left-deep And tree, so its depth is the number of terms: chains of about a thousand ANDs hit Python's recursion limit
    (RecursionError, not caught in this module).
    """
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
    """True when the column side of a comparison is wrapped in lower() / upper(), looking through the transparent wrappers.

    Walks down Paren, lower, upper, trim, coalesce and cast (through `.this`) and stops at the first other node, so a lower()
    under substr(), date() or year() is not seen (substr(lower(code), 1, 3) = 'i50' gives a case-sensitive Pred).
    """
    while isinstance(node, (exp.Paren, exp.Lower, exp.Upper, exp.Trim, exp.Coalesce, exp.Cast)):
        if isinstance(node, (exp.Lower, exp.Upper)):
            return True
        node = node.this
    return False


def _age_target(expr, scope, columns, now):
    """(table, column, reference datetime, at_event) when `expr` is an age in years: date_diff('year', col, ref) or year(ref) - year(col).
    The reference may be another date column (age at diagnosis / admission): then it is approximated by today and at_event is True.

    `expr` is one side of a comparison (sqlglot node). Recognised shapes:
      date_diff('year', <column>, <ref>)       sqlglot DateDiff: .expression is the start (the birth date), .this the end (ref);
                                               any unit whose name starts with YEAR.
      year(<ref>) - year(<column>)             Sub(Year, Year). This is the calendar-year difference, which can be one more
                                               than the age in whole years; it is translated exactly like date_diff.
    <ref> is a constant (current_date, DATE '2020-01-01'... -> (value, False)) or a column that resolves to a base column other
    than birth_date (-> (now, True)); an unresolvable column (a CTE column, for instance) makes the whole expression unsupported.
    The result is returned only when <column> resolves to a birth_date column and the reference is a datetime; otherwise None.
    """
    def ref_of(node):
        """(reference datetime, at_event) for the end side of the age expression, or None when it cannot be used."""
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
    data window (at most DATA_YEARS before today), so "older than n at the event" is guaranteed by being older than n + DATA_YEARS today.

    With n floored to an int, up = DATA_YEARS for an age at an event (else 0) and born(k) = ref minus k calendar years:
      age >  n  -> birth <= born(n + 1 + up)
      age >= n  -> birth <= born(n + up)
      age <  n  -> birth >  born(n)
      age <= n  -> birth >  born(n + 1)
      age =  n  -> born(n + 1 + up) < birth <= born(n)
      age <> n, non-numeric n -> no Pred.
    For an age at an event these are sufficient conditions only under the stated assumption: when the query pins the event date
    further back than DATA_YEARS (diag_date in 2010, say), the bounds no longer guarantee the age at the event, and for an upper
    bound the birth may fall after the event. With the year(ref) - year(col) form, the lt / le / eq bounds admit births in the
    part of the boundary year after ref's day and month, where the calendar-year difference is one more than the age.
    born() raises Implausible when the shift leaves the calendar; math.floor raises OverflowError for an infinite n (1e400).
    """
    if isinstance(n, bool) or not isinstance(n, (int, float)):
        return []
    n = math.floor(n)
    up = DATA_YEARS if at_event else 0
    born = lambda k: _shift(ref, -k, "year")
    return {"gt": lambda: [Pred(table, column, "le", born(n + 1 + up))], "ge": lambda: [Pred(table, column, "le", born(n + up))],
            "lt": lambda: [Pred(table, column, "gt", born(n))], "le": lambda: [Pred(table, column, "gt", born(n + 1))],
            "eq": lambda: [Pred(table, column, "gt", born(n + 1 + up)), Pred(table, column, "le", born(n))]}.get(op, lambda: [])()


def _span_target(expr, scope, columns, ctypes):
    """(table, end_column, start_column, unit) for date_diff('unit', start_col, end_col) over two temporal columns of one table instance.

    `expr` is one side of a comparison. Both arguments must be plain exp.Column nodes that resolve to the same base table and
    carry the same qualifier as written (two unqualified columns qualify; a.end_date vs b.start_date of a self-join does not), and
    both must be date / timestamp columns. The unit is returned lower case with a trailing "s" stripped; it is not validated:
    "second", "millisecond" or "quarter" are returned as they are (check_plausible treats unknown units as days, and grow.py has
    no conversion for them). The argument order decides which column is the "end": date_diff('day', end_date, start_date) > 0
    becomes a positive span on start_date. Columns of two different tables (lab within N hours of admission) are not spans.
    """
    if not (isinstance(expr, exp.DateDiff) and expr.args.get("unit") is not None
            and isinstance(expr.this, exp.Column) and isinstance(expr.expression, exp.Column)):
        return None
    end, start = _resolve(expr.this, scope, columns), _resolve(expr.expression, scope, columns)  # sqlglot: this = end, expression = start
    if not end or not start or end[0] != start[0] or expr.this.table != expr.expression.table:
        return None
    ct = ctypes[end[0]]
    if not all(c == "date" or c.startswith("timestamp") for c in (ct[end[1]], ct[start[1]])):
        return None
    return end[0], end[1], start[1], expr.args["unit"].name.lower().rstrip("s")


def _preds_of(node, scope, columns, ctypes, now):
    """Preds of one conjunct `node` (a sqlglot condition) in `scope`, with ci and alias filled in (neg is set by extract).

    Calls _preds_raw, then:
      ci     when the column side was under lower() / upper() (state["ci"]), the string ops (eq ne in nin like nlike regex nregex)
             get ci=True; range ops keep ci=False.
      alias  for each Pred, the first exp.Column of the conjunct (in find_all order) that resolves to (p.table, p.column) gives
             "<qualifier as written>@<hex id(scope)>". The qualifier is col.table (the alias, the table name, or "" when the
             column is unqualified), not the source the column resolved to: "d.code ... AND diag_date ..." on one table instance
             yields two different aliases, i.e. two instances for grow.Keyer and for the per-instance checks. A Pred with no
             such column keeps alias "".
    Implausible propagates from _preds_raw.
    """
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
                alias = "%s@%x" % (col.table, id(scope))  # id(scope): unique while the scope tree is alive (all of extract)
                break
        tagged.append(dataclasses.replace(p, alias=alias))
    return tagged


def _preds_raw(node, scope, columns, ctypes, now, state):
    """Preds (without alias / neg) for one conjunct, by sqlglot node type; [] for anything unsupported.

    Branches, in order:
      EQ / NEQ / GT / GTE / LT / LTE  1) a span on either side (date_diff over two columns of one instance; not for <>),
                                      2) an age on either side (_age_target -> _age_preds on birth_date),
                                      3) column (possibly wrapped) on the left and a constant on the right, else the reverse with
                                         the operator flipped -> _compare. Both sides columns -> const raises NotConst -> [].
      Between                         age BETWEEN a AND b -> age ge a + age le b; column BETWEEN -> _compare ge low + le high.
                                      date_diff(...) BETWEEN is neither an age (unless unit year) nor a span: [].
      In                              literal list over an "id" column -> in (strings converted for numeric columns). IN
                                      (subquery) has no .expressions -> [] (the subquery is a scope visited by extract).
      Like / ILike                    like, or nlike when negate=True (sqlglot's NOT LIKE). ILIKE (not Trino) is case-sensitive here.
      RegexpLike                      regex.
      Is NULL                         isnull.
      Not                             NOT (x IS NULL) -> notnull, NOT x IN (list) -> nin (values not converted for numeric
                                      columns), NOT x LIKE -> nlike, NOT regexp_like -> nregex; one Paren level is looked
                                      through. NOT of anything else (BETWEEN, =, AND, OR, EXISTS...) -> [].
    Only "id" kinds are accepted for IN / LIKE / regexp_like / IS NULL; date()/year()/substr() there give [].
    `state` is a dict shared with _preds_of: target() records in state["ci"] whether the column side has lower() / upper().
    NotConst, KeyError, ValueError and AttributeError are swallowed ([]): non-constant operand, unknown type, bad number.
    Implausible is NOT swallowed (year out of range, date shift overflow); neither are TypeError / OverflowError.
    """
    def target(expr):
        """(table, column, kind, n) for the column side `expr`, or None; also records lower()/upper() in state["ci"]."""
        u = _unwrap(expr)
        if not u:
            return None
        r = _resolve(u[0], scope, columns)
        if r:
            state["ci"] = _has_case(expr)  # last resolved target wins (only one column side per conjunct in practice)
        return (r[0], r[1], u[1], u[2]) if r else None

    try:
        if isinstance(node, tuple(_OPS)):
            op = _OPS[type(node)]
            sp = _span_target(node.left, scope, columns, ctypes)
            if sp and op != "ne":
                n = const(node.right, now)
                # span value = (start column, unit, op, n); booleans are ints in Python and are excluded explicitly
                return [Pred(sp[0], sp[1], "span", (sp[2], sp[3], op, n))] if isinstance(n, (int, float)) and not isinstance(n, bool) else []
            sp = _span_target(node.right, scope, columns, ctypes)
            if sp and op != "ne":  # N op date_diff(...): flip the operator so the span reads date_diff(...) op N
                n = const(node.left, now)
                return [Pred(sp[0], sp[1], "span", (sp[2], sp[3], _FLIP[op], n))] if isinstance(n, (int, float)) and not isinstance(n, bool) else []
            a = _age_target(node.left, scope, columns, now)
            if a:
                return _age_preds(*a, op, const(node.right, now))
            a = _age_target(node.right, scope, columns, now)
            if a:
                return _age_preds(*a, _FLIP[op], const(node.left, now))
            t, v, flipped = target(node.left), None, False  # `flipped` is assigned but not read afterwards
            if t:
                v = const(node.right, now)  # NotConst here (column = column) ends the branch with []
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
            lo, hi = const(node.args["low"], now), const(node.args["high"], now)  # bounds must both be constants
            ct = ctypes[t[0]][t[1]]
            return _compare(t[0], t[1], ct, t[2], t[3], "ge", lo) + _compare(t[0], t[1], ct, t[2], t[3], "le", hi)
        if isinstance(node, exp.In):
            t = target(node.this)
            if not t or t[2] != "id" or not node.expressions:  # no .expressions: IN (subquery) or IN UNNEST(...)
                return []
            ct = ctypes[t[0]][t[1]]
            vals = [const(e, now) for e in node.expressions]
            if ct in NUMERIC:  # '1' -> 1, '1.5' -> 1.5; a non-number raises ValueError -> []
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
            inner = node.this.this if isinstance(node.this, exp.Paren) else node.this  # NOT (x ...) and NOT x ...
            if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):  # sqlglot: x IS NOT NULL = Not(Is(x, Null))
                t = target(inner.this)
                return [Pred(t[0], t[1], "notnull")] if t and t[2] == "id" else []
            if isinstance(inner, exp.In):  # x NOT IN (literals); NOT IN (subquery) is handled by _negation in extract
                t = target(inner.this)
                if t and t[2] == "id" and inner.expressions:
                    return [Pred(t[0], t[1], "nin", tuple(const(e, now) for e in inner.expressions))]
            if isinstance(inner, (exp.Like, exp.ILike)):  # NOT x LIKE p (the operator form NOT LIKE is Like(negate=True) above)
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
    """Id of the NOT that wraps this subquery (NOT EXISTS (...) / x NOT IN (...)), else ''.

    `sel` is the exp.Select of one scope. Walks up through Subquery / Paren wrappers; if the first other ancestor is an Exists or
    an In whose PARENT is a Not, the group id is "n" + hex id() of that Not node. Consequences of looking only at the direct
    parent chain of this SELECT:
      - NOT (EXISTS (...)) / NOT (x IN (subquery)): the Paren sits between the Not and the Exists / In -> '' (treated as positive);
      - NOT NOT EXISTS (...): the inner Not is found -> the scope is negated although the two NOTs cancel;
      - a derived table, CTE, UNION branch or nested IN subquery inside the negated subquery: its SELECT has another parent ->
        '' (positive); a negated scope whose source is a CTE / derived table therefore has no base table and gets no "any" Pred;
      - the position of the NOT EXISTS (under an OR, in a CASE of the SELECT list) is not considered: it is always a forbidden
        group of the patient.
    The id is a memory address: unique for the life of the tree, different between two parses of the same SQL.
    """
    node = sel.parent
    while isinstance(node, (exp.Subquery, exp.Paren)):
        node = node.parent
    if isinstance(node, (exp.Exists, exp.In)) and isinstance(node.parent, exp.Not):
        return "n%x" % id(node.parent)
    return ""


def _or_branches(node):
    """Yields the branches of an OR chain (one Paren level around each OR is looked through); a non-OR node is one branch.

    The recursion depth equals the number of branches (sqlglot builds left-deep Or trees): chains of about a thousand ORs raise
    RecursionError, which extract does not catch.
    """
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

    Parameters: `tree` is the sqlglot expression of the whole statement (cohort.py passes sqlglot.parse_one(sql, read="trino")),
    `now` the naive datetime used for current_date / current_timestamp and for the "no patients from the future" rule.
    Returns:
      preds   de-duplicated list of Pred, positive and negated (neg != ""), in first-seen order (scopes in build_scope traversal
              order, inside a scope WHERE conjuncts before JOIN ... ON conjuncts);
      tables  set of base-table names used as a source in any scope (used by cohort.py only in the memo / seed key);
      alts    list (de-duplicated) of ORs, each a tuple of branches, each branch a tuple of Preds; only positive ORs.
    Every SELECT scope is visited, whatever its role (main query, CTE, derived table, WHERE / ON / SELECT-list subquery, any
    set-operation branch, EXCEPT included); see the module docstring for what that implies. HAVING / QUALIFY are not read here
    (cohort.py refuses those queries before calling extract); aggregate FILTER (WHERE ...) clauses are not read either.
    Raises Implausible (see check_plausible and the OR rule at the end); other exceptions may escape (module docstring).
    """
    root = build_scope(tree)
    preds, tables, alts = [], set(), []
    if root is None:  # not a query sqlglot can scope (e.g. a bare expression)
        return preds, tables, alts
    for scope in root.traverse():  # children before parents; CTEs, derived tables, subqueries and union branches included
        for s in scope.sources.values():
            if isinstance(s, exp.Table) and s.name in columns:
                tables.add(s.name)
        sel = scope.expression
        if not isinstance(sel, exp.Select):  # a UNION / INTERSECT / EXCEPT node itself: its branches are scopes of their own
            continue
        neg_scope = _negation(sel)  # "" or the forbidden-group id of a NOT EXISTS / NOT IN subquery
        where = list(_conjuncts(sel.args["where"].this)) if sel.args.get("where") else []
        # LEFT JOIN b ON <filters on b> ... WHERE b.col IS NULL is an anti-join: the ON filters on b are what the patient must NOT have
        # Detection: a LEFT JOIN of a table node (base table or CTE reference) whose alias appears in a top-level WHERE conjunct
        # "<alias>.<any column> IS NULL". An IS NULL inside an OR does not count (that LEFT JOIN stays an ordinary join).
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
        # Every ON conjunct is collected, for inner and outer joins alike: the ON of an ordinary LEFT / RIGHT JOIN is read as if it
        # were WHERE (also its conditions on the preserved side). The ON of an anti-join goes, whole, to the anti-join's group,
        # including conditions on other tables of the join.
        for j in sel.args.get("joins") or []:
            if j.args.get("on") is not None:
                alias = j.this.alias_or_name if isinstance(j.this, exp.Table) else None
                items += [(c, anti.get(alias, neg_scope)) for c in _conjuncts(j.args["on"])]
        produced = {}  # neg group id -> tables that received at least one Pred of that group
        for c, neg in items:
            inner = c.this if isinstance(c, exp.Paren) else c
            if isinstance(inner, exp.Or) and neg:
                # Each branch becomes its own group "<neg>.<k>", made of the branch's Preds only (the scope's other conjuncts are
                # not repeated in it); a branch that is impossible is skipped (forbidding it is free).
                for k, b in enumerate(_or_branches(inner)):  # NOT (x OR y) = NOT x AND NOT y: each branch is forbidden on its own
                    try:
                        bp = [p for cc in _conjuncts(b) for p in _preds_of(cc, scope, columns, ctypes, now)]
                    except Implausible:
                        continue
                    for p in bp:
                        preds.append(dataclasses.replace(p, neg="%s.%d" % (neg, k)))
                        produced.setdefault(neg, set()).add(p.table)  # counted under the scope's id, so no "any" for this table
            elif isinstance(inner, exp.Or):
                raw = []  # one entry per branch: its Preds, [] (nothing extractable) or None (impossible)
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
        # Groups considered: every neg id seen in items, the scope's own id and every anti-join id. For the scope's own id, every
        # base table of the scope qualifies (so a joined episodes / demographics without filters gets "any" too, which grow cannot
        # remove). For an anti-join id the test is "name in anti", i.e. ANY anti-joined table of the scope, not only this join's:
        # with two anti-joins, each group also receives an "any" Pred for the other anti-joined table.
        for neg in {n for _, n in items if n} | ({neg_scope} if neg_scope else set()) | set(anti.values()):
            bases = [s.name for name, s in scope.sources.items() if isinstance(s, exp.Table) and s.name in columns
                     and (neg in anti.values() and name in anti or neg == neg_scope)]
            for t in bases:
                if t not in produced.get(neg, set()):
                    preds.append(Pred(t, "patient_ref", "any", neg=neg))
    preds = list(dict.fromkeys(preds))  # Pred is hashable: identical filters (same alias and group) are kept once, in order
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
            if bp:  # a possible branch with nothing extractable is not kept (and does not stop the "every alternative" rule)
                branches.append(tuple(dict.fromkeys(bp)))
        if branches:
            kept.append(tuple(branches))
        elif dropped:  # also raised when the only surviving branches had no extractable filter (e.g. "... OR length(x) = 5")
            raise Implausible("every alternative of an OR asks for impossible values")
    return preds, tables, list(dict.fromkeys(kept))


def check_plausible(preds, ctypes, now):
    """Raises Implausible when the filters cannot describe real clinical data: dates outside YEAR_RANGE, an age above MAX_AGE (or a
    birth date in the future), absurd magnitudes in lab / vital values.

    `preds` is a list of Pred (extract passes all of them, then common + one OR branch at a time), `ctypes` {table: {col: type}},
    `now` the request datetime. Negated Preds are only used by the final contradiction check. Checks, in order (positive Preds):
      span      |n| converted to days with minute 1/1440, hour 1/24, day 1, week 7, month 30, year 365 and ANY OTHER unit as 1
                day (so date_diff('second', ...) > 7200 counts as 7200 days); more than 3650 days (10 years) -> Implausible;
                lt with n <= 0, le / eq with n < 0 -> negative duration -> Implausible.
      future    a datetime value after `now` with ge / gt / eq, or an IN whose datetimes are all after `now` (generated patients
                always end before today). gt with exactly `now` passes. Upper bounds in the future are fine.
      range     any datetime value (any op, upper bounds and NOT-style ops included) with a year outside YEAR_RANGE.
      magnitude any number above MAX_FLOAT in absolute value on a double / real column (integer columns are not checked).
      birth     per table, the birth_date window [now - MAX_AGE years, now] narrowed by ge/gt (lower) and le/lt (upper; strictness
                is ignored) and eq; empty -> Implausible; an IN with no value inside the window -> Implausible.
    Then _check_measures, _check_sex_age and _check_contradictions (positive vs negated). Returns None.
    """
    negs = [p for p in preds if p.neg]
    preds = [p for p in preds if not p.neg]  # what the patient must NOT have never needs to be possible
    for p in preds:
        if p.op == "span":
            # p.value = (start column, unit, op, n): approximate the duration in days to compare it with the 10-year ceiling
            days = abs(p.value[3]) * {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}.get(p.value[1], 1)
            if days > 3650:
                raise Implausible("%s.%s: a span of %s %ss is not a clinical duration" % (p.table, p.column, p.value[3], p.value[1]))
            op, n = p.value[2], p.value[3]
            if (op == "lt" and n <= 0) or (op in ("le", "eq") and n < 0):  # only durations below zero could satisfy these
                raise Implausible("%s: %s cannot end before %s starts (negative duration)" % (p.table, p.column, p.value[0]))
            continue
        # datetime values of the Pred (one for scalar ops, several for in / nin); only lower bounds and equalities can be "future"
        dts = [v for v in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)) if isinstance(v, dt.datetime)]
        if dts and ((p.op in ("ge", "gt", "eq") and dts[0] > now) or (p.op == "in" and all(v > now for v in dts))):
            raise Implausible("%s.%s: asks for dates after today (%s): no patients from the future" % (p.table, p.column, dts[0].date()))
        for v in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)):
            if isinstance(v, dt.datetime) and not YEAR_RANGE[0] <= v.year <= YEAR_RANGE[1]:
                raise Implausible("%s.%s: date %s is out of range" % (p.table, p.column, v.date()))
            if isinstance(v, (int, float)) and not isinstance(v, bool) and ctypes.get(p.table, {}).get(p.column) in ("double", "real") and abs(v) > MAX_FLOAT:
                raise Implausible("%s.%s: value %s is not a clinical magnitude" % (p.table, p.column, v))
    by_table = {}  # birth_date Preds by table, across every alias (one patient has one birth date)
    for p in preds:
        if p.column == "birth_date":
            by_table.setdefault(p.table, []).append(p)
    for table, ps in by_table.items():
        # Window of possible birth dates. `now` keeps its time of day while age Preds built from current_date use 00:00, so
        # "age >= 120" / "age = 120" (birth on or before today 00:00 minus 120 years) falls just outside it and is rejected,
        # and "age < 0" (birth after today 00:00) still fits before `now` and is accepted.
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
    """Filters that cannot all hold (code = 'A' AND code NOT LIKE 'A%', start >= 2026-05 AND start < 2026-04, "has X AND has no X"): nothing to generate.

    `preds` are the positive Preds, `negs` the negated ones. Two checks:
      1. Per (table, alias, column), spans excluded: when there is an eq / in Pred, some value of the FIRST such Pred must satisfy
         every Pred of the group (evaluated with satisfies, as "varchar" for strings and "double" otherwise); and the tightest
         ge/gt and le/lt bounds (_bounds) must leave a non-empty range (equal bounds need both inclusive). Groups mixing value
         types in their bounds are skipped (TypeError). Not detected: isnull with another op, isnull with notnull, like vs nlike /
         regex vs nregex without an eq / in, contradictory spans. Preds of different aliases are never compared with each other.
      2. Per (neg group, table): when every Pred of the group (none of them "any") is, by (table, column, op, value) and ignoring
         alias and ci, also a positive Pred, the patient "must have and not have the same thing". Conditions dropped from the
         group during extraction (column-to-column correlations such as d2.diag_date < d.diag_date or d2.episode_ref <>
         d.episode_ref) are not taken into account, nor are the other tables of a group that spans several tables.
    """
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
        except TypeError:  # e.g. a datetime bound and a string bound on the same column
            continue
        # lo / hi are (value, strict) tuples: empty when lo > hi, or lo == hi with either bound strict
        if lo and hi and (lo[0] > hi[0] or (lo[0] == hi[0] and (lo[1] or hi[1]))):
            raise Implausible("%s.%s: the range is empty" % (table, column))
    # (table, column, op, value) of every positive Pred; values are tuples already (the list case is defensive)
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
# Each entry: code (lab_sap_ref / rc_sap_ref) -> (description in lower case, lowest possible result_num, highest possible
# result_num), both inclusive, in the units the FakeNex warehouse uses for that parameter (datanex_fake.catalogs LABS / VITALS).
# The description is matched against lab_descr / rc_descr filters as written or with only its first letter upper-cased
# (_check_measures); the warehouse descriptions of LAB2405, LAB2404, LAB2575, LAB1173, LABDDCC, LABNTBNPU, LABHG3, LAB3070-LAB3073
# ("ALAT ...", "PCR", "INR", "pH arterial", "Bicarbonato actual, sangre arter"...) are spelt differently, so an exact
# lab_descr = '<warehouse value>' filter does not select those entries (a code filter or a lower() LIKE does).
LAB_LIMITS = {
    # urea mg/dL; creatinine mg/dL; sodium mmol/L
    "LAB110": ("urea", 0, 1000), "LAB2467": ("creatinina sangre", 0, 40), "LABNASV": ("sodio, sangre", 80, 220),
    # potassium mmol/L; glucose mg/dL
    "LABRPAK": ("potasio, sangre", 0.5, 15), "LAB2422": ("glucosa", 0, 3000),
    # ALT and AST in U/L
    "LAB2405": ("alat alanin aminotransferasa", 0, 50000), "LAB2404": ("asa aspartat aminotransferasa", 0, 50000),
    # total bilirubin mg/dL; albumin g/L; CRP mg/L in the warehouse (mg/dL in the DataNex dictionary dicc/dic_lab_loinc)
    "LAB2407": ("bilirrubina adulto total", 0, 80), "LAB1782": ("albumina", 0, 100), "LAB2575": ("pcr", 0, 1000),
    # procalcitonin ng/mL; lactate mmol/L in the warehouse (the DataNex dictionary lists LABRPALAC in mg/dL); haemoglobin g/dL
    "LAB3040": ("procalcitonina serum", 0, 1000), "LABRPALAC": ("lactato, sangre", 0, 40), "LABHBST": ("hemoglobina sangre", 0, 30),
    # leukocytes and platelets 10^9/L
    "LAB1300": ("leucocitos recuento", 0, 1000), "LAB1301": ("plaquetas recuento", 0, 5000),
    # prothrombin time and aPTT in seconds
    "LAB1100": ("tiempo de protombina segundos", 0, 300), "LAB1101": ("tiempo de tromboplastina parcial", 0, 500),
    # fibrinogen g/L; INR (no unit); D-dimer ng/mL
    "LAB1102": ("fibrinogeno", 0, 12), "LAB1173": ("inr", 0, 30), "LABDDCC": ("dimero d cuantitativo", 0, 200000),
    # high-sensitivity troponin ng/L; NT-proBNP pg/mL
    "LABTROPSU": ("troponina alta sensibilidad", 0, 200000), "LABNTBNPU": ("nt-probnp plasma", 0, 300000),
    # HbA1c (IFCC) mmol/mol; arterial pH (no unit)
    "LABHG3": ("hemoglobina glicada ifcc", 0, 250), "LAB3070": ("ph arterial", 6.3, 8.0),
    # arterial pCO2 and pO2 in mmHg
    "LAB3071": ("pco2 sangre arterial", 5, 250), "LAB3072": ("po2 sangre arterial", 0, 800),
    # arterial bicarbonate mmol/L
    "LAB3073": ("bicarbonato actual, sangre arterial", 0, 80),
}
RC_LIMITS = {
    # heart rate bpm; systolic / diastolic blood pressure mmHg
    "FC": ("frecuencia cardíaca", 0, 350), "TAS": ("tensión arterial sistólica", 0, 350), "TAD": ("tensión arterial diastólica", 0, 250),
    # temperature ºC; SpO2 %; respiratory rate per minute
    "TEMP": ("temperatura", 10, 47), "PULSIOX": ("saturación de oxígeno (pulsioximetría)", 0, 100), "FR": ("frecuencia respiratoria", 0, 100),
    # FiO2 in % (21 = room air, so fractions 0.21-1.0 are rejected); weight kg
    "FIO2": ("fracción inspirada de oxígeno", 21, 100), "PESO": ("peso", 0.3, 600),
}
# table -> (code column, description column, limits). Only labs and rc are checked; result_num is the value column of both.
MEASURE_TABLES = {"labs": ("lab_sap_ref", "lab_descr", LAB_LIMITS), "rc": ("rc_sap_ref", "rc_descr", RC_LIMITS)}


def _feasible(preds, lo, hi):
    """Is there a value in [lo, hi] that satisfies every numeric predicate?

    `preds` are the result_num Preds of one instance. eq / in need at least one numeric value inside [lo, hi] (the current
    bounds, already narrowed by earlier Preds of the list); ge / gt / le / lt narrow the interval (a strict bound only matters
    when it equals the opposite end); ne, nin, isnull, notnull and non-numeric values are ignored. Note that eq / in values are
    checked against the bounds seen so far, so their position in the list matters.
    """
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
    """Lab results and vital signs: physiologically impossible values (negative creatinine, K 50, T 60 ºC, SBP < 0) are rejected.

    Per (table, alias) of labs / rc that has result_num Preds:
      known   the LIMITS entries that satisfy EVERY code / description Pred of that instance: the code Pred is evaluated on the
              entry's key, the description Pred on the entry's lower-case description or on that description with its first
              letter upper-cased. A broad pattern matches the entry even when it also covers other real parameters (lower(lab_descr)
              LIKE '%lactato%' also matches "Lactato LDH" in U/L, '%potasio%' urine potassium, 'Creatinina%' creatine kinase,
              '%albumin%' microalbuminuria); the entry's limits are then applied to all of them.
      check   with known entries, at least one must leave a feasible value (_feasible); with none (no code / description filter,
              or a parameter not in the table), result_num must admit a value >= 0, so any negative-only filter is rejected,
              including parameters that are negative in real life (base excess, central venous pressure).
    Preds of the same instance but different aliases (d.x and unqualified y) are not grouped together.
    """
    groups = {}
    for p in preds:
        if p.table in MEASURE_TABLES:
            groups.setdefault((p.table, p.alias), []).append(p)
    for (table, _), ps in groups.items():
        code_col, descr_col, limits = MEASURE_TABLES[table]
        nums = [p for p in ps if p.column == "result_num"]
        if not nums:
            continue
        ids = [p for p in ps if p.column in (code_col, descr_col)]  # what says WHICH parameter the row is
        known = [k for k, (descr, _lo, _hi) in limits.items()
                 if ids and all(satisfies(p, k if p.column == code_col else descr, "varchar")
                                or (p.column == descr_col and satisfies(p, descr.capitalize(), "varchar")) for p in ids)]
        if known:
            if not any(_feasible(nums, limits[k][1], limits[k][2]) for k in known):
                names = ", ".join(sorted({limits[k][0] for k in known}))
                raise Implausible("%s.result_num: impossible value for %s" % (table, names))
        elif not _feasible(nums, 0, float("inf")):  # also reached for an empty range (BETWEEN 10 AND 5), with this message
            raise Implausible("%s.result_num: lab results and vital signs cannot be negative" % table)


# ------------------------------------------------------------------ sex / age vs diagnosis
# (ICD-10 prefixes, sexes that can have them, (min age, max age) at diagnosis). The data window is about 9 years long (2018 to
# today), so the age at diagnosis of a patient is at most 9 years below the age today.
# Each rule: (ICD-10 prefixes matched with str.startswith on the upper-cased example code, sexes that can have the code or None
# for any sex (demographics.sex: 1 male, 2 female, 3 other, -1 not reported), (min age, max age) in years at diagnosis, name used
# in the Spanish Implausible message). Rules are tried in order and the first one that gives a reason wins, so for C61 / N40 the
# male-genital sex rule is reported before the prostate age rule. An example code shorter than a prefix (LIKE 'N4%' gives "N4")
# matches no rule, so short patterns are never rejected.
DX_RULES = [
    # pregnancy, delivery and puerperium (chapter O) and the pregnancy Z codes: weeks of gestation (Z3A), pregnant state,
    # supervision of pregnancy, antenatal screening, outcome of delivery, postpartum care
    (("O", "Z3A", "Z33", "Z34", "Z35", "Z36", "Z37", "Z39"), {2, 3, -1}, (9, 60), "embarazo / parto"),
    # female genital organs: malignant (C51-C58: vulva, vagina, cervix, corpus uteri, uterus, ovary, other, placenta),
    # inflammatory (N70-N77) and non-inflammatory (N80-N98) disorders, benign uterine / ovarian neoplasms (D25-D27)
    (("C51", "C52", "C53", "C54", "C55", "C56", "C57", "C58", "N70", "N71", "N72", "N73", "N74", "N75", "N76", "N77", "N80", "N81", "N82",
      "N83", "N84", "N85", "N86", "N87", "N88", "N89", "N90", "N91", "N92", "N93", "N94", "N95", "N96", "N97", "N98", "D25", "D26", "D27"),
     {2, 3, -1}, (0, MAX_AGE), "patología genital femenina"),
    # male genital organs: malignant (C60-C63: penis, prostate, testis, other), N40-N53 (prostate, testis, penis, male
    # infertility, erectile dysfunction...), benign neoplasm of male genital organs (D29)
    (("C60", "C61", "C62", "C63", "N40", "N41", "N42", "N43", "N44", "N45", "N46", "N47", "N48", "N49", "N50", "N51", "N52", "N53", "D29"),
     {1, 3, -1}, (0, MAX_AGE), "patología genital masculina"),
    # prostate cancer and benign prostatic hyperplasia: same sexes as above plus an age floor of 25
    (("C61", "N40"), {1, 3, -1}, (25, MAX_AGE), "próstata"),
    # Alzheimer's disease: any sex, 30 or older at diagnosis
    (("G30",), None, (30, MAX_AGE), "enfermedad de Alzheimer"),
    # perinatal conditions (chapter P) and liveborn infants (Z38): at most 1 year old at diagnosis. CIE-10-ES allows chapter P
    # codes for the whole life of a patient while the condition persists; this rule rejects them above 1 + DATA_YEARS years today.
    (("P", "Z38"), None, (0, 1), "patología perinatal"),
]
# Years between the earliest data and today (base data from 2018). Used to widen ages at an event (_age_preds) and to allow an age
# today up to DATA_YEARS above a rule's maximum (_check_sex_age). It is a fixed number while the real window grows every year, and
# it does not cover events that a query pins further back in time.
DATA_YEARS = 9


def _code_examples(p, rng):
    """Upper-cased example codes that the diagnosis-code Pred `p` can produce, for the DX_RULES check; [] = do not check.

      eq / in   every listed value;
      like      the literal text before the first % or _ (LIKE '%O80%' gives nothing, LIKE 'C61%' gives "C61");
      regex     up to 8 distinct samples from regex_example with `rng`, so alternatives that are never drawn are not considered;
      others    (ne, nin, nlike, nregex, isnull...) nothing.
    """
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
    """Raises Implausible when no example code of a positive diagnosis-code Pred is possible for the patient's sex / age (DX_RULES).

    `preds` are positive Preds (the whole list, so code, sex and birth_date Preds of different instances are combined: they are
    the same patient). allowed_sex = the sexes in (1, 2, 3, -1) that satisfy every demographics.sex Pred. The birth-date window
    gives age_min / age_max today (365.25-day years). For each Pred on diagnostics.code (health_issues has no `code` column, so
    its branch never applies; other code columns such as pathology_diagnostic.diag_code are not checked) the examples of
    _code_examples are tried: an example is possible when no matching rule rejects it; a rule rejects it when the allowed sexes
    and the rule's sexes do not intersect, or when age_max < min age, or age_min - DATA_YEARS > max age. The Pred is rejected
    only when every example is impossible. The message is in Spanish (it is shown to users in the cohort note).
    """
    import random as _random
    sex = [p for p in preds if p.table == "demographics" and p.column == "sex"]
    allowed_sex = {s for s in (1, 2, 3, -1) if all(satisfies(p, s, "integer") for p in sex)}
    births = [p for p in preds if p.column == "birth_date" and isinstance(p.value, dt.datetime)]
    blo, bhi = _add_months(now, -12 * MAX_AGE), now  # same window as check_plausible (strictness ignored)
    for p in births:
        if p.op in ("ge", "gt"):
            blo = max(blo, p.value)
        elif p.op in ("le", "lt"):
            bhi = min(bhi, p.value)
        elif p.op == "eq":
            blo, bhi = max(blo, p.value), min(bhi, p.value)
    age_min, age_max = (now - bhi).days / 365.25, (now - blo).days / 365.25  # age today
    rng = _random.Random(7)  # fixed seed: the regex samples, hence the verdict, are the same on every run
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
                elif age_max < amin or age_min - DATA_YEARS > amax:  # too young today, or too old even DATA_YEARS ago
                    why = "%s con una edad de %d-%d años" % (name, int(age_min), int(age_max))
                if why:
                    break
            if why is None:
                break  # at least one matching code is possible
            reasons.append(why)
        else:  # the for loop ended without break: every example code was impossible
            raise Implausible("%s.code: %s no es posible" % (p.table, reasons[0]))


# ------------------------------------------------------------------ satisfaction and solving
def _like_regex(pattern):
    """Compiled Python regex equivalent to the SQL LIKE `pattern`: % -> .*, _ -> ., every other character literal, anchored at
    both ends. re.S lets % and _ match newlines (DataNex descriptions carry trailing newlines). There is no ESCAPE support: a
    backslash is a literal character. Case-sensitive, as LIKE in Trino; ci is applied by satisfies by lower-casing both sides."""
    return re.compile("^" + "".join(".*" if ch == "%" else "." if ch == "_" else re.escape(ch) for ch in pattern) + "$", re.S)


def _to_dt(v):
    """`v` as a naive datetime: datetimes as they are, dates at 00:00, strings through parse_dt; anything else raises NotConst.

    Also called by grow.py (span_ok, force_span, coerce, episode handling) on warehouse values."""
    if isinstance(v, dt.datetime):  # checked first: datetime is a subclass of date
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    if isinstance(v, str):
        return parse_dt(v)
    raise NotConst(v)


def satisfies(pred, value, ctype):
    """Does the Python `value` of one row's column satisfy `pred`? `ctype` is the column's Trino type ("varchar", "date"...).

    Used by grow.py on simulator / warehouse values and inside this module by the plausibility and contradiction checks.
      any            always True (a negated group without filters matches every row);
      isnull/notnull value is / is not None; every other op is False for None (SQL three-valued logic: NULL never matches).
      ci             lower-cases a string value and the pattern / value(s) of eq, ne, like, nlike, in, nin; regex / nregex use re.I.
      temporal       for ge gt le lt eq ne in nin, when the column is date / timestamp or the Pred value is a datetime, both sides
                     go through _to_dt; on a varchar column (date stored as text) the row value is truncated to its day.
      like / nlike   via _like_regex on str(value); regex / nregex via re.search on str(value) (Python re, not Java regex).
      span / unknown False (spans are evaluated by grow.span_ok).
    Values that cannot be compared (NotConst from _to_dt, TypeError between types, re.error in a pattern) give False.
    """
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
            pv = tuple(x.lower() if isinstance(x, str) else x for x in pv)  # rebuilt on every call (O(len) per value)
    flags = re.I if pred.ci else 0  # regex / nregex patterns are not lower-cased above; case is ignored through the flag instead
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
            v = value  # numbers and strings are compared as they are (no numeric parsing of strings here)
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
    """A string matching a simple regex (alternations, classes, groups, quantifiers), or None.

    `pattern` is the regexp_like pattern, `rng` a random.Random (only used to pick one alternative of each |). Construction:
    one top-level alternative is chosen; ^ and $ are dropped; \\d -> "1", \\w / \\D / \\W / \\S -> "a", \\s -> " ", any other
    escaped character stands for itself; a class [...] gives its first character ("a" for a negated class, which may then fail);
    a group is built recursively ((?: is stripped; other group flags are not understood); "." -> "a"; * and ? -> zero
    repetitions, + -> one, {n,m} -> n. The result is verified with re.search(pattern, example); None when it does not match or
    when the pattern cannot be handled (ValueError / IndexError / re.error). Python re semantics, not Java's.
    """
    def alt(p):
        """Top-level alternatives of `p`: splits on | outside groups and character classes (escaped [ ( ) are skipped)."""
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
        """One example string for the (sub)pattern `p`, atom by atom; quantifiers apply to the atom just built."""
        p = rng.choice(alt(p))
        res, i = "", 0
        while i < len(p):
            ch, atom = p[i], None
            if ch in "^$":  # anchors produce no character
                i += 1
                continue
            if ch == "\\" and i + 1 < len(p):
                nxt = p[i + 1]
                atom = {"d": "1", "w": "a", "s": " ", "D": "a", "W": "a", "S": "a"}.get(nxt, nxt)
                i += 2
            elif ch == "[":
                j = p.index("]", i + 1)  # ValueError when unclosed -> None
                body = p[i + 1:j]
                atom = ("a" if body.startswith("^") else body[0]) if body else "a"  # [0-9] -> "0", [A-Z] -> "A"
                i = j + 1
            elif ch == "(":
                depth, j = 1, i + 1
                while j < len(p) and depth:  # find the matching ")" (escapes inside the group are not considered here)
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
            if q and q in "*?":  # zero occurrences is the simplest match
                atom, i = "", i + 1
            elif q == "+":
                i += 1
            elif q == "{":
                j = p.index("}", i)
                lo = p[i + 1:j].split(",")[0]
                atom, i = atom * int(lo or 1), j + 1  # {n}, {n,} and {n,m} -> n copies ({,m} -> 1 copy)
            res += atom
        return res

    try:
        example = build(pattern)
        return example if re.search(pattern, example) else None
    except (ValueError, IndexError, re.error):
        return None


def _num(v, ctype, rng_value):
    """`rng_value` rounded for the column type: int for integer / bigint, 2 decimals otherwise. The `v` parameter is not used."""
    if ctype in ("integer", "bigint"):
        return int(round(rng_value))
    return round(rng_value, 2)


def _bounds(preds):
    """(lo, hi): the tightest lower bound among ge / gt Preds and the tightest upper bound among le / lt Preds.

    Each bound is (value, strict) or None; at equal values the strict one wins. Other ops are ignored. Comparing values of
    different types raises TypeError (callers catch it in _check_contradictions).
    """
    lo = hi = None
    for p in preds:
        if p.op in ("ge", "gt") and (lo is None or p.value > lo[0] or (p.value == lo[0] and p.op == "gt")):
            lo = (p.value, p.op == "gt")
        if p.op in ("le", "lt") and (hi is None or p.value < hi[0] or (p.value == hi[0] and p.op == "lt")):
            hi = (p.value, p.op == "lt")
    return lo, hi


def candidates(preds, ctype, template, rng):
    """Candidate values for one column, best first; the caller keeps the first that satisfies every predicate.

    `preds` are the Preds of one column of one table instance, `ctype` its Trino type, `template` the value the row already has
    (from the simulator or a seed row; None for a blank row), `rng` a random.Random (grow passes its seeded generator). Order:
      1. eq values, then in values (shuffled); None when there is an isnull Pred;
      2. one value inside the tightest bounds: temporal columns get a datetime at 10-90 % of [lo, hi], with an open upper end
         capped at yesterday by the wall clock (datetime.now(), not extract's `now`), or 0-300 days beyond an only bound; date and
         varchar columns get it truncated to the day, timestamps at exactly 00:00 get a daytime hour; numeric columns get a value
         at 15-85 % of [lo, hi] (or a small step past an only bound), rounded by _num, plus that value +/- one unit;
      3. for like: the literal prefix of 'prefix%' followed by the template's tail ('2024-03%' -> '2024-03-12'), then the pattern
         with % removed and _ replaced by "x"; for regex: the first of up to 4 regex_example draws that works;
      4. for notnull without a template: 1 (numeric) or "x"; then the template itself, template + "x" / "x" + template for
         strings, template + 1 / + 2 for numbers;
      5. "N/A" when there is a ne / nin / nlike / nregex Pred (last resort for "not X" on a text column).
    Values are not checked here; solve does that.
    """
    out = []
    temporal = ctype == "date" or ctype.startswith("timestamp") or any(isinstance(p.value, dt.datetime) for p in preds)
    for p in preds:
        if p.op == "eq":
            out.append(p.value)
        elif p.op == "in":
            out += rng.sample(list(p.value), len(p.value))  # a random order, so the patients spread over the listed values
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
            v = a + (b - a) * rng.uniform(0.1, 0.9)  # away from the edges, so strict bounds are met too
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
            elif v.hour in (0,) and ctype.startswith("timestamp"):  # a midnight timestamp looks artificial: move it into the day
                v = v + dt.timedelta(hours=rng.randint(8, 17), minutes=rng.randint(0, 59))
            out.append(v)
    elif lo or hi:
        a = lo[0] if lo else None
        b = hi[0] if hi else None
        if a is not None and b is not None and b >= a:
            v = a + (b - a) * rng.uniform(0.15, 0.85)
        elif a is not None:  # only a lower bound: step 5 % of |a| above it (at least 1 for integers, 0.5 otherwise), scaled 15-100 %
            v = a + max(abs(a) * 0.05, 1.0 if ctype in ("integer", "bigint") else 0.5) * rng.uniform(0.15, 1.0)
        else:  # only an upper bound: the same step below it
            v = b - max(abs(b) * 0.05, 1.0 if ctype in ("integer", "bigint") else 0.5) * rng.uniform(0.15, 1.0)
        # the rounded value and one unit (1 or 0.01) on each side, in case rounding pushed it onto a strict bound
        out += [_num(None, ctype, v), _num(None, ctype, v) + (1 if ctype in ("integer", "bigint") else 0.01), _num(None, ctype, v) - (1 if ctype in ("integer", "bigint") else 0.01)]
    for p in preds:
        if p.op == "like":
            m = re.fullmatch(r"([^%_]*)%", p.value)  # a plain 'prefix%' pattern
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
    """(True, value) with a value satisfying every predicate on the column, else (False, None).

    Tries candidates(preds, ctype, template, rng) in order and checks each with satisfies against every Pred. A (True, None)
    result is possible when None is the first satisfying candidate (isnull). Spans are never satisfied here (satisfies returns
    False for them), so grow.py keeps span Preds out of the per-column lists.
    """
    for c in candidates(preds, ctype, template, rng):
        if all(satisfies(p, c, ctype) for p in preds):
            return True, c
    return False, None
