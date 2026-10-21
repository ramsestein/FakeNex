"""Cohort completion for FakeNex.

When a query selects a cohort with filters (WHERE / JOIN ... ON conditions on columns of the base tables) and fewer than
MIN_RESULTS distinct patients satisfy them, NEW_CASES new patients that satisfy exactly those filters are generated with the
same simulator that built the base data (grow.py) and APPENDED to the warehouse, in every table. Only then is the user's query
executed, unchanged. The warehouse keeps growing for as long as the service lives (a redeploy rebuilds it from the image).
Generated patient_ref / episode_ref values are >= ID_BASE.

Text: each new patient gets one randomly chosen clinical course (NOTA_CLIN) and four other randomly chosen reports from other
patients, re-keyed.
"""
import hashlib
import http.client
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

try:
    import grow
    import predicates as P
except ImportError:  # imported as part of a package
    from . import grow
    from . import predicates as P

SCHEMA = "datascope_gestor_prod"
CATALOG = "awsdatacatalog"
MIN_RESULTS = 10
NEW_CASES = 10
ID_BASE = grow.ID_BASE
WAREHOUSE = os.environ.get("FAKENEX_WAREHOUSE", "/data/warehouse/" + SCHEMA)
# Columns whose accents are double-encoded in the real DataNex: a filter with an accented character legitimately returns nothing
# there (documented trap), so it must not be "fixed" by generating rows that contain the correct accent.
ENCODING_TRAP = {("lab_microbiologia", "method_descr"), ("lab_microbiologia", "micro_descr"), ("lab_microbiologia", "result"),
                 ("micro", "method_descr"), ("micro", "result_text")}


def hits_encoding_trap(preds):
    for p in preds:
        if (p.table, p.column) in ENCODING_TRAP:
            vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
            if any(isinstance(v, str) and any(ord(ch) > 127 for ch in v) for v in vals):
                return True
    return False


def has_text_filter(tree):
    """True when a WHERE / JOIN ... ON condition looks at the content of the report sections (section_text)."""
    conds = [w.this for w in tree.find_all(exp.Where)] + [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on") is not None]
    return any(c.name.lower() == "section_text" for cond in conds for c in cond.find_all(exp.Column))


class CohortError(Exception):
    pass


# ------------------------------------------------------------------ Trino client (internal queries)
def _connect(upstream, timeout):
    host, port = upstream[0], upstream[1]
    return (http.client.HTTPSConnection if len(upstream) > 2 and upstream[2] else http.client.HTTPConnection)(host, port, timeout=timeout)


class TrinoClient:
    def __init__(self, upstream, user="fakenex-internal", deadline=None):
        self.upstream, self.user, self.deadline = upstream, user, deadline

    def query(self, sql, timeout=120):
        hdr = {"X-Trino-User": self.user, "X-Trino-Catalog": CATALOG, "X-Trino-Schema": SCHEMA, "Content-Type": "text/plain; charset=utf-8"}
        for attempt in range(40):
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
                            raise TimeoutError(msg)
                        raise CohortError(msg[:300])
                    if res.get("columns") and cols is None:
                        cols = res["columns"]
                    rows += res.get("data", [])
                    nxt = res.get("nextUri")
                    if not nxt:
                        return cols or [], rows
                    if self.deadline and time.monotonic() > self.deadline:
                        raise CohortError("time budget exceeded")
                    conn.request("GET", "/v1/" + nxt.split("/v1/", 1)[1], headers=hdr)
                    res = json.loads(conn.getresponse().read())
            except TimeoutError:
                time.sleep(1.5)
            finally:
                conn.close()
        raise CohortError("trino not ready")

    def schema(self):
        _, rows = self.query("SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = '%s' "
                             "ORDER BY table_name, ordinal_position" % SCHEMA)
        columns, ctypes = {}, {}
        for t, c, d in rows:
            columns.setdefault(t, []).append(c)
            ctypes.setdefault(t, {})[c] = d
        return columns, ctypes


# ------------------------------------------------------------------ probe
def _probe_select(tree, columns):
    """`SELECT <patient> AS fnx_p FROM <the select's FROM/JOIN/WHERE>`, or None when no source exposes patient_ref."""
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
    while isinstance(node, exp.Subquery) and not node.args.get("with"):
        node = node.this
    if isinstance(node, kind) and not node.args.get("with") and not node.args.get("order") and not node.args.get("limit"):
        return _leaves(node.this, kind) + _leaves(node.expression, kind)
    return [node]


def build_probe(tree, columns):
    """`SELECT count(DISTINCT patient) FROM (<the query's FROM/JOIN/WHERE>)`; for INTERSECT / UNION of selects, the same over the
    combined patient sets. None when no source exposes patient_ref."""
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
    sql: str
    generated: int = 0
    note: str = ""


class Augmenter:
    def __init__(self, upstream, enabled=True, budget=150, now=None, log=print, warehouse=None):
        self.upstream, self.enabled, self.budget, self.now, self.log = upstream, enabled, budget, now, log
        self.warehouse = warehouse or WAREHOUSE
        self._schema = None
        self._unsatisfied = set()
        self._lock = threading.Lock()  # one growth at a time: concurrent identical queries must not add the patients twice

    def _get_schema(self, client):
        if self._schema is None:
            self._schema = client.schema()
        return self._schema

    def augment(self, sql):
        if not self.enabled or not re.match(r"(?is)^\s*(WITH|SELECT)\b", sql):
            return Result(sql, 0, "skip: not a SELECT")
        try:
            return self._augment(sql)
        except Exception as exc:  # never break a query because of the completion layer
            self.log("[cohort] skipped (%s: %s)" % (type(exc).__name__, str(exc)[:160]))
            return Result(sql, 0, "error")

    def _augment(self, sql):
        client = TrinoClient(self.upstream, deadline=time.monotonic() + self.budget)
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
        every = list(preds) + [p for alt in alts for br in alt for p in br]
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
        with self._lock:
            _, rows = client.query(probe)  # another request may have grown the warehouse while this one waited
            count = rows[0][0] if rows else 0
            if count >= MIN_RESULTS:
                return Result(sql, 0, "cohort %d" % count)
            canon = ("|".join(sorted(p.key() for p in preds)) + "||" + ",".join(sorted(tables)) + "||"
                     + "/".join(sorted("&".join(sorted(p.key() for p in br)) for alt in alts for br in alt)))
            if canon in self._unsatisfied:
                return Result(sql, 0, "filters already tried without reaching %d patients" % MIN_RESULTS)
            seed = int(hashlib.sha256(canon.encode()).hexdigest()[:12], 16)
            summary = grow.grow(client, columns, ctypes, preds, alts, NEW_CASES, seed, self.warehouse, self.log)
            _, rows = client.query(probe)
            after = rows[0][0] if rows else 0
            if after < MIN_RESULTS:  # the filters cannot be met by construction: do not keep adding patients on every run
                self._unsatisfied.add(canon)
        self.log("[cohort] cohort=%d < %d: added %d patients (%s); cohort now %d" % (
            count, MIN_RESULTS, summary["patients"], ", ".join("%s %d" % kv for kv in sorted(summary["rows"].items())), after))
        return Result(sql, summary["patients"], "generated")
