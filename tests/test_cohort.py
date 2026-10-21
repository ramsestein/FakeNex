import datetime as dt
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

import predicates as P  # noqa: E402
import cohort  # noqa: E402
import sqlglot  # noqa: E402

COLS = {
    "episodes": ["patient_ref", "episode_ref", "episode_type_ref", "start_date", "end_date", "load_date"],
    "diagnostics": ["patient_ref", "episode_ref", "diag_date", "code", "diag_descr", "class", "poa"],
    "labs": ["patient_ref", "episode_ref", "extrac_date", "care_level_ref", "lab_descr", "result_num", "units"],
    "exitus": ["patient_ref", "exitus_date"],
    "micro": ["patient_ref", "episode_ref", "method_descr", "micro_descr"],
    "clinical_reports_gestor": ["id", "creation_date", "type", "patient_ref", "episode_ref"],
}
TYPES = {"patient_ref": "integer", "episode_ref": "integer", "care_level_ref": "integer", "start_date": "timestamp(3)", "end_date": "timestamp(3)",
         "load_date": "timestamp(3)", "diag_date": "timestamp(3)", "extrac_date": "timestamp(3)", "result_num": "real", "exitus_date": "date",
         "id": "bigint"}
CT = {t: {c: TYPES.get(c, "varchar") for c in cs} for t, cs in COLS.items()}
NOW = dt.datetime(2026, 10, 21, 12, 0, 0)
D = "datascope_gestor_prod"


def extract(sql):
    return P.extract(sqlglot.parse_one(sql, read="trino"), COLS, CT, NOW)


def keys(preds):
    return sorted(p.key() for p in preds)


class ExtractTests(unittest.TestCase):
    def test_cte_join_and_wrappers(self):
        preds, tables, alts = extract(
            f"""WITH c AS (SELECT d.patient_ref, d.episode_ref FROM {D}.diagnostics d WHERE d."class" = 'P' AND regexp_like(d.code, '^I50')
                AND d.diag_date >= timestamp '2024-01-01 00:00:00')
            SELECT l.lab_descr FROM {D}.labs l JOIN c ON c.episode_ref = l.episode_ref WHERE l.lab_descr = 'Creatinina' AND l.result_num > 3""")
        self.assertEqual(tables, {"diagnostics", "labs"})
        self.assertEqual(alts, [])
        self.assertEqual(keys(preds), sorted(["diagnostics.class eq 'P'", "diagnostics.code regex '^I50'",
                                              "diagnostics.diag_date ge %r" % dt.datetime(2024, 1, 1), "labs.lab_descr eq 'Creatinina'", "labs.result_num gt 3"]))

    def test_date_year_and_relative_constants(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE year(e.start_date) = 2023 AND date(e.end_date) <= date_add('day', -30, current_date)")
        got = {(p.column, p.op): p.value for p in preds}
        self.assertEqual(got[("start_date", "ge")], dt.datetime(2023, 1, 1))
        self.assertEqual(got[("start_date", "lt")], dt.datetime(2024, 1, 1))
        self.assertEqual(got[("end_date", "lt")], dt.datetime(2026, 9, 22))  # NOW - 30 days, plus one day for date() <=

    def test_in_between_like_isnull_substr_not(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.poa IN ('Y','N') AND d.code LIKE 'I5%' AND d.diag_descr IS NOT NULL "
                              f"AND substr(d.code, 1, 3) = 'I50' AND d.diag_date BETWEEN date '2024-01-01' AND date '2024-12-31' AND d.poa NOT IN ('U')")
        ops = {(p.column, p.op) for p in preds}
        self.assertTrue({("poa", "in"), ("code", "like"), ("diag_descr", "notnull"), ("diag_date", "ge"), ("diag_date", "le"), ("poa", "nin")} <= ops)
        self.assertIn(("code", "like"), ops)

    def test_unqualified_column_and_table_without_prefix(self):
        preds, tables, _ = extract("SELECT * FROM episodes WHERE episode_type_ref = 'EM'")
        self.assertEqual(tables, {"episodes"})
        self.assertEqual(keys(preds), ["episodes.episode_type_ref eq 'EM'"])

    def test_or_becomes_alternatives_and_unsupported_is_ignored(self):
        preds, _, alts = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.poa = 'Y' AND (d.code = 'A' OR d.code LIKE 'J%' OR length(d.code) > 3)")
        self.assertEqual(keys(preds), ["diagnostics.poa eq 'Y'"])
        self.assertEqual(len(alts), 1)
        self.assertEqual(len(alts[0]), 2)  # the length() branch has nothing extractable
        p, _, a = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE length(d.code) > 3 OR d.code = d.poa")
        self.assertEqual((p, a), ([], []))

    def test_column_to_column_and_other_scopes(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e JOIN {D}.exitus x ON x.patient_ref = e.patient_ref "
                              f"WHERE e.patient_ref IN (SELECT patient_ref FROM {D}.exitus WHERE exitus_date > date '2025-01-01')")
        self.assertEqual(keys(preds), ["exitus.exitus_date gt %r" % dt.datetime(2025, 1, 1)])


class SolveTests(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(5)

    def test_numeric_and_temporal_ranges(self):
        ok, v = P.solve([P.Pred("t", "c", "gt", 3)], "real", 1.0, self.rng)
        self.assertTrue(ok and 3 < v < 4)
        ok, v = P.solve([P.Pred("t", "c", "ge", dt.datetime(2030, 1, 1)), P.Pred("t", "c", "lt", dt.datetime(2030, 2, 1))], "timestamp(3)", dt.datetime(2020, 1, 1), self.rng)
        self.assertTrue(ok and dt.datetime(2030, 1, 1) <= v < dt.datetime(2030, 2, 1))

    def test_strings_regex_like_in_and_conflict(self):
        for pred, tpl in ((P.Pred("d", "code", "regex", "^I50"), "J18.9"), (P.Pred("d", "code", "like", "I5%"), "J18.9"), (P.Pred("d", "code", "in", ("A", "B")), "x")):
            ok, v = P.solve([pred], "varchar", tpl, self.rng)
            self.assertTrue(ok and P.satisfies(pred, v, "varchar"), pred)
        self.assertEqual(P.solve([P.Pred("d", "code", "eq", "A"), P.Pred("d", "code", "eq", "B")], "varchar", "x", self.rng), (False, None))

    def test_like_prefix_keeps_the_template_tail_for_date_strings(self):
        ok, v = P.solve([P.Pred("t", "creation_date", "like", "2024-03%")], "varchar", "2018-05-12", self.rng)
        self.assertEqual((ok, v), (True, "2024-03-12"))

    def test_regex_examples(self):
        rng = random.Random(1)
        for pat in ("^I50", "neumon|insuficiencia", r"^(I21|I50)\d{2}[.]\d", "^[A-Z][0-9]{2}$", "x*y+", "dolor tor[aà]cic"):
            ex = P.regex_example(pat, rng)
            self.assertIsNotNone(ex, pat)


class SqlTests(unittest.TestCase):
    def test_literals_are_typed(self):
        self.assertEqual(cohort.lit(None, "integer"), "CAST(NULL AS integer)")
        self.assertEqual(cohort.lit("it's", "varchar"), "CAST('it''s' AS varchar)")
        self.assertEqual(cohort.lit("2024-03-01 10:00:00.000", "timestamp(3)"), "CAST(TIMESTAMP '2024-03-01 10:00:00.000' AS timestamp(3))")
        self.assertEqual(cohort.lit("2024-03-01", "date"), "DATE '2024-03-01'")
        t = 'array(row("section_id" varchar, "section_index" integer, "section_text" varchar))'
        self.assertEqual(cohort.lit([["A", 1, "x'y"]], t), "CAST(ARRAY[ROW('A', 1, 'x''y')] AS %s)" % t)
        self.assertEqual(cohort.lit(["01.02.1950", "1", "ESP"], 'row("birth_date" varchar, "sex" varchar, "nation" varchar)'),
                         "CAST(ROW('01.02.1950', '1', 'ESP') AS row(\"birth_date\" varchar, \"sex\" varchar, \"nation\" varchar))")

    def test_inject_alias_forms_and_safe_spots(self):
        sub = {"labs": "(SUB)"}
        self.assertEqual(cohort.inject(f"SELECT 1 FROM {D}.labs l WHERE l.x = 1", sub), "SELECT 1 FROM (SUB) l WHERE l.x = 1")
        self.assertEqual(cohort.inject(f"SELECT 1 FROM {D}.labs AS l", sub), "SELECT 1 FROM (SUB) AS l")
        self.assertEqual(cohort.inject(f"SELECT 1 FROM {D}.labs WHERE labs.x = 1", sub), "SELECT 1 FROM (SUB) AS labs WHERE labs.x = 1")
        self.assertEqual(cohort.inject("SELECT 1 FROM awsdatacatalog.datascope_gestor_prod.labs JOIN x ON 1=1", sub),
                         "SELECT 1 FROM (SUB) AS labs JOIN x ON 1=1")
        self.assertEqual(cohort.inject("SELECT 1 FROM labs", sub), "SELECT 1 FROM (SUB) AS labs")
        self.assertEqual(cohort.inject("SELECT 1 FROM (SELECT 2 FROM labs)", sub), "SELECT 1 FROM (SELECT 2 FROM (SUB) AS labs)")
        # untouched: a CTE with the same name, a string, a comment, a 3-part column reference, other tables
        self.assertEqual(cohort.inject("WITH labs AS (SELECT 1) SELECT * FROM labs", sub, {"labs"}), "WITH labs AS (SELECT 1) SELECT * FROM labs")
        for same in ("SELECT 'FROM labs'", "SELECT 1 -- FROM labs\n", f"SELECT {D}.labs.x FROM t", f"SELECT 1 FROM {D}.episodes"):
            self.assertEqual(cohort.inject(same, sub), same)

    def test_probe_keeps_from_where_and_drops_the_rest(self):
        tree = sqlglot.parse_one(f"WITH c AS (SELECT patient_ref FROM {D}.exitus WHERE exitus_date > date '2025-01-01') "
                                 f"SELECT e.episode_type_ref, count(*) FROM {D}.episodes e JOIN c ON c.patient_ref = e.patient_ref "
                                 f"WHERE e.episode_type_ref = 'EM' GROUP BY 1 ORDER BY 2 DESC LIMIT 5", read="trino")
        probe = cohort.build_probe(tree, COLS)
        self.assertTrue(probe.startswith("SELECT count(DISTINCT fnx_p) FROM (WITH c AS"))
        self.assertIn("e.patient_ref AS fnx_p", probe)
        for gone in ("GROUP BY", "ORDER BY", "LIMIT"):
            self.assertNotIn(gone, probe)
        self.assertIsNone(cohort.build_probe(sqlglot.parse_one("SELECT 1", read="trino"), COLS))

    def test_encoding_trap_guard(self):
        self.assertTrue(cohort.hits_encoding_trap([P.Pred("micro", "method_descr", "like", "%Eritròcits%")]))
        self.assertFalse(cohort.hits_encoding_trap([P.Pred("micro", "method_descr", "like", "%Eritr%cits%")]))
        self.assertFalse(cohort.hits_encoding_trap([P.Pred("episodes", "episode_type_ref", "eq", "ñ")]))


class FakeClient:
    def query(self, sql):
        raise AssertionError("no query expected: " + sql[:80])


class BuilderOfflineTests(unittest.TestCase):
    """Patching and re-keying on hand-made cloned cases (no Trino)."""

    def make(self, preds, alts=()):
        return cohort.Builder(FakeClient(), COLS, CT, ["episodes", "labs"], preds, list(alts), random.Random(3), NOW)

    def cases(self, n=4):
        out = []
        for i in range(n):
            c = cohort.Case(i, 1_000_000_000 + i, 1_100_000_000 + i, 7, 70, dt.datetime(2019, 5, 1, 8), dt.datetime(2019, 5, 6, 8))
            c.data = {"episodes": [{"patient_ref": 70, "episode_ref": 7, "episode_type_ref": "EM", "start_date": "2019-05-01 08:00:00.000",
                                    "end_date": "2019-05-06 08:00:00.000", "load_date": "2019-05-07 00:00:00.000"}],
                      "labs": [{"patient_ref": 70, "episode_ref": 7, "extrac_date": "2019-05-01 09:00:00.000", "care_level_ref": 500,
                                "lab_descr": "Sodio", "result_num": 140.0, "units": "mmol/L"} for _ in range(5)]}
            out.append(c)
        return out

    def test_rekey_patch_and_timeline_shift(self):
        preds = [P.Pred("episodes", "episode_type_ref", "eq", "HOSP"), P.Pred("episodes", "start_date", "ge", dt.datetime(2031, 1, 1)),
                 P.Pred("episodes", "start_date", "lt", dt.datetime(2031, 2, 1)), P.Pred("labs", "lab_descr", "eq", "Creatinina"),
                 P.Pred("labs", "result_num", "gt", 3), P.Pred("labs", "episode_ref", "eq", 7)]
        b = self.make(preds)
        b._seeds = lambda t, cols: []  # no real rows to copy: values are forced directly
        cs = self.cases()
        b._rekey(cs)
        b._patch(cs)
        for c in cs:
            ep, labs = c.data["episodes"][0], c.data["labs"]
            self.assertEqual(ep["patient_ref"], c.pid)
            self.assertEqual(ep["episode_ref"], c.eid)
            self.assertEqual(ep["episode_type_ref"], "HOSP")
            self.assertTrue("2031-01-01" <= ep["start_date"] < "2031-02-01", ep["start_date"])
            self.assertTrue(all(r["patient_ref"] == c.pid and r["episode_ref"] == c.eid for r in labs))  # joins by key hold
            self.assertTrue(all(r["care_level_ref"] == 500 + 100_000_000 * (c.index + 1) for r in labs))
            hits = [r for r in labs if r["lab_descr"] == "Creatinina" and r["result_num"] > 3]
            self.assertEqual(len(hits), cohort.PATCH_ROWS)
            self.assertTrue(all(r["extrac_date"].startswith("2031-") for r in labs))  # the whole timeline moved with the episode
            self.assertEqual(sum(1 for r in labs if r["lab_descr"] == "Sodio"), len(labs) - cohort.PATCH_ROWS)  # other rows untouched

    def test_seed_rows_provide_coherent_payload(self):
        preds = [P.Pred("labs", "lab_descr", "eq", "Creatinina"), P.Pred("labs", "result_num", "gt", 3)]
        b = self.make(preds)
        seed = {"patient_ref": 1, "episode_ref": 2, "extrac_date": "2020-01-01 00:00:00.000", "care_level_ref": 9, "lab_descr": "Creatinina",
                "result_num": 0.9, "units": "mg/dL"}
        b._seed_cache = {("labs", tuple(sorted(p.key() for p in preds))): [seed]}
        cs = self.cases(1)
        b._rekey(cs)
        b._patch(cs)
        r = cs[0].data["labs"][0]
        self.assertEqual((r["lab_descr"], r["units"]), ("Creatinina", "mg/dL"))
        self.assertGreater(r["result_num"], 3)
        self.assertEqual(r["care_level_ref"], 500 + 100_000_000)  # keys and dates stay the case's own, not the seed's

    def test_or_branches_alternate_between_cases(self):
        alt = ((P.Pred("episodes", "episode_type_ref", "eq", "HOSP"),), (P.Pred("episodes", "episode_type_ref", "eq", "HAH"),))
        b = self.make([], [alt])
        b._seed_cache = {("episodes", ("episodes.episode_type_ref eq 'HOSP'",)): [], ("episodes", ("episodes.episode_type_ref eq 'HAH'",)): []}
        cs = self.cases(4)
        b._rekey(cs)
        b._patch(cs)
        self.assertEqual([c.data["episodes"][0]["episode_type_ref"] for c in cs], ["HOSP", "HAH", "HOSP", "HAH"])

    def test_deterministic_salt(self):
        self.assertEqual(self.make([]).salt, self.make([]).salt)
        self.assertIn(self.make([]).salt, self.make([])._hk("episode_ref"))


class AugmenterTests(unittest.TestCase):
    def aug(self, probe=None, raises=None):
        a = cohort.Augmenter(("x", 1), log=lambda m: None, now=NOW)
        a._schema = (COLS, CT)

        class C:
            def __init__(self, *args, **kw):
                pass

            def query(self, sql):
                if raises:
                    raise raises
                return [], [[probe]]

        self._orig = cohort.TrinoClient
        cohort.TrinoClient = C
        self.addCleanup(lambda: setattr(cohort, "TrinoClient", self._orig))
        return a

    def test_passthrough_cases(self):
        a = self.aug(probe=99)
        for sql, why in ((f"SELECT count(*) FROM {D}.episodes", "no filters"), ("SHOW TABLES", "not a SELECT"), ("DROP TABLE x", "not a SELECT"),
                         (f"SELECT 1 FROM {D}.episodes WHERE patient_ref = 5 AND episode_type_ref = 'EM'", "filter by patient/episode id"),
                         (f"SELECT 1 FROM {D}.micro WHERE method_descr LIKE '%Eritròcits%'", "accent filter"),
                         (f"SELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'EM'", "cohort 99")):
            r = a.augment(sql)
            self.assertEqual((r.sql, r.generated), (sql, 0), sql)
            self.assertIn(why, r.note)

    def test_internal_failure_never_breaks_the_query(self):
        a = self.aug(raises=RuntimeError("boom"))
        sql = f"SELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'EM'"
        r = a.augment(sql)
        self.assertEqual((r.sql, r.generated, r.note), (sql, 0, "error"))

    def test_disabled(self):
        a = cohort.Augmenter(("x", 1), enabled=False, log=lambda m: None)
        self.assertEqual(a.augment(f"SELECT 1 FROM {D}.episodes WHERE x = 1").generated, 0)


if __name__ == "__main__":
    unittest.main()
