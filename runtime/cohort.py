"""Cohort completion for FakeNex.

When a query selects a cohort with filters (WHERE / JOIN ... ON conditions on columns of the base tables) and fewer than
MIN_RESULTS distinct patients satisfy them, NEW_CASES synthetic cases that satisfy exactly those filters are generated and
injected *into that single query* as inline VALUES (a UNION ALL on each referenced table). Nothing is written anywhere: the
generated rows live only inside the statement that is sent to Trino, they are the same for the same filters (seeded by them)
and they are invisible to every other query and user. Generated patient_ref/episode_ref values are >= ID_BASE.

A case is built by cloning a real episode of the base data (re-keying every identifier consistently across tables, so joins by
patient_ref / episode_ref hold) and then forcing the filtered columns to values that satisfy the filters. Text: each new case
gets one randomly chosen clinical course (NOTA_CLIN) and four other randomly chosen reports from other cases, re-keyed.
"""
import datetime as dt
import hashlib
import http.client
import json
import random
import re
import threading
import time
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

try:
    import predicates as P
    import sqlshim
except ImportError:  # imported as part of a package
    from . import predicates as P
    from . import sqlshim

SCHEMA = "datascope_gestor_prod"
CATALOG = "awsdatacatalog"
MIN_RESULTS = 5
NEW_CASES = 10
ID_BASE = 1_000_000_000
ID_TOP = 2_000_000_000
PATCH_ROWS = 3
MAX_SQL_CHARS = 900_000
PATIENT_TABLES = {"demographics", "exitus", "health_issues"}
WINDOW_TABLES = {"rc": "result_date"}
NO_PATIENT = {"dic_lab_loinc"}
TEXT_TABLE = "clinical_reports_gestor"
INT_KEYS = ("care_level_ref", "treatment_ref", "surgery_ref")
STR_KEYS = ("case_ref", "sample_ref", "antibiogram_ref", "accession_number")
KEEP_COLUMNS = {"patient_ref", "episode_ref", *INT_KEYS, *STR_KEYS, "id"}
ROW_CAP = {"labs": 24, "rc": 30, "administrations": 24, "prescriptions": 14, "provisions": 8, "dynamic_forms": 16, "special_records": 10,
           "encounters": 8, "diagnostics": 10, "perfusions": 12, "movements": 8, "care_levels": 6}
DEFAULT_CAP = 12
SHIFT_SKIP = {"birth_date"}  # patched directly instead of anchoring the case timeline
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


# ------------------------------------------------------------------ SQL literals
def _q(s):
    return "'" + str(s).replace("'", "''") + "'"


def _split_top(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def lit(v, t):
    """Typed SQL literal for a value of Trino type `t` (so the VALUES rows UNION ALL with the base table without coercion issues)."""
    T = t.lower()
    if v is None:
        return "CAST(NULL AS %s)" % t
    if T in ("integer", "bigint"):
        return "CAST(%d AS %s)" % (int(v), t)
    if T in ("double", "real"):
        f = float(v)
        return "CAST(NULL AS %s)" % t if f != f or f in (float("inf"), float("-inf")) else "CAST(%r AS %s)" % (f, t)
    if T == "varchar":
        return "CAST(%s AS varchar)" % _q(v)
    if T == "date":
        return "DATE '%s'" % str(v)[:10]
    if T.startswith("timestamp"):
        return "CAST(TIMESTAMP '%s' AS %s)" % (_ts(v), t)
    if T.startswith("array("):
        inner = t[6:-1]
        items = ", ".join(_raw(x, inner) for x in v)
        return "CAST(ARRAY[%s] AS %s)" % (items, t) if v else "CAST(ARRAY[] AS %s)" % t
    if T.startswith("row("):
        return "CAST(%s AS %s)" % (_raw(v, t), t)
    raise CohortError("unsupported type " + t)


def _raw(v, t):
    """Literal without a CAST, for the inside of ARRAY[...] / ROW(...)."""
    T = t.lower()
    if v is None:
        return "NULL"
    if T.startswith("row("):
        fields = [f.strip() for f in _split_top(t[4:-1])]
        return "ROW(%s)" % ", ".join(_raw(x, f.split(" ", 1)[1]) for x, f in zip(v, fields))
    if T in ("integer", "bigint"):
        return str(int(v))
    if T in ("double", "real"):
        return repr(float(v))
    return _q(v)


def _ts(v):
    d = P._to_dt(v)
    return d.strftime("%Y-%m-%d %H:%M:%S.") + "%03d" % (d.microsecond // 1000)


def fmt(v, ctype):
    """A temporal / numeric value formatted for a column of type `ctype` (strings stay strings, datetimes become text)."""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        if ctype == "date" or ctype == "varchar":
            return v.strftime("%Y-%m-%d")
        return _ts(v)
    return v


# ------------------------------------------------------------------ cases
@dataclass
class Case:
    index: int
    pid: int
    eid: int | None
    template_ep: int | None
    template_pid: int | None
    start: dt.datetime | None
    end: dt.datetime | None
    data: dict = field(default_factory=dict)  # table -> list of {col: value}


def pred_sql(p):
    c = '"%s"' % p.column
    if isinstance(p.value, dt.datetime):
        return None  # temporal predicates are satisfied by patching, not by template selection
    return {"eq": lambda: "%s = %s" % (c, _q(p.value) if isinstance(p.value, str) else p.value),
            "ne": lambda: "%s <> %s" % (c, _q(p.value) if isinstance(p.value, str) else p.value),
            "in": lambda: "%s IN (%s)" % (c, ", ".join(_q(x) if isinstance(x, str) else str(x) for x in p.value)),
            "like": lambda: "%s LIKE %s" % (c, _q(p.value)),
            "regex": lambda: "regexp_like(%s, %s)" % (c, _q(p.value)),
            "ge": lambda: "%s >= %s" % (c, p.value), "gt": lambda: "%s > %s" % (c, p.value),
            "le": lambda: "%s <= %s" % (c, p.value), "lt": lambda: "%s < %s" % (c, p.value),
            "isnull": lambda: "%s IS NULL" % c, "notnull": lambda: "%s IS NOT NULL" % c}.get(p.op, lambda: None)()


class Builder:
    def __init__(self, client, columns, ctypes, tables, preds, alts, rng, now):
        self.client, self.columns, self.ctypes, self.rng, self.now = client, columns, ctypes, rng, now
        self.tables = [t for t in tables if t in columns and t not in NO_PATIENT and "patient_ref" in columns[t]]
        self.preds = self._group(preds)  # filters every case must satisfy
        self.alts = [tuple(tuple(p for p in br if p.column not in KEEP_COLUMNS) for br in alt) for alt in alts]  # one branch per OR
        self.pred_tables = set(self.preds) | {p.table for alt in self.alts for br in alt for p in br}
        self._seed_cache = {}
        self.salt = "%012x" % rng.getrandbits(48)  # per-query salt: deterministic "random" picks (same filters -> same cases)
        self.text = TEXT_TABLE in self.tables
        self.work = list(self.tables)
        if self.text and "demographics" not in self.work:
            self.work.append("demographics")

    @staticmethod
    def _group(preds):
        out = {}
        for p in preds:
            if p.column not in KEEP_COLUMNS:
                out.setdefault(p.table, {}).setdefault(p.column, []).append(p)
        return out

    def case_preds(self, i):
        """{table: {column: [Pred]}} for case i: the common filters plus one branch of every OR (alternating between cases)."""
        merged = {t: {c: list(ps) for c, ps in cols.items()} for t, cols in self.preds.items()}
        for alt in self.alts:
            for p in alt[i % len(alt)]:
                merged.setdefault(p.table, {}).setdefault(p.column, []).append(p)
        return merged

    def _seeds(self, t, cols):
        """Real rows of `t` that satisfy the categorical filters: their content (code, unit, description...) is copied into the
        patched rows so a forced value stays coherent with the rest of the row (e.g. an 'rc' TEMP reading keeps a plausible value)."""
        preds = [p for ps in cols.values() for p in ps]
        key = (t, tuple(sorted(p.key() for p in preds)))
        if key not in self._seed_cache:
            rows = []
            for kinds in (None, ("eq", "in", "like", "regex", "ne", "nin")):
                conds = [s for p in preds if kinds is None or p.op in kinds for s in [pred_sql(p)] if s]
                if not conds:
                    continue
                rows = self._rows(t, "SELECT * FROM %s.%s WHERE %s ORDER BY %s LIMIT 40" % (SCHEMA, t, " AND ".join(conds), self._rowkey(t)))
                if rows:
                    break
            self._seed_cache[key] = rows
        return self._seed_cache[key]

    # -- helpers
    def _hk(self, expr):
        """Deterministic pseudo-random ordering key for one value."""
        return "xxhash64(to_utf8('%s' || CAST(%s AS varchar)))" % (self.salt, expr)

    def _rowkey(self, t):
        scalar = [c for c in self.columns[t] if not self.ctypes[t][c].startswith(("row(", "array("))][:8]
        return "xxhash64(to_utf8('%s' || concat_ws('|', %s)))" % (self.salt, ", ".join('CAST("%s" AS varchar)' % c for c in scalar))

    def _rows(self, table, sql):
        cols, rows = self.client.query(sql)
        names = [c["name"] for c in cols]
        return [dict(zip(names, r)) for r in rows]

    def _capped(self, table, where, partition):
        cap = ROW_CAP.get(table, DEFAULT_CAP)
        sql = ('SELECT * FROM (SELECT t.*, row_number() OVER (PARTITION BY %s ORDER BY %s) AS fnx_rn FROM %s.%s t WHERE %s) WHERE fnx_rn <= %d'
               % (partition, self._rowkey(table), SCHEMA, table, where, cap))
        out = self._rows(table, sql)
        for r in out:
            r.pop("fnx_rn", None)
        return out

    def _templates(self, n):
        ep_tables = [t for t in self.work if "episode_ref" in self.columns[t] and t not in PATIENT_TABLES and t not in WINDOW_TABLES and t != TEXT_TABLE]
        ep_tables.sort(key=lambda t: (t not in self.pred_tables, t))
        for strict in (True, False):
            tabs = list(ep_tables)
            while tabs:
                parts = []
                for t in tabs:
                    conds = ["episode_ref IS NOT NULL"]
                    if strict:
                        conds += [s for ps in self.preds.get(t, {}).values() for p in ps for s in [pred_sql(p)] if s]
                    parts.append("SELECT DISTINCT episode_ref FROM %s.%s WHERE %s" % (SCHEMA, t, " AND ".join(conds)))
                _, rows = self.client.query("SELECT episode_ref FROM (%s) ORDER BY %s LIMIT %d" % (" INTERSECT ".join(parts), self._hk("episode_ref"), n * 4))
                if rows:
                    return [r[0] for r in rows]
                tabs.pop()
        _, rows = self.client.query("SELECT episode_ref FROM %s.episodes ORDER BY %s LIMIT %d" % (SCHEMA, self._hk("episode_ref"), n * 4))
        return [r[0] for r in rows]

    # -- main
    def build(self, n):
        rng = self.rng
        eps = self._templates(n)
        if not eps:
            raise CohortError("no template episodes")
        picks = [eps[i % len(eps)] for i in range(n)]
        info = {r["episode_ref"]: r for r in self._rows("episodes", "SELECT episode_ref, patient_ref, start_date, end_date FROM %s.episodes WHERE episode_ref IN (%s)"
                                                         % (SCHEMA, ", ".join(str(e) for e in set(picks))))}
        used = set()

        def fresh():
            while True:
                v = rng.randint(ID_BASE, ID_TOP - 1)
                if v not in used:
                    used.add(v)
                    return v

        cases = []
        for i, e in enumerate(picks):
            r = info[e]
            cases.append(Case(i, fresh(), fresh(), e, r["patient_ref"], P._to_dt(r["start_date"]), P._to_dt(r["end_date"])))
        # rows of each template episode, per table
        for t in self.work:
            if t == TEXT_TABLE:
                continue
            cols = self.columns[t]
            by_key = {}
            if t in PATIENT_TABLES:
                pts = sorted({c.template_pid for c in cases})
                for r in self._capped(t, "patient_ref IN (%s)" % ", ".join(map(str, pts)), "patient_ref"):
                    by_key.setdefault(("p", r["patient_ref"]), []).append(r)
            elif t in WINDOW_TABLES:
                dcol = WINDOW_TABLES[t]
                seen, clauses = set(), []
                for c in cases:
                    k = (c.template_pid, c.template_ep)
                    if k not in seen:
                        seen.add(k)
                        clauses.append("(patient_ref = %d AND %s BETWEEN TIMESTAMP '%s' AND TIMESTAMP '%s')" % (c.template_pid, dcol, _ts(c.start), _ts(c.end)))
                for r in self._capped(t, " OR ".join(clauses), "patient_ref"):
                    by_key.setdefault(("p", r["patient_ref"]), []).append(r)
            else:
                for r in self._capped(t, "episode_ref IN (%s)" % ", ".join(str(e) for e in set(picks)), "episode_ref"):
                    by_key.setdefault(("e", r["episode_ref"]), []).append(r)
            missing = []
            for c in cases:
                key = ("p", c.template_pid) if (t in PATIENT_TABLES or t in WINDOW_TABLES) else ("e", c.template_ep)
                rows = by_key.get(key, [])
                if rows:
                    c.data[t] = [dict(r) for r in rows]
                else:
                    missing.append(c)
            if missing and t not in ("demographics",):
                self._borrow(t, missing)
            elif missing:
                for c in missing:
                    c.data[t] = []
        self._rekey(cases)
        self._patch(cases)
        if self.text:
            self._reports(cases)
        out = {}
        for t in self.tables:
            rows = []
            for c in cases:
                for r in c.data.get(t, []):
                    rows.append([r.get(col) for col in self.columns[t]])
            if rows:
                out[t] = rows
        return out, cases

    def _borrow(self, t, missing):
        """Rows for cases whose template episode has none: take another real episode's rows and rebase them to the case's dates."""
        key = "patient_ref" if (t in PATIENT_TABLES or t in WINDOW_TABLES) else "episode_ref"
        _, ks = self.client.query("SELECT k FROM (SELECT DISTINCT %s AS k FROM %s.%s WHERE %s IS NOT NULL) ORDER BY %s LIMIT %d"
                                  % (key, SCHEMA, t, key, self._hk("k"), len(missing) * 2))
        if not ks:
            for c in missing:
                c.data[t] = []
            return
        ids = [k[0] for k in ks]
        rows = self._capped(t, "%s IN (%s)" % (key, ", ".join(map(str, ids))), key)
        groups = {}
        for r in rows:
            groups.setdefault(r[key], []).append(r)
        order = [groups[k] for k in ids if k in groups]
        for j, c in enumerate(missing):
            g = [dict(r) for r in order[j % len(order)]]
            for r in g:
                if r.get("episode_ref") is not None:
                    r["episode_ref"] = c.template_ep  # re-keyed to the case's episode by _rekey
            self._rebase(t, g, c.start)
            c.data[t] = g

    def _temporal(self, t):
        return [c for c in self.columns[t] if self.ctypes[t][c] == "date" or self.ctypes[t][c].startswith("timestamp")]

    def _rebase(self, t, rows, target):
        vals = [P._to_dt(r[c]) for r in rows for c in self._temporal(t) if r.get(c) is not None]
        if not vals or target is None:
            return
        self._shift_rows(t, rows, target - min(vals))

    def _shift_rows(self, t, rows, delta):
        for r in rows:
            for c in self._temporal(t):
                if r.get(c) is not None:
                    r[c] = fmt(P._to_dt(r[c]) + delta, self.ctypes[t][c])

    def _rekey(self, cases):
        for c in cases:
            k = c.index + 1
            for t, rows in c.data.items():
                for r in rows:
                    r["patient_ref"] = c.pid
                    if "episode_ref" in r and r["episode_ref"] is not None:
                        r["episode_ref"] = c.eid if r["episode_ref"] == c.template_ep else None
                    for col in INT_KEYS:
                        if r.get(col) is not None:
                            r[col] = int(r[col]) + 100_000_000 * k
                    for col in STR_KEYS:
                        if r.get(col) is not None:
                            r[col] = "%s~g%d" % (r[col], k)

    def _anchor(self, preds):
        """(table, column) whose predicates move the case timeline, preferring the episode dates."""
        order = sorted(preds, key=lambda t: (t != "episodes", t))
        for t in order:
            for col, ps in preds[t].items():
                if col in SHIFT_SKIP or col == "load_date" or col not in self._temporal(t):
                    continue
                return t, col
        return None

    def _payload(self, t):
        temporal = set(self._temporal(t))
        return [c for c in self.columns[t] if c not in KEEP_COLUMNS and c not in temporal and c != "creation_date"]

    def _patch(self, cases):
        rng = self.rng
        for c in cases:
            preds = self.case_preds(c.index)
            anchor = self._anchor(preds)
            if anchor:
                t, col = anchor
                rows = c.data.get(t) or []
                if rows and rows[0].get(col) is not None:
                    ok, target = P.solve(preds[t][col], self.ctypes[t][col], P._to_dt(rows[0][col]), rng)
                    if ok and isinstance(target, dt.datetime):
                        delta = target - P._to_dt(rows[0][col])
                        for tt, rr in c.data.items():
                            self._shift_rows(tt, rr, delta)
                        c.start, c.end = c.start + delta, c.end + delta
            for t, cols in preds.items():
                if t == TEXT_TABLE:
                    continue
                rows = c.data.get(t)
                if not rows:
                    continue
                seeds = self._seeds(t, cols)
                for r in rows[:PATCH_ROWS]:
                    if seeds:
                        seed = rng.choice(seeds)
                        for col in self._payload(t):
                            r[col] = seed.get(col)
                    for col, ps in cols.items():
                        ctype = self.ctypes[t][col]
                        cur = r.get(col)
                        if cur is not None and all(P.satisfies(p, cur, ctype) for p in ps):
                            continue
                        ok, val = P.solve(ps, ctype, cur, rng)
                        if ok:
                            r[col] = fmt(val, ctype)

    def _reports(self, cases):
        rng = self.rng
        cols, rows = self.client.query("SELECT * FROM %s.%s ORDER BY %s LIMIT 400" % (SCHEMA, TEXT_TABLE, self._hk("id")))
        names = [c["name"] for c in cols]
        pool = [dict(zip(names, r)) for r in rows]
        used = set()
        for c in cases:
            preds = self.case_preds(c.index).get(TEXT_TABLE, {})
            tp = preds.get("type", [])
            usable = [d for d in pool if all(P.satisfies(p, d["type"], "varchar") for p in tp)] if tp else pool
            if not usable:
                usable = pool
            course = [d for d in usable if d["type"] == "NOTA_CLIN"]
            others = [d for d in usable if d["type"] != "NOTA_CLIN"]
            if tp or not course or len(others) < 4:
                docs = [rng.choice(usable) for _ in range(5)]
            else:
                docs = [rng.choice(course)] + [rng.choice(others) for _ in range(4)]
            demo = (c.data.get("demographics") or [None])[0]
            birth = P._to_dt(demo["birth_date"]) if demo and demo.get("birth_date") else None
            out = []
            for d in docs:
                nd = {k: (json.loads(json.dumps(v))) for k, v in d.items()}
                while True:
                    rid = rng.randint(10_000_000_000, 20_000_000_000)
                    if rid not in used:
                        used.add(rid)
                        break
                nd.update(id=rid, patient_ref=c.pid, episode_ref=c.eid)
                span = max(1, int((c.end - c.start).total_seconds() // 86400)) if c.start and c.end else 1
                nd["creation_date"] = (c.start + dt.timedelta(days=rng.randint(0, span))).strftime("%Y-%m-%d") if c.start else nd["creation_date"]
                for col, ps in preds.items():
                    if col in ("type", "id"):
                        continue
                    cur = nd.get(col)
                    if cur is None or not all(P.satisfies(p, cur, self.ctypes[TEXT_TABLE][col]) for p in ps):
                        ok, val = P.solve(ps, self.ctypes[TEXT_TABLE][col], cur, rng)
                        if ok:
                            nd[col] = fmt(val, self.ctypes[TEXT_TABLE][col])
                if nd.get("demographic_data"):
                    bd = nd["demographic_data"]
                    if birth is not None:
                        bd[0] = birth.strftime("%d.%m.%Y")
                    if demo:
                        bd[1] = str(demo.get("sex")) if demo.get("sex") is not None else bd[1]
                        bd[2] = demo.get("natio_ref") or bd[2]
                out.append(nd)
            c.data[TEXT_TABLE] = out


# ------------------------------------------------------------------ SQL rewriting
def values_subquery(table, rows, columns, ctypes):
    cols = columns[table]
    body = ",\n".join("(" + ", ".join(lit(v, ctypes[table][c]) for v, c in zip(r, cols)) + ")" for r in rows)
    return ("(SELECT * FROM %s.%s.%s UNION ALL SELECT * FROM (VALUES\n%s\n) AS fnx_g(%s))"
            % (CATALOG, SCHEMA, table, body, ", ".join('"%s"' % c for c in cols)))


_RESERVED = {"WHERE", "JOIN", "ON", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "FULL", "GROUP", "ORDER", "LIMIT", "UNION", "USING", "HAVING",
             "WINDOW", "SELECT", "INTERSECT", "EXCEPT", "FETCH", "OFFSET", "TABLESAMPLE", "NATURAL", "LATERAL", "UNNEST", "FROM", "AS", "WITH"}
_REF = re.compile(r'(?is)\b(FROM|JOIN)(\s+)((?:"?awsdatacatalog"?\s*\.\s*)?(?:"?datascope_gestor_prod"?\s*\.\s*)?"?([A-Za-z_]\w*)"?)(?![\w.(])')


def inject(sql, subqueries, cte_names=()):
    """Replace FROM/JOIN references to the tables in `subqueries` (table -> SQL) by their subquery, keeping or adding an alias."""
    masked = P_mask(sql)
    out, last = [], 0
    for m in _REF.finditer(masked):
        name = m.group(4)
        if name not in subqueries:
            continue
        qualified = "datascope_gestor_prod" in m.group(3).lower()
        if not qualified and name in cte_names:
            continue
        tail = re.match(r"(?is)\s*(AS\s+)?([A-Za-z_]\w*|\"[^\"]+\")?", masked[m.end():])
        has_alias = bool(tail and (tail.group(1) or (tail.group(2) and tail.group(2).upper() not in _RESERVED)))
        out.append(sql[last:m.start(3)])
        out.append(subqueries[name] + ("" if has_alias else " AS " + name))
        last = m.end(3)
    out.append(sql[last:])
    return "".join(out)


def P_mask(sql):
    return sqlshim._mask(sql)


# ------------------------------------------------------------------ probe
def build_probe(tree, columns):
    """`SELECT count(DISTINCT patient) FROM (<the query's FROM/JOIN/WHERE>)`, or None when no source exposes patient_ref."""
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
    t.set("expressions", [exp.alias_(exp.column("patient_ref", table=alias), "fnx_p")])
    for k in ("group", "having", "order", "limit", "offset", "distinct", "qualify", "windows"):
        t.set(k, None)
    return "SELECT count(DISTINCT fnx_p) FROM (%s) AS fnx_probe" % t.sql(dialect="trino")


# ------------------------------------------------------------------ public entry point
@dataclass
class Result:
    sql: str
    generated: int = 0
    note: str = ""


class Augmenter:
    def __init__(self, upstream, enabled=True, budget=40, now=None, log=print, max_parallel=2):
        self.upstream, self.enabled, self.budget, self.now, self.log = upstream, enabled, budget, now, log
        self._schema = None
        self._gate = threading.BoundedSemaphore(max_parallel)  # internal queries must not starve the users' own

    def _get_schema(self, client):
        if self._schema is None:
            self._schema = client.schema()
        return self._schema

    def augment(self, sql):
        if not self.enabled or not re.match(r"(?is)^\s*(WITH|SELECT)\b", sql):
            return Result(sql, 0, "skip: not a SELECT")
        if not self._gate.acquire(timeout=self.budget):
            self.log("[cohort] skipped (busy)")
            return Result(sql, 0, "busy")
        try:
            return self._augment(sql)
        except Exception as exc:  # never break a query because of the completion layer
            self.log("[cohort] skipped (%s: %s)" % (type(exc).__name__, str(exc)[:160]))
            return Result(sql, 0, "error")
        finally:
            self._gate.release()

    def _augment(self, sql):
        client = TrinoClient(self.upstream, deadline=time.monotonic() + self.budget)
        columns, ctypes = self._get_schema(client)
        tree = sqlglot.parse_one(sql, read="trino")
        now = self.now or dt.datetime.now().replace(microsecond=0)
        preds, tables, alts = P.extract(tree, columns, ctypes, now)
        if not preds and not alts:
            return Result(sql, 0, "no filters")
        every = list(preds) + [p for alt in alts for br in alt for p in br]
        if any(p.column in P.IDENTITY_COLUMNS and p.op in ("eq", "in") for p in every):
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
        canon = ("|".join(sorted(p.key() for p in preds)) + "||" + ",".join(sorted(tables)) + "||"
                 + "/".join(sorted("&".join(sorted(p.key() for p in br)) for alt in alts for br in alt)))
        rng = random.Random(int(hashlib.sha256(canon.encode()).hexdigest()[:12], 16))
        builder = Builder(client, columns, ctypes, tables, preds, alts, rng, now)
        data, cases = builder.build(NEW_CASES)
        if not data:
            return Result(sql, 0, "nothing generated")
        subs = {t: values_subquery(t, rows_, columns, ctypes) for t, rows_ in data.items()}
        ctes = {c.alias for c in tree.find_all(exp.CTE)}
        new_sql = inject(sql, subs, ctes)
        if len(new_sql) > MAX_SQL_CHARS:
            raise CohortError("generated statement too large (%d chars)" % len(new_sql))
        self.log("[cohort] cohort=%d < %d: generated %d cases for %s" % (count, MIN_RESULTS, len(cases), sorted(data)))
        return Result(new_sql, len(cases), "generated")
