"""Regression tests for the review of November 2026 (docs/REVISION_2026-11.md): cohort growth (runtime/grow.py, runtime/cohort.py).

Each test names the finding it covers (C4, C5, C16...). Every test that grows works on its own copy of a small exported warehouse,
so the tests are independent of each other and of tests/test_grow.py.
"""
import csv
import datetime as dt
import http.server
import json
import random
import re
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "runtime"))

import pyarrow.parquet as pq  # noqa: E402
import sqlglot  # noqa: E402

import cohort  # noqa: E402
import grow  # noqa: E402
import predicates as P  # noqa: E402
from datanex_fake.generator import generate  # noqa: E402
from datanex_fake.schema import parse_schema, tabular_schema  # noqa: E402
from datanex_fake.sim import Config  # noqa: E402
from datanex_fake.trino_export import SCHEMA_NAME, export  # noqa: E402
from datanex_fake.writer import write_all  # noqa: E402

CONTEXT = ROOT / "context_2026-09-09.txt"
D = "datascope_gestor_prod"
NOW = dt.datetime.now().replace(microsecond=0)
# the column that dates the start of each kind of clinical activity (a patient cannot do any of it before birth or after death)
ACTIVITY = {"episodes": "start_date", "labs": "extrac_date", "rc": "result_date", "administrations": "administration_date",
            "prescriptions": "start_drug_date", "provisions": "start_date", "encounters": "date", "care_levels": "start_date",
            "movements": "start_date", "surgery": "start_date", "micro": "extrac_date", "diagnostics": "diag_date"}


def as_dt(v):
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    return None


class LocalClient:
    """The internal queries grow makes, answered from the generated CSV. `seeds(sql)` (optional) answers the seed-row queries."""

    def __init__(self, schema, csv_dir, seeds=None):
        self.schema, self.csv_dir, self.seeds = schema, Path(csv_dir), seeds
        self.sqls = []

    def query(self, sql, timeout=120):
        self.sqls.append(sql)
        if "information_schema.columns" in sql:
            return [], [[t, c[0], c[1].lower()] for t, cols in self.schema.items() for c in cols]
        if "min(diag_ref)" in sql:
            best = {}
            with open(self.csv_dir / "diagnostics.csv", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    best.setdefault(r["code"], int(r["diag_ref"]))
            return [], [[k, v] for k, v in best.items()]
        if self.seeds and "LIMIT 40" in sql:
            return self.seeds(sql)
        return [], []


class Fixture(unittest.TestCase):
    """Builds one small warehouse for the class; `fresh()` gives each test its own copy."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="fnx_fix_"))
        schema = parse_schema(CONTEXT)
        sim = generate(Config(n_patients=60, seed=7))
        write_all(sim, tabular_schema(CONTEXT), cls.tmp / "csv")
        eps = sim.t["episodes"][:8]
        demo = {r["patient_ref"]: r for r in sim.t["demographics"]}
        (cls.tmp / "text").mkdir()
        with open(cls.tmp / "text" / "clinical_reports_gestor.jsonl", "w", encoding="utf-8") as fh:
            for i, e in enumerate(eps):
                d = demo[e["patient_ref"]]
                fh.write(json.dumps({"id": 100 + i, "version": 1, "creation_date": e["start_date"].date().isoformat(),
                                     "type": "NOTA_CLIN" if i % 3 == 0 else "IA_ALTA", "patient_ref": e["patient_ref"],
                                     "episode_ref": e["episode_ref"],
                                     "demographic_data": {"birth_date": d["birth_date"].isoformat(), "sex": str(d["sex"]), "nation": d["natio_ref"]},
                                     "sections": [{"section_id": "MOTIV_CONS", "section_index": 1, "section_text": "texto %d" % i}]}) + "\n")
        export(str(CONTEXT), str(cls.tmp / "csv"), str(cls.tmp / "text"), str(cls.tmp / "trino"))
        cls.base_wh = cls.tmp / "trino" / "warehouse" / SCHEMA_NAME
        cls.schema = schema
        cls.columns = {t: [c[0] for c in cols] for t, cols in schema.items()}
        cls.ctypes = {t: {c[0]: c[1].lower() for c in cols} for t, cols in schema.items()}
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def fresh(self):
        type(self).n += 1
        dst = self.tmp / ("wh%03d" % self.n)
        shutil.copytree(self.base_wh, dst)
        return dst

    def client(self, seeds=None):
        return LocalClient(self.schema, self.tmp / "csv", seeds)

    def extract(self, sql):
        preds, _, alts = P.extract(sqlglot.parse_one(sql, read="trino"), self.columns, self.ctypes, NOW)
        return preds, alts

    def grow(self, wh, preds, alts=(), n=6, seed=1, client=None, **kw):
        return grow.grow(client or self.client(), self.columns, self.ctypes, list(preds), list(alts), n, seed, wh, log=lambda m: None, **kw)

    @staticmethod
    def table(wh, t):
        return pq.read_table(str(wh / t)).to_pylist()

    def generated(self, wh, t):
        return [r for r in self.table(wh, t) if r.get("patient_ref") is not None and r["patient_ref"] >= grow.ID_BASE]

    @staticmethod
    def grow_files(wh):
        return sorted(str(p.relative_to(wh)) for p in wh.glob("*/*grow_*"))


class FakeTrino:
    """Stand-in for cohort.TrinoClient in Augmenter tests: probes answered from a script, the rest by a LocalClient."""
    probes = []  # each entry: a number (the count) or an exception instance to raise
    local = None

    def __init__(self, upstream, user=None, deadline=None):
        self.deadline = deadline

    def query(self, sql, timeout=120):
        if sql.startswith("SELECT count(DISTINCT fnx_p)"):
            v = FakeTrino.probes.pop(0) if FakeTrino.probes else 0
            if isinstance(v, Exception):
                raise v
            return [], [[v]]
        return FakeTrino.local.query(sql)


class AugmenterFixture(Fixture):
    def augmenter(self, wh, probes, budget=150):
        FakeTrino.probes, FakeTrino.local = list(probes), self.client()
        orig = cohort.TrinoClient
        cohort.TrinoClient = FakeTrino
        self.addCleanup(setattr, cohort, "TrinoClient", orig)
        self.logs = []
        a = cohort.Augmenter(("x", 1), budget=budget, now=NOW, log=self.logs.append, warehouse=wh)
        a._schema = (self.columns, self.ctypes)
        return a


def slow_attempts(test, seconds):
    """Makes every Grower.attempt sleep `seconds` first (a slow simulation)."""
    orig = grow.Grower.attempt

    def slow(self, *a, **k):
        time.sleep(seconds)
        return orig(self, *a, **k)
    grow.Grower.attempt = slow
    test.addCleanup(setattr, grow.Grower, "attempt", orig)


# ---------------------------------------------------------------------------------------------------------------- C4
class BirthTests(Fixture):
    def test_c4_age_filters_never_give_a_record_before_birth(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.demographics p JOIN {D}.episodes e ON e.patient_ref = p.patient_ref "
                                   f"WHERE date_diff('year', p.birth_date, current_date) < 1 AND e.episode_type_ref LIKE 'HOSP%'")
        out = self.grow(wh, preds, alts, n=4, seed=3)
        self.assertGreaterEqual(out["patients"], 1)
        birth = {r["patient_ref"]: as_dt(r["birth_date"]) for r in self.generated(wh, "demographics")}
        self.assertTrue(all(b > NOW - dt.timedelta(days=366) for b in birth.values()), birth)
        for t, c in ACTIVITY.items():
            for r in self.generated(wh, t):
                v = as_dt(r.get(c))
                if v is not None:
                    self.assertGreaterEqual(v.date(), birth[r["patient_ref"]].date(), (t, c, r))


# ---------------------------------------------------------------------------------------------------------------- C5
class BudgetTests(AugmenterFixture):
    PREDS = [P.Pred("diagnostics", "code", "eq", "ZZZ99.9")]

    def test_c5_a_spent_deadline_stops_the_build_and_writes_nothing(self):
        wh = self.fresh()
        with self.assertRaises(grow.GrowTimeout):
            self.grow(wh, self.PREDS, deadline=time.monotonic() - 1)
        self.assertEqual(self.grow_files(wh), [])
        slow_attempts(self, 0.05)
        t0 = time.monotonic()
        with self.assertRaises(grow.GrowTimeout):
            self.grow(wh, self.PREDS, n=10, deadline=time.monotonic() + 0.5)
        self.assertLess(time.monotonic() - t0, 3)  # checked per attempt, not only at the end
        self.assertEqual(self.grow_files(wh), [])

    def test_c5_augmenter_timeout_leaves_the_warehouse_as_it_was(self):
        wh = self.fresh()
        slow_attempts(self, 0.05)
        a = self.augmenter(wh, [0, 0, 0], budget=1)
        r = a.augment(f"SELECT count(*) FROM {D}.diagnostics d WHERE d.code = 'ZZZ99.9'")
        self.assertEqual(r.generated, 0)
        self.assertIn("time budget", r.note)
        self.assertEqual(self.grow_files(wh), [])

    def test_c5_written_batch_is_reported_even_if_the_final_probe_fails(self):
        wh = self.fresh()
        a = self.augmenter(wh, [0, 0, cohort.CohortError("time budget exceeded")])
        r = a.augment(f"SELECT count(*) FROM {D}.diagnostics d WHERE d.code = 'ZZZ99.9'")
        self.assertEqual((r.generated, r.note), (10, "generated"))
        self.assertTrue(self.grow_files(wh))
        self.assertTrue(any("added 10 patients" in m for m in self.logs), self.logs)


# ---------------------------------------------------------------------------------------------------------------- C16 / int32
class KeyTests(Fixture):
    PREDS = [P.Pred("episodes", "episode_type_ref", "eq", "HOSP_IQ"), P.Pred("episodes", "start_date", "ge", dt.datetime(2024, 5, 1)),
             P.Pred("episodes", "start_date", "lt", dt.datetime(2024, 6, 1))]

    def test_c16_batches_0_and_20_share_no_surrogate_key(self):
        wh = self.fresh()
        self.grow(wh, self.PREDS, n=6, seed=1)
        for b in range(1, 20):  # 19 more growths, as far as next_batch is concerned
            shutil.copy(wh / "demographics" / "grow_0000.parquet", wh / "demographics" / ("grow_%04d.parquet" % b))
        self.grow(wh, self.PREDS, n=6, seed=2)
        for t, c in (("care_levels", "care_level_ref"), ("prescriptions", "treatment_ref"), ("surgery", "surgery_ref")):
            a = set(pq.read_table(wh / t / "grow_0000.parquet").column(c).to_pylist())
            b = set(pq.read_table(wh / t / "grow_0020.parquet").column(c).to_pylist())
            self.assertTrue(a and b, t)
            self.assertFalse(a & b, (t, sorted(a & b)[:5]))
            base = set(pq.read_table(wh / t / ("%s.parquet" % t)).column(c).to_pylist()) if (wh / t / ("%s.parquet" % t)).exists() else set()
            self.assertFalse((a | b) & base, t)

    def test_ids_and_keys_fit_in_int32_up_to_the_last_batch(self):
        wh = self.fresh()
        g = grow.Grower(LocalClient(self.schema, self.tmp / "csv"), self.columns, self.ctypes, wh, random.Random(1))
        last = grow.MAX_BATCHES - 1
        sim = g.make_sim(last)
        self.assertLess(max(sim.ids.next() for _ in range(5)), 2 ** 31)
        out = {"care_levels": [{"care_level_ref": 39999 + i} for i in range(3)], "prescriptions": [{"treatment_ref": 89_999_999}],
               "surgery": [{"surgery_ref": 39_999_999}]}
        g.rekey(out, last)
        self.assertTrue(all(0 < v < 2 ** 31 for rows in out.values() for r in rows for v in r.values()), out)
        # a warehouse already at the last batch number refuses to grow instead of overflowing patient_ref
        shutil.copy(wh / "demographics" / "demographics.parquet", wh / "demographics" / ("grow_%04d.parquet" % grow.MAX_BATCHES))
        with self.assertRaises(grow.GrowLimit):
            self.grow(wh, self.PREDS, n=2)


# ---------------------------------------------------------------------------------------------------------------- C17
class SeedSqlTests(Fixture):
    def test_c17_pred_sql_quotes_every_literal(self):
        self.assertEqual(grow.pred_sql(P.Pred("diagnostics", "code", "ge", "I20")), "\"code\" >= 'I20'")
        self.assertEqual(grow.pred_sql(P.Pred("diagnostics", "code", "lt", "O'B")), "\"code\" < 'O''B'")
        self.assertEqual(grow.pred_sql(P.Pred("labs", "result_num", "gt", 3)), "\"result_num\" > 3")
        sql = grow.pred_sql(P.Pred("episodes", "start_date", "in", (dt.datetime(2024, 1, 1, 10), dt.datetime(2024, 2, 1, 10))))
        self.assertIn(sql, (None, "\"start_date\" IN (timestamp '2024-01-01 10:00:00', timestamp '2024-02-01 10:00:00')"))
        self.assertEqual(grow.pred_sql(P.Pred("diagnostics", "poa", "nin", ("U", "W"))), "\"poa\" NOT IN ('U', 'W')")
        for p in (P.Pred("labs", "result_num", "gt", float("inf")), P.Pred("labs", "result_num", "gt", float("nan"))):
            self.assertIsNone(grow.pred_sql(p))

    def test_c17_a_text_range_does_not_abort_the_growth(self):
        wh = self.fresh()

        def trino_like(sql):  # Trino rejects an unquoted identifier where a literal was meant
            if re.search(r"\"code\" (>=|<) [A-Z]", sql):
                raise RuntimeError("line 1:1: Column 'z90' cannot be resolved")
            return [{"name": "code"}], []
        client = self.client(trino_like)
        preds, alts = self.extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code >= 'Z90' AND d.code < 'Z91'")
        out = self.grow(wh, preds, alts, n=2, client=client)
        self.assertGreaterEqual(out["patients"], 1)
        self.assertTrue(any("\"code\" >= 'Z90'" in s for s in client.sqls), client.sqls)


# ---------------------------------------------------------------------------------------------------------------- C18
class DeathTests(Fixture):
    def test_c18_a_forced_death_comes_after_every_activity(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.exitus x JOIN {D}.episodes e ON e.patient_ref = x.patient_ref "
                                   f"WHERE x.exitus_date >= date '2025-01-01' AND e.episode_type_ref = 'HOSP'")
        out = self.grow(wh, preds, alts, n=6, seed=11)
        death = {r["patient_ref"]: as_dt(r["exitus_date"]) for r in self.generated(wh, "exitus")}
        self.assertGreaterEqual(len([p for p, d in death.items() if d >= dt.datetime(2025, 1, 1)]), min(4, out["patients"]))
        for t, c in ACTIVITY.items():
            for r in self.generated(wh, t):
                d, v = death.get(r["patient_ref"]), as_dt(r.get(c))
                if d is not None and v is not None:
                    self.assertLessEqual(v.date(), d.date(), (t, c, r, d))


# ---------------------------------------------------------------------------------------------------------------- C19
class CascadeTests(Fixture):
    def test_c19_a_removed_prescription_takes_its_administrations(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT EXISTS (SELECT 1 FROM {D}.prescriptions r "
                                   f"WHERE r.patient_ref = d.patient_ref AND r.atc_ref LIKE 'J01%')")
        self.grow(wh, preds, alts, n=8, seed=5)
        rx = self.generated(wh, "prescriptions")
        self.assertFalse([r for r in rx if (r["atc_ref"] or "").startswith("J01")])
        refs = {r["treatment_ref"] for r in rx}
        for t in ("administrations", "perfusions"):
            dangling = [r for r in self.generated(wh, t) if r["treatment_ref"] is not None and r["treatment_ref"] not in refs]
            self.assertEqual(dangling, [], t)

    def test_c19_a_removed_care_level_takes_its_movements(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND e.start_date >= timestamp '2024-01-01 00:00:00' "
                                   f"AND NOT EXISTS (SELECT 1 FROM {D}.care_levels c WHERE c.episode_ref = e.episode_ref AND c.care_level_type_ref = 'WARD')")
        self.grow(wh, preds, alts, n=6, seed=6)
        levels = self.generated(wh, "care_levels")
        self.assertFalse([r for r in levels if r["care_level_type_ref"] == "WARD"])
        refs = {r["care_level_ref"] for r in levels}
        for t in ("movements", "labs", "rc", "administrations", "prescriptions", "perfusions", "micro", "antibiograms"):
            dangling = [r for r in self.generated(wh, t) if r.get("care_level_ref") is not None and r["care_level_ref"] not in refs]
            self.assertEqual(dangling, [], t)

    def test_c19_alive_patients_have_no_exitus_discharge(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref LIKE 'HOSP%' AND e.patient_ref NOT IN (SELECT patient_ref FROM {D}.exitus)")
        self.grow(wh, preds, alts, n=8, seed=9)
        self.assertEqual(self.generated(wh, "exitus"), [])
        self.assertFalse([r for r in self.generated(wh, "adm_disch") if r["mot_descr"] == "Exitus"])


# ---------------------------------------------------------------------------------------------------------------- C20 / C21
class ForceTests(Fixture):
    def test_c20_seed_rows_do_not_bring_their_coding_and_the_principal_diagnosis_stays(self):
        wh = self.fresh()
        base = {t: self.table(self.base_wh, t) for t in ("diagnostics",)}
        ctypes = self.ctypes

        def fake_seeds(g, t, cols):  # what Trino would answer: real rows that satisfy the categorical filters
            ps = [p for ps in cols.values() for p in ps if p.op in ("eq", "in", "like", "regex")]
            return [r for r in base.get(t, []) if all(P.satisfies(p, r.get(p.column), ctypes[t][p.column]) for p in ps)][:40]
        self.assertTrue(fake_seeds(None, "diagnostics", {"code": [P.Pred("diagnostics", "code", "eq", "R53.83")]}))
        orig = grow.Grower.seeds
        grow.Grower.seeds = fake_seeds
        self.addCleanup(setattr, grow.Grower, "seeds", orig)
        preds, alts = self.extract(f"SELECT 1 FROM {D}.episodes e JOIN {D}.diagnostics d ON d.episode_ref = e.episode_ref "
                                   f"WHERE e.episode_type_ref = 'HOSP' AND d.code = 'R53.83'")
        self.grow(wh, preds, alts, n=6, seed=5)
        eps = {r["episode_ref"]: r for r in self.generated(wh, "episodes")}
        dg = self.generated(wh, "diagnostics")
        forced = [r for r in dg if r["code"] == "R53.83" and eps[r["episode_ref"]]["episode_type_ref"] == "HOSP"]
        self.assertTrue(forced)
        self.assertFalse([r for r in forced if r["class"] == "A"], "outpatient class copied from the seed")
        self.assertLessEqual(max(Counter(r["episode_ref"] for r in forced).values()), 1)
        n_p = Counter(r["episode_ref"] for r in dg if r["class"] == "P")
        for e, r in eps.items():
            if r["episode_type_ref"] in ("HOSP", "HOSP_IQ", "HAH"):
                self.assertEqual(n_p[e], 1, r)

    def test_c20_a_secondary_class_filter_never_recodes_the_principal_diagnosis(self):
        wh = self.fresh()
        preds = [P.Pred("diagnostics", "class", "eq", "S"), P.Pred("diagnostics", "code", "eq", "ZZZ11.1"), P.Pred("episodes", "episode_type_ref", "eq", "HOSP")]
        out = self.grow(wh, preds, n=5, seed=12)
        self.assertGreaterEqual(out["patients"], 4)
        eps = {r["episode_ref"]: r for r in self.generated(wh, "episodes")}
        dg = self.generated(wh, "diagnostics")
        self.assertTrue([r for r in dg if r["code"] == "ZZZ11.1" and r["class"] == "S"])
        n_p = Counter(r["episode_ref"] for r in dg if r["class"] == "P")
        for e, r in eps.items():
            self.assertEqual(n_p[e], 1 if r["episode_type_ref"] in ("HOSP", "HOSP_IQ", "HOSP_RN", "HAH") else 0, r)

    def test_c21_blank_rows_have_ordered_dates_and_own_keys(self):
        wh = self.fresh()
        g = grow.Grower(self.client(), self.columns, self.ctypes, wh, random.Random(4))
        g.sim = g.make_sim(0)
        win = (dt.datetime(2024, 3, 1, 10), dt.datetime(2024, 3, 6, 12))
        pairs = {"care_levels": [("start_date", "end_date")], "surgery": [("start_date", "end_date")],
                 "prescriptions": [("start_drug_date", "end_drug_date")], "labs": [("extrac_date", "result_date")],
                 "micro": [("extrac_date", "res_date")], "provisions": [("start_date", "end_date"), ("start_date_plan", "end_date_plan")]}
        own = {"care_levels": "care_level_ref", "surgery": "surgery_ref", "prescriptions": "treatment_ref", "provisions": "accession_number"}
        for _ in range(20):
            for t, ps in pairs.items():
                r = g.blank(t, 5, 6, win)
                for a, b in ps:
                    self.assertLessEqual(r[a], r[b], (t, r))
                    self.assertLessEqual(r[b], NOW)
                if t in own:
                    self.assertIsNotNone(r[own[t]], t)

    def test_c21_an_episode_type_without_care_levels_never_gets_them(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.episodes e JOIN {D}.care_levels c ON c.episode_ref = e.episode_ref "
                                   f"WHERE e.episode_type_ref = 'AM' AND c.care_level_type_ref = 'ICU'")
        try:
            self.grow(wh, preds, alts, n=4, seed=2)
        except grow.GrowError:
            pass  # every candidate was incoherent: nothing is written, which is the honest answer
        eps = {r["episode_ref"]: r["episode_type_ref"] for r in self.generated(wh, "episodes")} if self.grow_files(wh) else {}
        for t in ("care_levels", "movements"):
            rows = self.generated(wh, t) if self.grow_files(wh) else []
            self.assertFalse([r for r in rows if eps.get(r["episode_ref"]) == "AM"], t)


# ---------------------------------------------------------------------------------------------------------------- C25
class FileTests(Fixture):
    PREDS = [P.Pred("diagnostics", "code", "eq", "ZZZ99.9")]

    def leftovers(self, wh):
        for t in ("labs", "clinical_reports_gestor"):
            (wh / t / ".tmp_grow_0000.parquet").write_bytes(b"PAR1 truncated by a kill")
        shutil.copy(wh / "episodes" / "episodes.parquet", wh / "episodes" / "grow_0000.parquet")  # a batch without its demographics file

    def test_c25_hidden_leftovers_and_incomplete_batches_are_ignored_and_cleaned(self):
        wh = self.fresh()
        self.leftovers(wh)
        out = self.grow(wh, self.PREDS, n=3)
        self.assertEqual(out["patients"], 3)
        self.assertEqual(list(wh.glob("*/.tmp_grow_*")), [])
        refs = [r["episode_ref"] for r in self.table(wh, "episodes")]
        self.assertEqual(len(refs), len(set(refs)))

    def test_c25_the_augmenter_cleans_the_warehouse_at_start(self):
        wh = self.fresh()
        self.leftovers(wh)
        cohort.Augmenter(("x", 1), log=lambda m: None, warehouse=wh)
        self.assertEqual(list(wh.glob("*/.tmp_grow_*")), [])
        self.assertFalse((wh / "episodes" / "grow_0000.parquet").exists())
        cohort.Augmenter(("x", 1), log=lambda m: None, warehouse=self.tmp / "missing")  # a missing warehouse is not an error

    def test_c25_a_failure_while_renaming_leaves_nothing_and_demographics_comes_last(self):
        wh = self.fresh()
        calls = []
        real = grow.os.replace

        def failing(src, dst):
            calls.append(Path(dst))
            if len(calls) == 3:
                raise OSError("disk full")
            return real(src, dst)
        grow.os.replace = failing
        self.addCleanup(setattr, grow.os, "replace", real)
        with self.assertRaises(OSError):
            self.grow(wh, self.PREDS, n=2)
        self.assertEqual(self.grow_files(wh), [])
        calls.clear()
        grow.os.replace = lambda s, d: (calls.append(Path(d)), real(s, d))[1]
        self.grow(wh, self.PREDS, n=2)
        self.assertEqual(calls[-1].parent.name, "demographics")


# ---------------------------------------------------------------------------------------------------------------- C26
class ProbeTests(unittest.TestCase):
    COLS = {"episodes": ["patient_ref", "episode_ref", "episode_type_ref"], "diagnostics": ["patient_ref", "episode_ref", "code"]}

    def probe(self, sql):
        return cohort.build_probe(sqlglot.parse_one(sql, read="trino"), self.COLS)

    def test_c26_the_patient_comes_from_the_preserved_side_of_an_outer_join(self):
        p = self.probe(f"SELECT e.episode_ref FROM {D}.diagnostics d RIGHT JOIN {D}.episodes e ON d.episode_ref = e.episode_ref AND d.code = 'ZZ' "
                       f"WHERE e.episode_type_ref = 'HOSP'")
        self.assertIn("e.patient_ref AS fnx_p", p)
        p = self.probe(f"SELECT 1 FROM {D}.episodes e LEFT JOIN {D}.diagnostics d ON d.episode_ref = e.episode_ref WHERE e.episode_type_ref = 'HOSP'")
        self.assertIn("e.patient_ref AS fnx_p", p)

    def test_c26_intersect_keeps_the_selected_columns(self):
        p = self.probe(f"SELECT episode_ref FROM {D}.diagnostics WHERE code = 'A' INTERSECT SELECT episode_ref FROM {D}.diagnostics WHERE code = 'B'")
        self.assertIn("INTERSECT", p)
        self.assertEqual(len(re.findall(r"episode_ref AS fnx_c0", p)), 2, p)
        p = self.probe(f"SELECT patient_ref FROM {D}.diagnostics WHERE code = 'A' INTERSECT SELECT patient_ref FROM {D}.diagnostics WHERE code = 'B'")
        self.assertIn("INTERSECT", p)


# ---------------------------------------------------------------------------------------------------------------- C27
class _Trino(http.server.BaseHTTPRequestHandler):
    """A scripted Trino: `mode` decides the answers; every request is recorded in `log`."""
    mode, log = "slow", []

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError:  # the client gave up first (the socket-timeout test)
            pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Trino.log.append(("POST", self.path))
        if _Trino.mode == "slow":
            time.sleep(1.5)
            return self._send({"data": [[1]], "columns": [{"name": "x"}]})
        if _Trino.mode == "init" and sum(1 for m, _ in _Trino.log if m == "POST") == 1:
            return self._send({"error": {"message": "Trino server is still initializing"}})
        if _Trino.mode == "init":
            return self._send({"data": [[7]], "columns": [{"name": "x"}]})
        self._send({"id": "q1", "nextUri": "http://elsewhere:9/v1/statement/executing/q1/y/1"})

    def do_GET(self):
        _Trino.log.append(("GET", self.path))
        time.sleep(0.2)
        self._send({"id": "q1", "nextUri": "http://elsewhere:9/v1/statement/executing/q1/y/2"})

    def do_DELETE(self):
        _Trino.log.append(("DELETE", self.path))
        self.send_response(204)
        self.end_headers()


class ClientTests(unittest.TestCase):
    def setUp(self):
        _Trino.log = []
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Trino)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.up = ("127.0.0.1", self.srv.server_address[1])

    def test_c27_a_socket_timeout_is_not_retried_as_initializing(self):
        _Trino.mode = "slow"
        c = cohort.TrinoClient(self.up, deadline=time.monotonic() + 5)
        with self.assertRaises(cohort.CohortError):
            c.query("SELECT 1", timeout=0.3)
        self.assertEqual([m for m, _ in _Trino.log], ["POST"])

    def test_c27_an_abandoned_query_is_cancelled(self):
        _Trino.mode = "poll"
        c = cohort.TrinoClient(self.up, deadline=time.monotonic() + 0.8)
        with self.assertRaises(cohort.CohortError):
            c.query("SELECT 1")
        time.sleep(0.3)
        self.assertIn("DELETE", [m for m, _ in _Trino.log], _Trino.log)
        self.assertTrue(all(p.startswith("/v1/statement/executing/q1/") for m, p in _Trino.log if m == "DELETE"))

    def test_c27_initializing_is_still_retried(self):
        _Trino.mode = "init"
        orig = cohort.INIT_PAUSE
        cohort.INIT_PAUSE = 0.05
        self.addCleanup(setattr, cohort, "INIT_PAUSE", orig)
        self.assertEqual(cohort.TrinoClient(self.up).query("SELECT 1")[1], [[7]])


class LockTests(AugmenterFixture):
    def test_c27_waiting_for_the_lock_is_bounded(self):
        a = self.augmenter(self.fresh(), [0, 0, 0], budget=1)
        a._lock.acquire()
        box = []
        th = threading.Thread(target=lambda: box.append(a.augment(f"SELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'EM'")), daemon=True)
        th.start()
        th.join(5)
        alive = th.is_alive()
        a._lock.release()
        self.assertFalse(alive, "augment waited for the lock without a timeout")
        self.assertEqual(box[0].generated, 0)
        self.assertIn("busy", box[0].note)


# ---------------------------------------------------------------------------------------------------------------- S5 / S6
class SecurityTests(AugmenterFixture):
    def test_s5_the_internal_user_is_random(self):
        user = cohort.TrinoClient(("x", 1)).user
        self.assertNotEqual(user, "fakenex-internal")
        self.assertEqual(user, cohort.INTERNAL_USER)
        self.assertRegex(user, r"[0-9a-f]{16}")

    def caps(self, hour, total):
        for name, v in (("MAX_GROWTHS_PER_HOUR", hour), ("MAX_GROWTHS_TOTAL", total)):
            self.addCleanup(setattr, grow, name, getattr(grow, name))
            setattr(grow, name, v)

    def test_s6_growth_is_capped_per_hour_and_in_total(self):
        preds = [P.Pred("diagnostics", "code", "eq", "ZZZ99.9")]
        for hour, total in ((1, 100), (100, 1)):
            wh = self.fresh()
            self.caps(hour, total)
            self.grow(wh, preds, n=2)
            before = self.grow_files(wh)
            with self.assertRaises(grow.GrowLimit):
                self.grow(wh, preds, n=2, seed=2)
            self.assertEqual(self.grow_files(wh), before)
            a = self.augmenter(wh, [0, 0, 0])
            r = a.augment(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'ZZZ99.8'")
            self.assertEqual(r.generated, 0)
            self.assertTrue(r.note.startswith("growth limit"), r.note)
            self.assertIn("limit", r.notice)
            self.assertEqual(self.grow_files(wh), before)


# ---------------------------------------------------------------------------------------------------------------- Bajas (runtime)
class LowTests(AugmenterFixture):
    def test_generated_rows_are_never_dated_after_now(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'ZZZ99.9' AND d.diag_date >= current_date - interval '6' day")
        self.grow(wh, preds, alts, n=8, seed=4)
        now = dt.datetime.now()
        for t in sorted(p.name for p in wh.iterdir() if p.is_dir()):
            if t == "clinical_reports_gestor":
                continue
            for r in self.generated(wh, t):
                late = {c: v for c, v in r.items() if as_dt(v) is not None and as_dt(v) > now}
                self.assertEqual(late, {}, (t, r))

    def test_grow_error_is_remembered(self):
        a = self.augmenter(self.base_wh, [0] * 10)
        calls = []

        def failing(*args, **kw):
            calls.append(1)
            raise grow.GrowError("no patient could be generated")
        orig = cohort.grow.grow
        cohort.grow.grow = failing
        self.addCleanup(setattr, cohort.grow, "grow", orig)
        sql = f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'ZZZ99.9'"
        a.augment(sql)
        r = a.augment(sql)
        self.assertEqual(len(calls), 1)
        self.assertIn("already tried", r.note)

    def test_a_leading_comment_or_parenthesis_is_examined(self):
        a = self.augmenter(self.base_wh, [99] * 10)
        for sql in (f"-- my cohort\nSELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'EM'",
                    f"/* x */ SELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'EM'",
                    f"(SELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'EM')",
                    f" ( /* y */ WITH c AS (SELECT 1 AS x) SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'EM')"):
            self.assertEqual(a.augment(sql).note, "cohort 99", sql)
        self.assertIn("not a SELECT", a.augment("-- comment\nSHOW TABLES").note)

    def test_a_text_filter_through_a_cte_alias_is_detected(self):
        sql = (f"WITH t AS (SELECT cr.patient_ref, sec.section_text AS txt FROM {D}.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec)) "
               f"SELECT count(*) FROM t WHERE lower(t.txt) LIKE '%endocarditis%'")
        self.assertTrue(cohort.has_text_filter(sqlglot.parse_one(sql, read="trino")))
        sql = (f"WITH t(p, txt) AS (SELECT cr.patient_ref, sec.section_text FROM {D}.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec)) "
               f"SELECT count(*) FROM t WHERE t.txt LIKE '%x%'")
        self.assertTrue(cohort.has_text_filter(sqlglot.parse_one(sql, read="trino")))
        sql = f"WITH t AS (SELECT cr.patient_ref, cr.type AS kind FROM {D}.clinical_reports_gestor cr) SELECT count(*) FROM t WHERE t.kind = 'IA_ALTA'"
        self.assertFalse(cohort.has_text_filter(sqlglot.parse_one(sql, read="trino")))

    def test_reports_respect_type_negations_and_are_not_repeated(self):
        wh = self.fresh()
        with self.assertRaises(grow.GrowError):  # no report of that type exists anywhere: nothing to copy, nothing generated
            self.grow(wh, [P.Pred("clinical_reports_gestor", "type", "eq", "NO_SUCH_TYPE")], n=2)
        self.assertEqual(self.grow_files(wh), [])
        self.grow(wh, [P.Pred("diagnostics", "code", "eq", "ZZZ99.9")], n=6, seed=3)
        texts = {}
        for r in self.generated(wh, "clinical_reports_gestor"):
            texts.setdefault(r["patient_ref"], []).append(r["sections"][0]["section_text"])
        self.assertTrue(texts)
        self.assertTrue(all(len(v) == len(set(v)) for v in texts.values()), texts)
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'ZZZ99.9' AND NOT EXISTS (SELECT 1 FROM {D}.clinical_reports_gestor r "
                                   f"WHERE r.patient_ref = d.patient_ref AND r.type = 'IA_ALTA')")
        self.grow(wh, preds, alts, n=4, seed=3)
        rep = self.generated(wh, "clinical_reports_gestor")
        self.assertTrue(rep)
        self.assertFalse([r for r in rep if r["type"] == "IA_ALTA"])

    def test_every_written_patient_is_counted(self):
        wh = self.fresh()
        preds = [P.Pred("demographics", "sex", "eq", 2), P.Pred("diagnostics", "code", "eq", "O80"),
                 P.Pred("episodes", "start_date", "ge", dt.datetime(2024, 1, 1)), P.Pred("episodes", "start_date", "lt", dt.datetime(2024, 7, 1))]
        out = self.grow(wh, preds, n=4, seed=8)
        self.assertEqual(len({r["patient_ref"] for r in self.generated(wh, "demographics")}), out["patients"])
        self.assertFalse([r for r in self.generated(wh, "episodes") if r["episode_type_ref"] == "HOSP_RN"])


# ---------------------------------------------------------------------------------------------------------------- C6 (grow side)
def partial(p, value=True):
    """Pred with the `partial` flag of the predicates contract (a negated group that lost conditions). The field does not exist
    yet in this worktree, so it is set on the frozen instance directly; after the merge use P.Pred(..., partial=True)."""
    object.__setattr__(p, "partial", value)
    return p


class PartialNegationTests(Fixture):
    POS = [P.Pred("diagnostics", "code", "eq", "I21.9", alias="d@1"), P.Pred("diagnostics", "diag_date", "ge", dt.datetime(2025, 1, 1), alias="d@1")]

    def test_c6_a_partial_group_never_removes_the_row_the_query_needs(self):
        wh = self.fresh()
        neg = partial(P.Pred("diagnostics", "code", "like", "I21%", alias="d2@2", neg="n1"))
        out = self.grow(wh, self.POS + [neg], n=4, seed=21)
        self.assertEqual(out["patients"], 4)
        hit = {r["patient_ref"] for r in self.generated(wh, "diagnostics") if r["code"] == "I21.9" and r["diag_date"] >= dt.datetime(2025, 1, 1)}
        self.assertEqual(len(hit), 4)

    def test_c6_a_complete_group_that_forbids_the_required_row_drops_the_patient(self):
        wh = self.fresh()
        neg = P.Pred("diagnostics", "code", "like", "I21%", alias="d2@2", neg="n1")
        with self.assertRaises(grow.GrowError):
            self.grow(wh, self.POS + [neg], n=3, seed=21)
        self.assertEqual(self.grow_files(wh), [])

    def test_c6_a_partial_group_on_episodes_keeps_the_required_episode(self):
        # e.episode_type_ref = 'HOSP' AND NOT EXISTS (episodes e2 JOIN diagnostics d2 ... e2 HOSP AND d2.code LIKE 'J18%'): predicates.py
        # gives one partial group over two tables; the HOSP episode the query needs must survive it
        wh = self.fresh()
        neg = [partial(P.Pred("episodes", "episode_type_ref", "eq", "HOSP", alias="#1", neg="n1")),
               partial(P.Pred("diagnostics", "code", "like", "J18%", alias="#2", neg="n1"))]
        out = self.grow(wh, [P.Pred("episodes", "episode_type_ref", "eq", "HOSP")] + neg, n=5, seed=4)
        self.assertGreaterEqual(out["patients"], 4)
        hosp = {r["patient_ref"] for r in self.generated(wh, "episodes") if r["episode_type_ref"] == "HOSP"}
        self.assertEqual(len(hosp), out["patients"])
        self.assertFalse([r for r in self.generated(wh, "diagnostics") if r["code"].startswith("J18")])

    def test_forced_rows_avoid_the_date_windows_of_an_exact_negation(self):
        # d.code LIKE 'E11%' AND NOT EXISTS (... d2.code LIKE 'E11%' AND (d2.diag_date < DATE '2020-01-01' OR d2.diag_date > DATE '2024-12-31'))
        wh = self.fresh()
        neg = [P.Pred("diagnostics", "code", "like", "E11%", alias="#1", neg="n1.0"), P.Pred("diagnostics", "diag_date", "lt", dt.datetime(2020, 1, 1), alias="#1", neg="n1.0"),
               P.Pred("diagnostics", "code", "like", "E11%", alias="#1", neg="n1.1"), P.Pred("diagnostics", "diag_date", "gt", dt.datetime(2024, 12, 31), alias="#1", neg="n1.1")]
        out = self.grow(wh, [P.Pred("diagnostics", "code", "like", "E11%")] + neg, n=6, seed=13)
        self.assertGreaterEqual(out["patients"], 5)
        e11 = [r for r in self.generated(wh, "diagnostics") if r["code"].startswith("E11")]
        self.assertEqual(len({r["patient_ref"] for r in e11}), out["patients"])
        self.assertTrue(all(dt.datetime(2020, 1, 1) <= r["diag_date"] <= dt.datetime(2024, 12, 31) for r in e11), e11)


class SpanTests(unittest.TestCase):
    def test_an_upper_bounded_span_is_forced_well_inside_the_bound(self):
        row = {"start_date": dt.datetime(2024, 1, 1, 8), "end_date": dt.datetime(2024, 3, 1, 8)}
        p = P.Pred("care_levels", "end_date", "span", ("start_date", "day", "lt", 30))
        grow.force_span(p, row)
        self.assertTrue(grow.span_ok(p, row))
        self.assertEqual((row["end_date"] - row["start_date"]).days, 14)
        q = P.Pred("care_levels", "end_date", "span", ("start_date", "day", "gt", 30))
        grow.force_span(q, row)
        self.assertEqual((row["end_date"] - row["start_date"]).days, 31)


# ---------------------------------------------------------------------------------------------------------------- newborns
class NewbornTests(Fixture):
    def newborn_checks(self, wh, out):
        """Every written patient is counted, and every HOSP_RN episode / Z38 code belongs to a patient born at that episode's start."""
        demo = {r["patient_ref"]: as_dt(r["birth_date"]) for r in self.generated(wh, "demographics")}
        self.assertEqual(len(demo), out["patients"])
        eps = {r["episode_ref"]: r for r in self.generated(wh, "episodes")}
        z38 = {r["episode_ref"] for r in self.generated(wh, "diagnostics") if r["code"].startswith("Z38")}
        for e in eps.values():
            if e["episode_type_ref"] == "HOSP_RN" or e["episode_ref"] in z38:
                self.assertLessEqual(abs((e["start_date"].date() - demo[e["patient_ref"]].date()).days), 1, (e, demo[e["patient_ref"]]))
        return demo, eps

    def test_a_newborn_query_counts_and_writes_the_newborn(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT count(DISTINCT e.patient_ref) FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP_RN' "
                                   f"AND e.start_date >= DATE '2024-01-01'")
        out = self.grow(wh, preds, alts, n=4, seed=3)
        demo, eps = self.newborn_checks(wh, out)
        rn = {e["patient_ref"] for e in eps.values() if e["episode_type_ref"] == "HOSP_RN" and e["start_date"] >= dt.datetime(2024, 1, 1)}
        self.assertGreaterEqual(len(rn), 3)
        self.assertTrue(all(demo[p] >= dt.datetime(2024, 1, 1) - dt.timedelta(days=1) for p in rn))
        birth = [r for r in self.generated(wh, "adm_disch") if r["mot_type"] == "ST" and r["mot_descr"] == "Nacimiento"]
        self.assertTrue(birth and all(eps[r["episode_ref"]]["episode_type_ref"] == "HOSP_RN" for r in birth))

    def test_a_liveborn_code_and_a_newborn_with_filters_on_the_baby(self):
        wh = self.fresh()
        preds, alts = self.extract(f"SELECT 1 FROM {D}.diagnostics d JOIN {D}.demographics p ON p.patient_ref = d.patient_ref "
                                   f"WHERE d.code LIKE 'Z38%' AND p.sex = 1 AND d.diag_date >= DATE '2025-01-01'")
        out = self.grow(wh, preds, alts, n=4, seed=5)
        demo, _eps = self.newborn_checks(wh, out)
        self.assertGreaterEqual(out["patients"], 3)
        sexes = {r["patient_ref"]: r["sex"] for r in self.generated(wh, "demographics")}
        self.assertEqual(set(sexes.values()), {1})

    def test_hosp_rn_or_z38_on_an_older_patient_is_incoherent(self):
        g = grow.Grower(self.client(), self.columns, self.ctypes, self.fresh(), random.Random(1))
        t = dt.datetime(2025, 3, 1, 10)
        for typ, code in (("HOSP_RN", "Z38.00"), ("HOSP", "Z38.00"), ("HOSP_RN", "J18.9")):
            new = {"demographics": [{"patient_ref": 7, "birth_date": dt.date(1970, 5, 1)}],
                   "episodes": [{"patient_ref": 7, "episode_ref": 8, "episode_type_ref": typ, "start_date": t, "end_date": t + dt.timedelta(days=2)}],
                   "diagnostics": [{"patient_ref": 7, "episode_ref": 8, "code": code, "class": "P", "diag_date": t + dt.timedelta(days=1)}]}
            self.assertTrue(g.incoherent(new, 7), (typ, code))
            new["demographics"][0]["birth_date"] = t.date()
            self.assertIsNone(g.incoherent(new, 7), (typ, code))
        new["adm_disch"] = [{"patient_ref": 7, "episode_ref": 8, "mot_ref": 13, "mot_descr": "Nacimiento", "mot_type": "ST"}]
        new["episodes"][0]["episode_type_ref"] = "HOSP"
        new["demographics"][0]["birth_date"] = dt.date(1990, 5, 1)
        self.assertTrue(g.incoherent(new, 7))  # a birth motive on an admission that is neither a delivery nor a newborn's
        new["diagnostics"][0]["code"] = "O80"
        self.assertIsNone(g.incoherent(new, 7))

    def test_a_newborn_cannot_be_an_adult(self):
        sql = (f"SELECT 1 FROM {D}.episodes e JOIN {D}.demographics p ON p.patient_ref = e.patient_ref "
               f"WHERE e.episode_type_ref = 'HOSP_RN' AND p.birth_date < DATE '1990-01-01'")
        wh = self.fresh()  # born before 1990: the newborn's admission is then before 1990 too (the birth filter anchors it)
        out = self.grow(wh, *self.extract(sql), n=3, seed=2)
        demo, _eps = self.newborn_checks(wh, out)
        self.assertTrue(demo and all(b < dt.datetime(1990, 1, 1) for b in demo.values()), demo)
        wh = self.fresh()  # born before 1990 with a newborn admission after 2024: no such patient
        with self.assertRaises(grow.GrowError):
            self.grow(wh, *self.extract(sql + " AND e.start_date >= DATE '2024-01-01'"), n=3, seed=2)
        self.assertEqual(self.grow_files(wh), [])


# ---------------------------------------------------------------------------------------------------------------- dead code
class DeadCodeTests(Fixture):
    def test_unused_names_are_gone(self):
        self.assertFalse(hasattr(grow, "MAX_ATTEMPTS"))
        self.assertFalse(hasattr(cohort, "ID_BASE"))
        self.assertNotIn("random", vars(cohort))

    def test_follow_up_visits_of_an_attempt_are_generated(self):
        g = grow.Grower(self.client(), self.columns, self.ctypes, self.fresh(), random.Random(2))
        sim = g.make_sim(0)
        t0 = dt.datetime(2024, 1, 10, 9)
        g.window(sim, t0)
        follow = 0
        for _ in range(8):
            p, new = g.attempt(sim, "appendicitis", t0, {})
            self.assertEqual(sim.cur_heap, [])
            stays = [e for e in new.get("episodes", []) if e["episode_type_ref"] == "HOSP_IQ"]
            follow += any(e["episode_type_ref"] == "AM" and stays and e["start_date"] > stays[0]["end_date"] for e in new.get("episodes", []))
        self.assertGreater(follow, 0)


if __name__ == "__main__":
    unittest.main()
