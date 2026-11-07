"""Cohort completion for FakeNex.

When a query selects a cohort with filters (WHERE / JOIN ... ON conditions on columns of the base tables) and fewer than
MIN_RESULTS distinct patients satisfy them, NEW_CASES new patients that satisfy exactly those filters are generated with the
same simulator that built the base data (grow.py) and APPENDED to the warehouse, in every table. Only then is the user's query
executed, unchanged. The warehouse keeps growing for as long as the service lives (a redeploy rebuilds it from the image).
Generated patient_ref / episode_ref values are >= ID_BASE.

Text: each new patient gets one randomly chosen clinical course (NOTA_CLIN) and four other randomly chosen reports from other
patients, re-keyed.

Where this module sits in the request path
------------------------------------------
Client -> Caddy (public port 8080) -> runtime/sqlshim.py (127.0.0.1:8082, only POST /v1/statement) -> UNNEST rewrite ->
Augmenter.augment(sql) (this module, called synchronously in the proxy's request thread) -> the proxy forwards the returned SQL (always
the same text it passed in) to Trino (127.0.0.1:8081). runtime/launch.py creates ONE Augmenter per process when FAKENEX_COMPLETE is
true (the default) and sqlglot imports; otherwise no hook is installed and queries are forwarded as written.

Algorithm (Augmenter._augment)
------------------------------
1. Gate: disabled, or the text does not start with WITH / SELECT (leading whitespace allowed; a leading comment or parenthesis is
   not) -> pass through.
2. Schema (information_schema.columns, cached for the life of the Augmenter); sqlglot parse in the Trino dialect.
3. Refusals (the query runs as written): HAVING / QUALIFY anywhere; a WHERE / ON that reads section_text; implausible filters
   (predicates.Implausible: impossible ages, dates, values, contradictions); no extractable filter; a filter on patient_ref /
   episode_ref; an accented filter on a double-encoded column (ENCODING_TRAP); no source exposing patient_ref (no probe).
4. Probe: `SELECT count(DISTINCT fnx_p) FROM (<the query's FROM / JOIN / WHERE, selecting patient_ref AS fnx_p>)` (build_probe).
   MIN_RESULTS or more -> pass through.
5. Under the lock: probe again (another request may have grown the warehouse meanwhile); if the canonical filters already failed
   to reach MIN_RESULTS in this process (`_unsatisfied`), stop; else seed = first 48 bits of sha256(canonical filters), call
   grow.grow(NEW_CASES patients), probe a third time and remember the filters as unsatisfiable when still below MIN_RESULTS.
6. Result(sql unchanged, generated = patients made) -> sqlshim adds the X-FakeNex-Generated-Cases header when generated > 0.

Concurrency model
-----------------
One threading.Lock per Augmenter serialises growths inside this process (sqlshim's server runs one thread per connection). The
lock is held across all the network calls of a growth (re-probe, grow's seed / diag_ref queries, final probe), so requests that need
a growth queue behind it; requests whose first probe already reaches MIN_RESULTS never take the lock. Waiting for the lock has no
timeout. There is no inter-process coordination: two proxy processes on the same warehouse would not exclude each other (launch.py
starts only one).

Time budget and failure model
-----------------------------
`budget` (150 s) becomes a deadline on the TrinoClient created at the start of each request; it is checked only before each HTTP
request / poll inside TrinoClient.query. Time spent waiting for the lock counts against it, and CPU-bound work in grow.py is not
interrupted: a growth that outlives the deadline still writes its files, and the next Trino call (the final probe) then raises. Every
exception inside `_augment` is caught by `augment`, logged, and turned into Result(original sql, 0, "error"), so the user's query
always runs. "The database is left as it was" only holds for failures before grow.write: an error after the files were written
(e.g. the final probe hitting the deadline) keeps the new patients but reports generated = 0 and skips the `_unsatisfied` bookkeeping.
A query abandoned on the deadline is not cancelled on Trino (no DELETE of its nextUri).

Constants and environment
-------------------------
MIN_RESULTS = 10 (generation when the probe counts fewer distinct patients), NEW_CASES = 10 (patients asked from grow.grow),
budget = 150 s (Augmenter default), TrinoClient: up to 40 attempts with 1.5 s pauses while Trino is starting, 120 s socket timeout.
FAKENEX_WAREHOUSE: warehouse directory (default /data/warehouse/datascope_gestor_prod). FAKENEX_COMPLETE is read by launch.py.

Interactions
------------
runtime/predicates.py (extract, Pred, Implausible, IDENTITY_COLUMNS), runtime/grow.py (grow, ID_BASE), runtime/sqlshim.py (calls
`augment`), Trino over HTTP as user "fakenex-internal" (catalog awsdatacatalog, schema datascope_gestor_prod).
"""
import hashlib
import http.client
import json
import os
import random  # not used in this module
import re
import threading
import time
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

try:
    import grow  # runtime/ (repository) or /opt (container) is on sys.path
    import predicates as P
except ImportError:  # imported as part of a package
    from . import grow
    from . import predicates as P

SCHEMA = "datascope_gestor_prod"  # schema of every internal query (X-Trino-Schema) and of information_schema.columns
CATALOG = "awsdatacatalog"  # catalog sent as X-Trino-Catalog
MIN_RESULTS = 10  # a cohort with fewer distinct patients than this triggers a growth (README / docs still say 5)
NEW_CASES = 10  # patients asked from grow.grow per growth
ID_BASE = grow.ID_BASE  # re-exported for readers of this module; not used here
WAREHOUSE = os.environ.get("FAKENEX_WAREHOUSE", "/data/warehouse/" + SCHEMA)  # the Parquet directory Trino reads (see Dockerfile)
# Columns whose accents are double-encoded in the real DataNex: a filter with an accented character legitimately returns nothing
# there (documented trap), so it must not be "fixed" by generating rows that contain the correct accent.
ENCODING_TRAP = {("lab_microbiologia", "method_descr"), ("lab_microbiologia", "micro_descr"), ("lab_microbiologia", "result"),
                 ("micro", "method_descr"), ("micro", "result_text")}


def hits_encoding_trap(preds):
    """True when a filter on an ENCODING_TRAP column compares with a string that contains a non-ASCII character (ord > 127).

    Checks scalar values and IN / NOT IN tuples, positive and negated filters alike. A LIKE pattern that avoids the accent
    ('%Eritr%cits%') does not count, so it can still generate.
    """
    for p in preds:
        if (p.table, p.column) in ENCODING_TRAP:
            vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
            if any(isinstance(v, str) and any(ord(ch) > 127 for ch in v) for v in vals):
                return True
    return False


def has_text_filter(tree):
    """True when a WHERE / JOIN ... ON condition looks at the content of the report sections (section_text).

    Looks, anywhere in the tree (CTEs and subqueries included), for a column whose name is section_text inside a WHERE or a JOIN's ON.
    A column only named so in the SELECT list does not count, nor does a filter on an alias of it defined in a CTE / subquery
    (`WITH t AS (SELECT sec.section_text AS txt ...) ... WHERE t.txt LIKE ...` is not detected).
    """
    conds = [w.this for w in tree.find_all(exp.Where)] + [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on") is not None]
    return any(c.name.lower() == "section_text" for cond in conds for c in cond.find_all(exp.Column))


class CohortError(Exception):
    """An internal Trino query failed or the time budget ran out; caught by Augmenter.augment like any other exception."""
    pass


# ------------------------------------------------------------------ Trino client (internal queries)
def _connect(upstream, timeout):
    """New HTTP(S) connection to `upstream` = (host, port[, use_https]); `timeout` is the socket timeout in seconds."""
    host, port = upstream[0], upstream[1]
    return (http.client.HTTPSConnection if len(upstream) > 2 and upstream[2] else http.client.HTTPConnection)(host, port, timeout=timeout)


class TrinoClient:
    """Minimal client of Trino's REST protocol for the internal queries (probe, schema, grow's seed rows and diag_ref map).

    Talks directly to Trino (not through sqlshim, so no rewrite and no recursion into the Augmenter), as `user` (default
    "fakenex-internal"; Trino has no authentication here, so the name only labels the queries). `deadline` is a time.monotonic() value
    or None.
    """

    def __init__(self, upstream, user="fakenex-internal", deadline=None):
        self.upstream, self.user, self.deadline = upstream, user, deadline

    def query(self, sql, timeout=120):
        """Runs `sql` to completion and returns (columns, rows): Trino's column descriptors ([] when none) and every row of every page.

        Protocol: POST /v1/statement, then GET each nextUri on the same keep-alive connection until there is none; only the path of
        nextUri is used, so the host Trino puts in it does not matter. Errors: a Trino error whose message contains "initializing"
        (server still starting) is retried after 1.5 s, up to 40 attempts in total; any other Trino error raises CohortError with the
        first 300 characters of the message. TimeoutError is the retry signal, and socket timeouts (`timeout` seconds without data)
        are TimeoutError too, so a slow answer also makes the statement be submitted again. The deadline is checked before each
        attempt and before each poll; when it has passed, CohortError("time budget exceeded") is raised and the running Trino query is
        left behind (not cancelled). Connection errors (OSError other than timeouts) propagate.
        """
        hdr = {"X-Trino-User": self.user, "X-Trino-Catalog": CATALOG, "X-Trino-Schema": SCHEMA, "Content-Type": "text/plain; charset=utf-8"}
        for attempt in range(40):  # 40 attempts x 1.5 s: about a minute of Trino start-up, unless the deadline comes first
            if self.deadline and time.monotonic() > self.deadline:
                raise CohortError("time budget exceeded")
            conn = _connect(self.upstream, timeout)
            try:
                conn.request("POST", "/v1/statement", sql.encode("utf-8"), hdr)
                res = json.loads(conn.getresponse().read())
                cols, rows = None, []
                while True:
                    if "error" in res:
                        msg = res["error"].get("message", "")
                        if "initializing" in msg and attempt < 39:
                            raise TimeoutError(msg)  # retried by the except clause below
                        raise CohortError(msg[:300])
                    if res.get("columns") and cols is None:
                        cols = res["columns"]
                    rows += res.get("data", [])
                    nxt = res.get("nextUri")
                    if not nxt:
                        return cols or [], rows
                    if self.deadline and time.monotonic() > self.deadline:
                        raise CohortError("time budget exceeded")
                    conn.request("GET", "/v1/" + nxt.split("/v1/", 1)[1], headers=hdr)  # same path, our own host / port
                    res = json.loads(conn.getresponse().read())
            except TimeoutError:
                time.sleep(1.5)
            finally:
                conn.close()
        raise CohortError("trino not ready")

    def schema(self):
        """({table: [column, ...]}, {table: {column: data_type}}) of SCHEMA, columns in ordinal order; data_type as Trino reports it
        (lower case, e.g. 'varchar', 'timestamp(3)', 'array(row(...))'). One information_schema query."""
        _, rows = self.query("SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = '%s' "
                             "ORDER BY table_name, ordinal_position" % SCHEMA)
        columns, ctypes = {}, {}
        for t, c, d in rows:
            columns.setdefault(t, []).append(c)
            ctypes.setdefault(t, {})[c] = d
        return columns, ctypes


# ------------------------------------------------------------------ probe
def _probe_select(tree, columns):
    """`SELECT <patient> AS fnx_p FROM <the select's FROM/JOIN/WHERE>`, or None when no source exposes patient_ref.

    Works on a copy of the SELECT `tree`: the select list is replaced by `<alias>.patient_ref AS fnx_p` and GROUP BY, HAVING, ORDER BY,
    LIMIT, OFFSET, DISTINCT, QUALIFY and WINDOW of this level are dropped; WITH, FROM, JOINs (with their ON) and WHERE are kept as they
    are, including LIMITs inside CTEs and subqueries. The patient column is taken from the first source of the scope (in sqlglot's
    order: FROM, then the joins) that is a base table having patient_ref, else from the first CTE / derived table whose select list
    names patient_ref. With an outer join that first source may be the null-supplying side (e.g. `a RIGHT JOIN b`: a.patient_ref is
    NULL for b's unmatched rows, and count(DISTINCT) does not count NULLs). The SQL is regenerated by sqlglot in the Trino dialect.
    """
    if not isinstance(tree, exp.Select):
        return None
    t = tree.copy()
    scope = build_scope(t)
    alias = None
    for name, src in scope.sources.items():  # prefer a base table (reliable with outer joins), then a CTE / subquery
        if isinstance(src, exp.Table) and src.name in columns and "patient_ref" in columns[src.name]:
            alias = name
            break
    if alias is None:
        for name, src in scope.sources.items():
            if not isinstance(src, exp.Table) and "patient_ref" in [s.lower() for s in src.expression.named_selects]:
                alias = name
                break
    if alias is None:
        return None
    t.set("expressions", [exp.alias_(exp.column("patient_ref", table=alias or None), "fnx_p")])
    for k in ("group", "having", "order", "limit", "offset", "distinct", "qualify", "windows"):
        t.set(k, None)
    return t.sql(dialect="trino")


def _leaves(node, kind):
    """The operands of a chain of set operations of one `kind` (Union or Intersect), flattened left to right.

    Parentheses (Subquery without WITH) are looked through; an operand with its own WITH, ORDER BY or LIMIT, or of another kind (e.g.
    an EXCEPT inside a UNION), is kept as one leaf. sqlglot represents UNION and UNION ALL with the same class.
    """
    while isinstance(node, exp.Subquery) and not node.args.get("with"):
        node = node.this
    if isinstance(node, kind) and not node.args.get("with") and not node.args.get("order") and not node.args.get("limit"):
        return _leaves(node.this, kind) + _leaves(node.expression, kind)
    return [node]


def build_probe(tree, columns):
    """`SELECT count(DISTINCT patient) FROM (<the query's FROM/JOIN/WHERE>)`; for INTERSECT / UNION of selects, the same over the
    combined patient sets. None when no source exposes patient_ref.

    For a set operation every leaf must be a SELECT with a patient source (else None; EXCEPT is not handled). The leaves are
    combined with INTERSECT (distinct) or UNION (distinct) over their patient_ref, whatever columns the user's branches select: an
    INTERSECT of episode_ref lists becomes an intersection of patients. A top-level set operation with a WITH clause, or a query
    wrapped in parentheses, gives None. The probe reads the same tables with the same filters as the user's query, so it costs about
    as much as the query without its aggregation; it is run up to three times per growth.
    """
    if isinstance(tree, exp.Select):
        sel = _probe_select(tree, columns)
        return None if sel is None else "SELECT count(DISTINCT fnx_p) FROM (%s) AS fnx_probe" % sel
    if isinstance(tree, (exp.Intersect, exp.Union)) and not tree.args.get("with"):
        sels = [_probe_select(leaf.this if isinstance(leaf, exp.Subquery) else leaf, columns) for leaf in _leaves(tree, type(tree))]
        if not sels or any(s is None for s in sels):
            return None
        joiner = " INTERSECT " if isinstance(tree, exp.Intersect) else " UNION "
        return "SELECT count(DISTINCT fnx_p) FROM (%s) AS fnx_probe" % joiner.join("(%s)" % s for s in sels)
    return None


# ------------------------------------------------------------------ public entry point
@dataclass
class Result:
    """What Augmenter.augment returns to sqlshim.

    `sql`: the statement to forward (always the text received); `generated`: patients added by this request (0 when nothing was
    generated, also after an internal error); `note`: short reason, for logs and tests ("cohort 12", "no filters", "error"...).
    """
    sql: str
    generated: int = 0
    note: str = ""


class Augmenter:
    """The sqlshim hook: decides, per statement, whether the warehouse must grow before the statement runs (see the module docstring).

    `upstream`: (host, port[, https]) of Trino for the internal queries; `enabled`: False makes every call a pass-through; `budget`:
    seconds per request (deadline of the TrinoClient); `now`: fixed "today" for predicates.extract (tests), None = the clock;
    `log`: message sink; `warehouse`: Parquet directory (default WAREHOUSE). State shared by all request threads: the cached schema,
    `_unsatisfied` (canonical filters that did not reach MIN_RESULTS after a growth; in memory only, lost on restart) and the lock.
    """

    def __init__(self, upstream, enabled=True, budget=150, now=None, log=print, warehouse=None):
        self.upstream, self.enabled, self.budget, self.now, self.log = upstream, enabled, budget, now, log
        self.warehouse = warehouse or WAREHOUSE
        self._schema = None  # (columns, ctypes) once loaded; filled without the lock (two threads may both load it, same result)
        self._unsatisfied = set()  # read and written only under _lock
        self._lock = threading.Lock()  # one growth at a time: concurrent identical queries must not add the patients twice

    def _get_schema(self, client):
        """The warehouse schema, loaded through `client` on first use and then cached (the schema does not change at run time)."""
        if self._schema is None:
            self._schema = client.schema()
        return self._schema

    def augment(self, sql):
        """Entry point called by sqlshim for every POST /v1/statement: returns Result(sql, generated, note) and never raises.

        Only statements that start with WITH or SELECT (case-insensitive, after optional whitespace) are examined. Any exception of
        `_augment` is logged and gives Result(sql, 0, "error"); files that grow.write had already written stay in the warehouse.
        """
        if not self.enabled or not re.match(r"(?is)^\s*(WITH|SELECT)\b", sql):
            return Result(sql, 0, "skip: not a SELECT")
        try:
            return self._augment(sql)
        except Exception as exc:  # never break a query because of the completion layer
            self.log("[cohort] skipped (%s: %s)" % (type(exc).__name__, str(exc)[:160]))
            return Result(sql, 0, "error")

    def _augment(self, sql):
        """The decision and the growth for one statement (steps 2-6 of the module docstring); may raise, `augment` catches.

        Side effects: internal Trino queries (schema on first use, one to three probes, grow's queries), new Parquet files when it
        generates, `_unsatisfied` updated, one log line per growth or implausible refusal.
        """
        client = TrinoClient(self.upstream, deadline=time.monotonic() + self.budget)  # the budget starts now (lock wait included)
        columns, ctypes = self._get_schema(client)
        tree = sqlglot.parse_one(sql, read="trino")
        if any(s.args.get("having") is not None or s.args.get("qualify") is not None for s in tree.find_all(exp.Select)):
            # "patients with more than 40 admissions": an aggregate condition cannot be built row by row
            return Result(sql, 0, "aggregate condition (HAVING): not generated")
        if has_text_filter(tree):
            # owner's decision: generated reports are random, so a filter on their content would never be met
            return Result(sql, 0, "filter on report text: not generated")
        import datetime as dt
        now = self.now or dt.datetime.now().replace(microsecond=0)
        try:
            preds, tables, alts = P.extract(tree, columns, ctypes, now)
        except P.Implausible as exc:  # an age of 30000 years, year 9999999...: the honest answer is the (empty) real one
            self.log("[cohort] nothing generated: implausible filters (%s)" % exc)
            return Result(sql, 0, "implausible: %s" % exc)
        if not preds and not alts:
            return Result(sql, 0, "no filters")
        every = list(preds) + [p for alt in alts for br in alt for p in br]  # common filters plus every OR branch
        # "any" is the marker of a negated scope without filters (NOT IN (SELECT patient_ref FROM exitus)), not an id filter
        if any(p.column in P.IDENTITY_COLUMNS and p.op != "any" for p in every):
            return Result(sql, 0, "filter by patient/episode id")
        if hits_encoding_trap(every):
            return Result(sql, 0, "accent filter on a double-encoded column: empty result preserved")
        probe = build_probe(tree, columns)
        if probe is None:
            return Result(sql, 0, "no patient source")
        _, rows = client.query(probe)
        count = rows[0][0] if rows else 0
        if count >= MIN_RESULTS:
            return Result(sql, 0, "cohort %d" % count)
        with self._lock:  # no timeout: waits for any growth in progress; released on return and on exceptions
            _, rows = client.query(probe)  # another request may have grown the warehouse while this one waited
            count = rows[0][0] if rows else 0
            if count >= MIN_RESULTS:
                return Result(sql, 0, "cohort %d" % count)
            # canonical form of the filters: sorted Pred keys (table.column op value [ci] [!neg]) | tables | OR branches. Pred.key()
            # has no alias, and a negated Pred's key carries predicates.py's group id ("n" / "a" + hex id() of a sqlglot node), which
            # differs from one parse to the next: for queries with negations the canon (seed, `_unsatisfied`) is not stable.
            canon = ("|".join(sorted(p.key() for p in preds)) + "||" + ",".join(sorted(tables)) + "||"
                     + "/".join(sorted("&".join(sorted(p.key() for p in br)) for alt in alts for br in alt)))
            if canon in self._unsatisfied:
                return Result(sql, 0, "filters already tried without reaching %d patients" % MIN_RESULTS)
            seed = int(hashlib.sha256(canon.encode()).hexdigest()[:12], 16)  # first 12 hex digits = 48 bits
            summary = grow.grow(client, columns, ctypes, preds, alts, NEW_CASES, seed, self.warehouse, self.log)
            _, rows = client.query(probe)  # files are already written here: an exception now reports "error" but keeps them
            after = rows[0][0] if rows else 0
            if after < MIN_RESULTS:  # the filters cannot be met by construction: do not keep adding patients on every run
                self._unsatisfied.add(canon)
        # a grow.GrowError (no patient could be made) propagates before this point: the canon is not recorded in that case
        self.log("[cohort] cohort=%d < %d: added %d patients (%s); cohort now %d" % (
            count, MIN_RESULTS, summary["patients"], ", ".join("%s %d" % kv for kv in sorted(summary["rows"].items())), after))
        return Result(sql, summary["patients"], "generated")
