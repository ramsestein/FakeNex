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
    "labs": ["patient_ref", "episode_ref", "extrac_date", "care_level_ref", "lab_sap_ref", "lab_descr", "result_num", "units"],
    "exitus": ["patient_ref", "exitus_date"],
    "micro": ["patient_ref", "episode_ref", "method_descr", "micro_descr"],
    "clinical_reports_gestor": ["id", "creation_date", "type", "patient_ref", "episode_ref"],
    "demographics": ["patient_ref", "birth_date", "sex"],
    "care_levels": ["patient_ref", "episode_ref", "care_level_ref", "start_date", "end_date", "care_level_type_ref"],
}
TYPES = {"patient_ref": "integer", "episode_ref": "integer", "care_level_ref": "integer", "start_date": "timestamp(3)", "end_date": "timestamp(3)",
         "load_date": "timestamp(3)", "diag_date": "timestamp(3)", "extrac_date": "timestamp(3)", "result_num": "real", "exitus_date": "date",
         "birth_date": "date", "id": "bigint"}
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


class PlausibilityTests(unittest.TestCase):
    def test_age_filters_become_birth_date_bounds(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 100")
        self.assertEqual([(p.column, p.op, p.value.year) for p in preds], [("birth_date", "le", NOW.year - 101)])
        # a difference of calendar years: born from Jan 1 of NOW.year - 80 to Dec 31 of NOW.year - 65 (exact, not an age in years)
        preds, _, _ = extract(f"SELECT 1 FROM {D}.demographics p WHERE year(current_date) - year(p.birth_date) BETWEEN 65 AND 80")
        self.assertEqual(sorted((p.op, p.value) for p in preds), [("ge", dt.datetime(NOW.year - 80, 1, 1)), ("lt", dt.datetime(NOW.year - 64, 1, 1))])

    def test_absurd_values_are_rejected(self):
        for sql in (f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 30000",
                    f"SELECT 1 FROM {D}.demographics p WHERE year(current_date) - year(p.birth_date) >= 130",
                    f"SELECT 1 FROM {D}.demographics p WHERE p.birth_date < date '1700-01-01'",
                    f"SELECT 1 FROM {D}.demographics p WHERE p.birth_date > current_date + interval '5' year",
                    f"SELECT 1 FROM {D}.diagnostics WHERE diag_date >= timestamp '9999-01-01 00:00:00'",
                    f"SELECT 1 FROM {D}.diagnostics WHERE year(diag_date) = 30000",
                    f"SELECT 1 FROM {D}.diagnostics WHERE diag_date >= date_add('year', 99999999, current_date)",
                    f"SELECT 1 FROM {D}.labs WHERE result_num > 1000000000000",
                    f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 200 OR year(current_date) - year(p.birth_date) > 150"):
            with self.assertRaises(P.Implausible, msg=sql):
                extract(sql)

    def test_patients_from_the_future_are_rejected(self):
        for sql in (f"SELECT 1 FROM {D}.diagnostics WHERE diag_date >= timestamp '2041-01-01 00:00:00'",
                    f"SELECT 1 FROM {D}.episodes WHERE start_date > current_date + interval '1' day",
                    f"SELECT 1 FROM {D}.episodes WHERE year(start_date) = 2030",
                    f"SELECT 1 FROM {D}.episodes WHERE date(start_date) = date '2027-01-01'"):
            with self.assertRaises(P.Implausible, msg=sql):
                extract(sql)
        # upper bounds in the future are fine (past dates satisfy them), and so is today
        for sql in (f"SELECT 1 FROM {D}.episodes WHERE start_date <= timestamp '2041-01-01 00:00:00' AND episode_type_ref = 'HOSP'",
                    f"SELECT 1 FROM {D}.episodes WHERE start_date >= timestamp '2026-09-30 23:59:59'"):
            self.assertTrue(extract(sql)[0], sql)

    def test_age_at_the_event_is_understood(self):
        dem = f"{D}.diagnostics d JOIN {D}.demographics p ON p.patient_ref = d.patient_ref"
        with self.assertRaises(P.Implausible):
            extract(f"SELECT 1 FROM {dem} WHERE regexp_like(d.code, '^O8[0-4]') AND date_diff('year', p.birth_date, d.diag_date) > 80")
        preds, _, _ = extract(f"SELECT 1 FROM {dem} WHERE d.code LIKE 'G30%' AND date_diff('year', p.birth_date, d.diag_date) >= 90")
        b = next(p for p in preds if p.column == "birth_date")
        self.assertEqual((b.op, b.value.year), ("le", NOW.year - 90 - P.DATA_YEARS))
        # born in NOW.year - 17 or later: the year difference is below 18 at every diagnosis up to today
        preds, _, _ = extract(f"SELECT 1 FROM {dem} WHERE year(d.diag_date) - year(p.birth_date) < 18")
        self.assertEqual([(p.column, p.op, p.value) for p in preds], [("birth_date", "ge", dt.datetime(NOW.year - 17, 1, 1))])

    def test_clinically_impossible_combinations_are_rejected(self):
        dem = f"{D}.diagnostics d JOIN {D}.demographics p ON p.patient_ref = d.patient_ref"
        for sql in (f"SELECT 1 FROM {dem} WHERE p.sex = 1 AND regexp_like(d.code, '^O8[0-4]')",
                    f"SELECT 1 FROM {dem} WHERE p.sex = 2 AND d.code LIKE 'C61%'",
                    f"SELECT 1 FROM {dem} WHERE date_diff('year', p.birth_date, current_date) < 5 AND d.code LIKE 'G30%'",
                    f"SELECT 1 FROM {dem} WHERE date_diff('year', p.birth_date, current_date) > 80 AND regexp_like(d.code, '^O8[0-4]')",
                    f"SELECT 1 FROM {dem} WHERE date_diff('year', p.birth_date, current_date) > 40 AND d.code LIKE 'Z38%'",
                    f"SELECT 1 FROM {D}.labs WHERE lab_sap_ref = 'LAB2467' AND result_num < 0",
                    f"SELECT 1 FROM {D}.labs WHERE lab_descr = 'Potasio, sangre' AND result_num > 50",
                    f"SELECT 1 FROM {D}.labs WHERE result_num < -1",
                    f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('day', c.start_date, c.end_date) < 0",
                    f"SELECT 1 FROM {dem} WHERE p.sex = 1 AND (regexp_like(d.code, '^O8') OR d.code LIKE 'C56%')"):
            with self.assertRaises(P.Implausible, msg=sql):
                extract(sql)

    def test_rare_but_possible_extremes_pass(self):
        dem = f"{D}.diagnostics d JOIN {D}.demographics p ON p.patient_ref = d.patient_ref"
        for sql in (f"SELECT 1 FROM {dem} WHERE p.sex = 2 AND regexp_like(d.code, '^O8[0-4]')",
                    f"SELECT 1 FROM {dem} WHERE p.sex = 1 AND d.code LIKE 'C50%'",  # male breast cancer exists
                    f"SELECT 1 FROM {dem} WHERE date_diff('year', p.birth_date, current_date) > 85 AND d.code LIKE 'G30%'",
                    f"SELECT 1 FROM {dem} WHERE date_diff('year', p.birth_date, current_date) < 3 AND d.code LIKE 'P07%'",
                    f"SELECT 1 FROM {dem} WHERE date_diff('year', p.birth_date, current_date) > 40 AND d.code LIKE 'P07%'",  # chapter P: for life
                    f"SELECT 1 FROM {D}.labs WHERE lab_sap_ref = 'LABRPAK' AND result_num > 9",
                    f"SELECT 1 FROM {D}.labs WHERE lower(lab_descr) LIKE '%sodio%' AND result_num < 110",
                    f"SELECT 1 FROM {D}.labs WHERE lower(lab_descr) LIKE '%potasio%' AND result_num > 50",  # a pattern also matches urine potassium: no limits
                    f"SELECT 1 FROM {D}.labs WHERE lab_descr = 'Troponina I' AND result_num > 50000",  # a parameter without limits: not checked
                    f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('day', c.start_date, c.end_date) <= 0"):
            self.assertTrue(extract(sql)[0], sql)
        preds, _, alts = extract(f"SELECT 1 FROM {dem} WHERE p.sex = 1 AND (regexp_like(d.code, '^O8') OR d.code LIKE 'J18%')")
        self.assertEqual(len(alts), 1)
        self.assertEqual([p.value for br in alts[0] for p in br], ["J18%"])

    def test_text_content_filters_are_not_generated(self):
        a = cohort.Augmenter(("x", 1), log=lambda m: None, now=NOW)
        a._schema = (COLS, CT)
        sql = (f"SELECT count(*) FROM {D}.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec) "
               f"WHERE cr.type = 'IA_ALTA' AND regexp_like(lower(sec.section_text), 'endocarditis')")
        r = a.augment(sql)
        self.assertEqual((r.sql, r.generated), (sql, 0))
        self.assertIn("text", r.note)
        only_select = sqlglot.parse_one(f"SELECT substr(sec.section_text, 1, 10) FROM {D}.clinical_reports_gestor cr "
                                        f"CROSS JOIN UNNEST(cr.sections) AS u(sec) WHERE cr.type = 'X'", read="trino")
        self.assertFalse(cohort.has_text_filter(only_select))

    def test_having_is_not_generated(self):
        a = cohort.Augmenter(("x", 1), log=lambda m: None, now=NOW)
        a._schema = (COLS, CT)
        sql = f"SELECT count(*) FROM (SELECT patient_ref FROM {D}.episodes WHERE episode_type_ref = 'HOSP' GROUP BY 1 HAVING count(*) > 40)"
        r = a.augment(sql)
        self.assertEqual((r.sql, r.generated), (sql, 0))
        self.assertIn("HAVING", r.note)

    def test_plausible_values_pass_and_one_impossible_branch_is_dropped(self):
        for sql in (f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) >= 110",
                    f"SELECT 1 FROM {D}.diagnostics WHERE diag_date >= timestamp '2026-01-01 00:00:00'",
                    f"SELECT 1 FROM {D}.labs WHERE result_num > 5000"):
            self.assertTrue(extract(sql)[0], sql)
        preds, _, alts = extract(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 30000 OR p.sex = 2")
        self.assertEqual(len(alts), 1)
        self.assertEqual(len(alts[0]), 1)

    def test_augmenter_does_not_generate_for_impossible_filters(self):
        a = cohort.Augmenter(("x", 1), log=lambda m: None, now=NOW)
        a._schema = (COLS, CT)
        sql = f"SELECT count(*) FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 30000"
        r = a.augment(sql)
        self.assertEqual((r.sql, r.generated), (sql, 0))
        self.assertTrue(r.note.startswith("implausible"), r.note)


class NegationTests(unittest.TestCase):
    def test_not_exists_and_not_in_become_forbidden_groups(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT EXISTS "
                              f"(SELECT 1 FROM {D}.labs l WHERE l.episode_ref = d.episode_ref AND l.lab_descr = 'Creatinina' AND l.result_num > 3)")
        pos = [p for p in preds if not p.neg]
        neg = [p for p in preds if p.neg]
        self.assertEqual([(p.table, p.column) for p in pos], [("diagnostics", "code")])
        self.assertEqual(sorted((p.table, p.column, p.op) for p in neg), [("labs", "lab_descr", "eq"), ("labs", "result_num", "gt")])
        self.assertEqual(len({p.neg for p in neg}), 1)
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND e.patient_ref NOT IN "
                              f"(SELECT patient_ref FROM {D}.exitus)")
        self.assertEqual([(p.table, p.op, bool(p.neg)) for p in preds if p.neg], [("exitus", "any", True)])

    def test_anti_join_moves_the_on_filters_to_the_forbidden_group(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d LEFT JOIN {D}.labs l ON l.episode_ref = d.episode_ref AND l.lab_descr = 'Creatinina' "
                              f"WHERE d.code LIKE 'N17%' AND l.episode_ref IS NULL")
        self.assertEqual([(p.table, p.column) for p in preds if not p.neg], [("diagnostics", "code")])
        self.assertEqual([(p.table, p.column, p.op) for p in preds if p.neg], [("labs", "lab_descr", "eq")])

    def test_not_like_and_not_regexp_are_understood(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code NOT LIKE 'J%' AND NOT regexp_like(d.code, '^N')")
        self.assertEqual(sorted(p.op for p in preds), ["nlike", "nregex"])
        like = next(p for p in preds if p.op == "nlike")
        self.assertTrue(P.satisfies(like, "A41", "varchar"))
        self.assertFalse(P.satisfies(like, "J18", "varchar"))
        rx = next(p for p in preds if p.op == "nregex")
        self.assertFalse(P.satisfies(rx, "N10", "varchar"))
        self.assertTrue(P.satisfies(rx, "J18", "varchar"))

    def test_negated_filters_are_not_plausibility_checked_and_do_not_skip(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT EXISTS "
                              f"(SELECT 1 FROM {D}.labs l WHERE l.episode_ref = d.episode_ref AND l.lab_sap_ref = 'LAB2467' AND l.result_num < 0)")
        self.assertTrue(any(p.neg for p in preds))  # forbidding an impossible value is trivially satisfied: no Implausible

    def test_contradictory_filters_are_not_generated(self):
        for sql in (f"SELECT 1 FROM {D}.diagnostics WHERE code = 'R50.9' AND code NOT LIKE 'R%'",
                    f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'J15.1' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics h WHERE h.patient_ref = d.patient_ref AND h.code = 'J15.1')",
                    f"SELECT 1 FROM {D}.episodes WHERE start_date >= timestamp '2026-05-01 00:00:00' AND start_date < timestamp '2026-04-01 00:00:00'",
                    f"SELECT 1 FROM {D}.labs WHERE result_num > 10 AND result_num < 5",
                    f"SELECT 1 FROM {D}.episodes WHERE episode_type_ref = 'HOSP' AND episode_type_ref IN ('EM', 'AM')"):
            with self.assertRaises(P.Implausible, msg=sql):
                extract(sql)
        for sql in (f"SELECT 1 FROM {D}.diagnostics WHERE code = 'R50.9' AND diag_descr NOT LIKE '%aguda%'",
                    f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'J15.1' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics h WHERE h.patient_ref = d.patient_ref AND h.code = 'I10')",
                    f"SELECT 1 FROM {D}.episodes WHERE start_date >= timestamp '2026-04-01 00:00:00' AND start_date < timestamp '2026-05-01 00:00:00'"):
            self.assertTrue(extract(sql)[0], sql)

    def test_negated_scope_does_not_make_the_query_look_like_an_identity_filter(self):
        a = cohort.Augmenter(("x", 1), log=lambda m: None, now=NOW)
        a._schema = (COLS, CT)
        sql = f"SELECT count(*) FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND e.patient_ref NOT IN (SELECT patient_ref FROM {D}.exitus)"
        self.assertNotIn("filter by patient", a.augment(sql).note)


class SelfJoinSpanAndSetTests(unittest.TestCase):
    def test_self_join_gives_two_instances(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics a JOIN {D}.diagnostics b ON a.patient_ref = b.patient_ref "
                              f"WHERE regexp_like(a.code, '^N1') AND regexp_like(b.code, '^J1')")
        self.assertEqual(len(preds), 2)
        self.assertEqual(len({p.alias for p in preds}), 2)

    def test_subquery_over_the_same_table_is_another_instance(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'A' AND d.patient_ref IN (SELECT patient_ref FROM {D}.diagnostics WHERE code = 'B')")
        self.assertEqual(len({p.alias for p in preds if p.column == "code"}), 2)

    def test_date_diff_over_two_columns_is_a_span(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.care_levels c WHERE c.care_level_type_ref = 'ICU' AND date_diff('day', c.start_date, c.end_date) > 30")
        span = next(p for p in preds if p.op == "span")
        self.assertEqual((span.table, span.column, span.value), ("care_levels", "end_date", ("start_date", "day", "gt", 30)))
        with self.assertRaises(P.Implausible):
            extract(f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('day', c.start_date, c.end_date) > 99999")

    def test_probe_for_unaliased_subquery(self):
        q = (f"SELECT count(*) FROM (SELECT patient_ref FROM {D}.diagnostics WHERE code = 'A' INTERSECT "
             f"SELECT patient_ref FROM {D}.diagnostics WHERE code = 'B')")
        probe = cohort.build_probe(sqlglot.parse_one(q, read="trino"), COLS)
        self.assertNotIn('""', probe)
        self.assertIn("SELECT patient_ref AS fnx_p FROM (SELECT patient_ref", probe)

    def test_probe_for_intersect_and_union(self):
        q = f"SELECT patient_ref FROM {D}.diagnostics WHERE code = 'A' INTERSECT SELECT patient_ref FROM {D}.diagnostics WHERE code = 'B'"
        probe = cohort.build_probe(sqlglot.parse_one(q, read="trino"), COLS)
        self.assertIn("INTERSECT", probe)
        self.assertEqual(probe.count("fnx_p"), 4)
        self.assertIn(" UNION ", cohort.build_probe(sqlglot.parse_one(q.replace("INTERSECT", "UNION"), read="trino"), COLS))
        self.assertIsNone(cohort.build_probe(sqlglot.parse_one(q.replace("INTERSECT", "EXCEPT"), read="trino"), COLS))
        preds, _, _ = extract(q)
        self.assertEqual(len({p.alias for p in preds}), 2)


class CaseInsensitiveTests(unittest.TestCase):
    def test_lower_makes_string_filters_ignore_case(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics WHERE lower(diag_descr) LIKE '%dengue%' AND code = 'A90'")
        like = next(p for p in preds if p.op == "like")
        eq = next(p for p in preds if p.op == "eq")
        self.assertTrue(like.ci)
        self.assertFalse(eq.ci)
        self.assertTrue(P.satisfies(like, "DENGUE CLASICO", "varchar"))
        self.assertFalse(P.satisfies(eq, "a90", "varchar"))
        self.assertIn("lower(", cohort.grow.pred_sql(like))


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

    def test_negated_filters_that_never_reach_the_threshold_grow_once(self):
        # C3: the canonical form of a query with negations is the same on every request, so the "already tried" memo matches and
        # the same SQL does not add NEW_CASES patients again on every run
        a = self.aug(probe=0)
        seeds = []
        orig = cohort.grow.grow
        cohort.grow.grow = lambda *args, **kw: seeds.append(args[6]) or {"patients": 10, "rows": {}}
        self.addCleanup(lambda: setattr(cohort.grow, "grow", orig))
        sql = (f"SELECT count(*) FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT EXISTS (SELECT 1 FROM {D}.exitus x "
               f"WHERE x.patient_ref = d.patient_ref) AND d.patient_ref NOT IN (SELECT patient_ref FROM {D}.labs WHERE lab_sap_ref = 'LAB2467')")
        self.assertEqual(a.augment(sql).note, "generated")
        self.assertIn("already tried", a.augment(sql).note)
        self.assertEqual(len(seeds), 1)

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
