"""Cohort completion for FakeNex.

When a query selects a cohort with filters (WHERE / JOIN ... ON conditions on columns of the base tables) and fewer than
MIN_RESULTS distinct patients satisfy them, NEW_CASES new patients that satisfy exactly those filters are generated with the
same simulator that built the base data (grow.py) and APPENDED to the warehouse, in every table. Only then is the user's query
executed, unchanged. The warehouse keeps growing for as long as the service lives (a redeploy rebuilds it from the image), within
grow.py's limits (MAX_GROWTHS_PER_HOUR, MAX_GROWTHS_TOTAL). Generated patient_ref / episode_ref values are >= grow.ID_BASE.

Text: each new patient gets one randomly chosen clinical course (NOTA_CLIN) and up to four other randomly chosen reports from other
patients, re-keyed.

Where this module sits in the request path
------------------------------------------
Client -> Caddy (public port 8080) -> runtime/sqlshim.py (127.0.0.1:8082, only POST /v1/statement[/]) -> UNNEST rewrite ->
Augmenter.augment(sql) (this module, called synchronously in the proxy's request thread) -> the proxy forwards the returned SQL (always
the same text it passed in) to Trino (127.0.0.1:8081). runtime/launch.py creates ONE Augmenter per process when FAKENEX_COMPLETE is
true (the default) and sqlglot imports; otherwise no hook is installed and queries are forwarded as written.

Algorithm (Augmenter._augment)
------------------------------
1. Gate: disabled, or the text does not start with WITH / SELECT once leading whitespace, comments (-- and /* */) and opening
   parentheses are skipped (is_query) -> pass through.
2. Schema (information_schema.columns, cached for the life of the Augmenter); sqlglot parse in the Trino dialect; parentheses around
   the whole statement are looked through.
3. Refusals (the query runs as written): HAVING / QUALIFY anywhere; a WHERE / ON that reads section_text, directly or through an alias
   of it defined in a CTE / subquery; implausible filters (predicates.Implausible: impossible ages, dates, values, contradictions);
   no extractable filter; a filter on patient_ref / episode_ref; an accented filter on a double-encoded column (ENCODING_TRAP); no
   source exposing patient_ref (no probe).
4. Probe: `SELECT count(DISTINCT fnx_p) FROM (<the query's FROM / JOIN / WHERE, selecting patient_ref AS fnx_p>)` (build_probe).
   MIN_RESULTS or more -> pass through.
5. The lock, waited for at most until MIN_GROW_SECONDS before the deadline ("busy" otherwise). Under it: probe again (another request
   may have grown the warehouse meanwhile); if the canonical filters already failed in this process (`_unsatisfied`), stop; else
   seed = first 48 bits of sha256(canonical filters) and grow.grow(NEW_CASES patients, deadline). grow.GrowLimit (a growth limit was
   reached) -> Result with a notice for the user; grow.GrowTimeout -> nothing written, nothing remembered; grow.GrowError (no patient
   could be made) -> the canon is remembered. Once grow returned, the files are written and the growth is reported as such whatever
   happens next: a final probe with its own short budget (FINAL_PROBE_SECONDS) decides whether the filters are remembered as
   unsatisfiable (still below MIN_RESULTS); if that probe fails, nothing is remembered.
6. Result(sql unchanged, generated = patients made, note, notice) -> sqlshim adds the X-FakeNex-Generated-Cases header when
   generated > 0 and the X-FakeNex-Notice header when there is a notice.

Concurrency model
-----------------
One threading.Lock per Augmenter serialises growths inside this process (sqlshim's server runs one thread per connection). The
lock is held across all the network calls of a growth (re-probe, grow's seed / diag_ref queries, final probe), so requests that need
a growth queue behind it; requests whose first probe already reaches MIN_RESULTS never take the lock. Waiting for the lock is bounded:
a request gives up ("busy", query run as written) when the lock is not free while at least MIN_GROW_SECONDS of its budget remain.
There is no inter-process coordination: two proxy processes on the same warehouse would not exclude each other (launch.py starts only
one).

Time budget and failure model
-----------------------------
`budget` (BUDGET = 150 s) becomes a deadline (time.monotonic) at the start of each request. TrinoClient checks it before every HTTP
request and poll, bounds every socket wait by it, and cancels (DELETE of the nextUri) a query it abandons; grow.grow checks it before
every patient, every module run and right before writing, and raises GrowTimeout with nothing written. So a request either writes a
complete batch and reports it, or leaves the warehouse as it was. Every exception inside `_augment` is caught by `augment`, logged, and
turned into Result(original sql, 0, "error"), so the user's query always runs; no path reports "error" after a batch was written.

Constants and environment
-------------------------
MIN_RESULTS = 10 (generation when the probe counts fewer distinct patients), NEW_CASES = 10 (patients asked from grow.grow), BUDGET =
150 s, MIN_GROW_SECONDS = 45 s, FINAL_PROBE_SECONDS = 30 s, TrinoClient: up to INIT_ATTEMPTS = 40 attempts with INIT_PAUSE = 1.5 s
pauses while Trino is starting, 120 s socket timeout (never beyond the deadline), CANCEL_TIMEOUT = 5 s for the cancelling DELETE.
INTERNAL_USER: the X-Trino-User of the internal queries, random per process (S5). FAKENEX_WAREHOUSE: warehouse directory (default
/data/warehouse/datascope_gestor_prod). FAKENEX_COMPLETE is read by launch.py.

Interactions
------------
runtime/predicates.py (extract, Pred, Implausible, IDENTITY_COLUMNS), runtime/grow.py (grow, cleanup, GrowError, GrowTimeout,
GrowLimit, pred_sql), runtime/sqlshim.py (calls `augment`), Trino over HTTP as user INTERNAL_USER (catalog awsdatacatalog, schema
datascope_gestor_prod).
"""
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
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
MIN_RESULTS = 10  # a cohort with fewer distinct patients than this triggers a growth
NEW_CASES = 10  # patients asked from grow.grow per growth
BUDGET = 150  # seconds per request (Augmenter default): probes, lock wait and the growth itself
MIN_GROW_SECONDS = 45  # the lock is only waited for while at least this much of the budget would remain for the growth
FINAL_PROBE_SECONDS = 30  # budget of the bookkeeping probe that follows a written batch (the batch counts as written whatever it says)
INIT_ATTEMPTS = 40  # TrinoClient: POST attempts while Trino answers "initializing" (about a minute of start-up)
INIT_PAUSE = 1.5  # seconds between those attempts
CANCEL_TIMEOUT = 5  # socket timeout of the DELETE that cancels an abandoned query
# X-Trino-User of the internal queries: random per process, so nobody can pose as it to list the probes (which embed other users'
# FROM / WHERE) in system.runtime.queries. Trino has no authentication here; the name only labels the queries.
INTERNAL_USER = "fakenex-internal-" + secrets.token_hex(12)
WAREHOUSE = os.environ.get("FAKENEX_WAREHOUSE", "/data/warehouse/" + SCHEMA)  # the Parquet directory Trino reads (see Dockerfile)
# Columns whose accents are double-encoded in the real DataNex: a filter with an accented character legitimately returns nothing
# there (documented trap), so it must not be "fixed" by generating rows that contain the correct accent.
ENCODING_TRAP = {("lab_microbiologia", "method_descr"), ("lab_microbiologia", "micro_descr"), ("lab_microbiologia", "result"),
                 ("micro", "method_descr"), ("micro", "result_text")}
# What may precede the first keyword of a query: whitespace, -- line comments, /* block */ comments and opening parentheses.
_LEAD = re.compile(r"(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/|\()*", re.S)


def is_query(sql):
    """True when `sql` is a WITH / SELECT statement (case-insensitive) once leading whitespace, comments and opening parentheses
    are skipped. An unterminated /* comment is not skipped (the text is then not a query for this test)."""
    return re.match(r"(WITH|SELECT)\b", sql[_LEAD.match(sql).end():], re.I) is not None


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

    The names that carry section text are section_text itself plus, transitively, every alias defined over an expression that reads
    one of them: `SELECT sec.section_text AS txt` in a CTE or subquery, and the column lists of CTEs / derived tables
    (`WITH t(p, txt) AS (SELECT cr.patient_ref, sec.section_text ...)`). Looks anywhere in the tree (CTEs and subqueries included)
    for a column with one of those names inside a WHERE or a JOIN's ON. A column only named so in the SELECT list does not count.
    An unrelated column that happens to share a derived alias name is also counted (the growth is then refused, the safe side).
    """
    derived = {"section_text"}
    reads = lambda node: any(c.name.lower() in derived for c in node.find_all(exp.Column))
    changed = True
    while changed:  # until no new name: an alias of an alias of section_text...
        changed = False
        for a in tree.find_all(exp.Alias):
            name = (a.alias or "").lower()
            if name and name not in derived and reads(a.this):
                derived.add(name)
                changed = True
        for ta in tree.find_all(exp.TableAlias):  # WITH t(a, b) AS (SELECT x, y ...): position i of the list names select item i
            body = ta.parent.this if isinstance(ta.parent, (exp.CTE, exp.Subquery)) else None
            if isinstance(body, exp.Select) and ta.columns:
                for ident, e in zip(ta.columns, body.expressions):
                    if ident.name.lower() not in derived and reads(e):
                        derived.add(ident.name.lower())
                        changed = True
    conds = [w.this for w in tree.find_all(exp.Where)] + [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on") is not None]
    return any(c.name.lower() in derived for cond in conds for c in cond.find_all(exp.Column))


def has_negation(tree):
    """True when the statement excludes rows through another table: NOT EXISTS, NOT IN (subquery) or EXCEPT. Used only for
    warehouses grown by gengrow, whose negations predicates.extract cannot tie to the root key (DataNex correlates on
    patient_ref / episode_ref), so they would be silently ignored."""
    if tree.find(exp.Except):
        return True
    for node in tree.find_all(exp.Not):
        inner = node.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        if isinstance(inner, exp.Exists) or (isinstance(inner, exp.In) and inner.args.get("query") is not None):
            return True
    return False


class CohortError(Exception):
    """An internal Trino query failed, did not answer in time, or the time budget ran out; caught by Augmenter.augment like any
    other exception."""
    pass


class _Initializing(Exception):
    """Internal retry signal of TrinoClient.query: Trino answered that it is still initializing."""
    pass


# ------------------------------------------------------------------ Trino client (internal queries)
def _connect(upstream, timeout):
    """New HTTP(S) connection to `upstream` = (host, port[, use_https]); `timeout` is the socket timeout in seconds."""
    host, port = upstream[0], upstream[1]
    return (http.client.HTTPSConnection if len(upstream) > 2 and upstream[2] else http.client.HTTPConnection)(host, port, timeout=timeout)


def _path(next_uri):
    """The path of a nextUri: only the path is used, so the host Trino put in it (the public one) does not matter."""
    return "/v1/" + next_uri.split("/v1/", 1)[1]


class TrinoClient:
    """Minimal client of Trino's REST protocol for the internal queries (probe, schema, grow's seed rows and diag_ref map).

    Talks directly to Trino (not through sqlshim, so no rewrite and no recursion into the Augmenter), as `user` (default
    INTERNAL_USER, random per process). `deadline` is a time.monotonic() value or None.
    """

    def __init__(self, upstream, user=None, deadline=None):
        self.upstream, self.user, self.deadline = upstream, user or INTERNAL_USER, deadline

    def _expired(self):
        return self.deadline is not None and time.monotonic() > self.deadline

    def _cancel(self, next_uri, hdr):
        """Best-effort DELETE of `next_uri` (Trino cancels the query), on a new connection with CANCEL_TIMEOUT; errors are ignored."""
        try:
            conn = _connect(self.upstream, CANCEL_TIMEOUT)
            try:
                conn.request("DELETE", _path(next_uri), headers=hdr)
                conn.getresponse().read()
            finally:
                conn.close()
        except (OSError, http.client.HTTPException, IndexError):
            pass

    def query(self, sql, timeout=120):
        """Runs `sql` to completion and returns (columns, rows): Trino's column descriptors ([] when none) and every row of every page.

        Protocol: POST /v1/statement, then GET each nextUri on the same keep-alive connection until there is none. Errors: a Trino error
        whose message contains "initializing" (server still starting) is retried after INIT_PAUSE seconds, up to INIT_ATTEMPTS attempts
        in total; any other Trino error raises CohortError with the first 300 characters of the message. The socket timeout is `timeout`
        seconds, never more than what remains of the deadline (at least 1 s); a socket timeout is NOT retried: it raises CohortError
        (and cancels the query when its nextUri is known). The deadline is checked before each attempt and each poll; when it has passed,
        CohortError("time budget exceeded") is raised and the running query is cancelled. Connection errors (OSError other than
        timeouts) propagate.
        """
        hdr = {"X-Trino-User": self.user, "X-Trino-Catalog": CATALOG, "X-Trino-Schema": SCHEMA, "Content-Type": "text/plain; charset=utf-8"}
        for attempt in range(INIT_ATTEMPTS):
            if self._expired():
                raise CohortError("time budget exceeded")
            wait = timeout if self.deadline is None else max(1.0, min(timeout, self.deadline - time.monotonic()))
            conn = _connect(self.upstream, wait)
            nxt = None
            try:
                try:
                    conn.request("POST", "/v1/statement", sql.encode("utf-8"), hdr)
                    res = json.loads(conn.getresponse().read())
                    cols, rows = None, []
                    while True:
                        if "error" in res:
                            msg = res["error"].get("message", "")
                            if "initializing" in msg and attempt < INIT_ATTEMPTS - 1:
                                raise _Initializing(msg)
                            raise CohortError(msg[:300])
                        if res.get("columns") and cols is None:
                            cols = res["columns"]
                        rows += res.get("data", [])
                        nxt = res.get("nextUri")
                        if not nxt:
                            return cols or [], rows
                        if self._expired():
                            self._cancel(nxt, hdr)
                            raise CohortError("time budget exceeded")
                        conn.request("GET", _path(nxt), headers=hdr)  # same path, our own host / port
                        res = json.loads(conn.getresponse().read())
                except (TimeoutError, socket.timeout):  # Trino did not answer within `wait` seconds (one class since 3.10)
                    if nxt:
                        self._cancel(nxt, hdr)
                    raise CohortError("trino did not answer within %.0f s" % wait)
            except _Initializing:
                time.sleep(INIT_PAUSE)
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
def _nullable(sel):
    """Names (alias or table name) of the sources of SELECT `sel` that an outer join can NULL-extend: the right side of a LEFT JOIN,
    everything before a RIGHT JOIN, both sides of a FULL JOIN. Their patient_ref may be NULL for rows the query keeps."""
    frm = sel.args.get("from_") or sel.args.get("from")  # the arg name changed in recent sqlglot versions
    seen = [frm.this.alias_or_name] if frm is not None and frm.this is not None else []
    out = set()
    for j in sel.args.get("joins") or []:
        name, side = j.this.alias_or_name, (j.args.get("side") or "").upper()
        if side == "LEFT":
            out.add(name)
        elif side == "RIGHT":
            out.update(seen)
        elif side == "FULL":
            out.update(seen)
            out.add(name)
        seen.append(name)
    return out


def _projection(sel):
    """The select items of SELECT `sel` when they can be kept in a set-operation probe (no star, aggregate or window function, no
    GROUP BY), else None."""
    items = sel.expressions
    if not items or sel.args.get("group") or any(e.find(exp.Star) or e.find(exp.AggFunc) or e.find(exp.Window) for e in items):
        return None
    return items


def _probe_select(tree, columns, keep=None, key="patient_ref"):
    """`SELECT [<keep items> AS fnx_c0, ...,] <patient> AS fnx_p FROM <the select's FROM/JOIN/WHERE>`, or None when no source exposes
    patient_ref.

    Works on a copy of the SELECT `tree`: the select list is replaced and GROUP BY, HAVING, ORDER BY, LIMIT, OFFSET, DISTINCT, QUALIFY
    and WINDOW of this level are dropped; WITH, FROM, JOINs (with their ON) and WHERE are kept as they are, including LIMITs inside CTEs
    and subqueries. The patient column is taken from the first source of the scope (in sqlglot's order: FROM, then the joins) that is a
    base table having patient_ref and that no outer join NULL-extends (_nullable: with `d RIGHT JOIN episodes e` it is e), else from the
    first such CTE / derived table whose select list names patient_ref, else from a NULL-extended source as a last resort. `keep`
    (set-operation leaves, see build_probe) is the list of the user's select items, kept in front as fnx_c0, fnx_c1... The SQL is
    regenerated by sqlglot in the Trino dialect.
    """
    if not isinstance(tree, exp.Select):
        return None
    t = tree.copy()
    scope = build_scope(t)
    nullable = _nullable(t)
    is_table = lambda src: isinstance(src, exp.Table) and src.name in columns and key in columns[src.name]
    is_derived = lambda src: not isinstance(src, exp.Table) and key in [s.lower() for s in src.expression.named_selects]
    alias = None
    for preserved in (True, False):  # a source the joins keep whole first; a NULL-extended one only when nothing else has patients
        for test in (is_table, is_derived):
            alias = next((name for name, src in scope.sources.items() if (name not in nullable) == preserved and test(src)), None)
            if alias is not None:
                break
        if alias is not None:
            break
    if alias is None:
        return None
    items = [exp.alias_(e.unalias().copy(), "fnx_c%d" % i) for i, e in enumerate(keep or [])]
    t.set("expressions", items + [exp.alias_(exp.column(key, table=alias or None), "fnx_p")])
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


def build_probe(tree, columns, key="patient_ref"):
    """`SELECT count(DISTINCT patient) FROM (<the query's FROM/JOIN/WHERE>)`; for INTERSECT / UNION of selects, the same over the
    combined branches. None when no source exposes patient_ref.

    For a set operation every leaf must be a SELECT with a patient source (else None; EXCEPT is not handled). When every leaf's select
    list can be kept (_projection) and all have the same length, each branch selects the user's items AND its patient, so an
    INTERSECT of episode_ref lists intersects (episode, patient) pairs, i.e. counts the patients of the episodes in both branches, not
    the patients that appear in both; otherwise (star, aggregates...) the branches select only their patient. The leaves are combined
    with INTERSECT (distinct) or UNION (distinct). A top-level set operation with a WITH clause gives None. The probe reads the same
    tables with the same filters as the user's query, so it costs about as much as the query without its aggregation; it is run up to
    three times per growth.
    """
    if isinstance(tree, exp.Select):
        sel = _probe_select(tree, columns, key=key)
        return None if sel is None else "SELECT count(DISTINCT fnx_p) FROM (%s) AS fnx_probe" % sel
    if isinstance(tree, (exp.Intersect, exp.Union)) and not tree.args.get("with"):
        leaves = [leaf.this if isinstance(leaf, exp.Subquery) else leaf for leaf in _leaves(tree, type(tree))]
        keep = [(_projection(leaf) if isinstance(leaf, exp.Select) else None) for leaf in leaves]
        if any(k is None for k in keep) or len({len(k) for k in keep}) != 1:
            keep = [None] * len(leaves)
        sels = [_probe_select(leaf, columns, k, key=key) for leaf, k in zip(leaves, keep)]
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
    generated, also after an internal error); `note`: short reason, for logs and tests ("cohort 12", "no filters", "generated",
    "growth limit: ...", "error"...); `notice`: a sentence for the user who sent the query, set when a growth was needed but refused by a
    limit (empty otherwise). sqlshim sends `generated` as the X-FakeNex-Generated-Cases header and a non-empty `notice` as the
    X-FakeNex-Notice header (tools/fakenex_query.py prints it on stderr).
    """
    sql: str
    generated: int = 0
    note: str = ""
    notice: str = ""


class Augmenter:
    """The sqlshim hook: decides, per statement, whether the warehouse must grow before the statement runs (see the module docstring).

    `upstream`: (host, port[, https]) of Trino for the internal queries; `enabled`: False makes every call a pass-through; `budget`:
    seconds per request (the deadline handed to TrinoClient and grow.grow); `now`: fixed "today" for predicates.extract (tests), None =
    the clock; `log`: message sink; `warehouse`: Parquet directory (default WAREHOUSE). Creating it removes the files an interrupted
    growth left in the warehouse (grow.cleanup). State shared by all request threads: the cached schema, `_unsatisfied` (canonical
    filters -> why they were given up: a GrowError, or still below MIN_RESULTS after a growth; in memory only, lost on restart) and the
    lock.
    """

    def __init__(self, upstream, enabled=True, budget=BUDGET, now=None, log=print, warehouse=None, generic=None):
        self.upstream, self.enabled, self.budget, self.now, self.log = upstream, enabled, budget, now, log
        self.warehouse = warehouse or WAREHOUSE
        # generic: a gengrow.GenericGrower for a warehouse built from another context document (its root key replaces
        # patient_ref, its identifiers replace patient_ref / episode_ref, and it makes the batches instead of grow.grow)
        self.generic = generic
        self.key = generic.root_key if generic else "patient_ref"
        self.identity = generic.identity_columns if generic else P.IDENTITY_COLUMNS
        commit = generic.root if generic else grow.COMMIT_TABLE
        self._schema = None  # (columns, ctypes) once loaded; filled without the lock (two threads may both load it, same result)
        self._unsatisfied = {}  # canon -> reason; read and written only under _lock
        self._lock = threading.Lock()  # one growth at a time: concurrent identical queries must not add the patients twice
        try:  # leftovers of a growth interrupted by a crash or a kill (hidden files, a batch without its demographics file)
            removed = grow.cleanup(self.warehouse, log, commit=commit)
            if removed:
                log("[cohort] removed %d files left by an interrupted growth" % len(removed))
        except OSError as exc:
            log("[cohort] warehouse cleanup failed (%s)" % exc)

    def _get_schema(self, client):
        """The warehouse schema, loaded through `client` on first use and then cached (the schema does not change at run time)."""
        if self._schema is None:
            self._schema = client.schema()
        return self._schema

    def augment(self, sql):
        """Entry point called by sqlshim for every POST /v1/statement: returns Result(sql, generated, note, notice) and never raises.

        Only statements that pass is_query (WITH / SELECT after optional whitespace, comments and parentheses) are examined. Any
        exception of `_augment` is logged and gives Result(sql, 0, "error"); `_augment` never lets one escape after a batch was written.
        """
        if not self.enabled or not is_query(sql):
            return Result(sql, 0, "skip: not a SELECT")
        try:
            return self._augment(sql)
        except Exception as exc:  # never break a query because of the completion layer
            self.log("[cohort] skipped (%s: %s)" % (type(exc).__name__, str(exc)[:160]))
            return Result(sql, 0, "error")

    def _augment(self, sql):
        """The decision and the growth for one statement (steps 2-6 of the module docstring); may raise before anything is written,
        `augment` catches.

        Side effects: internal Trino queries (schema on first use, one to three probes, grow's queries), new Parquet files when it
        generates, `_unsatisfied` updated, one log line per growth, refusal by a limit or implausible filters.
        """
        deadline = time.monotonic() + self.budget  # the budget starts now (lock wait included)
        client = TrinoClient(self.upstream, deadline=deadline)
        columns, ctypes = self._get_schema(client)
        tree = sqlglot.parse_one(sql, read="trino")
        while isinstance(tree, exp.Subquery) and not tree.alias:  # "(SELECT ...)": the statement inside the parentheses
            tree = tree.this
        if any(s.args.get("having") is not None or s.args.get("qualify") is not None for s in tree.find_all(exp.Select)):
            # "patients with more than 40 admissions": an aggregate condition cannot be built row by row
            return Result(sql, 0, "aggregate condition (HAVING): not generated")
        if has_text_filter(tree):
            # owner's decision: generated reports are random, so a filter on their content would never be met
            return Result(sql, 0, "filter on report text: not generated")
        if self.generic is not None and has_negation(tree):
            return Result(sql, 0, "negated filters: not generated for this database")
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
        if any(p.column in self.identity and p.op != "any" for p in every):
            return Result(sql, 0, "filter by patient/episode id")
        if hits_encoding_trap(every):
            return Result(sql, 0, "accent filter on a double-encoded column: empty result preserved")
        probe = build_probe(tree, columns, key=self.key)
        if probe is None:
            return Result(sql, 0, "no patient source")
        _, rows = client.query(probe)
        count = rows[0][0] if rows else 0
        if count >= MIN_RESULTS:
            return Result(sql, 0, "cohort %d" % count)
        wait = deadline - time.monotonic() - MIN_GROW_SECONDS  # never start a growth with less than MIN_GROW_SECONDS left
        if not (self._lock.acquire(timeout=wait) if wait > 0 else self._lock.acquire(blocking=False)):
            self.log("[cohort] cohort=%d < %d: another growth is running, nothing generated" % (count, MIN_RESULTS))
            return Result(sql, 0, "busy: another growth is running, nothing generated")
        try:
            _, rows = client.query(probe)  # another request may have grown the warehouse while this one waited
            count = rows[0][0] if rows else 0
            if count >= MIN_RESULTS:
                return Result(sql, 0, "cohort %d" % count)
            # canonical form of the filters: sorted Pred keys | tables | OR branches. Pred.key() includes the instance alias and the
            # forbidden-group id, both numbered by predicates.py in walking order, so the canon (seed, _unsatisfied) is the same on
            # every request for the same SQL.
            canon = ("|".join(sorted(p.key() for p in preds)) + "||" + ",".join(sorted(tables)) + "||"
                     + "/".join(sorted("&".join(sorted(p.key() for p in br)) for alt in alts for br in alt)))
            if canon in self._unsatisfied:
                return Result(sql, 0, "filters already tried without reaching %d patients (%s)" % (MIN_RESULTS, self._unsatisfied[canon]))
            seed = int(hashlib.sha256(canon.encode()).hexdigest()[:12], 16)  # first 12 hex digits = 48 bits
            try:
                if self.generic is not None:
                    summary = self.generic.grow(client, ctypes, preds, alts, NEW_CASES, seed, self.warehouse, self.log,
                                                deadline=deadline)
                else:
                    summary = grow.grow(client, columns, ctypes, preds, alts, NEW_CASES, seed, self.warehouse, self.log,
                                        deadline=deadline)
            except grow.GrowLimit as exc:  # nothing written; temporary (hourly) or until redeploy (total): not remembered
                self.log("[cohort] cohort=%d < %d: %s" % (count, MIN_RESULTS, exc))
                return Result(sql, 0, "growth limit reached", notice=str(exc))
            except grow.GrowTimeout as exc:  # nothing written; may succeed when the server is less busy: not remembered
                self.log("[cohort] cohort=%d < %d: %s" % (count, MIN_RESULTS, exc))
                return Result(sql, 0, "time budget exceeded: nothing generated")
            except grow.GrowError as exc:  # no patient could be made: running the whole simulation again would give the same
                self._unsatisfied[canon] = str(exc)
                self.log("[cohort] cohort=%d < %d: %s" % (count, MIN_RESULTS, exc))
                return Result(sql, 0, "not generated: %s" % exc)
            # From here on the batch is in the warehouse: whatever happens, this request reports it.
            after = None
            try:
                _, rows = TrinoClient(self.upstream, deadline=time.monotonic() + FINAL_PROBE_SECONDS).query(probe)
                after = rows[0][0] if rows else 0
            except Exception as exc:  # bookkeeping only: the filters are not remembered either way
                self.log("[cohort] final probe failed (%s: %s)" % (type(exc).__name__, str(exc)[:160]))
            if after is not None and after < MIN_RESULTS:  # the filters cannot be met by construction: do not keep adding patients
                self._unsatisfied[canon] = "still %d patients after a growth" % after
        finally:
            self._lock.release()
        dropped = ", ".join("%s %d" % kv for kv in sorted(summary.get("dropped", {}).items()))
        self.log("[cohort] cohort=%d < %d: added %d patients (%s); cohort now %s%s" % (
            count, MIN_RESULTS, summary["patients"], ", ".join("%s %d" % kv for kv in sorted(summary["rows"].items())),
            "unknown" if after is None else after, "; dropped: " + dropped if dropped else ""))
        return Result(sql, summary["patients"], "generated")
