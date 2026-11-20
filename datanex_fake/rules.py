"""The generation-rule language of the context document (the ``Synthetic`` column and ``**Synthetic table:**`` lines).

Column rules
============
A rule is one term, optionally followed by modifiers separated by ``;``::

    enum(AM:60|EM:25|HOSP:15); null=0.02

Terms (``a..b`` is an inclusive range):

==========================  ======================================================================================
``sim``                     take the value from FakeNex's clinical simulator, same table and column (default for the
                            tables and columns the simulator knows)
``sim(column)``             take it from another column of the simulator's source table (renames)
``ref(table.column)``       a value of ``column`` from a row of ``table``: the parent row when ``table`` is the parent
                            (see ``rows=per``), otherwise a random row
``parent(column)``          the value of ``column`` in the parent row
``seq`` / ``seq(start)``    1, 2, 3... (or start, start+1...): unique identifiers
``enum(a|b|c)``             one of the values; ``enum(a:3|b:1)`` with weights
``int(a..b)``               uniform integer
``float(a..b)``             uniform real; ``float(a..b, 2)`` rounded to 2 decimals
``normal(mean, sd)``        normal real (``normal(mean, sd, decimals)``); clipped by ``min=`` / ``max=`` modifiers
``date(a..b)``              uniform date (``YYYY-MM-DD``)
``timestamp(a..b)``         uniform timestamp (dates or ``YYYY-MM-DD HH:MM:SS``)
``after(column, a..b u)``   the value of ``column`` in the same row (else in the parent row) plus a uniform offset; ``u`` is ``m``, ``h`` or
                            ``d`` (``after(start_date, 0..72 h)``); NULL if ``column`` is NULL
``pattern(LAB####)``        ``#`` = digit, ``@`` = capital letter, anything else literal
``const(x)``                always ``x``
``examples``                one of the column's values in the section's *Example rows* table
``null``                    always NULL
``llm``                     free text written later by the text phase (``python -m datanex_fake.text.generic``) from
                            the facts of the row's root entity; NULL until then
``sim or <rule>``           the simulator's value with engine ``auto``; ``<rule>`` with engine ``generic`` (and in
                            tables the simulator does not fill)
==========================  ======================================================================================

A rule other than ``sim`` on a column the simulator knows replaces the simulator's value for that column.

Modifiers: ``null=p`` (probability of NULL, 0..1), ``min=x`` / ``max=x`` (clip numbers), ``unique`` (no repeated
values in the table; the term is redrawn up to 1,000 times).

An empty rule means the default: ``sim`` when the simulator knows the column, otherwise ``seq`` for a single-column
primary key, a copy of the parent's column of the same name, ``ref`` to the table whose primary key has the same name,
``examples`` when the section has example values for the column, and a value of the column's type otherwise.

Table directives
================
``rows=N``                      N rows
``rows=patients``               as many rows as ``--patients``
``rows=per(table, a..b)``       for every row of ``table`` (the parent), a uniform number of rows in ``a..b``
``rows=per(table, a..b, p=x)``  the same, but only for a fraction ``x`` of the parent rows (the others get none)
``sim`` / ``sim(table)``        the rows of the simulator's table of the same name / of ``table`` (renames a table)
``sim or <directive>``          the simulator's rows with engine ``auto``; ``<directive>`` with engine ``generic``

An empty directive means: the simulator's rows when the simulator knows the table, else ``rows=per(T, 0..3)`` with T the
first table whose primary key matches a ``FK`` column of this one, else ``rows=100``.
"""
import datetime as dt
import re
from dataclasses import dataclass, field

NULL = None


class RuleError(ValueError):
    """A rule or directive that cannot be parsed; the message names it."""


@dataclass
class Rule:
    term: str
    args: list = field(default_factory=list)
    null: float = 0.0
    unique: bool = False
    min: float = None
    max: float = None
    text: str = ""
    fallback: "Rule" = None  # for ``sim or <rule>``: the rule used when the simulator does not fill the column


@dataclass
class Directive:
    kind: str  # "rows" | "patients" | "per" | "sim" | ""
    n: int = 0
    parent: str = ""
    lo: int = 0
    hi: int = 0
    p: float = 1.0  # rows=per(..., p=x): probability that a parent row has any child rows at all
    source: str = ""
    text: str = ""
    fallback: "Directive" = None  # for ``sim or <directive>``


TERM_RE = re.compile(r"^\s*([a-z_]+)\s*(?:\((.*)\))?\s*$", re.S)
RANGE_RE = re.compile(r"^\s*(.+?)\s*\.\.\s*(.+?)\s*$")
KNOWN = {"sim", "ref", "parent", "seq", "enum", "int", "float", "normal", "date", "timestamp", "after", "pattern",
         "const", "examples", "null", "llm"}


def _split_top(text, sep):
    """Split on ``sep`` outside parentheses."""
    out, cur, depth = [], [], 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


SIM_OR_RE = re.compile(r"^\s*(sim(?:\([^)]*\))?)\s+or\s+(.+)$", re.S)


def parse_rule(text):
    """Parse a column rule; ``""`` returns None (default). ``sim or <rule>`` -> a sim rule with ``fallback``."""
    text = (text or "").strip()
    if not text:
        return None
    m = SIM_OR_RE.match(text)
    if m:
        r = parse_rule(m.group(1))
        r.fallback = parse_rule(m.group(2))
        if r.fallback is not None and r.fallback.term == "sim":
            raise RuleError("sim or sim in %r" % text)
        r.text = text
        return r
    parts = _split_top(text, ";")
    m = TERM_RE.match(parts[0])
    if not m or m.group(1) not in KNOWN:
        raise RuleError("unknown rule %r" % text)
    term, raw = m.group(1), m.group(2)
    if term == "enum":
        args = [a.strip() for a in _split_top(raw or "", "|") if a.strip()]
        if not args:
            raise RuleError("enum() needs values: %r" % text)
    else:
        args = [a.strip() for a in _split_top(raw, ",")] if raw is not None and raw.strip() else []
    r = Rule(term, args, text=text)
    for mod in parts[1:]:
        mod = mod.strip()
        if not mod:
            continue
        if mod == "unique":
            r.unique = True
            continue
        k, _, v = mod.partition("=")
        k, v = k.strip(), v.strip()
        try:
            if k == "null":
                r.null = float(v)
            elif k == "min":
                r.min = float(v)
            elif k == "max":
                r.max = float(v)
            else:
                raise RuleError("unknown modifier %r in %r" % (mod, text))
        except ValueError as exc:
            raise RuleError("bad modifier %r in %r" % (mod, text)) from exc
    _check(r)
    return r


def _range(arg, conv, text):
    m = RANGE_RE.match(arg or "")
    if not m:
        raise RuleError("expected a range a..b in %r" % text)
    lo, hi = conv(m.group(1)), conv(m.group(2))
    if hi < lo:
        raise RuleError("empty range in %r" % text)
    return lo, hi


def parse_when(s):
    """``YYYY-MM-DD`` or ``YYYY-MM-DD HH:MM[:SS]`` -> datetime."""
    s = s.strip()
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, f)
        except ValueError:
            pass
    raise RuleError("bad date %r" % s)


UNIT = {"m": 60, "min": 60, "h": 3600, "d": 86400}


def _check(r):
    t = r.text
    if r.term in ("int",):
        r.args = list(_range(r.args[0] if r.args else "", lambda x: int(float(x)), t))
    elif r.term == "float":
        lo, hi = _range(r.args[0] if r.args else "", float, t)
        dec = int(r.args[1]) if len(r.args) > 1 else None
        r.args = [lo, hi, dec]
    elif r.term == "normal":
        if len(r.args) < 2:
            raise RuleError("normal(mean, sd) in %r" % t)
        r.args = [float(r.args[0]), float(r.args[1]), int(r.args[2]) if len(r.args) > 2 else None]
    elif r.term in ("date", "timestamp"):
        r.args = list(_range(r.args[0] if r.args else "", parse_when, t))
    elif r.term == "after":
        if len(r.args) != 2:
            raise RuleError("after(column, a..b unit) in %r" % t)
        m = re.match(r"^\s*(-?[\d.]+)\s*\.\.\s*(-?[\d.]+)\s*([a-z]+)\s*$", r.args[1])
        if not m or m.group(3) not in UNIT:
            raise RuleError("after(): offset like 0..72 h in %r" % t)
        k = UNIT[m.group(3)]
        lo, hi = float(m.group(1)) * k, float(m.group(2)) * k
        if hi < lo:
            raise RuleError("empty range in %r" % t)
        r.args = [r.args[0], lo, hi]
    elif r.term == "ref":
        if len(r.args) != 1 or "." not in r.args[0]:
            raise RuleError("ref(table.column) in %r" % t)
    elif r.term == "llm":
        if r.args:
            raise RuleError("llm takes no arguments (the column's Description is the instruction) in %r" % t)
    elif r.term in ("parent", "pattern", "const"):
        if len(r.args) != 1:
            raise RuleError("%s() needs one argument in %r" % (r.term, t))
    elif r.term == "seq":
        r.args = [int(r.args[0])] if r.args else [1]
    elif r.term == "sim":
        if len(r.args) > 1:
            raise RuleError("sim(column) in %r" % t)
    elif r.term == "enum":
        vals, weights = [], []
        for a in r.args:
            v, sep, w = a.rpartition(":")
            if sep and re.match(r"^\s*[\d.]+\s*$", w):
                vals.append(v.strip())
                weights.append(float(w))
            else:
                vals.append(a.strip())
                weights.append(1.0)
        r.args = [vals, weights]
    if not 0.0 <= r.null <= 1.0:
        raise RuleError("null= must be in 0..1 in %r" % t)


def parse_directive(text):
    """Parse a table directive; ``""`` returns None (default). ``sim or <directive>`` -> a sim directive with fallback."""
    text = (text or "").strip()
    if not text:
        return None
    m = SIM_OR_RE.match(text)
    if m:
        d = parse_directive(m.group(1) if m.group(1) != "sim" else "sim(*)")
        d.fallback = parse_directive(m.group(2))
        if d.fallback is not None and d.fallback.kind == "sim":
            raise RuleError("sim or sim in %r" % text)
        d.text = text
        return d
    if text in ("sim", "sim(*)"):
        return Directive("sim", source="", text=text)  # the simulator table of the same name
    m = re.match(r"^rows\s*=\s*(\d+)$", text)
    if m:
        return Directive("rows", n=int(m.group(1)), text=text)
    if re.match(r"^rows\s*=\s*patients$", text):
        return Directive("patients", text=text)
    m = re.match(r"^rows\s*=\s*per\(\s*([A-Za-z0-9_]+)\s*(?:,\s*(\d+)\s*\.\.\s*(\d+)\s*)?"
                 r"(?:,\s*p\s*=\s*([\d.]+)\s*)?\)$", text)
    if m:
        lo = int(m.group(2)) if m.group(2) else 1
        hi = int(m.group(3)) if m.group(3) else lo
        p = float(m.group(4)) if m.group(4) else 1.0
        if hi < lo:
            raise RuleError("empty range in %r" % text)
        if not 0.0 <= p <= 1.0:
            raise RuleError("p= must be in 0..1 in %r" % text)
        return Directive("per", parent=m.group(1), lo=lo, hi=hi, p=p, text=text)
    m = re.match(r"^sim\(\s*([A-Za-z0-9_]+)\s*\)$", text)
    if m:
        return Directive("sim", source=m.group(1), text=text)
    raise RuleError("unknown table directive %r" % text)


# ---------------------------------------------------------------------------------------------------- value conversion

def coerce(value, family):
    """Convert a rule value (often a string from an enum or the examples) to the Python type of a column family."""
    if value is None:
        return None
    if isinstance(value, str):
        v = value.strip()
        if v == "" or v.upper() == "NULL":
            return None
        if family == "int":
            return int(float(v))
        if family == "float":
            return float(v)
        if family == "date":
            return parse_when(v).date()
        if family == "timestamp":
            return parse_when(v)
        return v
    if family == "int":
        return int(value)
    if family == "float":
        return float(value)
    if family == "date" and isinstance(value, dt.datetime):
        return value.date()
    if family == "timestamp" and isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return dt.datetime(value.year, value.month, value.day)
    if family == "varchar" and not isinstance(value, str):
        return str(value)
    return value


def type_default(family, rng, n):
    """A plain value of the column's type when nothing else is known (n = row number, 0-based)."""
    if family == "int":
        return rng.randint(1, 1000)
    if family == "float":
        return round(rng.uniform(0, 100), 2)
    if family == "date":
        return (dt.datetime(2018, 1, 1) + dt.timedelta(days=rng.randrange(2922))).date()
    if family == "timestamp":
        return dt.datetime(2018, 1, 1) + dt.timedelta(seconds=rng.randrange(2922 * 86400))
    return "X%04d" % (n + 1)


def pattern_value(pat, rng):
    out = []
    for ch in pat:
        if ch == "#":
            out.append(str(rng.randrange(10)))
        elif ch == "@":
            out.append(chr(65 + rng.randrange(26)))
        else:
            out.append(ch)
    return "".join(out)
