"""Growing the FakeNex warehouse with patients that satisfy a query's filters.

Given the filters extracted from a query (see predicates.py), `grow` uses the same patient simulator that built the base data
(datanex_fake) to create NEW patients in every table: for each new patient it tries the clinical modules (pneumonia, sepsis,
hip fracture, birth...) and keeps the one that naturally satisfies most filters; whatever is still missing (a drug, a lab value, a
code that no module emits...) is forced onto rows of that same patient. Everything else (episodes, care levels, labs,
vitals, administrations, microbiology, surgery...) is what the simulator produces. Text: one clinical course plus four reports
picked at random from other patients, re-keyed.

The new rows are appended to the warehouse as extra Parquet files next to the existing ones, so they are real data from then on
for every query (until the service is redeployed and rebuilt from the image). Generated patient_ref / episode_ref are >= ID_BASE.
"""
import copy
import datetime as dt
import math
import os
import random
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

try:
    import predicates as P
except ImportError:  # imported as part of a package
    from . import predicates as P

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from datanex_fake.generator import Sim  # noqa: E402
from datanex_fake.modules import MODULES  # noqa: E402
from datanex_fake.sim import Config  # noqa: E402

SCHEMA = "datascope_gestor_prod"
ID_BASE = 1_000_000_000
PATCH_ROWS = 3
TEXT_TABLE = "clinical_reports_gestor"
NO_WRITE = {"dic_lab_loinc"}
NULL_EPISODE = {"rc"}  # documented: rc.episode_ref is always NULL
PATIENT_LEVEL = {"demographics", "exitus", "health_issues"}
SIBLINGS = {"drug_descr": ("drug_ref", "atc_ref", "atc_descr"), "atc_descr": ("atc_ref",), "atc_ref": ("atc_descr",)}
# A forced laboratory / vital name or code cannot keep the code, units (or panel) of a different parameter: the row is completed
# from the DataNex vocabulary (dic_lab_loinc for labs, dicc/rc/rc_sap.csv for rc) and, when the name is not in it, the row keeps
# no code at all. Same idea as SIBLINGS for drugs.
MEASURE_SYNC = {"labs": ("lab_sap_ref", "lab_descr", "lab_group_ref"), "rc": ("rc_sap_ref", "rc_descr", None)}
INT_KEYS = ("care_level_ref", "treatment_ref", "surgery_ref")
STR_KEYS = ("case_ref", "sample_ref", "antibiogram_ref", "accession_number")
KEEP_COLUMNS = {"patient_ref", "episode_ref", *INT_KEYS, *STR_KEYS, "id"}
MAX_ATTEMPTS = 24
DEFAULT_RANGE = (dt.datetime(2018, 3, 1), dt.datetime(2025, 6, 30))
H = lambda h: dt.timedelta(hours=h)
D = lambda d: dt.timedelta(days=d)


class GrowError(Exception):
    pass


class _Ids:
    def __init__(self, start):
        self.n = start

    def next(self):
        self.n += 1
        return self.n


class GrowSim(Sim):
    """The base simulator, with patient/episode ids from a reserved range."""

    def __init__(self, cfg, ids):
        super().__init__(cfg)
        self.ids = ids

    def uid(self, kind, lo=1_000_000, hi=8_499_999):
        if kind in ("p", "e"):
            return self.ids.next()
        return super().uid(kind, lo, hi)


# ------------------------------------------------------------------ predicates
def _q(s):
    return "'" + str(s).replace("'", "''") + "'"


def pred_sql(p):
    c = '"%s"' % p.column
    if isinstance(p.value, dt.datetime):
        return None
    q = lambda v: _q(v) if isinstance(v, str) else str(v)
    if p.ci and p.op in ("eq", "in", "like"):  # lower()/upper() in the query: look for the real values ignoring case
        c = 'lower("%s")' % p.column
        q = lambda v: "lower(%s)" % _q(v) if isinstance(v, str) else str(v)
    rx = "(?i)" if p.ci else ""
    return {"eq": lambda: "%s = %s" % (c, q(p.value)), "ne": lambda: "%s <> %s" % (c, q(p.value)),
            "in": lambda: "%s IN (%s)" % (c, ", ".join(q(x) for x in p.value)), "like": lambda: "%s LIKE %s" % (c, q(p.value)),
            "regex": lambda: "regexp_like(%s, %s)" % (c, _q(rx + p.value)),             "nlike": lambda: "%s NOT LIKE %s" % (c, q(p.value)), "nregex": lambda: "NOT regexp_like(%s, %s)" % (c, _q(rx + p.value)),
            "ge": lambda: "%s >= %s" % (c, p.value),
            "gt": lambda: "%s > %s" % (c, p.value), "le": lambda: "%s <= %s" % (c, p.value), "lt": lambda: "%s < %s" % (c, p.value),
            "isnull": lambda: "%s IS NULL" % c, "notnull": lambda: "%s IS NOT NULL" % c}.get(p.op, lambda: None)()


SPAN = "@span"  # pseudo column holding the date_diff(start, end) filters of one table instance


class Keyer:
    """Names the instances of each table in the filters: 'diagnostics' for the first alias, 'diagnostics#1' for the second (self-joins,
    subqueries over the same table). Every instance needs its own rows, since e.g. one diagnosis row cannot be both N10 and J18."""

    def __init__(self):
        self.m = {}

    def key(self, p):
        k = (p.table, p.alias)
        if k not in self.m:
            n = sum(1 for kk in self.m if kk[0] == p.table)
            self.m[k] = p.table if n == 0 else "%s#%d" % (p.table, n)
        return self.m[k]


def tbl(key):
    return key.split("#", 1)[0]


def group(preds, keyer):
    out = {}
    for p in preds:
        if p.column not in KEEP_COLUMNS and not p.neg:
            out.setdefault(keyer.key(p), {}).setdefault(SPAN if p.op == "span" else p.column, []).append(p)
    return out


def forbid_groups(preds):
    """{(group, table): [Pred]}: conjunctions of filters that NO row of the generated patient may satisfy (NOT EXISTS / NOT IN / anti-join)."""
    out = {}
    for p in preds:
        if p.neg:
            out.setdefault((p.neg, p.table), []).append(p)
    return out


UNREMOVABLE = {"episodes", "demographics"}  # a patient cannot lose these rows: if they violate a negation, the patient is not valid


def violates(row, preds, ctypes_t):
    for p in preds:
        if p.op == "span":
            if not span_ok(p, row):
                return False
        elif not P.satisfies(p, row.get(p.column), ctypes_t.get(p.column, "varchar")):
            return False
    return True


def case_preds(common, alts, i, keyer):
    """{instance: {column: [Pred]}} for patient i: the common filters plus one branch of every OR (alternating between patients)."""
    merged = {t: {c: list(ps) for c, ps in cols.items()} for t, cols in common.items()}
    for alt in alts:
        for p in alt[i % len(alt)]:
            if p.column not in KEEP_COLUMNS and not p.neg:
                merged.setdefault(keyer.key(p), {}).setdefault(SPAN if p.op == "span" else p.column, []).append(p)
    return merged


# ------------------------------------------------------------------ values and rows
def _is_temporal(ctype):
    return ctype == "date" or ctype.startswith("timestamp")


def norm_row(r):
    return {(k[:-1] if k.endswith("_") else k): v for k, v in r.items()}


UNIT_SECONDS = {"minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2629800, "year": 31557600}


def span_ok(p, row):
    """date_diff(unit, start, end) op n on one row; p.column is the end column, p.value = (start column, unit, op, n)."""
    start, unit, op, n = p.value
    s, e = row.get(start), row.get(p.column)
    if s is None or e is None:
        return False
    v = math.floor((P._to_dt(e) - P._to_dt(s)).total_seconds() / UNIT_SECONDS[unit])
    return {"gt": v > n, "ge": v >= n, "lt": v < n, "le": v <= n, "eq": v == n}[op]


def force_span(p, row):
    start, unit, op, n = p.value
    k = max({"gt": n + 1, "ge": n, "lt": n - 1, "le": n, "eq": n}[op], 0)
    delta = dt.timedelta(seconds=(k + 0.25) * UNIT_SECONDS[unit])
    s, e = row.get(start), row.get(p.column)
    now = dt.datetime.now().replace(microsecond=0)
    if s is not None:
        end = P._to_dt(s) + delta
        if end > now:  # never end in the future: move the start back instead
            end, s = now - dt.timedelta(hours=1), now - dt.timedelta(hours=1) - delta
            row[start] = s
        row[p.column] = end
    elif e is not None:
        row[start] = P._to_dt(e) - delta


def row_score(row, cols, ctypes_t):
    """Fraction of the filtered columns of one table instance that this row satisfies."""
    if not cols:
        return 1.0
    ok = 0
    for c, ps in cols.items():
        if c == SPAN:
            ok += all(span_ok(p, row) for p in ps)
        elif (row.get(c) is not None or any(p.op == "isnull" for p in ps)) and all(P.satisfies(p, row.get(c), ctypes_t[c]) for p in ps):
            ok += 1
    return ok / len(cols)


def coerce(v, t):
    if v is None:
        return None
    if pa.types.is_timestamp(t):
        return P._to_dt(v).replace(microsecond=0)
    if pa.types.is_date(t):
        return P._to_dt(v).date()
    if pa.types.is_integer(t):
        return int(v)
    if pa.types.is_floating(t):
        return float(v)
    if pa.types.is_string(t):
        if isinstance(v, dt.datetime):
            return v.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(v, dt.date):
            return v.isoformat()
        return str(v)
    return v


def _norm(value):
    return " ".join(str(value).split()).casefold()


_MEASURE_VOCAB = {}


def measure_vocab(table):
    """``(by_ref, by_descr)`` for ``labs`` / ``rc``: ref -> (descr, units, group), norm(descr) -> (ref, units, group).

    The vocabulary is the exported DataNex dictionary; the parameters the simulator models keep the units the warehouse
    reports (``catalogs``), and the rest of the dictionary is used as exported, without a panel.
    """
    if table not in _MEASURE_VOCAB:
        from datanex_fake import catalogs as C, dictionaries as D
        ref_col, descr_col, _ = MEASURE_SYNC[table]
        modeled = C.LABS if table == "labs" else C.VITALS
        by_ref = {}
        for row in D.rows("dic_lab_loinc_descr" if table == "labs" else "rc_sap"):
            by_ref[row[ref_col]] = (row[descr_col], row.get("units"), None)
        for ref, descr, units, *_rest in modeled.values():
            by_ref[ref] = (descr, units, _rest[-1] if table == "labs" else None)
        by_descr = {}
        for ref, (descr, units, group) in by_ref.items():
            by_descr.setdefault(_norm(descr), (ref, units, group))
        _MEASURE_VOCAB[table] = (by_ref, by_descr)
    return _MEASURE_VOCAB[table]


class Grower:
    def __init__(self, client, columns, ctypes, warehouse, rng, log=print):
        self.client, self.columns, self.ctypes, self.rng, self.log = client, columns, ctypes, rng, log
        self.wh = Path(warehouse)
        self._seed_cache = {}
        self.keyer = Keyer()
        self.salt = "%012x" % rng.getrandbits(48)

    # -- seeds: real rows (via Trino) whose content satisfies the categorical filters; copied so a forced value stays coherent
    def _rowkey(self, t):
        scalar = [c for c in self.columns[t] if not self.ctypes[t][c].startswith(("row(", "array("))][:8]
        return "xxhash64(to_utf8('%s' || concat_ws('|', %s)))" % (self.salt, ", ".join('CAST("%s" AS varchar)' % c for c in scalar))

    def seeds(self, t, cols):
        preds = [p for ps in cols.values() for p in ps]
        key = (t, tuple(sorted(p.key() for p in preds)))
        if key not in self._seed_cache:
            rows = []
            for kinds in (None, ("eq", "in", "like", "regex", "ne", "nin")):
                conds = [s for p in preds if kinds is None or p.op in kinds for s in [pred_sql(p)] if s]
                if not conds:
                    continue
                cols_, data = self.client.query("SELECT * FROM %s.%s WHERE %s ORDER BY %s LIMIT 40"
                                                % (SCHEMA, t, " AND ".join(conds), self._rowkey(t)))
                names = [c["name"] for c in cols_]
                rows = [dict(zip(names, r)) for r in data]
                if rows:
                    break
            self._seed_cache[key] = rows
        return self._seed_cache[key]

    def payload(self, t):
        return [c for c in self.columns[t] if c not in KEEP_COLUMNS and not _is_temporal(self.ctypes[t][c]) and c != "creation_date"]

    # -- the simulator
    def make_sim(self, batch):
        cfg = Config(n_patients=0)
        sim = GrowSim(cfg, _Ids(ID_BASE + batch * 1_000_000))
        sim.r = random.Random(self.rng.getrandbits(48))
        sim.cur_heap, sim.seq = [], 0
        _, rows = self.client.query("SELECT code, min(diag_ref) FROM %s.diagnostics GROUP BY 1" % SCHEMA)
        sim.diag_refs = {c: int(r) for c, r in rows}  # the base data's code -> diag_ref map, so new codes do not collide
        return sim

    @staticmethod
    def window(sim, t0):
        now = dt.datetime.now().replace(microsecond=0)
        sim.cfg.start = (t0 - D(20)).date()
        sim.cfg.end = (min(t0 + D(150), now)).date()
        sim.start = dt.datetime.combine(sim.cfg.start, dt.time(0))
        sim.end = max(min(t0 + D(150), now - H(1)), t0 + D(1))  # nothing happens after today
        sim.load_cap = min(sim.end + D(2), now)

    def anchor(self, preds):
        now = dt.datetime.now().replace(microsecond=0)
        span_days = max([abs(p.value[3]) * UNIT_SECONDS[p.value[1]] / 86400 for ps in preds.values() for p in ps.get(SPAN, [])
                         if p.value[2] in ("gt", "ge", "eq")] or [0])
        latest = now - D(3 + span_days)  # the stay must end before today

        def pick(d):
            d = d.replace(hour=0, minute=0, second=0, microsecond=0) + H(self.rng.randint(7, 20)) + dt.timedelta(minutes=self.rng.randint(0, 59))
            return min(d, latest)

        for t in sorted(preds, key=lambda t: (tbl(t) != "episodes", t)):
            for col, ps in preds[t].items():
                if col in ("birth_date", "load_date", SPAN):
                    continue
                ctype = self.ctypes[tbl(t)][col]
                if not (_is_temporal(ctype) or any(isinstance(p.value, dt.datetime) for p in ps)):
                    continue
                ok, val = P.solve(ps, ctype, None, self.rng)
                if ok and val is not None:
                    return pick(P._to_dt(val))
        a, b = DEFAULT_RANGE
        return pick(a + D(self.rng.randint(0, (b - a).days)))

    def attempt(self, sim, name, t0, prefs):
        """Runs one module for a fresh patient; returns (patient, new rows by table). The simulator is rolled back."""
        mark = {t: len(v) for t, v in sim.t.items()}
        try:
            kw = {}
            demo = prefs.get("demographics", {})
            if "sex" in demo:
                ok, v = P.solve(demo["sex"], "integer", None, self.rng)
                if ok:
                    kw["sex"] = int(v)
            if "birth_date" in demo:
                ok, v = P.solve(demo["birth_date"], "date", None, self.rng)
                if ok:
                    kw["birth"] = P._to_dt(v).date()
            m = MODULES.get(name)
            if "birth" not in kw:
                lo, hi = (m["age"] if m else (18, 90))
                kw["age"] = sim.r.uniform(max(lo, 0.5), hi)
            if name.startswith("birth_"):
                kw["sex"] = 2
            p = sim.make_patient(**kw)
            p.death = None
            p.busy = sim.start
            sim.emit_patient(p)
            if m is None:
                sim.process_am(p, t0)
            else:
                sim.process_acute(p, name, m, t0)
            if p.death and p.death <= sim.end:
                sim.add("exitus", patient_ref=p.pid, exitus_date=p.death.date(), load_date=sim.load_cap)
            new = {t: [norm_row(r) for r in sim.t[t][mark.get(t, 0):]] for t in sim.t if len(sim.t[t]) > mark.get(t, 0)}
            return p, new
        except Exception as exc:  # a module that cannot run at this date/age is just not a candidate
            self.log("[grow] attempt %s failed: %s: %s" % (name, type(exc).__name__, str(exc)[:120]))
            return None, {}
        finally:
            for t in list(sim.t):
                del sim.t[t][mark.get(t, 0):]

    def score(self, new, pid, prefs):
        total = 0.0
        for t, cols in prefs.items():
            tt = tbl(t)
            if tt == TEXT_TABLE or tt not in self.columns:
                continue
            mine = [r for r in new.get(tt, []) if r.get("patient_ref") == pid]
            total += max((row_score(r, cols, self.ctypes[tt]) for r in mine), default=0.0)
        return total

    def need(self, prefs):
        return float(sum(1 for t in prefs if tbl(t) != TEXT_TABLE and tbl(t) in self.columns))

    # -- forcing what the simulator did not produce
    def blank(self, t, pid, ep, win):
        row = {c: None for c in self.columns[t]}
        row["patient_ref"] = pid
        if "episode_ref" in row and t not in NULL_EPISODE:
            row["episode_ref"] = ep
        for c in self.columns[t]:
            ct = self.ctypes[t][c]
            if _is_temporal(ct) and c != "birth_date":
                row[c] = min(win[1] + H(1), dt.datetime.now()) if c == "load_date" else win[0] + dt.timedelta(minutes=self.rng.randint(0, 600))
        return row

    @staticmethod
    def extend_episode(new, table, row, end):
        """A forced long stay (care level, movement...) must fit inside its episode."""
        if table == "episodes" or row.get("episode_ref") is None or end is None:
            return
        end = P._to_dt(end)
        for e in new.get("episodes", []):
            if e.get("episode_ref") == row["episode_ref"] and e.get("end_date") is not None and P._to_dt(e["end_date"]) < end:
                e["end_date"] = end

    def sync_measure(self, t, r, cols):
        """Completes a forced name/code of `labs` / `rc` from the dictionary, so the row never mixes two parameters."""
        ref_col, descr_col, group_col = MEASURE_SYNC[t]
        by_ref, by_descr = measure_vocab(t)
        if ref_col in cols and r.get(ref_col) in by_ref:  # a real code is the key: the description follows it
            r[descr_col], units, group = by_ref[r[ref_col]]
        elif descr_col in cols:
            ref, units, group = by_descr.get(_norm(r.get(descr_col)), (None, None, None))
            r[ref_col] = ref
        elif ref_col in cols:  # a code the dictionary does not know: no description or units can be claimed for it
            r[descr_col] = "%s %s (sintético)" % ("Parámetro" if t == "labs" else "Constante", r.get(ref_col))
            units, group = None, None
        else:
            return
        r["units"] = units
        if group_col:
            r[group_col] = group

    def force(self, new, pid, ep, win, prefs):
        rng = self.rng
        claimed = set()  # a row can only satisfy one instance of the table (a self-join needs two different rows)
        for t, cols in prefs.items():
            tt = tbl(t)
            if tt == TEXT_TABLE or tt not in self.columns or tt in NO_WRITE:
                continue
            ct = self.ctypes[tt]
            mine = [r for r in new.setdefault(tt, []) if r.get("patient_ref") == pid]
            # rows that belong to an episode must sit in the patient's main episode, or a join by episode_ref would not find them together
            episodic = ep is not None and "episode_ref" in self.columns[tt] and tt not in NULL_EPISODE and tt not in PATIENT_LEVEL
            scope = [r for r in mine if r.get("episode_ref") == ep] if episodic else mine
            done = [r for r in scope if id(r) not in claimed and row_score(r, cols, ct) >= 1.0]
            if done:
                claimed.add(id(done[0]))
                continue
            free = [r for r in scope if id(r) not in claimed]
            if free:
                targets = sorted(free, key=lambda r: -row_score(r, cols, ct))[:PATCH_ROWS]
            else:
                targets = [self.blank(tt, pid, ep, win) for _ in range(1 if tt in ("demographics", "exitus") else PATCH_ROWS)]
                new[tt].extend(targets)
            claimed.update(id(r) for r in targets)
            seeds = self.seeds(tt, cols)
            for r in targets:
                if seeds:
                    seed = rng.choice(seeds)
                    for c in self.payload(tt):
                        if c in seed:
                            r[c] = seed[c]
                for c, ps in cols.items():
                    if c == SPAN:
                        continue
                    cur = r.get(c)
                    if cur is not None and all(P.satisfies(p, cur, ct[c]) for p in ps):
                        continue
                    ok, val = P.solve(ps, ct[c], cur, rng)
                    if ok:
                        r[c] = val
                if not seeds:  # a forced name/code the base does not know: never keep the previous item's siblings
                    for c, sibs in SIBLINGS.items():
                        if c in cols:
                            for s in sibs:
                                if s in self.columns[tt] and s not in cols:
                                    r[s] = None
                for p in cols.get(SPAN, []):
                    if not span_ok(p, r):
                        force_span(p, r)
                        self.extend_episode(new, tt, r, r.get(p.column))
                if tt == "diagnostics" and not seeds and "code" in cols and "diag_descr" not in cols and r.get("code"):
                    r["diag_descr"] = "Diagnóstico %s (sintético)" % r["code"]  # never keep another diagnosis' description on a forced code
                if tt in MEASURE_SYNC:
                    self.sync_measure(tt, r, cols)

    # -- text
    def text_pool(self):
        d = self.wh / TEXT_TABLE
        files = sorted(f for f in d.glob("*.parquet"))
        pool = pq.read_table([str(f) for f in files]).to_pylist() if files else []
        pool.sort(key=lambda r: str(r["id"]))
        return pool

    def reports(self, pool, pid, ep, win, demo, tprefs, used):
        rng = self.rng
        if not pool:
            return []
        tp = tprefs.get("type", [])
        usable = [d for d in pool if all(P.satisfies(p, d["type"], "varchar") for p in tp)] if tp else pool
        usable = usable or pool
        course = [d for d in usable if d["type"] == "NOTA_CLIN"]
        others = [d for d in usable if d["type"] != "NOTA_CLIN"]
        docs = [rng.choice(usable) for _ in range(5)] if (tp or not course or len(others) < 4) else [rng.choice(course)] + [rng.choice(others) for _ in range(4)]
        out = []
        span = max(1, (win[1] - win[0]).days)
        for d in docs:
            nd = copy.deepcopy(d)
            while True:
                rid = rng.randint(10_000_000_000, 20_000_000_000)
                if rid not in used:
                    used.add(rid)
                    break
            nd.update(id=rid, patient_ref=pid, episode_ref=ep)
            nd["creation_date"] = (win[0] + D(rng.randint(0, span))).strftime("%Y-%m-%d")
            if demo and isinstance(nd.get("demographic_data"), dict):
                dd = nd["demographic_data"]
                b = P._to_dt(demo["birth_date"])
                dd["birth_date"] = b.strftime("%d.%m.%Y")
                if demo.get("sex") is not None:
                    dd["sex"] = type(dd.get("sex"))(demo["sex"]) if dd.get("sex") is not None else demo["sex"]
                if demo.get("natio_ref") is not None:
                    dd["nation"] = demo["natio_ref"]
            for c, ps in tprefs.items():
                if c in ("type", "id"):
                    continue
                cur = nd.get(c)
                if cur is None or not all(P.satisfies(p, cur, "varchar" if isinstance(cur, str) else "integer") for p in ps):
                    ok, val = P.solve(ps, "varchar" if isinstance(cur, str) or cur is None else "integer", cur, rng)
                    if ok:
                        nd[c] = val
            out.append(nd)
        return out

    def enforce(self, new, pid, forbids):
        """Removes the patient's rows that satisfy a forbidden group (NOT EXISTS / NOT IN / anti-join). False when a row that cannot be
        removed (an episode, the demographics) violates it: that patient cannot answer the query."""
        for (_neg, t), ps in forbids.items():
            if t not in self.columns:
                continue
            ct = self.ctypes[t]
            rows = new.get(t, [])
            bad = {id(r) for r in rows if r.get("patient_ref") == pid and violates(r, ps, ct)}
            if not bad:
                continue
            if t in UNREMOVABLE:
                return False
            new[t] = [r for r in rows if id(r) not in bad]
        return True

    # -- main
    def build(self, n, common, alts, batch, forbids=None):
        forbids = forbids or {}
        sim = self.make_sim(batch)
        names = [k for k, m in MODULES.items() if m.get("inc70", 0) > 0 or k.startswith("birth_")] + ["am_visit"]
        out = {}
        pool = self.text_pool() if TEXT_TABLE in self.columns else []
        used_ids = set()
        made = 0
        for i in range(n):
            prefs = case_preds(common, alts, i, self.keyer)
            t0 = self.anchor(prefs)
            self.window(sim, t0)
            best, best_s, need = None, -1.0, self.need(prefs)
            order = self.rng.sample(names, len(names))
            for name in order[:MAX_ATTEMPTS]:
                p, new = self.attempt(sim, name, t0, prefs)
                if p is None:
                    continue
                s = self.score(new, p.pid, prefs)
                if s > best_s:
                    best, best_s = (p, new), s
                if s >= need:
                    break
            if best is None:
                continue
            p, new = best
            eps = [r for r in new.get("episodes", []) if r.get("patient_ref") == p.pid]
            epc = prefs.get("episodes")
            dur = lambda r: ((P._to_dt(r["end_date"]) - P._to_dt(r["start_date"])) if r.get("end_date") and r.get("start_date") else dt.timedelta(0))
            # the episode every other table's rows are tied to: the one that best satisfies the episode filters, else the longest stay
            main = max(eps, key=lambda r: ((row_score(r, epc, self.ctypes["episodes"]) if epc else 0), dur(r)), default=None)
            ep = main["episode_ref"] if main else None
            win = (P._to_dt(main["start_date"]), P._to_dt(main.get("end_date") or main["start_date"])) if main and main.get("start_date") else (t0, t0 + D(3))
            self.force(new, p.pid, ep, win, prefs)
            if forbids and not self.enforce(new, p.pid, forbids):
                continue
            demo = next((r for r in new.get("demographics", []) if r.get("patient_ref") == p.pid), None)
            if TEXT_TABLE in self.columns:
                new[TEXT_TABLE] = self.reports(pool, p.pid, ep, win, demo, prefs.get(TEXT_TABLE, {}), used_ids)
            for t, rows in new.items():
                out.setdefault(t, []).extend(rows)
            made += 1
        return out, made

    def rekey(self, out, batch):
        """Moves the simulator's own surrogate keys out of the range the base data uses; applied to every table, so joins hold."""
        off, suffix = 100_000_000 * (batch % 20 + 1), "~g%d" % batch
        for t, rows in out.items():
            ct = self.ctypes.get(t, {})
            for r in rows:
                for c in INT_KEYS + STR_KEYS:
                    if r.get(c) is None or c not in ct:
                        continue
                    r[c] = (str(r[c]) + suffix) if ct[c] == "varchar" else int(r[c]) + off

    def write(self, out, batch):
        written = {}
        tmp = []
        for t, rows in out.items():
            d = self.wh / t
            if t in NO_WRITE or not rows or not d.is_dir():
                continue
            files = sorted(d.glob("*.parquet"))
            if not files:
                continue
            schema = pq.read_schema(files[0])
            data = [{f.name: coerce(r.get(f.name), f.type) if t != TEXT_TABLE else r.get(f.name) for f in schema} for r in rows]
            table = pa.Table.from_pylist(data, schema=schema)
            part = d / (".tmp_grow_%04d.parquet" % batch)
            pq.write_table(table, part, compression="snappy")
            tmp.append((part, d / ("grow_%04d.parquet" % batch)))
            written[t] = len(rows)
        for part, final in tmp:  # hidden names are ignored by Trino until the rename
            os.replace(part, final)
        return written


def next_batch(warehouse):
    d = Path(warehouse) / "demographics"
    return len(list(d.glob("grow_*.parquet")))


def grow(client, columns, ctypes, preds, alts, n, seed, warehouse, log=print):
    """Appends `n` new patients satisfying the filters to the warehouse. Returns {"patients": made, "rows": {table: count}}."""
    rng = random.Random(seed)
    g = Grower(client, columns, ctypes, warehouse, rng, log)
    batch = next_batch(warehouse)
    common = group(preds, g.keyer)
    forbids = forbid_groups(preds)
    alts = [tuple(tuple(p for p in br if p.column not in KEEP_COLUMNS) for br in alt) for alt in alts]
    out, made = g.build(n, common, alts, batch, forbids)
    if not made:
        raise GrowError("no patient could be generated")
    g.rekey(out, batch)
    return {"patients": made, "rows": g.write(out, batch)}
