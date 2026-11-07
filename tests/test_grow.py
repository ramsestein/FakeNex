import datetime as dt
import json
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "runtime"))

import pyarrow.parquet as pq  # noqa: E402

import grow  # noqa: E402
import predicates as P  # noqa: E402
from datanex_fake import dictionaries as D  # noqa: E402
from datanex_fake.generator import generate  # noqa: E402
from datanex_fake.schema import parse_schema, tabular_schema  # noqa: E402
from datanex_fake.sim import Config  # noqa: E402
from datanex_fake.trino_export import SCHEMA_NAME, export  # noqa: E402
from datanex_fake.writer import write_all  # noqa: E402

CONTEXT = ROOT / "context_2026-09-09.txt"


class LocalClient:
    """Answers the few internal queries `grow` makes, from the generated CSV (no seed rows: values are forced directly)."""

    def __init__(self, schema, csv_dir):
        self.schema, self.csv_dir = schema, Path(csv_dir)

    def query(self, sql):
        if "information_schema.columns" in sql:
            return [], [[t, c[0], c[1].lower()] for t, cols in self.schema.items() for c in cols]
        if "min(diag_ref)" in sql:
            import csv
            best = {}
            for r in csv.DictReader(open(self.csv_dir / "diagnostics.csv", encoding="utf-8")):
                best.setdefault(r["code"], int(r["diag_ref"]))
            return [], [[k, v] for k, v in best.items()]
        return [], []


class GrowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="fnx_grow_"))
        schema = parse_schema(CONTEXT)
        sim = generate(Config(n_patients=60, seed=7))
        write_all(sim, tabular_schema(CONTEXT), cls.tmp / "csv")
        eps = sim.t["episodes"][:8]
        demo = {r["patient_ref"]: r for r in sim.t["demographics"]}
        (cls.tmp / "text").mkdir()
        with open(cls.tmp / "text" / "clinical_reports_gestor.jsonl", "w", encoding="utf-8") as fh:
            for i, e in enumerate(eps):
                d = demo[e["patient_ref"]]
                fh.write(json.dumps({"id": 100 + i, "version": 1, "creation_date": e["start_date"].date().isoformat(), "type": "NOTA_CLIN" if i % 3 == 0 else "IA_ALTA",
                                     "patient_ref": e["patient_ref"], "episode_ref": e["episode_ref"],
                                     "demographic_data": {"birth_date": d["birth_date"].isoformat(), "sex": str(d["sex"]), "nation": d["natio_ref"]},
                                     "sections": [{"section_id": "MOTIV_CONS", "section_index": 1, "section_text": "texto %d" % i}]}) + "\n")
        export(str(CONTEXT), str(cls.tmp / "csv"), str(cls.tmp / "text"), str(cls.tmp / "trino"))
        cls.wh = cls.tmp / "trino" / "warehouse" / SCHEMA_NAME
        cls.schema = schema
        cls.columns = {t: [c[0] for c in cols] for t, cols in schema.items()}
        cls.ctypes = {t: {c[0]: c[1].lower() for c in cols} for t, cols in schema.items()}
        cls.client = LocalClient(schema, cls.tmp / "csv")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def table(self, t):
        return pq.read_table(str(self.wh / t)).to_pylist()

    def test_new_patients_in_every_table_satisfy_the_filters(self):
        preds = [P.Pred("diagnostics", "code", "eq", "ZZZ99.9"), P.Pred("diagnostics", "diag_date", "ge", dt.datetime(2025, 3, 1)),
                 P.Pred("labs", "lab_descr", "eq", "Creatinina"), P.Pred("labs", "result_num", "gt", 3)]
        before = {t: len(self.table(t)) for t in ("episodes", "labs", "demographics", "clinical_reports_gestor")}
        out = grow.grow(self.client, self.columns, self.ctypes, preds, [], 10, 123, self.wh)
        self.assertEqual(out["patients"], 10)
        diag = [r for r in self.table("diagnostics") if r["code"] == "ZZZ99.9" and r["diag_date"] >= dt.datetime(2025, 3, 1)]
        pats = {r["patient_ref"] for r in diag}
        self.assertEqual(len(pats), 10)
        now = dt.datetime.now()
        for t in ("episodes", "diagnostics", "labs", "care_levels", "administrations"):  # no patients from the future
            for r in self.table(t):
                if r["patient_ref"] >= grow.ID_BASE:
                    self.assertTrue(all(v <= now for k, v in r.items() if isinstance(v, dt.datetime)), (t, r))
        self.assertTrue(all(r["diag_descr"] == "Diagnóstico ZZZ99.9 (sintético)" for r in diag))
        self.assertTrue(all(p >= grow.ID_BASE for p in pats))
        new_eps = [r for r in self.table("episodes") if r["patient_ref"] in pats]
        self.assertGreaterEqual(len(new_eps), 10)
        self.assertTrue({r["episode_ref"] for r in diag} <= {r["episode_ref"] for r in new_eps})  # diagnostics join their episodes
        labs = [r for r in self.table("labs") if r["patient_ref"] in pats and r["lab_descr"] == "Creatinina" and r["result_num"] > 3]
        self.assertEqual(len({r["patient_ref"] for r in labs}), 10)
        self.assertEqual(len([r for r in self.table("demographics") if r["patient_ref"] in pats]), 10)
        self.assertGreater(len(self.table("labs")), before["labs"] + 50)  # the rest of the record comes from the simulator
        texts = [r for r in self.table("clinical_reports_gestor") if r["patient_ref"] in pats]
        self.assertEqual(len(texts), 50)
        self.assertTrue(all(r["episode_ref"] in {e["episode_ref"] for e in new_eps} for r in texts))
        self.assertEqual(len({r["id"] for r in self.table("clinical_reports_gestor")}), len(self.table("clinical_reports_gestor")))  # ids unique
        self.assertTrue(list(self.wh.glob("*/.tmp_grow_*")) == [])  # no half-written files left

    def test_second_batch_does_not_collide_with_the_first(self):
        preds = [P.Pred("episodes", "episode_type_ref", "eq", "HOSP"), P.Pred("episodes", "start_date", "ge", dt.datetime(2025, 5, 1)),
                 P.Pred("episodes", "start_date", "lt", dt.datetime(2025, 6, 1))]
        grow.grow(self.client, self.columns, self.ctypes, preds, [], 4, 1, self.wh)
        grow.grow(self.client, self.columns, self.ctypes, preds, [], 4, 2, self.wh)
        eps = self.table("episodes")
        refs = [r["episode_ref"] for r in eps]
        self.assertEqual(len(refs), len(set(refs)))
        hit = {r["patient_ref"] for r in eps if r["episode_type_ref"] == "HOSP" and dt.datetime(2025, 5, 1) <= r["start_date"] < dt.datetime(2025, 6, 1)}
        self.assertGreaterEqual(len(hit), 8)
        cl = [r["care_level_ref"] for r in self.table("care_levels")]
        self.assertEqual(len(cl), len(set(cl)))

    def test_a_forced_lab_name_or_code_never_mixes_two_parameters(self):
        cases = [  # a name the dictionary does not have keeps no code; a real one brings its code and units
            ([P.Pred("labs", "lab_descr", "eq", "Hemoglobina glicosilada")], None, "Hemoglobina glicosilada", None),
            ([P.Pred("labs", "lab_descr", "eq", "Metahemoglobina, sangre")], "LAB1475", "Metahemoglobina, sangre", "%"),
            ([P.Pred("labs", "lab_sap_ref", "eq", "LAB1468")], "LAB1468", "Hemoglobina A2", "N.D."),
            ([P.Pred("rc", "rc_descr", "eq", "distension abdominal")], "ABDOMEN_DIST", "distension abdominal", None),
        ]
        for i, (preds, ref, descr, units) in enumerate(cases):
            grow.grow(self.client, self.columns, self.ctypes, preds, [], 3, 700 + i, self.wh)
            value = preds[0].value
            rows = [r for r in self.table(preds[0].table) if r["patient_ref"] >= grow.ID_BASE and value in (r[preds[0].column], r.get("lab_descr"), r.get("rc_descr"))]
            self.assertEqual({r["lab_sap_ref"] if preds[0].table == "labs" else r["rc_sap_ref"] for r in rows}, {ref})
            self.assertTrue(rows and all(r.get("units") == units for r in rows))
        dictionary = {r["lab_sap_ref"]: r["lab_descr"] for r in D.rows("dic_lab_loinc_descr")}
        for r in self.table("labs"):
            if r["patient_ref"] >= grow.ID_BASE and r["lab_sap_ref"] in dictionary:
                self.assertEqual(r["lab_descr"], dictionary[r["lab_sap_ref"]], r)  # no row mixes two parameters

    def test_two_instances_of_one_table_get_different_rows(self):
        preds = [P.Pred("diagnostics", "code", "regex", "^N1[01]", alias="a@1"), P.Pred("diagnostics", "code", "regex", "^J1[2-8]", alias="b@2"),
                 P.Pred("episodes", "start_date", "ge", dt.datetime(2025, 3, 1)), P.Pred("episodes", "start_date", "lt", dt.datetime(2025, 4, 1))]
        grow.grow(self.client, self.columns, self.ctypes, preds, [], 6, 77, self.wh)
        diag = [r for r in self.table("diagnostics") if r["patient_ref"] >= grow.ID_BASE]
        pyelo = {r["patient_ref"] for r in diag if r["code"].startswith("N1") and r["diag_date"] >= dt.datetime(2025, 3, 1)}
        pneu = {r["patient_ref"] for r in diag if r["code"].startswith("J1") and r["diag_date"] >= dt.datetime(2025, 3, 1)}
        self.assertGreaterEqual(len(pyelo & pneu), 6)

    def test_span_filter_makes_long_icu_stays_that_fit_their_episode(self):
        preds = [P.Pred("care_levels", "care_level_type_ref", "eq", "ICU"), P.Pred("care_levels", "end_date", "span", ("start_date", "day", "gt", 30)),
                 P.Pred("episodes", "start_date", "ge", dt.datetime(2025, 1, 1)), P.Pred("episodes", "start_date", "lt", dt.datetime(2025, 2, 1))]
        grow.grow(self.client, self.columns, self.ctypes, preds, [], 5, 88, self.wh)
        eps = {r["episode_ref"]: r for r in self.table("episodes") if r["patient_ref"] >= grow.ID_BASE}
        long_icu = [r for r in self.table("care_levels") if r["patient_ref"] >= grow.ID_BASE and r["care_level_type_ref"] == "ICU"
                    and (r["end_date"] - r["start_date"]).days > 30]
        self.assertGreaterEqual(len({r["patient_ref"] for r in long_icu}), 5)
        self.assertTrue(all(eps[r["episode_ref"]]["end_date"] >= r["end_date"] for r in long_icu))

    def test_one_episode_holds_every_joined_row(self):
        import sqlglot
        s = "datascope_gestor_prod."
        sql = (f"SELECT 1 FROM {s}episodes e JOIN {s}diagnostics a ON a.episode_ref = e.episode_ref JOIN {s}diagnostics b ON b.episode_ref = e.episode_ref "
               f"JOIN {s}administrations m ON m.episode_ref = e.episode_ref WHERE e.episode_type_ref LIKE 'HOSP%' AND e.start_date > timestamp '2025-09-30 23:59:59' "
               f"AND regexp_like(a.code, '^N1[01]') AND regexp_like(b.code, '^J1[2-8]') AND lower(m.drug_descr) LIKE '%vancomicina%'")
        preds, _, alts = P.extract(sqlglot.parse_one(sql, read="trino"), self.columns, self.ctypes, dt.datetime.now())
        grow.grow(self.client, self.columns, self.ctypes, preds, alts, 8, 31, self.wh)
        eps = {r["episode_ref"]: r for r in self.table("episodes") if r["patient_ref"] >= grow.ID_BASE and r["episode_type_ref"].startswith("HOSP")
               and r["start_date"] > dt.datetime(2025, 9, 30, 23, 59, 59)}
        diag, adm = self.table("diagnostics"), self.table("administrations")
        ok = {e for e in eps
              if any(d["episode_ref"] == e and d["code"].startswith("N1") for d in diag) and any(d["episode_ref"] == e and d["code"].startswith("J1") for d in diag)
              and any(a["episode_ref"] == e and "vancomicina" in (a["drug_descr"] or "").lower() for a in adm)}
        self.assertGreaterEqual(len({eps[e]["patient_ref"] for e in ok}), 8)
        forced = [a for a in adm if a["patient_ref"] >= grow.ID_BASE and a["drug_descr"] == "vancomicina"]
        self.assertTrue(forced and all(a["atc_ref"] is None for a in forced))  # no ATC code of another drug

    def test_negations_are_respected_when_generating(self):
        import sqlglot
        s = "datascope_gestor_prod."
        sql = (f"SELECT 1 FROM {s}diagnostics d WHERE d.code LIKE 'J18%' AND d.diag_date >= timestamp '2025-02-01 00:00:00' "
               f"AND NOT EXISTS (SELECT 1 FROM {s}administrations a WHERE a.episode_ref = d.episode_ref AND a.atc_ref LIKE 'J01%') "
               f"AND d.patient_ref NOT IN (SELECT patient_ref FROM {s}exitus)")
        preds, _, alts = P.extract(sqlglot.parse_one(sql, read="trino"), self.columns, self.ctypes, dt.datetime.now())
        before = {r["patient_ref"] for r in self.table("demographics")}
        grow.grow(self.client, self.columns, self.ctypes, preds, alts, 6, 41, self.wh)
        mine = {r["patient_ref"] for r in self.table("demographics")} - before  # the warehouse is shared with the other tests
        new = {r["patient_ref"] for r in self.table("diagnostics") if r["patient_ref"] in mine and r["code"].startswith("J18")
               and r["diag_date"] >= dt.datetime(2025, 2, 1)}
        self.assertGreaterEqual(len(new), 4)
        adm = [a for a in self.table("administrations") if a["patient_ref"] in new]
        self.assertTrue(adm)  # they still receive other treatments
        self.assertFalse([a for a in adm if (a["atc_ref"] or "").startswith("J01")])  # but no antibiotic
        self.assertFalse({x["patient_ref"] for x in self.table("exitus")} & new)  # alive

    def test_or_branches_alternate(self):
        alt = ((P.Pred("episodes", "episode_type_ref", "eq", "HAH"),), (P.Pred("episodes", "episode_type_ref", "eq", "HOSP_IQ"),))
        p = (P.Pred("episodes", "start_date", "ge", dt.datetime(2024, 1, 1)), P.Pred("episodes", "start_date", "lt", dt.datetime(2024, 12, 31)))
        grow.grow(self.client, self.columns, self.ctypes, p, [alt], 6, 5, self.wh)
        kinds = {r["episode_type_ref"] for r in self.table("episodes") if r["start_date"] >= dt.datetime(2024, 1, 1) and r["start_date"] < dt.datetime(2025, 1, 1)
                 and r["patient_ref"] >= grow.ID_BASE}
        self.assertTrue({"HAH", "HOSP_IQ"} <= kinds)

    def test_demographic_filters_shape_the_patient(self):
        preds = [P.Pred("demographics", "sex", "eq", 2), P.Pred("episodes", "start_date", "ge", dt.datetime(2025, 6, 1)),
                 P.Pred("episodes", "start_date", "lt", dt.datetime(2025, 7, 1))]
        before = {r["patient_ref"] for r in self.table("demographics")}  # the warehouse is shared with the other tests, whose
        grow.grow(self.client, self.columns, self.ctypes, preds, [], 3, 9, self.wh)  # follow-up visits can fall in June 2025 too
        new = {r["patient_ref"]: r for r in self.table("demographics") if r["patient_ref"] >= grow.ID_BASE and r["patient_ref"] not in before}
        eps = {r["patient_ref"] for r in self.table("episodes") if dt.datetime(2025, 6, 1) <= r["start_date"] < dt.datetime(2025, 7, 1) and r["patient_ref"] in new}
        self.assertGreaterEqual(len(eps), 3)
        self.assertTrue(all(new[p]["sex"] == 2 for p in eps))


if __name__ == "__main__":
    unittest.main()
