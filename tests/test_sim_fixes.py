"""Regression tests for the tabular-generator fixes of the internal review of November 2026.

Each test names the finding it pins: G1-G3 and the "Bajas y medias-bajas (generador)" bullets for sim.py, catalogs.py,
cli.py, dictionaries.py, writer.py and schema.py. They use fixed seeds, so the statistical ones are deterministic.
"""
import collections
import contextlib
import datetime as dt
import importlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from datanex_fake import catalogs as C
from datanex_fake import cli
from datanex_fake import terminology as T
from datanex_fake import sim as S
from datanex_fake.generator import Sim
from datanex_fake.schema import base_type, parse_schema, tabular_schema
from datanex_fake.sim import Config
from datanex_fake.writer import fmt, write_all

ROOT = Path(__file__).resolve().parents[1]
CONTEXT = ROOT / "context_2026-09-09.txt"


def bare(seed=1, **kw):
    """A simulator with no initial population, for calling make_patient / process_am directly."""
    return Sim(Config(n_patients=0, seed=seed, **kw))


def bmi(p):
    return p.weight / (p.height / 100) ** 2


class Recorder(Sim):
    """Sim that records the sampled events, the outpatient blocks and the stays of each patient."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.sampled, self.blocks, self.stays, self.ran = {}, collections.defaultdict(list), collections.defaultdict(list), set()

    def sample_events(self, p):
        ev = super().sample_events(p)
        self.sampled[p.pid] = ev
        return ev

    def process_am(self, p, t, spec=None, reason=None, block=True):
        res = super().process_am(p, t, spec=spec, reason=reason, block=block)
        if block and res:
            self.blocks[p.pid].append((t, p.busy))
        return res

    def process_acute(self, p, name, m, t0):
        self.ran.add((p.pid, t0, name))
        super().process_acute(p, name, m, t0)
        self.stays[p.pid].append((t0, p.busy))


class GeneratedRunTests(unittest.TestCase):
    """Invariants checked on one generated population (G1 newborns, G3, AM visits / labs, SNOMED, deliveries)."""

    @classmethod
    def setUpClass(cls):
        cls.sim = Recorder(Config(n_patients=400, seed=7))
        cls.sim.run()
        cls.pats = {p.pid: p for p in cls.sim.patients}
        cls.stays = collections.defaultdict(list)
        for e in cls.sim.t["episodes"]:
            if e["episode_type_ref"] != "AM":
                cls.stays[e["patient_ref"]].append((e["start_date"], e["end_date"]))

    def test_g3_no_acute_event_lost_inside_an_outpatient_block(self):
        lost = []
        for pid, ev in self.sim.sampled.items():
            for t, name in ev:
                if name == "am_visit" or (pid, t, name) in self.sim.ran:
                    continue
                if any(s <= t < e for s, e in self.sim.stays[pid]):
                    continue  # dropped because a stay covers it: expected
                if any(s <= t < e for s, e in self.sim.blocks[pid]):
                    lost.append((pid, t, name))
        self.assertEqual(lost, [])
        self.assertTrue(self.sim.blocks, "no outpatient block was generated")

    def test_am_visits_never_inside_a_stay_nor_after_death(self):
        for e in self.sim.t["episodes"]:
            if e["episode_type_ref"] != "AM":
                continue
            pid = e["patient_ref"]
            self.assertFalse(any(s < e["start_date"] < en for s, en in self.stays[pid]), e)
            death = self.pats[pid].death if pid in self.pats else None
            if death:
                self.assertLess(e["end_date"], death, e)

    def test_outpatient_labs_inside_the_period_and_outside_stays(self):
        am = {e["episode_ref"]: e for e in self.sim.t["episodes"] if e["episode_type_ref"] == "AM"}
        n = 0
        for r in self.sim.t["labs"]:
            e = am.get(r["episode_ref"])
            if e is None or r["ou_med_ref"] == "ANE":  # ANE = pre-anaesthesia labs, written by inpatient.py
                continue
            n += 1
            self.assertGreaterEqual(r["extrac_date"], self.sim.start)
            self.assertLessEqual(r["extrac_date"], e["start_date"])
            self.assertFalse(any(s < r["extrac_date"] < en for s, en in self.stays[r["patient_ref"]]), r)
        self.assertGreater(n, 100)

    def test_g1_newborns_keep_their_given_sex(self):
        babies = [r for r in self.sim.t["demographics"] if r["patient_ref"] not in self.pats]
        self.assertTrue(babies)
        self.assertEqual({r["sex"] for r in babies} - {1, 2}, set())

    def test_one_description_per_snomed_code(self):
        descr = collections.defaultdict(set)
        for r in self.sim.t["health_issues"]:
            descr[r["snomed_ref"]].add(r["snomed_descr"])
        self.assertEqual({k: v for k, v in descr.items() if len(v) > 1}, {})

    def test_deliveries_of_one_mother_a_year_apart(self):
        eps = {e["episode_ref"]: e for e in self.sim.t["episodes"]}
        by = collections.defaultdict(list)
        for r in self.sim.t["diagnostics"]:
            if r["code"] in ("O80", "O82") and r["class_"] == "P":
                by[r["patient_ref"]].append(eps[r["episode_ref"]]["start_date"])
        for ds in by.values():
            ds.sort()
            for a, b in zip(ds, ds[1:]):
                self.assertGreaterEqual(b - a, S.MIN_BIRTH_GAP)


class PatientModelTests(unittest.TestCase):
    def test_g1_given_sex_is_never_replaced(self):
        s = bare(seed=1)
        for sex in (1, 2, 3, -1):
            self.assertEqual({s.make_patient(sex=sex).sex for _ in range(3000)}, {sex})
        drawn = collections.Counter(s.make_patient().sex for _ in range(20000))
        self.assertEqual(set(drawn), {1, 2, 3, -1})  # the 1.2 % unknown-sex draw still exists when sex is None
        self.assertLess(drawn[3] + drawn[-1], 0.02 * 20000)

    def test_g2_cad_boosts_heart_failure(self):
        s = bare(seed=2)
        hf = collections.Counter()
        for _ in range(12000):
            p = s.make_patient(age=72)
            if "HTN" not in p.chronic:
                hf["CAD" in p.chronic, "HF" in p.chronic] += 1
        with_cad = hf[True, True] / (hf[True, True] + hf[True, False])
        without = hf[False, True] / (hf[False, True] + hf[False, False])
        self.assertGreater(with_cad, 1.4 * without, (with_cad, without))  # the x1.8 boost (0.0626 vs 0.0688 before)

    def test_obesity_matches_the_stored_bmi(self):
        s = bare(seed=3)
        for _ in range(4000):
            p = s.make_patient(age=s.r.uniform(18, 90))
            self.assertEqual("OBES" in p.chronic, bmi(p) >= 30, (p.chronic, p.height, p.weight))

    def test_age_bands_touch(self):
        bands = [b for b, _w in S.AGE_BANDS]
        for (_lo, hi), (lo2, _hi2) in zip(bands, bands[1:]):
            self.assertEqual(hi, lo2)
        s = bare(seed=4)
        ages = [(s.cfg.start - s.make_patient().birth).days / 365.25 for _ in range(20000)]
        for lo, hi in ((17, 18), (39, 40), (64, 65), (79, 80)):
            self.assertTrue(any(lo + 0.01 < a < hi - 0.01 for a in ages), (lo, hi))

    def test_ckd_creatinine_stays_ckd_like_for_women(self):
        s = bare(seed=5)
        seen = 0
        for _ in range(6000):
            p = s.make_patient(age=75, sex=2)
            if "CKD" in p.chronic:
                seen += 1
                self.assertGreaterEqual(p.base["crea"], 1.1)
                self.assertLess(abs(p.base["urea"] - 28 * p.base["crea"]), 40)  # urea follows the final creatinine
        self.assertGreater(seen, 200)

    def test_background_mortality_below_40_counts_comorbidity(self):
        class FixedRng:
            """random() always returns u; uniform() its lower bound."""
            def __init__(self, u):
                self.u = u

            def random(self):
                return self.u

            def uniform(self, a, b):
                return a

        s = bare(seed=6)
        p = s.make_patient(age=30)
        s.r = FixedRng(0.0004)  # between 1 - exp(-0.0002) and 1 - exp(-0.0002 x 1.72 x 2)
        p.chronic = set()
        self.assertIsNone(s.sample_death(p))
        p.chronic = {"CANCER", "HTN", "DM2", "COPD"}
        self.assertEqual(s.sample_death(p), s.start)

    def test_children_grow_adults_do_not(self):
        s = bare(seed=7)
        kid = s.make_patient(age=5)
        h0, w0 = kid.height, kid.weight
        s.update_body(kid, s.start + dt.timedelta(days=6 * 365))
        self.assertGreater(kid.height, h0 + 15)
        self.assertGreater(kid.weight, w0)
        adult = s.make_patient(age=40)
        h1, w1 = adult.height, adult.weight
        self.assertIsNone(adult.growth)
        s.update_body(adult, s.start + dt.timedelta(days=6 * 365))
        self.assertEqual((adult.height, adult.weight), (h1, w1))

    def test_blood_group_drawn_from_the_catalogue(self):
        s = bare(seed=8)
        groups = collections.Counter(s.make_patient().abo for _ in range(3000))
        self.assertEqual({g for g, _rh in groups}, set(C.CATEGORICAL_LABS[0][3]))
        self.assertEqual({rh for _g, rh in groups}, set(C.CATEGORICAL_LABS[1][3]))

    def test_config_is_checked(self):
        with self.assertRaises(ValueError):
            Sim(Config(n_patients=0, start=dt.date(2025, 1, 2), end=dt.date(2025, 1, 1)))
        with self.assertRaises(ValueError):
            Sim(Config(n_patients=-1))
        with self.assertRaises(ValueError):
            Sim(Config(n_patients=0, rate_scale=-0.5))


class EventTests(unittest.TestCase):
    def test_g3_block_ends_before_the_next_acute_event(self):
        multi = 0
        for seed in range(60):
            s = bare(seed=seed)
            p = s.make_patient(age=70)
            p.death, p.busy = None, s.start
            t = dt.datetime(2021, 3, 1, 9)  # a Monday
            acute = t + dt.timedelta(days=4)
            s.cur_heap = [(acute, 1, "ami", None)]
            res = s.process_am(p, t)
            self.assertIsNotNone(res)
            self.assertLess(res[1], acute)
            self.assertLess(p.busy, acute)
            s2 = bare(seed=seed)
            p2 = s2.make_patient(age=70)
            p2.death, p2.busy = None, s2.start
            s2.cur_heap = []
            multi += s2.process_am(p2, t)[1] > t + dt.timedelta(days=4)
        self.assertGreater(multi, 0, "without an acute event some blocks must last longer than 4 days")

    def test_am_visit_rechecked_after_retiming(self):
        s = bare(seed=9)
        p = s.make_patient(age=60)
        sat = dt.datetime(2021, 3, 6, 10)  # Saturday: the visit moves to Monday 2021-03-08
        p.death, p.busy = dt.datetime(2021, 3, 7, 12), s.start
        self.assertIsNone(s.process_am(p, sat))  # the Monday visit would be after the death
        p.death = None
        p.busy = dt.datetime(2021, 3, 8, 23)  # a stay that ends late on Monday
        self.assertIsNone(s.process_am(p, sat))
        s.cur_heap = [(dt.datetime(2021, 3, 7, 18), 1, "pneumonia", None)]  # ED visit on Sunday evening
        p.busy = s.start
        self.assertIsNone(s.process_am(p, sat))

    def test_deliveries_spaced_even_with_high_rates(self):
        s = bare(seed=10, rate_scale=5)
        n = 0
        for _ in range(400):
            p = s.make_patient(age=24, sex=2)
            births = [t for t, name in s.sample_events(p) if name.startswith("birth_")]
            n += len(births)
            for a, b in zip(births, births[1:]):
                self.assertGreaterEqual(b - a, S.MIN_BIRTH_GAP)
        self.assertGreater(n, 400)

    def test_rate_scale_zero_samples_only_outpatient_blocks(self):
        s = bare(seed=11, rate_scale=0)
        names = {name for _ in range(300) for _t, name in s.sample_events(s.make_patient(age=70))}
        self.assertEqual(names, {"am_visit"})

    def test_covid_window_includes_its_last_day(self):
        lo, hi = S.COVID_WINDOW
        self.assertTrue(lo <= dt.datetime(2022, 6, 30, 23, 59, 59) <= hi)
        self.assertFalse(lo <= dt.datetime(2022, 7, 1) <= hi)


class CatalogueTests(unittest.TestCase):
    def test_snomed_codes_distinct_and_simulated(self):
        """SNOMED CT is not redistributed: every code is a synthetic SCTID in the FakeNex namespace (terminology.py)."""
        from datanex_fake.clinical import ClinicalMixin as emitter
        path_codes = [emitter.snomed_loc(k) for k in ("appendix", "gallbladder", "colon", "stomach", "?")]
        path_codes += [emitter.snomed_morph(n) for n in ("Apendicitis aguda", "Colecistitis crónica litiásica",
                                                          "Adenocarcinoma", "Gastritis crónica", "?")]
        codes = [v[0] for v in C.CHRONIC.values()] + [v[0] for v in S.ACUTE_SNOMED.values()]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(len(path_codes), len(set(path_codes)))
        for code in codes + path_codes:
            self.assertTrue(T.is_fakenex_sctid(code), code)
        self.assertTrue(T.is_valid_sctid(38341003))  # the shape check accepts a real SCTID ...
        self.assertFalse(T.is_fakenex_sctid(38341003))  # ... which is not a FakeNex code
        self.assertFalse(T.is_valid_sctid(38341004))  # wrong check digit

    def test_perfusion_bag_atc_matches_its_diluent(self):
        atc = {"B05BA91": "Suero glucosado", "B05BB91": "Sodio cloruro, solucion parenteral"}
        for key, (_ref, descr, bag_atc, bag_atc_descr, *_rest) in C.PERFUSIONS.items():
            self.assertEqual(atc.get(bag_atc), bag_atc_descr, key)
            want = "B05BA91" if "SG5%" in descr else "B05BB91" if "+ SF" in descr else None
            self.assertEqual(bag_atc, want, key)

    def test_vital_baseline_means_come_from_the_catalogue(self):
        s = bare(seed=12)
        tad = [s.make_patient(age=40).vbase["TAD"] for _ in range(3000)]
        self.assertAlmostEqual(sum(tad) / len(tad), C.VITALS["TAD"][3], delta=0.5)


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            cli.main(list(argv))
        return cm.exception.code, err.getvalue()

    def test_bad_arguments_are_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            out = str(Path(d) / "out")
            for argv, msg in ((["--start", "2025-01-02", "--end", "2025-01-01"], "is after --end"),
                              (["--start", "2025-13-01"], "not an ISO date"),
                              (["--patients", "-1"], "must be >= 0"),
                              (["--rate-scale", "-2"], "must be >= 0"),
                              (["--context", str(Path(d) / "missing.txt")], "context file not found")):
                code, err = self.run_cli(*argv, "--out", out)
                self.assertEqual(code, 2, argv)
                self.assertIn(msg, err)
            self.assertFalse(Path(out).exists())

    def test_default_context_found_from_another_directory(self):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                self.assertEqual(cli.resolve_context("context_2026-09-09.txt"), cli.REPO_ROOT / "context_2026-09-09.txt")
                self.assertIsNone(cli.resolve_context("no_such_context.txt"))
            finally:
                os.chdir(cwd)

    def test_main_module_import_does_not_run(self):
        mod = importlib.import_module("datanex_fake.__main__")
        self.assertTrue(callable(mod.main))


class WriterSchemaTests(unittest.TestCase):
    def fake(self, **tables):
        return SimpleNamespace(t=collections.defaultdict(list, tables), cfg=Config(n_patients=0), mod_count={})

    def test_unknown_column_in_any_row_fails(self):
        schema = tabular_schema(CONTEXT)
        rows = [{"patient_ref": 1, "exitus_date": dt.date(2020, 1, 1), "load_date": dt.datetime(2020, 1, 2)}] * 3
        rows = rows + [{"patient_ref": 2, "exitus_date": dt.date(2020, 1, 1), "bogus": 1}]
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError, "bogus"):
                write_all(self.fake(exitus=rows), schema, d)
            self.assertEqual(list(Path(d).iterdir()), [])  # nothing written before the check

    def test_rows_of_a_table_outside_the_schema_fail(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(ValueError, "not in the schema"):
            write_all(self.fake(made_up=[{"x": 1}]), tabular_schema(CONTEXT), d)

    def test_writer_output_unchanged_for_known_rows(self):
        schema = tabular_schema(CONTEXT)
        rows = [{"patient_ref": 1, "exitus_date": dt.date(2020, 1, 1), "load_date": dt.datetime(2020, 1, 2, 3, 4, 5, 999)},
                {"load_date": None, "patient_ref": 2}]  # other key order, a missing column
        with tempfile.TemporaryDirectory() as d:
            write_all(self.fake(exitus=rows), schema, d)
            text = (Path(d) / "exitus.csv").read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[1:], ["1,2020-01-01,2020-01-02 03:04:05", "2,,"])

    def test_unknown_types_fail_loudly(self):
        for typ, fam in (("integer", "int"), ("bigint", "int"), ("double", "float"), ("real", "float"),
                         ("timestamp(3)", "timestamp"), ("date", "date"), ("varchar", "varchar"), ("varchar(20)", "varchar"),
                         ("row(a varchar)", "row"), ("array(row(a integer))", "array")):
            self.assertEqual(base_type(typ), fam)
        for typ in ("boolean", "smallint", "decimal(10,2)", "time"):
            with self.assertRaises(ValueError):
                base_type(typ)
        with self.assertRaises(ValueError):
            fmt(1, "boolean")

    def test_parser_stops_at_the_next_chapter(self):
        text = ("# x\n## Tables\n\n### a\n\n| Column | Type | Key | Description |\n|---|---|---|---|\n| `id` | integer | PK | |\n\n"
                "## Appendix\n\n### b\n\n| Column | Type | Key | Description |\n|---|---|---|---|\n| `id` | boolean | | |\n")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ctx.txt"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(list(parse_schema(path)), ["a"])
        self.assertEqual(len(parse_schema(CONTEXT)), 31)


if __name__ == "__main__":
    unittest.main()
