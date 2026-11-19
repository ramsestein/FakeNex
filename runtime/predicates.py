"""Filter extraction, plausibility checks and constraint solving for FakeNex's cohort growth (pure functions, no I/O).

Where this module sits
----------------------
For every POST /v1/statement the proxy (runtime/sqlshim.py) hands the SQL to cohort.Augmenter.augment (runtime/cohort.py). cohort.py
parses it with sqlglot (Trino dialect), refuses some shapes on its own (HAVING / QUALIFY in any SELECT, a WHERE / ON that reads
report section text) and then calls `extract(tree, columns, ctypes, now)` from this module. `extract` returns the query's filters as
`Pred` objects. cohort.py then skips growth when there are neither Preds nor alts, when any Pred (OR branches included) other than
op "any" is on IDENTITY_COLUMNS, or when a Pred hits the double-encoded accent trap; otherwise it probes the real cohort size and,
below cohort.MIN_RESULTS distinct patients, calls grow.grow(...). grow.py groups the positive Preds by table instance (grow.Keyer,
from Pred.alias), steers the simulator with them, forces missing values with `solve` / `satisfies` / `candidates` / `regex_example`
from this module, and deletes the patient's rows that match a forbidden group (grow.forbid_groups / Grower.enforce, which evaluate
Preds with `satisfies`).

The Pred data model
-------------------
Pred(table, column, op, value, ci, alias, neg, partial) is a frozen (hashable) dataclass; `extract` de-duplicates with dict.fromkeys.
  table   name of a base table of the schema (never the SQL alias), e.g. "diagnostics".
  column  a column of that table. For op "span" it is the END column of the duration; for op "any" it is always "patient_ref".
  op / value:
    eq, ne           value is one scalar: str, int, float or datetime.datetime (dates are always naive datetimes; DATE gives 00:00).
    in, nin          value is a tuple of scalars (IN / NOT IN with a literal list).
    ge, gt, le, lt   value is one scalar (number, string or datetime).
    like, nlike      value is the LIKE pattern as written (% = any run, _ = one character; ESCAPE clauses are never extracted).
    regex, nregex    value is the regexp_like pattern as written; evaluated with Python re.search (unanchored, as in Trino).
    isnull, notnull  value is None.
    span             value is (start_column, unit, op, n) for date_diff(unit, start_column, column) <op> n on one row of one table
                     instance; unit is one of SPAN_UNITS (lower case, singular), op is eq, ge, gt, le or lt.
    any              value is None, only together with neg: the patient must have no row at all in that table (a forbidden group
                     with nothing extractable, e.g. NOT IN (SELECT patient_ref FROM exitus)).
  ci      True when the column side was wrapped in lower() / upper(): eq, ne, in, nin, like and nlike compare lower-cased values,
          regex and nregex use re.I. Other ops never get ci. A literal that the case function can never produce (upper(code) LIKE
          'i21%') is not given ci: it is Implausible (positive) or dropped as trivially true (ne / nlike / nin).
  alias   which INSTANCE of the table the filter belongs to: "" for the first instance of the table met while walking the query,
          "#1", "#2"... for the next ones. Every table source of every scope reference is its own instance (self-joins, subqueries
          over the same table, INTERSECT / UNION branches, a CTE referenced twice), except PER_PATIENT tables (demographics,
          exitus: one row per patient), whose references all share alias "". The instance is the SOURCE the column resolves to,
          so "d.code ... AND diag_date ..." over one table is one instance. Aliases are numbered in walking order, so they are the
          same for every parse of the same SQL and do not depend on how the SQL aliases are spelt.
  neg     "" for a positive filter. Otherwise the id of a forbidden group: the generated patient must have NO row of that table
          that satisfies every Pred of the group. Ids are numbered in walking order (one counter per extract call): "n<k>" (NOT
          EXISTS / NOT IN subquery), "a<k>" (anti-join), "x<k>" (right branch of EXCEPT), with ".<j>" appended when ORs / UNIONs
          inside the negation split it into several groups. grow.forbid_groups keys the groups by (neg, table): a group that spans
          several tables is enforced table by table.
  partial True on every Pred of a forbidden group that is BROADER than the negation in the query: a condition of the negated
          scope could not be extracted (a correlation such as d2.diag_date < d.diag_date, a condition on the preserved side of an
          anti-join, a nested negation, an age at an event...), or the group spans several tables (enforced table by table, each
          part alone forbids more than the conjunction). Partial groups skip the "has and has not" contradiction check, and grow.py
          (getattr(p, "partial", False)) does not delete rows that positive filters require because of them. Always False on
          positive Preds.
  Pred.key() is a printable canonical form (with ci, alias, neg and partial) that cohort.py uses for the growth seed and for its
  "already tried" memo, and grow.Grower.seeds as a cache key. It is stable across parses of the same SQL.

Walking the query (extract -> _Walker)
--------------------------------------
sqlglot's build_scope splits the statement into scopes (main SELECT, CTEs, derived tables, subqueries, set-operation branches). The
walker starts at the root scope with the positive sink (the patient's required filters) and only follows scopes that constrain the
cohort:
  - FROM / JOIN sources that are CTEs, derived tables or LATERAL subqueries are read into the same sink as the scope that uses them
    (a CTE is read once per reference, so a CTE that nobody references is never read). Sources of an ordinary outer join are not
    read (their rows are optional), sources of an anti-join are read into the anti-join's group.
  - Subqueries are read only when they are a conjunct of a WHERE / inner-join ON (with any NOTs and parentheses around them), or a
    conjunct of one branch of such an OR (then into that alternative): EXISTS (...) and <key> IN (SELECT ...). A subquery in the
    SELECT list, inside a comparison (scalar subquery) or under a CASE is never read. EXISTS needs a correlation by equality of two
    PATIENT_KEYS columns (x.patient_ref = e.patient_ref) and IN needs a
    PATIENT_KEYS column on the left (e.patient_ref IN ...); otherwise the subquery is not about the patient's own rows (an
    uncorrelated EXISTS, d.code NOT IN (SELECT code ...)) and is ignored.
  - The NOTs around a conjunct are counted (NOT (EXISTS ...), NOT NOT EXISTS ...): an odd number negates it. A negated subquery read
    from the positive sink becomes a new forbidden group; inside a forbidden group (double negation) or inside one alternative of an
    OR / UNION it cannot be expressed and is dropped (the enclosing group becomes partial).
  - UNION branches are alternatives (like an OR); INTERSECT branches are all required; for EXCEPT the left branch is read and the right
    branch becomes a forbidden group when it selects a PATIENT_KEYS column. Inside a forbidden group, a UNION splits the group (NOT
    (A OR B) = NOT A AND NOT B), and INTERSECT / EXCEPT keep only the left branch (partial).
  - Joins: inner / cross joins contribute their ON conjuncts. LEFT JOIN b ... WHERE b.col IS NULL (top-level conjunct) is an anti-join
    when its ON correlates b with another source through PATIENT_KEYS: the ON conjuncts on b alone go to the group, conditions on
    the preserved side or other correlations are dropped (partial). An outer join whose outer side has a null-rejecting top-level
    WHERE conjunct (l.result_num > 3, x.patient_ref IS NOT NULL...) is effectively inner and its ON is read; the ON of any other
    LEFT / RIGHT / FULL join only decides which rows match and is not read. IS NULL on a column of an outer (null-supplying) source is
    "no matching row", never a row with NULL, and gives no Pred.
Columns are resolved per scope (`_resolve_src`): a qualified column must name a base-table source of that scope; an unqualified one must
exist in exactly one base table that the scope selects from, and in no CTE / derived table / UNNEST source of it. Columns of CTEs,
derived tables, UNNEST aliases and outer (correlated) scopes are never resolved, so conditions on them give no Pred.

What becomes a Pred (one conjunct at a time, see _preds_raw)
------------------------------------------------------------
  column <op> constant or constant <op> column   =, <>, <, <=, >, >= (the operator is flipped when the column is on the right)
  column BETWEEN a AND b                          ge a + le b (a > b gives an empty range: Implausible, as in Trino)
  column IN (literals), column NOT IN (literals)  in / nin (strings converted for numeric and temporal columns)
  column LIKE p, column NOT LIKE p                like / nlike; over a temporal column (cast to varchar) 'YYYY-MM%' is a range
  regexp_like(column, p), NOT regexp_like(...)    regex / nregex
  column IS NULL, column IS NOT NULL              isnull / notnull (IS NOT NULL on IDENTITY_COLUMNS of a joined row is always true:
                                                  no Pred)
  NOT of any of these (also NOT (x = 1), NOT (a OR b), NOT (a AND b)) is pushed inside: = <-> <>, < <-> >=, LIKE <-> NOT LIKE...
  Column-side wrappers: lower / upper (-> ci), trim, coalesce(col, ...) (read as col), cast(col AS varchar / text), cast(col AS
  date) / date(col) (-> day ranges), year(col) (-> year ranges), substr(col, 1, n) = literal of length n (-> like 'literal%', a regex
  when the literal holds % or _, a date range over a cast temporal column).
  Constants: string and number literals, DATE / TIMESTAMP literals ('YYYY-MM-DD', 'YYYY-MM-DD HH:MM:SS[.ffffff]'), current_date,
  current_timestamp / now(), date_add(unit, n, x), x +/- INTERVAL 'n' unit, for units minute, hour, day, week, month and year.
  Dates outside YEAR_RANGE: a bound that every real date satisfies (end_date < 9999-12-31, >= 1800-01-01) gives no Pred; one that no
  real date satisfies (>= 9999-01-01, < 1700-01-01, year() = 30000) is Implausible. Infinite numbers (1e400) likewise.
  Ages (whole years): date_diff('year', birth_date, ref) <op> n and year(ref) - year(birth_date) <op> n become bounds on birth_date
  (exact calendar arithmetic for each form). ref is a constant, or another date column (age at an event): then the event dates
  come from the bounds that the same scope puts on that column, else from the last DATA_YEARS years, and the bounds hold for every
  event date in that window (for "=" they only make the age possible). When the window would need a patient older than MAX_AGE, a
  Pred moving the event later is added.
  Durations: date_diff(unit, start, end) <op> n over two temporal columns of the same table instance -> span, only for SPAN_UNITS
  (the units grow.span_ok converts); other units (second, millisecond, quarter...) give no Pred. Upper bounds beyond 10 years are
  always true and give no Pred.
Ignored (no Pred; the query still runs unchanged): column-to-column comparisons other than the PATIENT_KEYS correlations, functions
that cannot be inverted (length, month, date_trunc, arithmetic...), the date()/year()/substr() wrappers under IN / LIKE / regexp_like
/ IS NULL, NOT BETWEEN, LIKE ... ESCAPE, timestamp literals in any other format or with a time zone, and conditions on columns that do
not resolve. In a forbidden group, an ignored condition makes the group partial.

ORs and alternatives
--------------------
An OR conjunct is never flattened into AND. Every OR (at any depth) and every UNION becomes alternatives. In the positive sink each
top-level one becomes one entry of `alts`: a tuple of branches, each branch a tuple of Preds; nested ORs inside a branch are expanded
into several branches (at most MAX_BRANCHES). grow gives patient i branch i % len of every entry. Branches with nothing extractable are
left out (a patient needs to satisfy only one branch). Negations inside a branch are dropped (they cannot be attached to one branch).
Inside a forbidden group the ORs are distributed: NOT EXISTS (A AND (X OR Y)) gives the groups "<id>.0" = A AND X and "<id>.1" = A AND
Y; beyond MAX_BRANCHES combinations the ORs are dropped and the group is partial.

Order of the work in extract
----------------------------
  1. The walk (see above). An Implausible raised by a positive conjunct propagates at once; in a forbidden group it voids the group
     (a conjunction that can never hold forbids nothing); in an alternative it marks that alternative impossible.
  2. Forbidden groups are materialised: ORs distributed, "any" added on the table that carries the patient key when a group has no
     Pred at all, partial set.
  3. De-duplication (dict.fromkeys keeps the first-seen order).
  4. check_plausible(preds): spans (negative, contradictory, reversed arguments, longer than 10 years), dates after `now`, YEAR_RANGE,
     MAX_FLOAT, the birth-date window (MAX_AGE), then _check_measures (LAB_LIMITS / RC_LIMITS for exactly named parameters and the
     sign rule when no parameter is named), _check_sex_age (DX_RULES), _check_contradictions (per instance, and positive against
     the non-partial forbidden groups).
  5. Every OR branch is checked together with the common Preds; impossible branches are dropped. The query is Implausible only when
     every branch of an OR is impossible; when the possible branches have nothing extractable the OR is just left out.

Exceptions
----------
  NotConst     internal: "not a constant this module can evaluate". Caught inside this module (the condition is ignored). Also
               raised by parse_dt / _to_dt, which grow.py calls directly; satisfies turns it into False.
  Implausible  the filters describe data that cannot exist (age above MAX_AGE, dates outside YEAR_RANGE or after `now`, absurd
               magnitudes, impossible sex / age for an ICD-10 prefix, impossible lab / vital values, negative durations,
               contradictions). Raised by extract / check_plausible and caught by cohort.Augmenter._augment, which then runs the
               query unchanged and generates nothing.
  Anything else that escapes is caught by cohort.Augmenter.augment's catch-all (the query still runs unchanged, note "error"). AND /
  OR chains are walked iteratively, so long chains (thousands of terms) do not hit the recursion limit here.

Solving (used by grow.py)
-------------------------
  satisfies(pred, value, ctype) evaluates one Pred on one Python value; candidates(...) proposes values for one column, best first,
  always in the column's own type (int for integer columns, datetime for temporal ones, 'YYYY-MM-DD' strings for a varchar column
  compared as a date); solve(...) returns the first candidate that satisfies every Pred of the column; regex_example builds a string
  for a simple regex.
"""
import datetime as dt
import dataclasses
import itertools
import math
import re
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

# Trino data_type names (as information_schema.columns reports them) treated as numbers: a string literal compared with such a
# column is converted to int / float (_compare, the IN branch of _preds_raw), and solved values for them are always numbers.
NUMERIC = {"integer", "bigint", "double", "real"}
# Not used for extraction itself: cohort.py refuses to grow when any Pred other than op "any" is on one of these columns (a query by
# patient or episode id asks for specific people, not for a cohort). IS NOT NULL on them gives no Pred when the row is joined (it is
# always true), and IS NULL on an outer-joined source gives no Pred either (it means "no matching row"); x.episode_ref IS NULL on an
# inner table is still a Pred, so such a query is not grown.
IDENTITY_COLUMNS = {"patient_ref", "episode_ref"}
# Columns that link rows of one patient (the identity columns plus the surrogate keys that grow.py's INT_KEYS / STR_KEYS move per
# batch, and surgery.mov_ref): a correlation through one of them keeps a subquery about the patient's own rows. Correlations through
# IDENTITY_COLUMNS are exact in grow's model (every forced row sits in the patient's main episode); through the others the group is
# partial.
PATIENT_KEYS = IDENTITY_COLUMNS | {"care_level_ref", "treatment_ref", "surgery_ref", "mov_ref", "case_ref", "sample_ref", "antibiogram_ref",
                                   "accession_number"}
# Tables with at most one row per patient: every reference to them is the same instance (alias ""), so "sex = 1 INTERSECT sex = 2" is
# a contradiction and a filter in a subquery over demographics does not ask for a second demographics row.
PER_PATIENT = {"demographics", "exitus"}
# date_diff units that become spans, with their length in days for the 10-year ceiling. These are exactly the units of
# grow.UNIT_SECONDS (span_ok / force_span / Grower.anchor); any other unit gives no span.
SPAN_UNITS = {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 365}
MAX_SPAN_DAYS = 3650  # a duration that must be longer than this (10 years) is not clinical; shorter-than bounds above it are always true
MAX_BRANCHES = 256  # most alternatives one OR (or a forbidden group with ORs) is expanded into; beyond that the nested ORs are dropped


@dataclass(frozen=True)
class Pred:
    """One extracted filter: `table.column <op> value`, bound to one table instance (alias) and optionally to a forbidden group (neg).

    Field by field (see the module docstring for the full value model):
      table   base table name; column  a column of it ("patient_ref" for op "any", the end column for op "span");
      op      eq ne in nin ge gt le lt like nlike regex nregex isnull notnull span any;
      value   scalar, tuple (in / nin), (start_column, unit, op, n) for span, None for isnull / notnull / any;
      ci      lower()/upper() on the column side; alias  "" or "#<k>": the instance of the table; neg  "" or the id of a forbidden
      group; partial  the forbidden group is broader than the query's negation (see the module docstring).
    frozen=True makes Preds hashable, so they can be de-duplicated with dict.fromkeys and used in sets. `partial` is the last field
    (grow.py reads it with getattr(p, "partial", False)); the order of the others is fixed.
    """
    table: str
    column: str
    op: str          # eq ne in nin ge gt le lt like nlike regex nregex isnull notnull span any (see the module docstring)
    value: object = None
    ci: bool = False  # the column was wrapped in lower()/upper(): string comparisons ignore case
    alias: str = ""   # which instance of the table: "" for the first one met, "#1", "#2"... for the others (a self-join has two)
    neg: str = ""     # non-empty: the filter belongs to a forbidden group (NOT EXISTS / NOT IN / anti-join / EXCEPT): no row may satisfy all of them
    partial: bool = False  # the forbidden group lost conditions of the query (or spans several tables): it forbids more than the query does

    def key(self):
        """Printable canonical form "table.column op repr(value)[ ci][ alias][ !neg][ partial]" (lists shown as tuples).

        Used by cohort.py (sorted keys -> growth seed and the memo of filters that never reached MIN_RESULTS) and by
        grow.Grower.seeds (cache key). Every part is deterministic for a given SQL text (aliases and group ids are numbered in
        walking order), so the same query gives the same keys on every request; the alias keeps a self-join apart from the same
        filters on a single instance.
        """
        return "%s.%s %s %r%s%s%s%s" % (self.table, self.column, self.op,
                                        tuple(self.value) if isinstance(self.value, (list, tuple)) else self.value,
                                        " ci" if self.ci else "", " " + self.alias if self.alias else "",
                                        " !" + self.neg if self.neg else "", " partial" if self.partial else "")


class NotConst(Exception):
    """Internal signal: an expression is not a constant this module can evaluate (or a date string has an unknown format).

    Raised by const, _shift (unknown unit), parse_dt and _to_dt. _preds_raw and _age_target catch it and ignore the condition;
    satisfies catches it and returns False. It never reaches cohort.py from extract.
    """
    pass


class Implausible(Exception):
    """The filters ask for something that cannot exist (a 30000-year-old patient, year 9999999...): nothing must be generated.

    Raised by extract (through _compare, _shift, _age_preds, check_plausible and the OR handling) and caught by
    cohort.Augmenter._augment, which logs it and runs the user's query unchanged without generating patients. The message is shown in
    the Result note.
    """


MAX_AGE = 120  # oldest age accepted, in whole years: a patient may be 120 today, not 121 (check_plausible's birth-date window)
YEAR_RANGE = (1880, 2100)  # years of real data: bounds every real date satisfies are dropped, bounds no real date satisfies are Implausible
MAX_FLOAT = 1e7  # lab / vital / quantity values above this are not clinical data
# Years between the earliest data and today (base data from 2018). Default window of event dates for an age at an event (when the
# query does not bound the event column), and the margin _check_sex_age allows between the age today and the age at diagnosis. It is a
# fixed number while the real window grows every year.
DATA_YEARS = 9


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
      Literal                string literal -> its text; number -> float when the text has '.', 'e' or 'E', else int. A number
                             too large for a float (1e400) becomes float('inf'); the callers treat infinite bounds explicitly.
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
        return float(txt) if any(c in txt for c in ".eE") else int(txt)  # float('1e400') is inf, not an error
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


def _day(d):
    """`d` truncated to 00:00:00 of its day (datetime in, datetime out)."""
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


# ------------------------------------------------------------------ column resolution
_SETOP = getattr(exp, "SetOperation", exp.Union)  # sqlglot >= 26 has SetOperation; older versions derive Intersect / Except from Union


def _setop_scopes(scope):
    """[left, right] branch scopes of a set-operation scope (attribute name differs between sqlglot versions)."""
    return getattr(scope, "set_operation_scopes", None) or getattr(scope, "union_scopes", None) or []


def _from_of(sel):
    """The FROM node of a SELECT (the arg is "from_" in recent sqlglot, "from" in older versions), or None."""
    return sel.args.get("from_") or sel.args.get("from")


def _selected(scope):
    """{source name: exp.Table or Scope} of the sources the scope really reads (FROM and JOINs), in that order.

    scope.sources also lists every CTE of the enclosing WITH, referenced or not; selected_sources does not. Falls back to
    scope.sources when sqlglot refuses (a repeated alias raises OptimizeError).
    """
    try:
        return {name: src for name, (_node, src) in scope.selected_sources.items()}
    except Exception:  # sqlglot.errors.OptimizeError ("Alias already used")
        return dict(scope.sources)


def _source_columns(src):
    """Column names a non-table source exposes (CTE / derived table select list, UNNEST alias columns), or None when unknown (*)."""
    names = getattr(src.expression, "named_selects", None)
    if not names or "*" in names:
        return None
    return {n for n in names if n}


def _resolve_src(col, scope, columns):
    """(base_table, column, source name) for an exp.Column inside `scope` (a sqlglot Scope), or None.

    `columns` is {table: [column names]} from information_schema. Qualified column (d.code): the qualifier must be a source of
    this very scope that is a base table (exp.Table) of the schema having that column; a qualifier naming a CTE, a derived table,
    an UNNEST alias or an outer scope (correlated reference) gives None. For a column written db.table.col only the table part is
    looked at. Unqualified column: exactly one base table that the scope selects from must have it, and no CTE / derived table /
    UNNEST source of the scope may expose a column of that name (or expose an unknown list, SELECT *); otherwise None. The source
    name (the key of the source in the scope: its alias, or the table name) tells the instances apart (Pred.alias).
    """
    if col.table:
        src = scope.sources.get(col.table)  # keyed by alias (or by table name when there is no alias)
        if isinstance(src, exp.Table) and src.name in columns and col.name in columns[src.name]:
            return src.name, col.name, col.table
        return None
    sel = _selected(scope)
    hits = [(name, s.name) for name, s in sel.items() if isinstance(s, exp.Table) and s.name in columns and col.name in columns[s.name]]
    clash = any(not isinstance(s, exp.Table) and (_source_columns(s) is None or col.name in _source_columns(s)) for s in sel.values())
    return (hits[0][1], col.name, hits[0][0]) if len(hits) == 1 and not clash else None


def _resolve(col, scope, columns):
    """(base_table, column) for an exp.Column inside `scope`, or None (see _resolve_src). Only the table NAME is returned."""
    r = _resolve_src(col, scope, columns)
    return (r[0], r[1]) if r else None


def _unwrap(node, case=None):
    """(column_node, kind, n, case) for a possibly wrapped column, or None when `node` is not a supported column expression.

    kind is "id" (the column itself, possibly under transparent wrappers), "date" (day precision), "year" or "substr" (n is the
    substring length; n is None for the other kinds). There is no "month" kind: month(col) is not supported and gives None.
    case is "lower" / "upper" when the OUTERMOST case function on the way down is lower() / upper() (lower(upper(x)) is lower case),
    else None; it is followed through substr too (substr(lower(code), 1, 3) and lower(substr(code, 1, 3)) are both "lower").
    Transparent wrappers (kind of the inner expression kept): Paren, lower, upper, trim, coalesce (only its FIRST argument is
    followed; the fallback values are ignored, so coalesce(x, 0) > 5 is read as x > 5), cast to varchar / text.
    cast(col AS date) / try_cast(col AS date) and date(col) give "date"; year(col) gives "year"; substr(col, 1, n) with literal
    start 1 and literal length n gives "substr" (Trino substr is 1-based, so start 1 means a prefix). date / year / substr only
    apply directly over an "id" expression (year(date(x)) gives None). Any other cast or function gives None.
    """
    if isinstance(node, exp.Column):
        return node, "id", None, case
    if isinstance(node, exp.Paren):
        return _unwrap(node.this, case)
    if isinstance(node, (exp.Lower, exp.Upper)):
        return _unwrap(node.this, case or ("lower" if isinstance(node, exp.Lower) else "upper"))
    if isinstance(node, exp.Trim):
        return _unwrap(node.this, case)
    if isinstance(node, exp.Coalesce):  # node.this is the first argument; node.expressions (the fallbacks) are not looked at
        return _unwrap(node.this, case)
    if isinstance(node, exp.Cast):  # includes TryCast
        to = node.args["to"].this
        if to == exp.DataType.Type.DATE:
            c = _unwrap(node.this)
            return (c[0], "date", None, None) if c and c[1] == "id" else None
        if to in (exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT):
            return _unwrap(node.this, case)
        return None  # cast to integer / double / timestamp...: the comparison is not translated
    if isinstance(node, exp.Date):  # Trino date(x)
        c = _unwrap(node.this)
        return (c[0], "date", None, None) if c and c[1] == "id" else None
    if isinstance(node, exp.Year):
        c = _unwrap(node.this)
        return (c[0], "year", None, None) if c and c[1] == "id" else None
    if isinstance(node, exp.Substring):  # substr(x, s, n) and substring(x FROM s FOR n)
        c = _unwrap(node.this, case)
        try:
            start = int(node.args["start"].name)  # .name of a numeric Literal is its text; a missing length is None -> error
            length = int(node.args["length"].name)
        except Exception:
            return None
        return (c[0], "substr", length, c[3]) if c and c[1] == "id" and start == 1 else None
    return None


# ------------------------------------------------------------------ predicate construction
def _temporal(ctype):
    """True for Trino types date and timestamp(...) (ctype as information_schema reports it, lower case)."""
    return ctype == "date" or ctype.startswith("timestamp")


# Prefixes of Trino's CAST(timestamp AS varchar) text ('YYYY-MM-DD HH:MM:SS.fff') that name one whole period: length -> (strptime
# format, function giving the start of the next period).
_DATE_PREFIXES = {4: ("%Y", lambda d: _add_months(d, 12)), 7: ("%Y-%m", lambda d: _add_months(d, 1)),
                  10: ("%Y-%m-%d", lambda d: d + dt.timedelta(days=1)), 13: ("%Y-%m-%d %H", lambda d: d + dt.timedelta(hours=1)),
                  16: ("%Y-%m-%d %H:%M", lambda d: d + dt.timedelta(minutes=1)), 19: ("%Y-%m-%d %H:%M:%S", lambda d: d + dt.timedelta(seconds=1))}


def _date_prefix_range(text):
    """[start, end) of the period that the text prefix of a formatted date / timestamp names ('2024-05' -> May 2024), or None.

    Used for substr(CAST(ts AS varchar), 1, n) = 'literal' and CAST(ts AS varchar) LIKE 'literal%' over a temporal column: the
    string comparison is the same as the range on the column. Only the prefix lengths in _DATE_PREFIXES are understood.
    """
    spec = _DATE_PREFIXES.get(len(text))
    if not spec:
        return None
    try:
        start = dt.datetime.strptime(text, spec[0])
    except ValueError:
        return None
    try:
        return start, spec[1](start)
    except (OverflowError, ValueError):
        return None


def _infinite(val, op):
    """For an infinite numeric bound: raise Implausible when no finite value satisfies `op val`, else return True (always true).

    x > inf, x >= inf, x = inf (and x < -inf...) hold for nothing; x < inf, x <> inf hold for every value. Returns False for finite
    values and for everything that is not a float.
    """
    if not isinstance(val, float) or math.isfinite(val):
        return False
    if math.isnan(val):
        return True
    if (val > 0 and op in ("gt", "ge", "eq")) or (val < 0 and op in ("lt", "le", "eq")):
        raise Implausible("%s %s holds for no value" % (op, val))
    return True


def _compare(table, column, ctype, kind, n, op, val, state):
    """Preds for `wrapped(column) op val`.

    `ctype` is the Trino type of the column ("varchar", "integer", "date", "timestamp(3)"...), `kind` / `n` come from _unwrap,
    `op` is eq / ne / ge / gt / le / lt (already flipped when the column was on the right, negated under NOT) and `val` the Python
    constant. `state` is _preds_raw's dict: "trivial" is set when the condition is always true (no Pred needed), "approx" when it
    was understood only in part.
      kind "id"      one Pred(op, val). A string compared with a date / timestamp column is parsed with parse_dt (unknown
                     formats -> no Pred); a string compared with a numeric column becomes int / float (not a number -> no Pred).
                     Datetime values on a varchar column (date(cr.creation_date) style) stay datetimes; satisfies handles them.
      kind "date"    date(col) op d, translated to bounds on the raw column with d0 = d at 00:00 and d1 = d0 + 1 day:
                     =  -> ge d0 and lt d1;  >= -> ge d0;  > -> ge d1;  <= -> lt d1;  < -> lt d0;  <> -> nothing.
      kind "year"    year(col) op y (y an int) with y0 = Jan 1 of y and y1 = Jan 1 of y + 1, same table as for "date". A year
                     outside YEAR_RANGE is Implausible when no real date satisfies the comparison (= 30000, > 3000, < 1000) and
                     gives no Pred when every real date does (< 30000, > 1000, <> anything).
      kind "substr"  substr(col, 1, n) = 'literal' with len(literal) == n -> like 'literal%' on a text column; a regex
                     '^<escaped literal>' when the literal holds % or _ (so they stay literal characters); over a temporal column
                     (substr of CAST(ts AS varchar)) the period the literal names (_date_prefix_range). Other ops / lengths -> nothing.
    Infinite numeric values (1e400): Implausible or always true (_infinite). Returns a list (possibly empty) of Preds without
    alias / ci / neg (set later by _preds_of and the walker).
    """
    temporal = _temporal(ctype)  # "timestamp(3)", "timestamp(3) with time zone"...
    if _infinite(val, op):
        state["trivial"] = True
        return []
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
        if isinstance(val, bool) or not isinstance(val, int):
            return []
        if val > YEAR_RANGE[1] or val < YEAR_RANGE[0]:
            late = val > YEAR_RANGE[1]
            if op == "eq" or (late and op in ("ge", "gt")) or (not late and op in ("le", "lt")):
                raise Implausible("year %s is out of range" % val)
            state["trivial"] = True  # every real date is before (or after) that year
            return []
        y0, y1 = dt.datetime(val, 1, 1), dt.datetime(val + 1, 1, 1)  # [y0, y1) is the whole calendar year
        return {"eq": [Pred(table, column, "ge", y0), Pred(table, column, "lt", y1)], "ge": [Pred(table, column, "ge", y0)],
                "gt": [Pred(table, column, "ge", y1)], "le": [Pred(table, column, "lt", y1)], "lt": [Pred(table, column, "lt", y0)]}.get(op, [])
    if kind == "substr":
        if op != "eq" or not isinstance(val, str) or len(val) != n:
            return []
        if temporal:
            rng = _date_prefix_range(val)
            return [Pred(table, column, "ge", rng[0]), Pred(table, column, "lt", rng[1])] if rng else []
        if "%" in val or "_" in val:
            return [Pred(table, column, "regex", "^" + re.escape(val))]
        return [Pred(table, column, "like", val + "%")]
    return []


# sqlglot comparison node -> Pred op code. Not / Like / In / Between / Is are handled by their own branches in _preds_raw.
_OPS = {exp.EQ: "eq", exp.NEQ: "ne", exp.GT: "gt", exp.GTE: "ge", exp.LT: "lt", exp.LTE: "le"}
# Operator seen from the other side: `5 < x` is `x > 5`. eq / ne are symmetric.
_FLIP = {"gt": "lt", "ge": "le", "lt": "gt", "le": "ge", "eq": "eq", "ne": "ne"}
# Operator under NOT: NOT (x < 5) is x >= 5 (for a non-NULL x, the only rows the filter keeps anyway).
_NEGATE = {"eq": "ne", "ne": "eq", "gt": "le", "ge": "lt", "lt": "ge", "le": "gt"}


def _conjuncts(node):
    """Yields the AND-ed terms of a condition: And chains (also parenthesised ones) are flattened, everything else is one term.

    `node` is a sqlglot condition or None (no WHERE / ON). An OR, a NOT or any other node is yielded whole, in left-to-right order.
    Iterative (an explicit stack), so chains of thousands of ANDs are fine.
    """
    if node is None:
        return
    stack = [node]
    while stack:
        n = stack.pop()
        while isinstance(n, exp.Paren) and isinstance(n.this, (exp.And, exp.Paren)):
            n = n.this
        if isinstance(n, exp.And):
            stack.append(n.right)  # pushed first, popped after the left side
            stack.append(n.left)
        else:
            yield n


def _or_branches(node):
    """The branches of an OR chain, left to right (parentheses around nested ORs are looked through); a non-OR node is one branch.

    Iterative (sqlglot builds left-deep Or trees, so a recursive walk would hit the recursion limit at about a thousand branches).
    """
    out, stack = [], [node]
    while stack:
        n = stack.pop()
        while isinstance(n, exp.Paren) and isinstance(n.this, (exp.Or, exp.Paren)):
            n = n.this
        if isinstance(n, exp.Or):
            stack.append(n.right)
            stack.append(n.left)
        else:
            out.append(n)
    return out


def _identity_eq(node):
    """True for `a.patient_ref = b.patient_ref` / `a.episode_ref = b.episode_ref` (two columns, same IDENTITY_COLUMNS name).

    Such a join or correlation is what grow's model does by construction (every row of the patient, forced rows in the main
    episode), so it is "understood" although it gives no Pred."""
    l, r = node.left, node.right
    return isinstance(node, exp.EQ) and isinstance(l, exp.Column) and isinstance(r, exp.Column) and l.name == r.name and l.name in IDENTITY_COLUMNS


def _age_target(expr, scope, columns, now):
    """((table, column) of the birth date, reference, form) when `expr` is an age in years, else None.

    `expr` is one side of a comparison (sqlglot node). Recognised shapes (form):
      date_diff('year', <birth>, <ref>)        "diff": whole years between the dates (sqlglot DateDiff: .expression is the start,
                                               .this the end); any unit whose name starts with YEAR.
      year(<ref>) - year(<birth>)              "year": the difference of the calendar years (one more than the age in whole years
                                               before the birthday).
    <birth> must resolve to a birth_date column. reference is ("const", datetime) for a constant (current_date, DATE '2020-01-01'...)
    or ("event", column node, (table, column, source)) for another date column of the scope (age at diagnosis / admission); an
    unresolvable column (a CTE column, for instance) or a non-datetime constant makes the expression unsupported.
    """
    if isinstance(expr, exp.DateDiff) and expr.args.get("unit") is not None and expr.args["unit"].name.upper().startswith("YEAR") \
            and isinstance(expr.expression, exp.Column):
        col, end, form = expr.expression, expr.this, "diff"
    elif isinstance(expr, exp.Sub) and isinstance(expr.this, exp.Year) and isinstance(expr.expression, exp.Year) \
            and isinstance(expr.expression.this, exp.Column):
        col, end, form = expr.expression.this, expr.this.this, "year"
    else:
        return None
    r = _resolve(col, scope, columns)
    if not r or r[1] != "birth_date":
        return None
    if isinstance(end, exp.Column):
        e = _resolve_src(end, scope, columns)
        if not e or e[1] == "birth_date":
            return None
        return r, ("event", end, e), form
    try:
        v = const(end, now)
    except NotConst:
        return None
    return (r, ("const", v), form) if isinstance(v, dt.datetime) else None


def _jan1(year):
    """January 1 of `year` (a datetime), or Implausible when the year leaves 1..9999."""
    if not 1 <= year <= 9999:
        raise Implausible("year %s is out of range" % year)
    return dt.datetime(year, 1, 1)


def _age_preds(birth, ref, form, op, n, now, ctx, state):
    """Preds on the birth-date column (and possibly on the event column) that make `age op n` true; age in whole years.

    `birth` = (table, column) of the birth date, `ref` / `form` from _age_target, `op` one of eq ge gt le lt (ne gives nothing),
    `n` the constant, `ctx` the walker context (its "window" gives the event dates of an age at an event; None in the pre-pass,
    which then skips ages at events), `state` _preds_raw's flags.
    The age is a whole number, so n is first turned into an integer range [k_lo, k_hi]: > n -> >= floor(n) + 1, >= n -> >= ceil(n),
    < n -> <= ceil(n) - 1, <= n -> <= floor(n), = n -> exactly n (a fractional n can never be equal: Implausible). Infinite n:
    Implausible or always true (_infinite). Event dates E lie in [lo, hi]: the reference itself for a constant, the window for an
    event. With born(E, k) = E minus k calendar years and Y(E) = the year of E:
      form "diff"   age >= k for every E   birth <= born(lo, k)
                    age <= k for every E   birth >  born(hi, k + 1)
                    age  = k               born(lo, k + 1) < birth <= born(hi, k)      (for an event: the age is possible only)
      form "year"   year diff >= k         birth <  Jan 1 of Y(lo) - k + 1
                    year diff <= k         birth >= Jan 1 of Y(hi) - k
                    year diff  = k         Jan 1 of Y(lo) - k <= birth < Jan 1 of Y(hi) - k + 1
    For a constant reference these are exact. For an event they are approximations (state["approx"]): the ranges hold for every
    event of the window, the equality only for some. When "age >= k at every event of the window" needs a birth more than MAX_AGE
    years before today but a later event in the window would allow it, the window is cut: a Pred "event column >= E'" is added,
    E' half-way between the earliest event that allows it and the last one, and the bound uses E' (age at event >= 112 is
    possible with an event late enough). A huge upper age (age < 30000) is always true;
    a huge lower age raises Implausible (born() leaves the calendar).
    """
    table, column = birth
    if isinstance(n, bool) or not isinstance(n, (int, float)) or op not in ("eq", "ge", "gt", "le", "lt"):
        return []
    if _infinite(n, op):
        state["trivial"] = True
        return []
    k_lo = {"gt": math.floor(n) + 1, "ge": math.ceil(n), "eq": n}.get(op)
    k_hi = {"lt": math.ceil(n) - 1, "le": math.floor(n), "eq": n}.get(op)
    if op == "eq":
        if n != int(n):
            raise Implausible("an age in whole years cannot be %s" % n)
        k_lo = k_hi = int(n)
    out = []
    if ref[0] == "const":
        lo = hi = ref[1]
    else:
        state["approx"] = True  # the event date is not known: sufficient (or merely possible) bounds
        if state.get("forbid") or ctx is None or ctx.get("window") is None:
            return []  # pre-pass, or a forbidden group: the bounds would forbid LESS than the query, so the condition is dropped
        ev_table, ev_column, ev_source = ref[2]
        lo, hi = ctx["window"](ev_table, ctx["inst"].get(ev_source, ""), ev_column)
    born = lambda e, k: _shift(e, -k, "year")
    floor = _add_months(_day(now), -12 * (MAX_AGE + 1))  # births on or before this day are older than MAX_AGE today
    if form == "diff":
        if op == "eq":
            return [Pred(table, column, "gt", born(lo, k_lo + 1)), Pred(table, column, "le", born(hi, k_hi))]
        if k_lo is not None:
            if ref[0] == "event" and born(lo, k_lo) <= floor < born(hi, k_lo):
                first = born(floor, -k_lo) + dt.timedelta(days=1)  # the earliest event that still leaves a birth after `floor`
                lo = _day(first + (hi - first) / 2)  # half-way to the last event, so the birth has room on both sides
                out.append(Pred(ref[2][0], ref[2][1], "ge", lo))
            out.append(Pred(table, column, "le", born(lo, k_lo)))
        else:
            try:
                out.append(Pred(table, column, "gt", born(hi, k_hi + 1)))
            except Implausible:  # an upper age beyond the calendar: every patient is younger
                state["trivial"] = True
        return out
    if op == "eq":
        return [Pred(table, column, "ge", _jan1(lo.year - k_lo)), Pred(table, column, "lt", _jan1(hi.year - k_hi + 1))]
    if k_lo is not None:
        if ref[0] == "event" and _jan1(lo.year - k_lo + 1) <= floor < _jan1(hi.year - k_lo + 1):
            first = floor.year + k_lo  # the earliest event year that still leaves a birth year after `floor`
            lo = _jan1(first + max(0, hi.year - first) // 2)  # half-way to the last event year
            out.append(Pred(ref[2][0], ref[2][1], "ge", lo))
        out.append(Pred(table, column, "lt", _jan1(lo.year - k_lo + 1)))
    else:
        try:
            out.append(Pred(table, column, "ge", _jan1(hi.year - k_hi)))
        except Implausible:
            state["trivial"] = True
    return out


def _span_target(expr, scope, columns, ctypes):
    """(table, end_column, start_column, unit) for date_diff('unit', start_col, end_col) over two temporal columns of one table instance.

    `expr` is one side of a comparison. Both arguments must be plain exp.Column nodes that resolve to the same SOURCE of the scope
    (two unqualified columns of one table qualify; a.end_date vs b.start_date of a self-join does not), and both must be date /
    timestamp columns. The unit is returned lower case with a trailing "s" stripped, and only when it is one of SPAN_UNITS (the
    units grow converts); date_diff('second' | 'millisecond' | 'quarter', ...) gives None, so it is not extracted at all. The
    argument order decides which column is the "end": date_diff('day', end_date, start_date) > 0 becomes a span on start_date
    (check_plausible rejects such reversed spans when they must be positive). Columns of two different tables (lab within N hours
    of admission) are not spans.
    """
    if not (isinstance(expr, exp.DateDiff) and expr.args.get("unit") is not None
            and isinstance(expr.this, exp.Column) and isinstance(expr.expression, exp.Column)):
        return None
    end, start = _resolve_src(expr.this, scope, columns), _resolve_src(expr.expression, scope, columns)  # sqlglot: this = end, expression = start
    if not end or not start or end[0] != start[0] or end[2] != start[2]:
        return None
    unit = expr.args["unit"].name.lower()
    unit = unit[:-1] if unit.endswith("s") else unit
    if unit not in SPAN_UNITS:
        return None
    ct = ctypes[end[0]]
    if not all(_temporal(c) for c in (ct[end[1]], ct[start[1]])):
        return None
    return end[0], end[1], start[1], unit


def _span_preds(sp, op, n, state):
    """[Pred span] for `date_diff(...) op n`, [] when n is not a number or when the bound is always true.

    `sp` comes from _span_target. Infinite n: Implausible or always true (_infinite). An upper bound (lt / le) longer than
    MAX_SPAN_DAYS holds for every clinical duration and gives no Pred (grow.force_span would otherwise stretch the row to it).
    """
    if isinstance(n, bool) or not isinstance(n, (int, float)):
        return []
    if _infinite(n, op):
        state["trivial"] = True
        return []
    if op in ("lt", "le") and n * SPAN_UNITS[sp[3]] > MAX_SPAN_DAYS:
        state["trivial"] = True
        return []
    return [Pred(sp[0], sp[1], "span", (sp[2], sp[3], op, n))]


def _preds_of(node, scope, columns, ctypes, now, ctx=None, negate=False, forbid=False):
    """(Preds, exact) of one conjunct `node` (a sqlglot condition) in `scope`, with ci and alias filled in (neg is set later).

    `ctx` is the walker's per-scope context: "inst" {source name: alias}, "nullable" (source names on the outer side of an outer
    join) and "window" (event dates for ages at an event); None means "no instances known". `negate` reads the condition under a
    NOT. `forbid` says the conjunct belongs to a forbidden group: an age at an event is then dropped (not exact), because its
    bounds, made to hold for every event date, would forbid LESS than the query does. Calls _preds_raw, then:
      case   when the column side was under lower() / upper(), string literals are checked against it: a literal that the
             function can never produce makes eq / like / in impossible (Implausible; in keeps its possible values) and ne /
             nlike / nin always true (no Pred, or fewer values); otherwise eq ne in nin like nlike regex nregex get ci=True.
      alias  for each Pred, the first exp.Column of the conjunct (in find_all order) that resolves to (p.table, p.column) gives
             its source; the source's alias comes from ctx["inst"] ("" when unknown).
      outer  isnull on a column of a nullable source is dropped ("no matching row", not "a row with NULL"); notnull on an
             IDENTITY_COLUMNS column of a joined source is dropped (always true).
      range  datetime values outside YEAR_RANGE: always-true bounds are dropped, impossible ones raise Implausible (_year_range).
    exact is True when the Preds say exactly what the conjunct says (also when nothing was needed: an identity correlation or an
    always-true bound) and False when the conjunct was ignored or approximated; the walker marks forbidden groups partial on False.
    Implausible propagates from _preds_raw and from the checks above.
    """
    ctx = ctx or {"inst": {}, "nullable": set(), "window": None}
    state = {"case": None, "approx": False, "trivial": False, "forbid": forbid}
    out = _preds_raw(node, scope, columns, ctypes, now, state, ctx, negate)
    if state["case"]:
        out = _case_preds(out, state["case"], state)
    tagged = []
    for p in out:
        src = None
        for col in node.find_all(exp.Column):
            r = _resolve_src(col, scope, columns)
            if r and (r[0], r[1]) == (p.table, p.column):
                src = r[2]
                break
        if p.op == "isnull" and src in ctx["nullable"]:
            state["approx"] = True  # x.col IS NULL on an outer-joined x: "x has no matching row" cannot be a positive Pred
            continue
        if p.op == "notnull" and p.column in IDENTITY_COLUMNS and src not in ctx["nullable"]:
            state["trivial"] = True  # every joined row has its ids
            continue
        tagged.append(dataclasses.replace(p, alias=ctx["inst"].get(src, "")))
    tagged = _year_range(tagged, state)
    exact = not state["approx"] and (bool(tagged) or state["trivial"])
    return tagged, exact


def _case_preds(preds, case, state):
    """Preds of a conjunct whose column side is under lower() / upper() (`case`), with ci set and impossible literals handled.

    lower() only produces strings equal to their lower-case form (upper() to their upper-case form). A literal / LIKE pattern that is
    not (wildcards are not letters, so they never count) can never match: eq / like -> Implausible, ne / nlike -> always true (the
    Pred is dropped, state["trivial"]), in / nin keep their possible values (an in with none left is Implausible, a nin with none left
    is dropped). Regex patterns are not checked (classes such as [Nn] make it unreliable) and only get ci.
    """
    fits = (lambda s: s == s.lower()) if case == "lower" else (lambda s: s == s.upper())
    out = []
    for p in preds:
        if p.op not in ("eq", "ne", "in", "nin", "like", "nlike", "regex", "nregex"):
            out.append(p)
            continue
        if p.op in ("eq", "like", "ne", "nlike") and isinstance(p.value, str) and not fits(p.value):
            if p.op in ("eq", "like"):
                raise Implausible("%s(%s.%s) never matches %r" % (case, p.table, p.column, p.value))
            state["trivial"] = True
            continue
        if p.op in ("in", "nin"):
            vals = tuple(v for v in p.value if not isinstance(v, str) or fits(v))
            if not vals:
                if p.op == "in":
                    raise Implausible("%s(%s.%s) never matches any of %r" % (case, p.table, p.column, p.value))
                state["trivial"] = True
                continue
            p = dataclasses.replace(p, value=vals)
        out.append(dataclasses.replace(p, ci=True))
    return out


def _year_range(preds, state):
    """`preds` with YEAR_RANGE applied to their datetime values (C15: a far bound is not "out of range" when every date meets it).

    Per Pred with a datetime value outside YEAR_RANGE: ge / gt above the range and le / lt below it hold for no real date ->
    Implausible; ge / gt below and le / lt above hold for every real date -> dropped (state["trivial"]); eq -> Implausible; in keeps
    its values inside the range (none left -> Implausible); ne / nin drop the values outside (always true for them).
    """
    out = []
    lo_y, hi_y = YEAR_RANGE
    for p in preds:
        vals = p.value if isinstance(p.value, tuple) else (p.value,)
        bad = [v for v in vals if isinstance(v, dt.datetime) and not lo_y <= v.year <= hi_y]
        if not bad:
            out.append(p)
            continue
        if p.op in ("in", "nin"):
            keep = tuple(v for v in vals if not (isinstance(v, dt.datetime) and not lo_y <= v.year <= hi_y))
            if not keep and p.op == "in":
                raise Implausible("%s.%s: date %s is out of range" % (p.table, p.column, bad[0].date()))
            if keep:
                out.append(dataclasses.replace(p, value=keep))
            else:
                state["trivial"] = True
            continue
        late = bad[0].year > hi_y
        if p.op == "eq" or (late and p.op in ("ge", "gt")) or (not late and p.op in ("le", "lt")):
            raise Implausible("%s.%s: date %s is out of range" % (p.table, p.column, bad[0].date()))
        state["trivial"] = True  # ne, an upper bound after every real date or a lower bound before every real date
    return out


def _preds_raw(node, scope, columns, ctypes, now, state, ctx, negate=False):
    """Preds (without alias / neg) for one conjunct, by sqlglot node type; [] for anything unsupported.

    `negate` is True when the conjunct is read under a NOT (Not nodes toggle it; Paren is looked through). Branches, in order:
      EQ / NEQ / GT / GTE / LT / LTE  the operator is negated under NOT (_NEGATE); then
                                      1) a span on either side (date_diff over two columns of one source; not for <>),
                                      2) an age on either side (_age_target -> _age_preds on birth_date),
                                      3) `a.patient_ref = b.patient_ref` style identity correlations: no Pred, understood
                                         (state["trivial"]),
                                      4) column (possibly wrapped) on the left and a constant on the right, else the reverse with
                                         the operator flipped -> _compare. Both sides columns -> const raises NotConst -> [].
      Between                         age BETWEEN a AND b -> age ge a + age le b; column BETWEEN -> _compare ge low + le high.
                                      NOT BETWEEN (an OR) gives []. date_diff(...) BETWEEN is neither an age (unless unit year)
                                      nor a span: [].
      In                              literal list over an "id" column -> in, or nin under NOT; strings are converted for numeric
                                      columns (int / float) and temporal ones (parse_dt); infinite numbers are dropped. IN
                                      (subquery) has no .expressions -> [] (the walker reads subqueries itself).
      Like / ILike                    like / nlike (sqlglot's x NOT LIKE y is Like(negate=True), combined with `negate`). Over a
                                      temporal column, like 'YYYY-MM%' (CAST(ts AS varchar) LIKE ...) is the period it names
                                      (_date_prefix_range), anything else on a temporal column is []. ILIKE (not Trino) is
                                      case-sensitive here. LIKE ... ESCAPE parses as Escape and gives [].
      RegexpLike                      regex / nregex (not on temporal columns).
      Is NULL                         isnull / notnull.
    Only "id" kinds are accepted for IN / LIKE / regexp_like / IS NULL; date()/year()/substr() there give [].
    `state` is a dict shared with _preds_of: target() records in state["case"] the case function of the column side; "trivial" and
    "approx" flags come from the helpers. NotConst, KeyError, ValueError, AttributeError, TypeError and OverflowError are swallowed
    ([]): non-constant operand, unknown type, bad number. Implausible is NOT swallowed (year out of range, date shift overflow,
    impossible age...).
    """
    def target(expr):
        """(table, column, kind, n) for the column side `expr`, or None; also records lower()/upper() in state["case"]."""
        u = _unwrap(expr)
        if not u:
            return None
        r = _resolve(u[0], scope, columns)
        if r:
            state["case"] = u[3]  # last resolved target wins (only one column side per conjunct in practice)
        return (r[0], r[1], u[1], u[2]) if r else None

    while isinstance(node, (exp.Not, exp.Paren)):
        negate = negate != isinstance(node, exp.Not)
        node = node.this
    try:
        if isinstance(node, tuple(_OPS)):
            op = _OPS[type(node)]
            if negate:
                op = _NEGATE[op]
            sp = _span_target(node.left, scope, columns, ctypes)
            if sp and op != "ne":
                return _span_preds(sp, op, const(node.right, now), state)
            sp = _span_target(node.right, scope, columns, ctypes)
            if sp and op != "ne":  # N op date_diff(...): flip the operator so the span reads date_diff(...) op N
                return _span_preds(sp, _FLIP[op], const(node.left, now), state)
            a = _age_target(node.left, scope, columns, now)
            if a:
                return _age_preds(a[0], a[1], a[2], op, const(node.right, now), now, ctx, state)
            a = _age_target(node.right, scope, columns, now)
            if a:
                return _age_preds(a[0], a[1], a[2], _FLIP[op], const(node.left, now), now, ctx, state)
            if op == "eq" and _identity_eq(node):
                state["trivial"] = True  # a join / correlation on patient_ref or episode_ref: what grow does by construction
                return []
            t, v = target(node.left), None
            if t:
                v = const(node.right, now)  # NotConst here (column = column) ends the branch with []
            else:
                t = target(node.right)
                if not t:
                    return []
                v, op = const(node.left, now), _FLIP[op]
            return _compare(t[0], t[1], ctypes[t[0]][t[1]], t[2], t[3], op, v, state)
        if isinstance(node, exp.Between):
            if negate:
                return []  # NOT BETWEEN is an OR of two ranges
            a = _age_target(node.this, scope, columns, now)
            if a:
                return (_age_preds(a[0], a[1], a[2], "ge", const(node.args["low"], now), now, ctx, state)
                        + _age_preds(a[0], a[1], a[2], "le", const(node.args["high"], now), now, ctx, state))
            t = target(node.this)
            if not t:
                return []
            lo, hi = const(node.args["low"], now), const(node.args["high"], now)  # bounds must both be constants
            ct = ctypes[t[0]][t[1]]
            return _compare(t[0], t[1], ct, t[2], t[3], "ge", lo, state) + _compare(t[0], t[1], ct, t[2], t[3], "le", hi, state)
        if isinstance(node, exp.In):
            t = target(node.this)
            if not t or t[2] != "id" or not node.expressions:  # no .expressions: IN (subquery) or IN UNNEST(...)
                return []
            ct = ctypes[t[0]][t[1]]
            vals = [const(e, now) for e in node.expressions]
            if ct in NUMERIC:  # '1' -> 1, '1.5' -> 1.5; a non-number raises ValueError -> []
                vals = [float(v) if isinstance(v, str) and "." in v else int(v) if isinstance(v, str) else v for v in vals]
                vals = [v for v in vals if not (isinstance(v, float) and not math.isfinite(v))]
            elif _temporal(ct):
                vals = [parse_dt(v) if isinstance(v, str) else v for v in vals]  # an unknown format raises NotConst -> []
            if not vals:
                if negate:
                    state["trivial"] = True
                    return []
                raise Implausible("%s.%s IN (...) lists no possible value" % (t[0], t[1]))
            return [Pred(t[0], t[1], "nin" if negate else "in", tuple(vals))]
        if isinstance(node, (exp.Like, exp.ILike)):
            t = target(node.this)
            pat = const(node.expression, now)
            neg = bool(node.args.get("negate")) != negate  # sqlglot parses x NOT LIKE y as Like(negate=True)
            if not t or t[2] != "id" or not isinstance(pat, str):
                return []
            if _temporal(ctypes[t[0]][t[1]]):
                m = re.fullmatch(r"([^%_]*)%", pat)
                rng = _date_prefix_range(m.group(1)) if m and not neg else None
                return [Pred(t[0], t[1], "ge", rng[0]), Pred(t[0], t[1], "lt", rng[1])] if rng else []
            return [Pred(t[0], t[1], "nlike" if neg else "like", pat)]
        if isinstance(node, exp.RegexpLike):
            t = target(node.this)
            pat = const(node.expression, now)
            if not t or t[2] != "id" or not isinstance(pat, str) or _temporal(ctypes[t[0]][t[1]]):
                return []
            return [Pred(t[0], t[1], "nregex" if negate else "regex", pat)]
        if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):  # sqlglot: x IS NOT NULL = Not(Is(x, Null))
            t = target(node.this)
            return [Pred(t[0], t[1], "notnull" if negate else "isnull")] if t and t[2] == "id" else []
    except (NotConst, KeyError, ValueError, AttributeError, TypeError, OverflowError):
        return []
    return []


# ------------------------------------------------------------------ walking the scopes
class _Sink:
    """Where the Preds of the conditions being read go: the query's positive filters, one forbidden group, or one alternative.

    negated  the content is forbidden (a group, or an alternative inside a group);
    branch   one alternative of an OR / UNION (negations cannot be attached to it);
    gid      the id of a forbidden group ("" otherwise);
    preds    Preds of plain conjuncts; ors  one entry per OR / UNION read into this sink, each a list of _Sink alternatives;
    dropped  a condition was ignored or approximated (for a group: it is broader than the query's negation -> partial);
    void     a conjunct can never hold (an impossible alternative; a group that forbids nothing);
    keys     (table, alias) of the instances that carry the patient key, for the "any" Pred of a group without Preds.
    """

    def __init__(self, negated=False, branch=False, gid=""):
        self.negated, self.branch, self.gid = negated, branch, gid
        self.preds, self.ors, self.keys = [], [], []
        self.dropped = self.void = False


def _expand(sink):
    """The content of `sink` as a disjunction: [(preds, dropped, void, keys)], one entry per combination of its ORs' alternatives.

    NOT EXISTS (A AND (X OR Y)) is (A AND X) OR (A AND Y) under the NOT; a positive alternative with a nested OR becomes several
    alternatives the same way. At most MAX_BRANCHES combinations: an OR that would exceed it is dropped (marked in `dropped`).
    """
    combos = [(list(sink.preds), sink.dropped, sink.void, list(sink.keys))]
    for entry in sink.ors:
        options = [o for b in entry for o in _expand(b)]
        if not options:
            continue
        if len(combos) * len(options) > MAX_BRANCHES:
            combos = [(ps, True, v, ks) for ps, _d, v, ks in combos]
            continue
        combos = [(ps + ops, d or od, v or ov, ks + oks) for ps, d, v, ks in combos for ops, od, ov, oks in options]
    return combos


class _Walker:
    """One extract call: walks the scopes from the root, collecting positive Preds, alternatives and forbidden groups.

    State: `alias_of` {instance key: alias} and `count` {table: instances named so far} (Pred.alias), `groups` (forbidden-group
    sinks in creation order, numbered by `n`), `stack` (scopes being read: a recursive CTE is not followed into itself), `by_expr`
    {id of a scope's expression: Scope} (to find the scope of an EXISTS / IN subquery) and `scope_no` (traversal index of each
    scope, used in instance paths). Instance keys are "<path>:<source name>", the path being the chain of references that led to
    the scope ("/<cte or derived alias>", "/#<scope number>" for a subquery, "/u<k>" for a set-operation branch), so a CTE referenced
    twice gives two instances and every key is the same for every parse of the same SQL.
    """

    def __init__(self, root, columns, ctypes, now):
        self.root, self.columns, self.ctypes, self.now = root, columns, ctypes, now
        scopes = list(root.traverse())
        self.scope_no = {id(s): i for i, s in enumerate(scopes)}
        self.by_expr = {id(s.expression): s for s in scopes}
        self.alias_of, self.count, self.groups, self.n, self.stack = {}, {}, [], 0, set()
        self.pos = _Sink()

    # -- instances and groups
    def register(self, table, key):
        """Alias of the instance `key` of `table`: "" for the first instance of a table (and always for PER_PATIENT), "#k" after."""
        if key not in self.alias_of:
            if table in PER_PATIENT:
                self.alias_of[key] = ""
            else:
                k = self.count.get(table, 0)
                self.count[table] = k + 1
                self.alias_of[key] = "" if k == 0 else "#%d" % k
        return self.alias_of[key]

    def group(self, prefix):
        """A new forbidden-group sink with id "<prefix><k>" (k counts groups in walking order)."""
        self.n += 1
        g = _Sink(negated=True, gid="%s%d" % (prefix, self.n))
        self.groups.append(g)
        return g

    def key_from_col(self, scope, path, col):
        """(table, alias) of the base instance a column of `scope` comes from, following CTEs / derived tables; None if unknown."""
        r = _resolve_src(col, scope, self.columns)
        if r:
            return r[0], self.alias_of.get("%s:%s" % (path, r[2]), "")
        sel = _selected(scope)
        if col.table:
            src = sel.get(col.table)
            return self.key_of(src, "%s/%s" % (path, col.table), col.name) if isinstance(src, Scope) else None
        cands = [(name, s) for name, s in sel.items() if isinstance(s, Scope) and (_source_columns(s) is None or col.name in _source_columns(s))]
        return self.key_of(cands[0][1], "%s/%s" % (path, cands[0][0]), col.name) if len(cands) == 1 else None

    def key_of(self, scope, path, name):
        """(table, alias) behind the output column `name` of `scope` (a SELECT, or the first branch of a set operation), or None."""
        e = scope.expression
        if isinstance(e, _SETOP):
            br = _setop_scopes(scope)
            return self.key_of(br[0], path + "/u0", name) if br else None
        if not isinstance(e, exp.Select):
            return None
        for proj in e.expressions:
            node = proj.this if isinstance(proj, exp.Alias) else proj
            if isinstance(node, exp.Star) and len(_selected(scope)) == 1:
                (src_name, src), = _selected(scope).items()
                if isinstance(src, exp.Table):
                    return src.name, self.alias_of.get("%s:%s" % (path, src_name), "")
                return self.key_of(src, "%s/%s" % (path, src_name), name)
            if proj.alias_or_name == name and isinstance(node, exp.Column):
                return self.key_from_col(scope, path, node)
        return None

    # -- scopes
    def visit(self, scope, sink, path, key_col=None, corr=False):
        """Reads `scope` into `sink`. `key_col`: for the subquery of a NOT IN / EXCEPT / anti-joined CTE, the output column that
        carries the patient key; `corr`: for the subquery of a NOT EXISTS, the patient key is the inner side of its correlations.
        Either way the key instance is recorded in sink.keys (per alternative for a UNION)."""
        e = scope.expression
        if isinstance(e, _SETOP):
            br = _setop_scopes(scope)
            if len(br) != 2:
                sink.dropped = True
                return
            if isinstance(e, exp.Intersect):
                if sink.negated:  # NOT (A AND B): forbidding A alone is enough (and broader)
                    self.visit(br[0], sink, path + "/u0", key_col, corr)
                    sink.dropped = True
                else:
                    self.visit(br[0], sink, path + "/u0", key_col, corr)
                    self.visit(br[1], sink, path + "/u1", key_col, corr)
            elif isinstance(e, exp.Except):
                self.visit(br[0], sink, path + "/u0", key_col, corr)
                col = _first_output(br[1])
                if sink.negated or sink.branch:
                    sink.dropped = True  # A EXCEPT B under a negation or inside one alternative cannot be expressed
                elif col in PATIENT_KEYS:
                    g = self.group("x")
                    g.dropped = col not in IDENTITY_COLUMNS
                    self.visit(br[1], g, path + "/u1", col)
            else:  # UNION [ALL]: alternatives (a split of the group when negated)
                entry = []
                for k, s in enumerate(br):
                    b = _Sink(negated=sink.negated, branch=True)
                    self.visit(s, b, "%s/u%d" % (path, k), key_col, corr)
                    entry.append(b)
                sink.ors.append(entry)
            return
        if isinstance(e, exp.Select):
            self.visit_select(scope, sink, path, key_col, corr)
        elif isinstance(e, exp.Lateral):  # CROSS JOIN LATERAL (SELECT ...): the subquery is the only own source of the scope
            own = {n: s for n, s in scope.sources.items() if n not in scope.lateral_sources and n not in scope.cte_sources}
            for name, src in own.items():
                if isinstance(src, Scope):
                    self.visit(src, sink, "%s/%s" % (path, name or "lateral"), key_col, corr)
        # anything else (UNNEST, VALUES...) has no filters to read

    def visit_select(self, scope, sink, path, key_col=None, corr=False):
        """Reads one SELECT scope: instances, joins, sources that are scopes, anti-joins and every WHERE / inner ON conjunct
        (`key_col` / `corr`: see visit)."""
        if id(scope) in self.stack:  # WITH RECURSIVE: the CTE refers to itself
            sink.dropped = True
            return
        self.stack.add(id(scope))
        try:
            sel = scope.expression
            selected = _selected(scope)
            inst = {name: self.register(src.name, "%s:%s" % (path, name))
                    for name, src in selected.items() if isinstance(src, exp.Table) and src.name in self.columns}
            where = list(_conjuncts(sel.args["where"].this)) if sel.args.get("where") else []
            joins = sel.args.get("joins") or []
            nullable, anti, modes = self.join_roles(sel, scope, where, selected)
            ctx = {"inst": inst, "nullable": nullable, "window": None}
            for name, src in selected.items():  # CTEs and derived tables of an inner join: their filters are this patient's too
                if isinstance(src, Scope) and name not in nullable and name not in anti:
                    self.visit(src, sink, "%s/%s" % (path, name))
            items = [c for c in where if not any(c is a for a in anti.values())]
            for j, mode in zip(joins, modes):
                if mode == "inner" and j.args.get("on") is not None:
                    items += list(_conjuncts(j.args["on"]))
            ctx["window"] = self.event_window(items, scope, ctx)
            for j, mode in zip(joins, modes):
                if mode == "anti":
                    name = j.this.alias_or_name
                    self.anti_join(scope, sink, path, ctx, name, anti[name], j, selected[name])
            for c in items:
                self.handle(c, scope, sink, path, ctx)
            if key_col:
                sink.keys.append(self.key_of(scope, path, key_col))
            if corr:
                sink.keys += [self.key_from_col(s, p, c) for s, p, c in self.correlations(scope, path)]
        finally:
            self.stack.discard(id(scope))

    def join_roles(self, sel, scope, where, selected):
        """(nullable sources, {anti-joined source: its IS NULL conjunct}, mode of every join) for one SELECT.

        Modes, in join order: "inner" (inner / cross joins, and outer joins made inner by a null-rejecting top-level WHERE conjunct
        on their outer side: the ON is read like WHERE), "anti" (LEFT JOIN b with a top-level WHERE `b.<col> IS NULL` and no
        null-rejecting conjunct on b) and "outer" (the ON only decides which rows match; the outer side's sources are nullable).
        LEFT JOIN b: b is the outer side; RIGHT JOIN b: every source before it; FULL JOIN: both, inner only when both sides are
        required by WHERE.
        """
        frm = _from_of(sel)
        names = [frm.this.alias_or_name] if frm is not None else []
        required = set()  # sources whose rows some top-level WHERE conjunct needs (a NULL row would make it false)
        is_null = {}
        for c in where:
            if _null_rejecting(c):
                required |= self.sources_in(c, scope)
            if isinstance(c, exp.Is) and isinstance(c.expression, exp.Null) and isinstance(c.this, exp.Column) and c.this.table in selected:
                is_null.setdefault(c.this.table, c)
        nullable, anti, modes = set(), {}, []
        for j in sel.args.get("joins") or []:
            name = j.this.alias_or_name
            side = (j.side or "").upper()
            before = set(names)
            names.append(name)
            if side == "LEFT":
                if name in is_null and name not in required:
                    modes.append("anti")
                    anti[name] = is_null[name]
                elif name in required:
                    modes.append("inner")
                else:
                    modes.append("outer")
                    nullable.add(name)
            elif side == "RIGHT":
                if before & required:
                    modes.append("inner")
                else:
                    modes.append("outer")
                    nullable |= before
            elif side == "FULL":
                if name in required and before & required:
                    modes.append("inner")
                else:
                    modes.append("outer")
                    nullable |= before | {name}
            else:
                modes.append("inner")
        return nullable, anti, modes

    def sources_in(self, node, scope):
        """Names of the sources of `scope` that the columns of `node` belong to (qualified, or unqualified and resolvable)."""
        sel = _selected(scope)
        out = set()
        for col in node.find_all(exp.Column):
            if col.table:
                if col.table in sel:
                    out.add(col.table)
            else:
                r = _resolve_src(col, scope, self.columns)
                if r:
                    out.add(r[2])
        return out

    def event_window(self, items, scope, ctx):
        """Function (table, alias, column) -> (first, last) event date for an age at that event, from the conjuncts `items`.

        A pre-pass over the scope's own conjuncts (ages at events skipped) collects the datetime bounds of every column; the
        window of a column is those bounds, completed with `now` (last) and last - DATA_YEARS years (first).
        """
        bounds = {}
        pre = dict(ctx, window=None)
        for c in items:
            try:
                ps, _ = _preds_of(c, scope, self.columns, self.ctypes, self.now, pre)
            except Implausible:
                continue
            for p in ps:
                if isinstance(p.value, dt.datetime) and p.op in ("ge", "gt", "le", "lt", "eq"):
                    lo, hi = bounds.get((p.table, p.alias, p.column), (None, None))
                    if p.op in ("ge", "gt", "eq"):
                        lo = p.value if lo is None else max(lo, p.value)
                    if p.op in ("le", "lt", "eq"):
                        hi = p.value if hi is None else min(hi, p.value)
                    bounds[(p.table, p.alias, p.column)] = (lo, hi)
        now = self.now

        def window(table, alias, column):
            """(first, last) possible date of that event column: its bounds in the scope, else the last DATA_YEARS years (from
            the day of the last event at 00:00)."""
            lo, hi = bounds.get((table, alias, column), (None, None))
            hi = now if hi is None else min(hi, now)
            lo = _add_months(_day(hi), -12 * DATA_YEARS) if lo is None else lo
            return lo, max(lo, hi)
        return window

    def anti_join(self, scope, sink, path, ctx, name, isnull_c, join, src):
        """LEFT JOIN `name` ... WHERE name.col IS NULL: the patient must have no row of `name` that matches the ON conditions.

        Only when the ON correlates `name` with another source through PATIENT_KEYS (otherwise it is not about the patient's rows,
        e.g. a code missing from a dictionary, and it is ignored), and only from a sink that can hold groups (the positive sink): in
        a group or an alternative the negation is dropped. ON conjuncts that only use `name` go to the group; the identity
        correlation is understood; conditions on the preserved side and other correlations are dropped (partial). A CTE / derived
        table `name` is read into the group. When the IS NULL column is not a key, a matching row with that column NULL still
        passes, so the group also requires it NOT NULL.
        """
        on = list(_conjuncts(join.args.get("on")))
        corr = [c for c in on if isinstance(c, exp.EQ) and isinstance(c.left, exp.Column) and isinstance(c.right, exp.Column)
                and {c.left.table == name, c.right.table == name} == {True, False} and c.left.name in PATIENT_KEYS and c.right.name in PATIENT_KEYS]
        if not corr or sink.negated or sink.branch:
            sink.dropped = True
            return
        g = self.group("a")
        mine = [x for c in corr for x in (c.left, c.right) if x.table == name]
        g.dropped = not any(x.name in IDENTITY_COLUMNS for x in mine)
        if isinstance(src, exp.Table):
            g.keys.append((src.name, ctx["inst"].get(name, "")))
        else:
            self.visit(src, g, "%s/%s" % (path, name), mine[0].name)
        for c in on:
            if any(c is x for x in corr):
                continue
            srcs = self.sources_in(c, scope)
            if srcs and srcs <= {name}:
                self.handle(c, scope, g, path, ctx)
            else:
                g.dropped = True  # a condition on the preserved side, or a correlation through another column
        col = isnull_c.this
        if isinstance(src, exp.Table) and col.name not in PATIENT_KEYS and col.name not in {x.name for c in on for x in c.find_all(exp.Column)}:
            r = _resolve_src(col, scope, self.columns)
            if r:
                g.preds.append(Pred(r[0], r[1], "notnull", alias=ctx["inst"].get(name, "")))

    def correlations(self, scope, path):
        """[(select scope, its path, inner column)] for `inner = outer` equalities between a column of the subquery and a column of
        an outer query, both PATIENT_KEYS, in the WHERE / inner ON of the subquery (and of its set-operation branches)."""
        e = scope.expression
        if isinstance(e, _SETOP):
            return [x for k, s in enumerate(_setop_scopes(scope)) for x in self.correlations(s, "%s/u%d" % (path, k))]
        if not isinstance(e, exp.Select):
            return []
        sel = _selected(scope)
        conds = list(_conjuncts(e.args["where"].this)) if e.args.get("where") else []
        conds += [c for j in e.args.get("joins") or [] if not j.side and j.args.get("on") is not None for c in _conjuncts(j.args["on"])]
        out = []
        for c in conds:
            while isinstance(c, exp.Paren):
                c = c.this
            if isinstance(c, exp.EQ) and isinstance(c.left, exp.Column) and isinstance(c.right, exp.Column):
                for inner, outer in ((c.left, c.right), (c.right, c.left)):
                    is_inner = (inner.table in sel) if inner.table else True
                    is_outer = bool(outer.table) and outer.table not in sel
                    if is_inner and is_outer and inner.name in PATIENT_KEYS and outer.name in PATIENT_KEYS:
                        out.append((scope, path, inner))
                        break
        return out

    def subquery(self, node, negated, scope, sink, path):
        """EXISTS (...) / <key> IN (SELECT ...) used as a conjunct, `negated` when an odd number of NOTs surrounds it.

        The subquery must be about the patient's rows: IN needs a PATIENT_KEYS column on its left, EXISTS a PATIENT_KEYS
        correlation (C14: d.code NOT IN (SELECT code ...) is about codes of the whole warehouse); otherwise it is ignored (dropped).
        Positive: read into the same sink (its filters are conditions of the same patient, or of the same group). Negated from the
        positive sink: a new group "n<k>" (partial when the key is not an identity column); negated inside a group (a double
        negation) or inside an alternative: dropped.
        """
        sub_expr = node.this if isinstance(node, exp.Exists) else node.args["query"]
        while isinstance(sub_expr, (exp.Subquery, exp.Paren)):
            sub_expr = sub_expr.this
        sub = self.by_expr.get(id(sub_expr))
        if sub is None:
            sink.dropped = True
            return
        spath = "%s/#%d" % (path, self.scope_no[id(sub)])
        if isinstance(node, exp.In):
            left = node.this
            while isinstance(left, exp.Paren):
                left = left.this
            if not (isinstance(left, exp.Column) and left.name in PATIENT_KEYS):
                sink.dropped = True
                return
            key_col = _first_output(sub)
            key_col = left.name if key_col in (None, "*") else key_col  # SELECT * FROM ...: the column has the IN's name
            exact = left.name in IDENTITY_COLUMNS
        else:
            corr = self.correlations(sub, spath)
            if not corr:
                sink.dropped = True
                return
            key_col, exact = None, any(c.name in IDENTITY_COLUMNS for _s, _p, c in corr)
        if not negated:
            self.visit(sub, sink, spath)
            return
        if sink.negated or sink.branch:
            sink.dropped = True
            return
        g = self.group("n")
        g.dropped = not exact
        self.visit(sub, g, spath, key_col, corr=key_col is None)

    def handle(self, c, scope, sink, path, ctx, negated=False):
        """Reads one condition `c` of `scope` into `sink` (`negated`: it is under an odd number of NOTs).

        NOTs and parentheses are peeled off first. EXISTS / IN (subquery) -> subquery(). AND -> its conjuncts (under NOT: an OR of
        the negated conjuncts). OR -> an alternatives entry of the sink, one _Sink per branch (under NOT: the negated branches are
        conjuncts). Anything else -> _preds_of; exact=False marks the sink dropped. An Implausible from a conjunct propagates from
        the positive sink and voids a group or an alternative.
        """
        node = c
        while isinstance(node, (exp.Paren, exp.Not)):
            negated = negated != isinstance(node, exp.Not)
            node = node.this
        if isinstance(node, exp.Exists) or (isinstance(node, exp.In) and node.args.get("query") is not None):
            self.subquery(node, negated, scope, sink, path)
            return
        if isinstance(node, exp.And):
            if negated:  # NOT (a AND b) = NOT a OR NOT b
                self.alternatives([(x, True) for x in _conjuncts(node)], scope, sink, path, ctx)
            else:
                for x in _conjuncts(node):
                    self.handle(x, scope, sink, path, ctx)
            return
        if isinstance(node, exp.Or):
            if negated:  # NOT (a OR b) = NOT a AND NOT b
                for x in _or_branches(node):
                    self.handle(x, scope, sink, path, ctx, True)
            else:
                self.alternatives([(x, False) for x in _or_branches(node)], scope, sink, path, ctx)
            return
        try:
            ps, exact = _preds_of(node, scope, self.columns, self.ctypes, self.now, ctx, negated, sink.negated)
        except Implausible:
            if sink.negated or sink.branch:
                sink.void = True  # an alternative that can never hold / a forbidden conjunction that never matches
                return
            raise
        sink.preds += ps
        if not exact:
            sink.dropped = True

    def alternatives(self, branches, scope, sink, path, ctx):
        """Adds one OR entry to `sink`: every (condition, negated) of `branches` read into its own alternative sink."""
        entry = []
        for x, neg in branches:
            b = _Sink(negated=sink.negated, branch=True)
            self.handle(x, scope, b, path, ctx, neg)
            entry.append(b)
        sink.ors.append(entry)

    # -- result
    def finish(self):
        """(preds, alts): the positive Preds plus the materialised forbidden groups, and the raw alternatives of the positive sink.

        Groups: one per combination of their alternatives (_expand); void combinations are skipped; a combination without Preds
        gets Pred(<key table>, "patient_ref", "any") on its first known key instance (none known -> it forbids nothing and is
        skipped); partial = dropped, or the Preds and keys span more than one table. Alternatives: one raw entry per OR / UNION of
        the positive sink, each branch a list of Preds, [] (nothing extractable) or None (impossible).
        """
        preds = list(self.pos.preds)
        for g in self.groups:
            combos = _expand(g)
            for k, (ps, dropped, void, keys) in enumerate(combos):
                if void:
                    continue
                gid = g.gid if len(combos) == 1 else "%s.%d" % (g.gid, k)
                ps = list(dict.fromkeys(ps))
                keys = [x for x in keys if x]
                if not ps:
                    if not keys:
                        continue
                    ps = [Pred(keys[0][0], "patient_ref", "any", alias=keys[0][1])]
                partial = dropped or len({p.table for p in ps} | {t for t, _a in keys}) > 1
                preds += [dataclasses.replace(p, neg=gid, partial=partial) for p in ps]
        alts = [[None if void else ps for b in entry for ps, _d, void, _k in _expand(b)] for entry in self.pos.ors]
        return preds, alts


def _first_output(scope):
    """Name of the first output column of a SELECT scope (of the left branch for a set operation), or None."""
    e = scope.expression
    if isinstance(e, _SETOP):
        br = _setop_scopes(scope)
        return _first_output(br[0]) if br else None
    if isinstance(e, exp.Select) and e.expressions:
        return e.expressions[0].alias_or_name
    return None


def _null_rejecting(c):
    """True when the top-level WHERE conjunct `c` is false for a row whose columns are NULL (so an outer join on them acts as inner).

    Comparisons, BETWEEN, IN lists, LIKE, regexp_like, IS NOT NULL and their NOT forms are; IS NULL, OR, coalesce, CASE and
    subqueries are not (they can keep a NULL row).
    """
    while isinstance(c, exp.Paren):
        c = c.this
    if isinstance(c, exp.Not) and isinstance(c.this, exp.Is) and isinstance(c.this.expression, exp.Null):
        return True
    if c.find(exp.Or, exp.Is, exp.Coalesce, exp.Case, exp.If, exp.Exists, exp.Subquery):
        return False
    if isinstance(c, exp.Not):
        c = c.this
        while isinstance(c, exp.Paren):
            c = c.this
    return isinstance(c, (*_OPS, exp.Between, exp.In, exp.Like, exp.ILike, exp.RegexpLike))


def extract(tree, columns, ctypes, now):
    """(preds, tables, alts) for the whole query tree.

    `columns` = {table: [names]}, `ctypes` = {table: {col: type}}. `alts` lists, for every OR / UNION of the positive filters, its
    extractable branches: a case only has to satisfy one branch of each, so each case is given one (alternating between them).

    Parameters: `tree` is the sqlglot expression of the whole statement (cohort.py passes sqlglot.parse_one(sql, read="trino")),
    `now` the naive datetime used for current_date / current_timestamp and for the "no patients from the future" rule.
    Returns:
      preds   de-duplicated list of Pred, positive and negated (neg != ""), in first-seen order (positive Preds in walking order,
              then the forbidden groups in creation order);
      tables  set of base-table names used as a source in any scope (used by cohort.py only in the memo / seed key);
      alts    list (de-duplicated) of ORs, each a tuple of branches, each branch a tuple of Preds; only positive ORs.
    The walk only reads the scopes that constrain the cohort (module docstring). HAVING / QUALIFY are not read here (cohort.py
    refuses those queries before calling extract); aggregate FILTER (WHERE ...) clauses are not read either.
    Raises Implausible (see check_plausible and the OR rule at the end); other exceptions may escape (module docstring).
    """
    root = build_scope(tree)
    if root is None:  # not a query sqlglot can scope (e.g. a bare expression)
        return [], set(), []
    tables = {s.name for scope in root.traverse() for s in scope.sources.values() if isinstance(s, exp.Table) and s.name in columns}
    w = _Walker(root, columns, ctypes, now)
    w.visit(root, w.pos, "")
    preds, alts = w.finish()
    preds = list(dict.fromkeys(preds))  # Pred is hashable: identical filters (same alias and group) are kept once, in order
    check_plausible(preds, ctypes, now)
    kept = []
    for raw in alts:  # a branch is checked together with the common filters: "sex = 1 AND (parto OR neumonia)" keeps only neumonia
        branches, possible = [], False
        for bp in raw:
            try:
                if bp is None:
                    raise Implausible("impossible alternative")
                check_plausible(preds + bp, ctypes, now)
            except Implausible:
                continue
            possible = True
            if bp:  # a possible branch with nothing extractable is not kept
                branches.append(tuple(dict.fromkeys(bp)))
        if branches:
            kept.append(tuple(branches))
        elif not possible:
            raise Implausible("every alternative of an OR asks for impossible values")
        # else: only branches with nothing extractable are possible ("... OR length(x) = 5"): the OR is left out
    return preds, tables, list(dict.fromkeys(kept))


# ------------------------------------------------------------------ plausibility
def check_plausible(preds, ctypes, now):
    """Raises Implausible when the filters cannot describe real clinical data: dates outside YEAR_RANGE or after `now`, an age above
    MAX_AGE (or a birth date in the future), absurd magnitudes in lab / vital values, impossible durations, contradictions.

    `preds` is a list of Pred (extract passes all of them, then common + one OR branch at a time), `ctypes` {table: {col: type}},
    `now` the request datetime. Negated Preds are only used by the final contradiction check. Checks, in order (positive Preds):
      span      _check_spans: a duration that must exceed MAX_SPAN_DAYS, a negative one, contradictory bounds on one duration,
                and reversed date_diff arguments that must be positive.
      future    _check_future: a lower bound or equality that no date up to `now` meets (gt now, ge tomorrow on a date
                column...), an IN whose datetimes are all after `now` (generated patients always end before today). Upper bounds in
                the future are fine.
      range     a datetime value that no real date can meet (eq outside YEAR_RANGE, lower bound after it, upper bound before it).
                extract already dropped the always-true ones, so this only matters for Preds built elsewhere.
      magnitude any number above MAX_FLOAT in absolute value on a double / real column (integer columns are not checked).
      birth     per table, the birth_date window (_birth_window): empty -> Implausible.
    Then _check_measures, _check_sex_age and _check_contradictions (positive vs negated). Returns None.
    """
    negs = [p for p in preds if p.neg]
    preds = [p for p in preds if not p.neg]  # what the patient must NOT have never needs to be possible
    _check_spans([p for p in preds if p.op == "span"])
    lo_y, hi_y = YEAR_RANGE
    for p in preds:
        if p.op == "span":
            continue
        ctype = ctypes.get(p.table, {}).get(p.column, "")
        _check_future(p, ctype, now)
        vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
        out = [v for v in vals if isinstance(v, dt.datetime) and not lo_y <= v.year <= hi_y]
        if out and p.op == "in" and len(out) == len(vals):
            raise Implausible("%s.%s: date %s is out of range" % (p.table, p.column, out[0].date()))
        for v in vals:
            if isinstance(v, dt.datetime) and not lo_y <= v.year <= hi_y:
                late = v.year > hi_y
                if p.op == "eq" or (late and p.op in ("ge", "gt")) or (not late and p.op in ("le", "lt")):
                    raise Implausible("%s.%s: date %s is out of range" % (p.table, p.column, v.date()))
            if isinstance(v, (int, float)) and not isinstance(v, bool) and ctype in ("double", "real") and abs(v) > MAX_FLOAT:
                raise Implausible("%s.%s: value %s is not a clinical magnitude" % (p.table, p.column, v))
    by_table = {}  # birth_date Preds by table, across every alias (one patient has one birth date)
    for p in preds:
        if p.column == "birth_date":
            by_table.setdefault(p.table, []).append(p)
    for table, ps in by_table.items():
        _birth_window(ps, now, table)
    _check_measures(preds)
    _check_sex_age(preds, now)
    _check_contradictions(preds, negs)


def _birth_window(births, now, table="demographics"):
    """(first, last) possible birth date given the birth_date Preds `births`; Implausible when no birth date is possible.

    The window starts as (today - (MAX_AGE + 1) years, today]: a patient may be MAX_AGE years old today (born after that exclusive
    start), and nobody is born after today (both at day precision, so "age = 120" fits and "age < 0" does not). ge / gt narrow the
    start, le / lt the end (strictness kept: equal ends are only allowed when both are inclusive), eq both; an IN needs one value
    inside the window. Used by check_plausible (which raises) and _check_sex_age (ages for DX_RULES).
    """
    today = _day(now)
    start = _add_months(today, -12 * (MAX_AGE + 1))
    lo, lo_strict, hi, hi_strict = start, True, today, False
    for p in births:
        vals = [x for x in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)) if isinstance(x, dt.datetime)]
        if not vals:
            continue
        v = vals[0]
        if p.op in ("ge", "gt", "eq"):
            if v > lo or (v == lo and p.op == "gt"):
                lo, lo_strict = v, p.op == "gt"
        if p.op in ("le", "lt", "eq"):
            if v < hi or (v == hi and p.op == "lt"):
                hi, hi_strict = v, p.op == "lt"
        if p.op == "in" and not any(start < x <= today for x in vals):
            raise Implausible("%s.birth_date: no value implies an age between 0 and %d" % (table, MAX_AGE))
    if lo > hi or (lo == hi and (lo_strict or hi_strict)):
        raise Implausible("%s: the filters imply an age above %d years or a birth date in the future" % (table, MAX_AGE))
    return lo, hi


def _check_future(p, ctype, now):
    """Implausible when the positive Pred `p` needs a date after `now` (generated patients never have data from the future).

    eq: the value is after now. in: every datetime is after now. ge: the earliest matching value is after now; gt: the value is
    now or later. On a date column (day precision) the earliest match of ge x is x's day when x is midnight, else the next day, and
    of gt x the day after x's day (exitus_date > current_date is tomorrow).
    """
    vals = [v for v in (p.value if isinstance(p.value, (tuple, list)) else (p.value,)) if isinstance(v, dt.datetime)]
    if not vals:
        return
    v = vals[0]
    if p.op == "in":
        bad = all(x > now for x in vals)
    elif p.op == "eq":
        bad = v > now
    elif p.op == "ge":
        bad = (v if ctype != "date" or v == _day(v) else _day(v) + dt.timedelta(days=1)) > now
    elif p.op == "gt":
        bad = (_day(v) + dt.timedelta(days=1) > now) if ctype == "date" else v >= now
    else:
        bad = False
    if bad:
        raise Implausible("%s.%s: asks for dates after today (%s): no patients from the future" % (p.table, p.column, v.date()))


# Pairs (start column, end column) whose order is known: the end is never before the start. date_diff(unit, end, start) > 0 over one
# of them asks for a row that ends before it starts. Columns named "...start..." / "...end..." pair by name (start_date / end_date,
# start_drug_date / end_drug_date, start_date_plan / end_date_plan); the others are listed.
_ORDERED = {("extrac_date", "result_date"), ("extrac_date", "res_date"), ("case_date", "diag_date"), ("registration_date", "planned_date")}


def _ordered(start, end):
    """True when column `start` is known to never be later than column `end` on the same row."""
    return (start, end) in _ORDERED or ("start" in start and start.replace("start", "end") == end)


def _check_spans(spans):
    """Durations (positive span Preds) that cannot exist. The date_diff value is a whole number of units, so per Pred the allowed
    values are an integer range: gt n -> >= floor(n) + 1, ge n -> >= ceil(n), lt n -> <= ceil(n) - 1, le n -> <= floor(n),
    eq n -> exactly n (fractional: impossible).
      - a lower bound longer than MAX_SPAN_DAYS (10 years) is not a clinical duration;
      - an upper bound below 0 is a negative duration (the end before the start);
      - reversed arguments (date_diff('day', end_date, start_date), see _ordered) that must be >= 1 ask for the end before the start;
      - all the spans of one (table, alias, end column, start column, unit) must leave a common value (>= 7 AND < 3 cannot).
    """
    ranges = {}
    for p in spans:
        start, unit, op, n = p.value
        if isinstance(n, float) and op == "eq" and n != int(n):
            raise Implausible("%s.%s: a whole number of %ss cannot be %s" % (p.table, p.column, unit, n))
        k_lo = {"gt": math.floor(n) + 1, "ge": math.ceil(n), "eq": n}.get(op)
        k_hi = {"lt": math.ceil(n) - 1, "le": math.floor(n), "eq": n}.get(op)
        if k_lo is not None and k_lo * SPAN_UNITS.get(unit, 1) > MAX_SPAN_DAYS:
            raise Implausible("%s.%s: a span of %s %ss is not a clinical duration" % (p.table, p.column, n, unit))
        if k_hi is not None and k_hi < 0:  # only durations below zero could satisfy it
            raise Implausible("%s: %s cannot end before %s starts (negative duration)" % (p.table, p.column, start))
        if k_lo is not None and k_lo >= 1 and _ordered(p.column, start):
            raise Implausible("%s: %s cannot be after %s (reversed date_diff arguments)" % (p.table, p.column, start))
        lo, hi = ranges.get((p.table, p.alias, p.column, start, unit), (-math.inf, math.inf))
        lo, hi = max(lo, k_lo if k_lo is not None else -math.inf), min(hi, k_hi if k_hi is not None else math.inf)
        if lo > hi:
            raise Implausible("%s: the durations from %s to %s contradict each other" % (p.table, start, p.column))
        ranges[(p.table, p.alias, p.column, start, unit)] = (lo, hi)


def _must_prefix(p):
    """The literal text every value matching the positive pattern Pred `p` (like / regex) starts with ('' when none is known).

    like: the text before the first % or _. regex: only for patterns anchored with ^: the literal characters that follow (an escaped
    character counts as itself), stopping at the first metacharacter; a character followed by ?, * or { is optional and is not
    counted.
    """
    if p.op == "like":
        return re.split(r"[%_]", p.value, 1)[0]
    pat = p.value
    if not pat.startswith("^"):
        return ""
    out, i = "", 1
    while i < len(pat):
        ch = pat[i]
        if ch == "\\" and i + 1 < len(pat) and not pat[i + 1].isalnum():
            ch, step = pat[i + 1], 2
        elif ch in ".^$*+?{}[]\\|()":
            break
        else:
            step = 1
        nxt = pat[i + step] if i + step < len(pat) else ""
        if nxt in ("?", "*", "{"):
            break
        out += ch
        i += step
        if nxt == "+":
            break
    return out


def _covered_prefix(p):
    """A prefix B such that the negative pattern Pred `p` (nlike / nregex) forbids EVERY string starting with B, else None.

    nlike 'B%' (B without wildcards) and nregex '^B' / '^B.*' / 'B' (B literal; unanchored search also matches at the start).
    """
    if p.op == "nlike":
        m = re.fullmatch(r"([^%_]*)%", p.value)
        return m.group(1) if m else None
    m = re.fullmatch(r"\^?((?:[A-Za-z0-9 ,:;/=<>!@#&~'\"-]|\\[^A-Za-z0-9])*)(?:\.\*)?", p.value)
    return re.sub(r"\\(.)", r"\1", m.group(1)) if m else None


def _check_contradictions(preds, negs):
    """Filters that cannot all hold (code = 'A' AND code NOT LIKE 'A%', start >= 2026-05 AND start < 2026-04, "has X AND has no X"): nothing to generate.

    `preds` are the positive Preds, `negs` the negated ones. Checks:
      1. Per (table, alias, column), spans excluded:
         - isnull together with any other op (NULL satisfies nothing else, notnull included);
         - when there is an eq / in Pred, some value of the FIRST such Pred must satisfy every Pred of the group (evaluated with
           satisfies, as "varchar" for strings and "double" otherwise);
         - the tightest ge/gt and le/lt bounds (_bounds) must leave a non-empty range (equal bounds need both inclusive); groups
           mixing value types in their bounds are skipped (TypeError);
         - a positive pattern (like / regex) whose values all start with A, and a negative one (nlike / nregex) that forbids every
           string starting with a prefix of A (LIKE 'I21%' AND NOT LIKE 'I2%'); the same pattern both positive and negative.
         Preds of different aliases are never compared with each other (they are different rows).
      2. Per (neg group, table) of a group that is not partial: when every Pred of the group (none of them "any") is, by (table,
         column, op, value), also a positive Pred of ONE instance, the patient "must have and not have the same thing". Partial
         groups (C6: a correlation such as d2.diag_date < d.diag_date was dropped) are skipped: they forbid more than the query does.
    """
    groups = {}
    for p in preds:
        if p.op != "span":
            groups.setdefault((p.table, p.alias, p.column), []).append(p)
    for (table, _, column), ps in groups.items():
        ops = {p.op for p in ps}
        if "isnull" in ops and ops - {"isnull"}:
            raise Implausible("%s.%s: a NULL value cannot satisfy the other filters" % (table, column))
        explicit = [p for p in ps if p.op in ("eq", "in")]
        if explicit:
            vals = set(explicit[0].value if explicit[0].op == "in" else (explicit[0].value,))
            if not any(all(satisfies(p, v, "varchar" if isinstance(v, str) else "double") for p in ps) for v in vals):
                raise Implausible("%s.%s: the filters contradict each other" % (table, column))
        try:
            lo, hi = _bounds(ps)
        except TypeError:  # e.g. a datetime bound and a string bound on the same column
            lo = hi = None
        # lo / hi are (value, strict) tuples: empty when lo > hi, or lo == hi with either bound strict
        if lo and hi and (lo[0] > hi[0] or (lo[0] == hi[0] and (lo[1] or hi[1]))):
            raise Implausible("%s.%s: the range is empty" % (table, column))
        for pp in (p for p in ps if p.op in ("like", "regex")):
            for nn in (p for p in ps if p.op in ("nlike", "nregex")):
                fold = (lambda s: s.lower()) if nn.ci else (lambda s: s)
                if nn.op == "n" + pp.op and fold(nn.value) == fold(pp.value) and (nn.ci or not pp.ci):
                    raise Implausible("%s.%s: the same pattern is required and forbidden" % (table, column))
                b = _covered_prefix(nn)
                if b is not None and (nn.ci or not pp.ci) and fold(_must_prefix(pp)).startswith(fold(b)):
                    raise Implausible("%s.%s: every value of %r is excluded by %r" % (table, column, pp.value, nn.value))
    # (table, column, op, value) of the positive Preds of every instance; values are tuples already (the list case is defensive)
    by_instance = {}
    for p in preds:
        by_instance.setdefault((p.table, p.alias), set()).add((p.table, p.column, p.op, p.value if not isinstance(p.value, list) else tuple(p.value)))
    by_group = {}
    for p in negs:
        by_group.setdefault((p.neg, p.table), []).append(p)
    for (_, table), ps in by_group.items():
        if any(p.partial for p in ps):
            continue
        keys = [(p.table, p.column, p.op, p.value if not isinstance(p.value, list) else tuple(p.value)) for p in ps if p.op != "any"]
        if keys and len(keys) == len(ps) and any(all(k in have for k in keys) for (t, _a), have in by_instance.items() if t == table):
            raise Implausible("%s: the patient must have and not have the same thing" % table)


# ------------------------------------------------------------------ physiology
# Absolute limits of what a living (or just deceased) patient can show: much wider than normal ranges, so rare extremes a clinician may
# legitimately look for (K 9, Na 105, T 33) are accepted, and impossible ones (creatinine < 0, K 50, T 60) are not.
# Each entry: code (lab_sap_ref / rc_sap_ref) -> (description EXACTLY as the FakeNex warehouse writes it, lowest possible result_num,
# highest possible result_num), both inclusive, in the units the warehouse uses for that parameter (datanex_fake.catalogs LABS /
# VITALS; PESO from the DataNex dictionary dicc/rc). Some differ from the canonical unit of dic_lab_loinc (LABRPALAC and PCR are mg/dL
# there). The limits apply only when the query names the parameter exactly (_check_measures).
LAB_LIMITS = {
    # urea mg/dL; creatinine mg/dL; sodium mmol/L
    "LAB110": ("Urea", 0, 1000), "LAB2467": ("Creatinina sangre", 0, 40), "LABNASV": ("Sodio, sangre", 80, 220),
    # potassium mmol/L; glucose mg/dL
    "LABRPAK": ("Potasio, sangre", 0.5, 15), "LAB2422": ("Glucosa", 0, 3000),
    # ALT and AST in U/L
    "LAB2405": ("ALAT Alanin aminotransferasa", 0, 50000), "LAB2404": ("ASA aspartat aminotransferasa", 0, 50000),
    # total bilirubin mg/dL; albumin g/L; CRP mg/L
    "LAB2407": ("Bilirrubina adulto total", 0, 80), "LAB1782": ("Albumina", 0, 100), "LAB2575": ("PCR", 0, 1000),
    # procalcitonin ng/mL; lactate mmol/L; haemoglobin g/dL
    "LAB3040": ("Procalcitonina serum", 0, 1000), "LABRPALAC": ("Lactato, sangre", 0, 40), "LABHBST": ("Hemoglobina sangre", 0, 30),
    # leukocytes and platelets 10^9/L
    "LAB1300": ("Leucocitos recuento", 0, 1000), "LAB1301": ("Plaquetas recuento", 0, 5000),
    # prothrombin time and aPTT in seconds
    "LAB1100": ("Tiempo de protombina segundos", 0, 300), "LAB1101": ("Tiempo de tromboplastina parcial", 0, 500),
    # fibrinogen g/L; INR (no unit); D-dimer ng/mL
    "LAB1102": ("Fibrinogeno", 0, 12), "LAB1173": ("INR", 0, 30), "LABDDCC": ("Dimero D cuantitativo", 0, 200000),
    # high-sensitivity troponin ng/L; NT-proBNP pg/mL
    "LABTROPSU": ("Troponina alta sensibilidad", 0, 200000), "LABNTBNPU": ("NT-proBNP plasma", 0, 300000),
    # HbA1c (IFCC) mmol/mol; arterial pH (no unit)
    "LABHG3": ("Hemoglobina glicada IFCC", 0, 250), "LAB3070": ("pH arterial", 6.3, 8.0),
    # arterial pCO2 and pO2 in mmHg
    "LAB3071": ("pCO2 sangre arterial", 5, 250), "LAB3072": ("pO2 sangre arterial", 0, 800),
    # arterial bicarbonate mmol/L (the warehouse description is cut at 32 characters)
    "LAB3073": ("Bicarbonato actual, sangre arter", 0, 80),
}
RC_LIMITS = {
    # heart rate bpm; systolic / diastolic blood pressure mmHg
    "FC": ("Frecuencia cardíaca", 0, 350), "TAS": ("Tensión arterial sistólica", 0, 350), "TAD": ("Tensión arterial diastólica", 0, 250),
    # temperature ºC; SpO2 %; respiratory rate per minute
    "TEMP": ("Temperatura", 10, 47), "PULSIOX": ("Saturación de oxígeno (pulsioximetría)", 0, 100), "FR": ("Frecuencia respiratoria", 0, 100),
    # FiO2 in % (21 = room air, so fractions 0.21-1.0 are rejected); weight kg
    "FIO2": ("Fracción inspirada de oxígeno", 21, 100), "PESO": ("peso", 0.3, 600),
}
# table -> (code column, description column, limits). Only labs and rc are checked; result_num is the value column of both.
MEASURE_TABLES = {"labs": ("lab_sap_ref", "lab_descr", LAB_LIMITS), "rc": ("rc_sap_ref", "rc_descr", RC_LIMITS)}


def _feasible(preds, lo, hi):
    """Is there a value in [lo, hi] that satisfies every numeric predicate?

    `preds` are the result_num Preds of one instance. ge / gt / le / lt narrow the interval (a strict bound only matters when it
    equals the opposite end); then eq / in need at least one numeric value inside the final interval (that also satisfies the
    strict bounds); ne, nin, isnull, notnull and non-numeric values are ignored.
    """
    lo_s = hi_s = False
    for p in preds:
        if p.op in ("gt", "ge") and isinstance(p.value, (int, float)) and (p.value > lo or (p.value == lo and p.op == "gt")):
            lo, lo_s = p.value, p.op == "gt"
        elif p.op in ("lt", "le") and isinstance(p.value, (int, float)) and (p.value < hi or (p.value == hi and p.op == "lt")):
            hi, hi_s = p.value, p.op == "lt"
    if lo > hi or (lo == hi and (lo_s or hi_s)):
        return False
    inside = lambda v: isinstance(v, (int, float)) and (lo < v if lo_s else lo <= v) and (v < hi if hi_s else v <= hi)
    return all(any(inside(v) for v in (p.value if isinstance(p.value, (tuple, list)) else (p.value,))) for p in preds if p.op in ("eq", "in"))


def _check_measures(preds):
    """Lab results and vital signs: physiologically impossible values (negative creatinine, K 50, T 60 ºC, SBP < 0) are rejected.

    Per (table, alias) of labs / rc that has result_num Preds, by what the instance says about WHICH parameter the row is:
      nothing   (no eq / in / like / regex on the code or description column): grow would patch a row of a modelled parameter,
                all of which are non-negative, so result_num must admit a value >= 0 ("result_num < -1" alone is rejected);
      exactly   (an eq / in on the code or the description): the LIMITS entries that satisfy every code / description Pred of the
                instance (the description compared with the warehouse spelling, ci-aware); with entries, at least one must leave a
                feasible value (_feasible); with none (a parameter that is not modelled, e.g. base excess LAB3075 or PVC, which
                can be negative) nothing is checked;
      a pattern (like / regex only): the set of parameters is unknown ('%potasio%' also matches urine potassium, 'Creatinina%'
                creatine kinase, '%lactato%' LDH in U/L), so nothing is checked.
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
        named = [p for p in ps if p.column in (code_col, descr_col)]
        ident = [p for p in named if p.op in ("eq", "in", "like", "regex")]
        if not ident:
            if not _feasible(nums, 0, float("inf")):  # also reached for an empty range (BETWEEN 10 AND 5), with this message
                raise Implausible("%s.result_num: lab results and vital signs cannot be negative" % table)
            continue
        if not any(p.op in ("eq", "in") for p in ident):
            continue
        known = [k for k, (descr, _lo, _hi) in limits.items() if all(satisfies(p, k if p.column == code_col else descr, "varchar") for p in named)]
        if known and not any(_feasible(nums, limits[k][1], limits[k][2]) for k in known):
            names = ", ".join(sorted({limits[k][0] for k in known}))
            raise Implausible("%s.result_num: impossible value for %s" % (table, names))


# ------------------------------------------------------------------ sex / age vs diagnosis
# (ICD-10 prefixes, sexes that can have them, (min age, max age) at diagnosis). The data window is about DATA_YEARS long (2018 to
# today), so the age at diagnosis of a patient is at most DATA_YEARS below the age today.
# Each rule: (ICD-10 prefixes matched with str.startswith on the upper-cased example code, sexes that can have the code or None
# for any sex (demographics.sex: 1 male, 2 female, 3 other, -1 not reported), (min age, max age) in years at diagnosis, name used
# in the Spanish Implausible message). Rules are tried in order and the first one that gives a reason wins, so for C61 / N40 the
# male-genital sex rule is reported before the prostate age rule. An example code shorter than a prefix (LIKE 'N4%' gives "N4")
# matches no rule, so short patterns are never rejected. Chapter P (perinatal conditions) has no rule: CIE-10-ES allows those codes
# for the whole life of the patient while the condition persists.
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
    # liveborn infants according to place of birth (Z38): only on the birth episode, at most 1 year old at diagnosis
    (("Z38",), None, (0, 1), "recién nacido"),
]
# Columns holding ICD-10 diagnosis codes that DX_RULES applies to. pathology_diagnostic.diag_code holds SNOMED codes in the warehouse
# (numbers), so only ICD-10-shaped filters on it (diag_code LIKE 'C61%') can hit a rule.
CODE_COLUMNS = {("diagnostics", "code"), ("pathology_diagnostic", "diag_code")}


def _class_heads(body):
    """First character of every item of a regex character class body: '1-8' -> ['1'], 'OR' -> ['O', 'R'], 'A-Z0-9' -> ['A', '0']."""
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            ch, i = {"d": "1", "w": "a", "s": " "}.get(body[i + 1], body[i + 1]), i + 2
        else:
            ch, i = body[i], i + 1
        if i + 1 < len(body) and body[i] == "-":  # a range: its first character stands for it
            i += 2
        if ch not in out:
            out.append(ch)
    return out


def _regex_alternatives(p):
    """Top-level alternatives of the regex `p`: splits on | outside groups and character classes (escaped [ ( ) are skipped)."""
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


def _regex_examples(pattern, limit=64):
    """Distinct example strings for a simple regex: one per combination of its alternatives (| at any depth) and of the characters
    listed in its classes, at most `limit`, each verified with re.search; [] when the pattern cannot be handled.

    Deterministic (no random draws), so a rare alternative is never missed: '^(O..|C5[1-8]|R10)' gives "Oaa", "C51" and "R10".
    Same atom rules as regex_example: ^ / $ dropped, \\d -> "1", \\w / \\D / \\W / \\S -> "a", \\s -> " ", other escapes stand for
    themselves, "." -> "a", * and ? -> zero repetitions, + -> one, {n,m} -> n; a class gives the first character of each item
    (_class_heads), a negated class "a".
    """
    def options(p):
        """Example strings for the (sub)pattern `p`, alternative by alternative, at most `limit`."""
        out = []
        for a in _regex_alternatives(p):
            for s in itertools.islice(sequence(a), max(limit - len(out), 0)):
                if s not in out:
                    out.append(s)
            if len(out) >= limit:
                break
        return out

    def sequence(p):
        """Yields the example strings of one alternative (no top-level |): the product of the options of its atoms."""
        atoms, i = [], 0
        while i < len(p):
            ch = p[i]
            if ch in "^$":
                i += 1
                continue
            if ch == "\\" and i + 1 < len(p):
                opts, i = [{"d": "1", "w": "a", "s": " ", "D": "a", "W": "a", "S": "a"}.get(p[i + 1], p[i + 1])], i + 2
            elif ch == "[":
                j = p.index("]", i + 1)  # ValueError when unclosed -> []
                body = p[i + 1:j]
                opts, i = (["a"] if not body or body.startswith("^") else _class_heads(body)), j + 1
            elif ch == "(":
                depth, j = 1, i + 1
                while j < len(p) and depth:
                    depth += (p[j] == "(") - (p[j] == ")")
                    j += 1
                inner = p[i + 1:j - 1]
                opts, i = options(inner[2:] if inner.startswith("?:") else inner), j
            elif ch == ".":
                opts, i = ["a"], i + 1
            else:
                opts, i = [ch], i + 1
            q = p[i] if i < len(p) else ""
            if q and q in "*?":
                opts, i = [""], i + 1
            elif q == "+":
                i += 1
            elif q == "{":
                j = p.index("}", i)
                n = p[i + 1:j].split(",")[0]
                opts, i = [o * int(n or 1) for o in opts], j + 1
            atoms.append(opts)
        for combo in itertools.product(*atoms):
            yield "".join(combo)

    try:
        found = options(pattern)
        return [s for s in found if re.search(pattern, s)]
    except (ValueError, IndexError, re.error):
        return []


def _code_examples(p):
    """Upper-cased example codes that the diagnosis-code Pred `p` can produce, for the DX_RULES check; [] = do not check.

      eq / in   every listed value;
      like      the literal text before the first % or _ (LIKE '%O80%' gives nothing, LIKE 'C61%' gives "C61");
      regex     every alternative of the pattern (_regex_examples), so a rare alternative that is possible is always seen;
      others    (ne, nin, nlike, nregex, isnull...) nothing.
    """
    vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
    if p.op in ("eq", "in"):
        return [str(v).upper() for v in vals]
    if p.op == "like":
        head = re.split(r"[%_]", p.value, 1)[0]
        return [head.upper()] if head else []
    if p.op == "regex":
        return [x.upper() for x in _regex_examples(p.value) if x]
    return []


def _check_sex_age(preds, now):
    """Raises Implausible when no example code of a positive diagnosis-code Pred is possible for the patient's sex / age (DX_RULES).

    `preds` are positive Preds (the whole list, so code, sex and birth_date Preds of different instances are combined: they are
    the same patient). allowed_sex = the sexes in (1, 2, 3, -1) that satisfy every demographics.sex Pred. The birth-date window
    (_birth_window) gives age_min / age_max today (365.25-day years). For each Pred on a CODE_COLUMNS column the examples of
    _code_examples are tried: an example is possible when no matching rule rejects it; a rule rejects it when the allowed sexes
    and the rule's sexes do not intersect, or when age_max < min age, or age_min - DATA_YEARS > max age. The Pred is rejected
    only when every example is impossible. The message is in Spanish (it is shown to users in the cohort note).
    """
    sex = [p for p in preds if p.table == "demographics" and p.column == "sex"]
    allowed_sex = {s for s in (1, 2, 3, -1) if all(satisfies(p, s, "integer") for p in sex)}
    blo, bhi = _birth_window([p for p in preds if p.column == "birth_date"], now)
    age_min, age_max = (now - bhi).days / 365.25, (now - blo).days / 365.25  # age today
    for p in preds:
        if (p.table, p.column) not in CODE_COLUMNS:
            continue
        examples = _code_examples(p)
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
            raise Implausible("%s.%s: %s no es posible" % (p.table, p.column, reasons[0]))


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
        if op in ("ge", "gt", "le", "lt", "eq", "ne", "in", "nin") and (_temporal(ctype) or isinstance(pv, dt.datetime)):
            v = _to_dt(value)
            if op in ("in", "nin"):
                inset = [_to_dt(x) for x in pv]
                return (v in inset) == (op == "in")
            pv = _to_dt(pv)
            if ctype.startswith("varchar"):  # date stored as text: compare at day precision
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
    when the pattern cannot be handled (ValueError / IndexError / re.error). Python re semantics, not Java's. Used by candidates;
    the DX_RULES check uses the exhaustive _regex_examples instead.
    """
    def build(p):
        """One example string for the (sub)pattern `p`, atom by atom; quantifiers apply to the atom just built."""
        p = rng.choice(_regex_alternatives(p))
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


def _num(ctype, value):
    """`value` rounded for the column type: int for integer / bigint, 2 decimals otherwise."""
    if ctype in ("integer", "bigint"):
        return int(round(value))
    return round(value, 2)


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


_UNFIT = object()  # marker of a candidate that cannot be stored in the column's type (_typed)


def _typed(v, ctype, template):
    """Candidate `v` in the type a value of a `ctype` column must have, or _UNFIT.

    integer / bigint: ints (a float only when it is a whole number); double / real: ints and floats; date / timestamp: datetimes
    (strings and dates through _to_dt; date columns at 00:00); varchar: a datetime becomes 'YYYY-MM-DD' text, or 'YYYY-MM-DD
    HH:MM:SS' when the row's current value (`template`) is a text with a time, so a varchar date column compared through date()
    gets a value in its own format (C22); other values unchanged. None (isnull) passes. Other types pass unchanged.
    """
    if v is None:
        return None
    if ctype in ("integer", "bigint"):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not (math.isfinite(v) and v == int(v))):
            return _UNFIT
        return int(v)
    if ctype in ("double", "real"):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else _UNFIT
    if _temporal(ctype):
        try:
            d = _to_dt(v)
        except NotConst:
            return _UNFIT
        return _day(d) if ctype == "date" else d
    if ctype.startswith("varchar") and isinstance(v, dt.date):
        timed = isinstance(template, str) and len(template.strip()) > 10
        return v.strftime("%Y-%m-%d %H:%M:%S" if timed and isinstance(v, dt.datetime) else "%Y-%m-%d")
    return v


def _fallbacks(preds, ctype, template):
    """Last-resort candidates for "not X" / "not null" filters, in the column's own type (never "N/A" on a number or a date).

    Numeric columns: 1, 0, 2 and one above the largest excluded number; temporal columns: the template's date (or yesterday at
    10:00, by the wall clock) and the day before; text columns: "N/A" and "x".
    """
    if ctype in NUMERIC:
        excluded = [x for p in preds if p.op in ("ne", "nin") for x in (p.value if isinstance(p.value, tuple) else (p.value,))
                    if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)]
        return [1, 0, 2] + ([math.floor(max(excluded)) + 1] if excluded else [])
    if _temporal(ctype):
        try:
            base = _to_dt(template)
        except NotConst:
            base = dt.datetime.now().replace(hour=10, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
        return [base, base - dt.timedelta(days=1)]
    return ["N/A", "x"]


def candidates(preds, ctype, template, rng):
    """Candidate values for one column, best first, all in the column's type (_typed); the caller keeps the first that satisfies
    every predicate.

    `preds` are the Preds of one column of one table instance, `ctype` its Trino type, `template` the value the row already has
    (from the simulator or a seed row; None for a blank row), `rng` a random.Random (grow passes its seeded generator). Order:
      1. eq values, then in values (shuffled); None when there is an isnull Pred;
      2. one value inside the tightest bounds: temporal bounds (a temporal column, or datetime values on a varchar date column) get
         a datetime at 10-90 % of [lo, hi], with an open upper end capped at yesterday by the wall clock (datetime.now(), not
         extract's `now`), or 0-300 days beyond an only bound; date and varchar columns get it truncated to the day, timestamps at
         exactly 00:00 get a daytime hour; numeric columns get a value at 15-85 % of [lo, hi] (or a small step past an only bound),
         rounded by _num, plus that value +/- one unit;
      3. for like: the literal prefix of 'prefix%' followed by the template's tail ('2024-03%' -> '2024-03-12'), then the pattern
         with % removed and _ replaced by "x"; for regex: the first of up to 4 regex_example draws that works;
      4. the template itself, template + "x" / "x" + template for strings, template + 1 / + 2 for numbers;
      5. _fallbacks when there is a notnull without template or a ne / nin / nlike / nregex Pred.
    Candidates that do not fit the type are dropped (a LIKE example on a timestamp column, text on an integer column); varchar
    columns get datetimes as text. Values are not checked against the Preds here; solve does that.
    """
    out = []
    temporal = _temporal(ctype) or any(isinstance(p.value, dt.datetime) for p in preds)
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
            if ctype == "date" or ctype.startswith("varchar"):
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
        unit = 1 if ctype in ("integer", "bigint") else 0.01
        out += [_num(ctype, v), _num(ctype, v) + unit, _num(ctype, v) - unit]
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
    out.append(template)
    if isinstance(template, str):
        out += [template + "x", "x" + template]
    elif isinstance(template, (int, float)) and not isinstance(template, bool):
        out += [template + 1, template + 2]
    if (any(p.op == "notnull" for p in preds) and template is None) or any(p.op in ("ne", "nin", "nlike", "nregex") for p in preds):
        out += _fallbacks(preds, ctype, template)
    return [c for c in (_typed(v, ctype, template) for v in out) if c is not _UNFIT]


def solve(preds, ctype, template, rng):
    """(True, value) with a value satisfying every predicate on the column, else (False, None).

    Tries candidates(preds, ctype, template, rng) in order and checks each with satisfies against every Pred; the value has the
    column's type (see candidates). A (True, None) result is possible when None is the first satisfying candidate (isnull). Spans
    are never satisfied here (satisfies returns False for them), so grow.py keeps span Preds out of the per-column lists.
    """
    for c in candidates(preds, ctype, template, rng):
        if all(satisfies(p, c, ctype) for p in preds):
            return True, c
    return False, None
