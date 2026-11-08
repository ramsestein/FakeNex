"""Regression tests for runtime/predicates.py (review of November 2026, docs/REVISION_2026-11.md).

Every test names the finding it covers (C1, C2, ... or the "Bajas" bullet). The schema is the real one, read from the context file,
so the column types are those of the warehouse (creation_date is varchar, sex is integer, result_num is double...).
"""
import dataclasses
import datetime as dt
import inspect
import random
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "runtime"))

import sqlglot  # noqa: E402

import predicates as P  # noqa: E402
from datanex_fake.schema import parse_schema  # noqa: E402

_SCHEMA = parse_schema(ROOT / "context_2026-09-09.txt")
COLS = {t: [c for c, _, _ in cs] for t, cs in _SCHEMA.items()}
CT = {t: {c: ty.lower() for c, ty, _ in cs} for t, cs in _SCHEMA.items()}
NOW = dt.datetime(2026, 11, 4, 12, 0, 0)
D = "datascope_gestor_prod"
DEM = f"{D}.diagnostics d JOIN {D}.demographics p ON p.patient_ref = d.patient_ref"


def extract(sql, now=NOW):
    return P.extract(sqlglot.parse_one(sql, read="trino"), COLS, CT, now)


def pos(preds):
    return [p for p in preds if not p.neg]


def neg(preds):
    return [p for p in preds if p.neg]


def groups(preds):
    """{group id: sorted [(table, column, op, value)]} of the negated Preds."""
    out = {}
    for p in neg(preds):
        out.setdefault(p.neg, []).append((p.table, p.column, p.op, p.value))
    return {k: sorted(v, key=repr) for k, v in out.items()}


def canon(sql):
    preds, tables, alts = extract(sql)
    return (sorted(p.key() for p in preds), sorted(tables), sorted(sorted(p.key() for p in br) for alt in alts for br in alt))


class NegationScopeTests(unittest.TestCase):
    """C1, C2, C3, C13, C14: which scopes are negated, and stable group ids."""

    def test_c1_parenthesised_not_exists_and_not_in_stay_negated(self):
        for sql in (f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT (EXISTS (SELECT 1 FROM {D}.exitus x "
                    f"WHERE x.patient_ref = e.patient_ref AND x.exitus_date >= DATE '2025-01-01'))",
                    f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT (e.patient_ref IN (SELECT patient_ref FROM {D}.exitus "
                    f"WHERE exitus_date >= DATE '2025-01-01'))",
                    f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT ((EXISTS (SELECT 1 FROM {D}.exitus x "
                    f"WHERE x.patient_ref = e.patient_ref AND x.exitus_date >= DATE '2025-01-01')))"):
            preds, _, _ = extract(sql)
            self.assertEqual([(p.table, p.column) for p in pos(preds)], [("episodes", "episode_type_ref")], sql)
            self.assertEqual([(p.table, p.column, p.op) for p in neg(preds)], [("exitus", "exitus_date", "ge")], sql)

    def test_c1_double_negation_is_positive(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT NOT EXISTS (SELECT 1 FROM {D}.exitus x "
                              f"WHERE x.patient_ref = d.patient_ref AND x.exitus_date >= DATE '2025-01-01')")
        self.assertEqual(neg(preds), [])
        self.assertIn(("exitus", "exitus_date", "ge"), [(p.table, p.column, p.op) for p in preds])

    def test_c2_not_in_over_a_cte_is_negated(self):
        preds, _, _ = extract(f"WITH dead AS (SELECT patient_ref FROM {D}.exitus WHERE exitus_date >= DATE '2024-01-01') "
                              f"SELECT 1 FROM {D}.demographics d WHERE d.sex = 2 AND d.patient_ref NOT IN (SELECT patient_ref FROM dead)")
        self.assertEqual([(p.table, p.column) for p in pos(preds)], [("demographics", "sex")])
        self.assertEqual([(p.table, p.column, p.op) for p in neg(preds)], [("exitus", "exitus_date", "ge")])

    def test_c2_anti_join_on_a_cte_or_a_derived_table_is_negated(self):
        for sql in (f"WITH dm AS (SELECT DISTINCT patient_ref FROM {D}.diagnostics WHERE code LIKE 'E11%') SELECT 1 FROM {D}.episodes e "
                    f"LEFT JOIN dm ON dm.patient_ref = e.patient_ref WHERE dm.patient_ref IS NULL AND e.episode_type_ref = 'HOSP'",
                    f"SELECT 1 FROM {D}.episodes e LEFT JOIN (SELECT patient_ref FROM {D}.diagnostics WHERE code LIKE 'E11%') dm "
                    f"ON dm.patient_ref = e.patient_ref WHERE dm.patient_ref IS NULL AND e.episode_type_ref = 'HOSP'"):
            preds, _, _ = extract(sql)
            self.assertEqual([(p.table, p.column) for p in pos(preds)], [("episodes", "episode_type_ref")], sql)
            self.assertEqual([(p.table, p.column, p.op, p.value) for p in neg(preds)], [("diagnostics", "code", "like", "E11%")], sql)

    def test_c2_not_exists_over_a_derived_table_is_negated(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT EXISTS (SELECT 1 FROM "
                              f"(SELECT patient_ref FROM {D}.labs WHERE lab_sap_ref = 'LAB2467' AND result_num > 2) l WHERE l.patient_ref = e.patient_ref)")
        self.assertEqual([(p.table, p.column) for p in pos(preds)], [("episodes", "episode_type_ref")])
        self.assertEqual(sorted((p.table, p.column) for p in neg(preds)), [("labs", "lab_sap_ref"), ("labs", "result_num")])
        self.assertEqual(len({p.neg for p in neg(preds)}), 1)

    def test_c2_not_in_a_union_forbids_each_branch(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND e.patient_ref NOT IN "
                              f"(SELECT patient_ref FROM {D}.exitus UNION SELECT patient_ref FROM {D}.diagnostics WHERE code LIKE 'C%')")
        self.assertEqual([(p.table, p.column) for p in pos(preds)], [("episodes", "episode_type_ref")])
        self.assertEqual(sorted(groups(preds).values()), [[("diagnostics", "code", "like", "C%")], [("exitus", "patient_ref", "any", None)]])

    def test_c2_in_subquery_inside_not_exists_is_part_of_the_group(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'N17%' AND NOT EXISTS (SELECT 1 FROM {D}.labs l "
                              f"WHERE l.patient_ref = d.patient_ref AND l.episode_ref IN (SELECT episode_ref FROM {D}.episodes WHERE episode_type_ref = 'EM'))")
        self.assertEqual([(p.table, p.column) for p in pos(preds)], [("diagnostics", "code")])
        self.assertEqual([(p.table, p.column, p.value) for p in neg(preds)], [("episodes", "episode_type_ref", "EM")])

    def test_c2_except_right_branch_is_negated(self):
        for sql in (f"SELECT patient_ref FROM {D}.diagnostics WHERE code LIKE 'E11%' EXCEPT SELECT patient_ref FROM {D}.diagnostics WHERE code LIKE 'E10%'",
                    f"WITH c AS (SELECT patient_ref FROM {D}.diagnostics WHERE code LIKE 'E11%' EXCEPT SELECT patient_ref FROM {D}.diagnostics "
                    f"WHERE code LIKE 'E10%') SELECT 1 FROM c JOIN {D}.demographics p ON p.patient_ref = c.patient_ref WHERE p.sex = 2"):
            preds, _, _ = extract(sql)
            self.assertIn(("diagnostics", "code", "E11%"), [(p.table, p.column, p.value) for p in pos(preds)], sql)
            self.assertEqual([(p.table, p.column, p.value) for p in neg(preds)], [("diagnostics", "code", "E10%")], sql)

    def test_c2_unreferenced_cte_is_not_read(self):
        preds, _, _ = extract(f"WITH unused AS (SELECT patient_ref FROM {D}.exitus WHERE exitus_date >= DATE '2024-01-01') "
                              f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP'")
        self.assertEqual([(p.table, p.column) for p in preds], [("episodes", "episode_type_ref")])

    def test_c3_group_ids_and_keys_are_stable_across_parses(self):
        for sql in (f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT EXISTS (SELECT 1 FROM {D}.exitus x "
                    f"WHERE x.patient_ref = d.patient_ref AND x.exitus_date < DATE '2025-01-01')",
                    f"SELECT 1 FROM {D}.diagnostics d LEFT JOIN {D}.labs l ON l.patient_ref = d.patient_ref AND l.lab_sap_ref = 'LAB2467' "
                    f"WHERE d.code LIKE 'N17%' AND l.patient_ref IS NULL AND d.patient_ref NOT IN (SELECT patient_ref FROM {D}.exitus)",
                    f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'E11%' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d2 WHERE "
                    f"d2.patient_ref = d.patient_ref AND d2.code LIKE 'E11%' AND (d2.diag_date < DATE '2020-01-01' OR d2.diag_date > DATE '2024-01-01'))"):
            first = canon(sql)
            for _ in range(3):
                self.assertEqual(canon(sql), first, sql)
            ids = {p.neg for p in extract(sql)[0] if p.neg}
            self.assertTrue(ids and all(re.fullmatch(r"[nax]\d+(\.\d+)?", i) for i in ids), ids)  # numbered ("n1", "a2.0"), not addresses

    def test_c13_select_list_subqueries_do_not_shape_the_cohort(self):
        preds, _, _ = extract(f"SELECT p.patient_ref, CASE WHEN EXISTS (SELECT 1 FROM {D}.diagnostics x WHERE x.patient_ref = p.patient_ref "
                              f"AND x.code LIKE 'O%') THEN 1 ELSE 0 END AS embarazo FROM {D}.demographics p WHERE p.sex = 1")
        self.assertEqual([(p.table, p.column) for p in preds], [("demographics", "sex")])
        for sql in (f"SELECT d.patient_ref, (SELECT max(result_num) FROM {D}.labs l WHERE l.patient_ref = d.patient_ref AND l.lab_sap_ref = 'LAB2467') "
                    f"AS peak FROM {D}.diagnostics d WHERE d.code LIKE 'N17%'",
                    f"SELECT d.patient_ref, CASE WHEN NOT EXISTS (SELECT 1 FROM {D}.labs l WHERE l.patient_ref = d.patient_ref "
                    f"AND l.lab_sap_ref = 'LAB2467') THEN 1 END AS no_crea FROM {D}.diagnostics d WHERE d.code LIKE 'N17%'"):
            preds, _, _ = extract(sql)
            self.assertEqual([(p.table, p.column) for p in preds], [("diagnostics", "code")], sql)

    def test_c14_not_in_on_a_column_that_is_not_a_patient_key_is_ignored(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE regexp_like(d.code, '^I2[0-5]') AND d.poa = 'Y' "
                              f"AND d.code NOT IN (SELECT code FROM {D}.diagnostics WHERE class = 'S')")
        self.assertEqual(neg(preds), [])
        self.assertNotIn("class", [p.column for p in preds])

    def test_c2_other_negated_shapes(self):
        # NOT EXISTS over a UNION: one group per branch, each keyed on its own table (so neither is partial)
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT EXISTS (SELECT 1 FROM {D}.exitus x "
                              f"WHERE x.patient_ref = e.patient_ref UNION SELECT 1 FROM {D}.diagnostics d WHERE d.patient_ref = e.patient_ref AND d.code LIKE 'C%')")
        self.assertEqual(sorted(groups(preds).values()), [[("diagnostics", "code", "like", "C%")], [("exitus", "patient_ref", "any", None)]])
        self.assertFalse(any(p.partial for p in neg(preds)))
        # NOT IN (SELECT * FROM derived): the key is followed through the star
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.patient_ref NOT IN (SELECT * FROM (SELECT patient_ref FROM {D}.exitus) z)")
        self.assertEqual([(p.table, p.op) for p in neg(preds)], [("exitus", "any")])
        # a wide OR inside a negation is split into groups instead of collapsing to "no row at all"
        ors = " OR ".join("d.code = 'C%02d'" % i for i in range(100))
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d "
                              f"WHERE d.episode_ref = e.episode_ref AND ({ors}))")
        self.assertEqual(len(groups(preds)), 100)
        self.assertNotIn("any", [p.op for p in neg(preds)])

    def test_lateral_subquery_is_read(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e CROSS JOIN LATERAL (SELECT * FROM {D}.labs l WHERE l.episode_ref = e.episode_ref "
                              f"AND l.lab_sap_ref = 'LAB110') x")
        self.assertEqual([(p.table, p.column, p.value) for p in preds], [("labs", "lab_sap_ref", "LAB110")])

    def test_negation_under_an_or_is_not_a_global_group(self):
        preds, _, alts = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' OR NOT EXISTS (SELECT 1 FROM {D}.labs l "
                                 f"WHERE l.patient_ref = d.patient_ref AND l.lab_sap_ref = 'LAB2467')")
        self.assertEqual(neg(preds), [])
        self.assertEqual([[p.value for p in br] for alt in alts for br in alt], [["J18%"]])


class PartialGroupTests(unittest.TestCase):
    """C6, C7: groups that lost conditions, and the "any" marker."""

    def test_pred_contract_partial_is_the_last_field(self):
        names = [f.name for f in dataclasses.fields(P.Pred)]
        self.assertEqual(names, ["table", "column", "op", "value", "ci", "alias", "neg", "partial"])
        self.assertFalse(P.Pred("t", "c", "eq", 1).partial)
        self.assertIn("partial", P.Pred("t", "c", "eq", 1, neg="n1", partial=True).key())
        self.assertNotIn("partial", P.Pred("t", "c", "eq", 1, neg="n1").key())

    def test_c6_incident_case_is_partial_and_not_a_contradiction(self):
        for sql in (f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'I21%' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d2 "
                    f"WHERE d2.patient_ref = d.patient_ref AND d2.code LIKE 'I21%' AND d2.diag_date < d.diag_date)",
                    f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'I21.9' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d2 "
                    f"WHERE d2.patient_ref = d.patient_ref AND d2.code LIKE 'I21%' AND d2.diag_date < d.diag_date)"):
            preds, _, _ = extract(sql)
            self.assertTrue(neg(preds) and all(p.partial for p in neg(preds)), sql)
            self.assertTrue(all(not p.partial for p in pos(preds)), sql)

    def test_c6_exact_group_keeps_the_contradiction_check(self):
        with self.assertRaises(P.Implausible):
            extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'J15.1' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics h "
                    f"WHERE h.patient_ref = d.patient_ref AND h.code = 'J15.1')")
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'J18%' AND NOT EXISTS (SELECT 1 FROM {D}.exitus x "
                              f"WHERE x.patient_ref = d.patient_ref AND x.exitus_date >= DATE '2025-01-01')")
        self.assertTrue(neg(preds) and not any(p.partial for p in neg(preds)))

    def test_c6_or_inside_a_negated_scope_keeps_the_common_conditions(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'E11%' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d2 WHERE "
                              f"d2.patient_ref = d.patient_ref AND d2.code LIKE 'E11%' AND (d2.diag_date < DATE '2020-01-01' OR d2.diag_date > DATE '2024-01-01'))")
        g = groups(preds)
        self.assertEqual(len(g), 2)
        for members in g.values():
            self.assertIn(("diagnostics", "code", "like", "E11%"), members)
            self.assertEqual(len(members), 2)

    def test_c6_multi_table_group_is_partial(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT EXISTS (SELECT 1 FROM {D}.episodes e2 "
                              f"JOIN {D}.diagnostics d2 ON d2.episode_ref = e2.episode_ref WHERE e2.patient_ref = e.patient_ref AND e2.episode_type_ref = 'HOSP' "
                              f"AND d2.code LIKE 'J18%')")
        self.assertTrue(neg(preds) and all(p.partial for p in neg(preds)))

    def test_c6_age_at_an_event_inside_a_negation_is_dropped(self):
        # the sufficient bound of a positive age at an event (birth <= ...) would forbid LESS than the query: dropped, group partial
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d "
                              f"JOIN {D}.demographics p ON p.patient_ref = d.patient_ref WHERE d.episode_ref = e.episode_ref AND d.code LIKE 'I21%' "
                              f"AND date_diff('year', p.birth_date, d.diag_date) >= 65)")
        self.assertEqual([(p.table, p.column) for p in neg(preds)], [("diagnostics", "code")])
        self.assertTrue(all(p.partial for p in neg(preds)))

    def test_c7_any_only_for_the_table_that_carries_the_patient_key(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE e.episode_type_ref = 'HOSP' AND NOT EXISTS (SELECT 1 FROM {D}.diagnostics d2 "
                              f"JOIN {D}.episodes e2 ON e2.episode_ref = d2.episode_ref WHERE d2.patient_ref = e.patient_ref AND d2.code LIKE 'I21%' "
                              f"AND e2.start_date < e.start_date)")
        self.assertEqual([(p.table, p.op) for p in neg(preds)], [("diagnostics", "like")])

    def test_c7_two_anti_joins_do_not_share_their_any(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d LEFT JOIN {D}.labs l ON l.patient_ref = d.patient_ref AND l.lab_sap_ref = 'LAB2467' "
                              f"LEFT JOIN {D}.exitus x ON x.patient_ref = d.patient_ref WHERE d.code LIKE 'N17%' AND l.patient_ref IS NULL AND x.patient_ref IS NULL")
        self.assertEqual(sorted(groups(preds).values()), [[("exitus", "patient_ref", "any", None)], [("labs", "lab_sap_ref", "eq", "LAB2467")]])


class InstanceTests(unittest.TestCase):
    """C8 and Pred.key() with the alias."""

    def test_c8_patient_level_tables_are_one_instance(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.demographics p WHERE p.sex = 2 AND p.patient_ref IN (SELECT patient_ref FROM {D}.demographics "
                              f"WHERE birth_date < DATE '1950-01-01')")
        self.assertEqual(len({p.alias for p in preds}), 1)
        with self.assertRaises(P.Implausible):
            extract(f"SELECT patient_ref FROM {D}.demographics WHERE sex = 1 INTERSECT SELECT patient_ref FROM {D}.demographics WHERE sex = 2")

    def test_c8_union_branches_are_alternatives(self):
        preds, _, alts = extract(f"SELECT patient_ref FROM {D}.demographics WHERE sex = 1 UNION SELECT patient_ref FROM {D}.demographics WHERE sex = 2")
        self.assertEqual(preds, [])
        self.assertEqual(sorted([p.value for p in br] for alt in alts for br in alt), [[1], [2]])

    def test_c8_alias_is_the_resolved_source(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'I21%' AND diag_date >= DATE '2024-01-01'")
        self.assertEqual(len({p.alias for p in preds}), 1)
        with self.assertRaises(P.Implausible):
            extract(f"SELECT 1 FROM {D}.labs l WHERE l.lab_sap_ref = 'LABRPAK' AND result_num > 50")

    def test_key_tells_a_self_join_from_one_instance(self):
        two = canon(f"SELECT 1 FROM {D}.diagnostics a JOIN {D}.diagnostics b ON a.patient_ref = b.patient_ref "
                    f"WHERE regexp_like(a.code, '^N1') AND regexp_like(b.code, '^J1')")
        one = canon(f"SELECT 1 FROM {D}.diagnostics d WHERE regexp_like(d.code, '^N1') AND regexp_like(d.code, '^J1')")
        self.assertNotEqual(two[0], one[0])

    def test_key_does_not_depend_on_the_alias_spelling(self):
        self.assertEqual(canon(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code = 'X'"), canon(f"SELECT 1 FROM {D}.diagnostics zz WHERE zz.code = 'X'"))


class PlausibilityTests(unittest.TestCase):
    """C9, C10, C15 and the "Bajas (predicates.py)" bullets on ages, codes and contradictions."""

    def ok(self, sql):
        try:
            return extract(sql)
        except P.Implausible as exc:
            self.fail("%s -> Implausible: %s" % (sql, exc))

    def bad(self, sql):
        with self.assertRaises(P.Implausible, msg=sql):
            extract(sql)

    def test_c9_parameters_that_can_be_negative_or_broad_patterns_are_not_rejected(self):
        for sql in (f"SELECT 1 FROM {D}.labs WHERE lab_sap_ref = 'LAB3075' AND result_num < -5",
                    f"SELECT 1 FROM {D}.labs WHERE lower(lab_descr) LIKE '%exceso de base%' AND result_num < -5",
                    f"SELECT 1 FROM {D}.rc r WHERE r.rc_sap_ref = 'PVC' AND r.result_num < 0",
                    f"SELECT 1 FROM {D}.labs WHERE lower(lab_descr) LIKE '%lactato%' AND result_num > 300",
                    f"SELECT 1 FROM {D}.labs WHERE lower(lab_descr) LIKE '%potasio%' AND result_num > 30",
                    f"SELECT 1 FROM {D}.labs WHERE lab_descr LIKE 'Creatinina%' AND result_num > 1000",
                    f"SELECT 1 FROM {D}.labs WHERE lab_sap_ref IN ('LABRPAK', 'LAB2422') AND result_num > 100"):
            self.ok(sql)

    def test_c9_limit_descriptions_are_the_warehouse_spelling(self):
        from datanex_fake import catalogs
        spelled = {ref: descr for ref, descr, *_rest in list(catalogs.LABS.values()) + list(catalogs.VITALS.values())}
        for code, (descr, _lo, _hi) in list(P.LAB_LIMITS.items()) + list(P.RC_LIMITS.items()):
            if code in spelled:
                self.assertEqual(descr, spelled[code], code)

    def test_c9_exact_warehouse_descriptions_are_checked(self):
        for descr, cond in (("pH arterial", "> 9"), ("INR", "> 50"), ("ALAT Alanin aminotransferasa", "> 60000"),
                            ("Bicarbonato actual, sangre arter", "> 100"), ("NT-proBNP plasma", "> 400000"), ("Sodio, sangre", "> 300")):
            self.bad(f"SELECT 1 FROM {D}.labs l WHERE l.lab_descr = '{descr}' AND l.result_num {cond}")
        self.bad(f"SELECT 1 FROM {D}.labs l WHERE lower(l.lab_descr) = 'potasio, sangre' AND l.result_num > 50")
        self.bad(f"SELECT 1 FROM {D}.rc r WHERE r.rc_descr = 'Temperatura' AND r.result_num > 60")
        self.bad(f"SELECT 1 FROM {D}.labs WHERE result_num < -1")  # no parameter named: grow would patch a modelled one

    def test_c10_only_units_that_grow_converts_become_spans(self):
        import grow
        for unit in ("second", "millisecond", "quarter"):
            preds, _, _ = self.ok(f"SELECT 1 FROM {D}.surgery s WHERE date_diff('{unit}', s.start_date, s.end_date) > 7200")
            self.assertEqual([p for p in preds if p.op == "span"], [], unit)
        for unit in ("minute", "hour", "day", "week", "month", "year"):
            preds, _, _ = self.ok(f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('{unit}', c.start_date, c.end_date) >= 1")
            spans = [p for p in preds if p.op == "span"]
            self.assertEqual(len(spans), 1, unit)
            self.assertIn(spans[0].value[1], grow.UNIT_SECONDS)

    def test_c15_trivially_true_far_bounds_are_dropped_not_rejected(self):
        preds, _, _ = self.ok(f"SELECT 1 FROM {D}.episodes e WHERE e.end_date < TIMESTAMP '9999-12-31 00:00:00' AND e.episode_type_ref = 'HOSP'")
        self.assertEqual([(p.column, p.op) for p in preds], [("episode_type_ref", "eq")])
        preds, _, _ = self.ok(f"SELECT 1 FROM {D}.procedures p WHERE p.start_date BETWEEN TIMESTAMP '2018-01-01 00:00:00' AND TIMESTAMP '2200-12-31 00:00:00'")
        self.assertEqual([(p.column, p.op) for p in preds], [("start_date", "ge")])
        preds, _, _ = self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE d.diag_date >= DATE '1800-01-01' AND d.code LIKE 'I21%'")
        self.assertEqual([(p.column, p.op) for p in preds], [("code", "like")])
        self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE year(d.diag_date) < 30000 AND d.code LIKE 'I21%'")
        for sql in (f"SELECT 1 FROM {D}.diagnostics WHERE diag_date >= timestamp '9999-01-01 00:00:00'",
                    f"SELECT 1 FROM {D}.diagnostics WHERE year(diag_date) = 30000",
                    f"SELECT 1 FROM {D}.diagnostics WHERE diag_date < DATE '1700-01-01'",
                    f"SELECT 1 FROM {D}.demographics p WHERE p.birth_date < date '1700-01-01'"):
            self.bad(sql)

    def test_ages_from_calendar_year_differences_are_exact(self):
        preds, _, _ = self.ok(f"SELECT 1 FROM {D}.demographics p WHERE year(current_date) - year(p.birth_date) < 18")
        self.assertFalse(all(P.satisfies(p, dt.datetime(2008, 12, 15), "date") for p in preds))  # 2026 - 2008 = 18
        self.assertTrue(all(P.satisfies(p, dt.datetime(2009, 1, 1), "date") for p in preds))

    def test_age_at_a_pinned_event_uses_the_event_dates(self):
        preds, _, _ = self.ok(f"SELECT 1 FROM {DEM} WHERE d.diag_date BETWEEN DATE '2010-01-01' AND DATE '2010-12-31' "
                              f"AND date_diff('year', p.birth_date, d.diag_date) >= 65")
        b = [p for p in preds if p.column == "birth_date"]
        self.assertEqual([(p.op, p.value) for p in b], [("le", dt.datetime(1945, 1, 1))])

    def test_age_window_edges(self):
        self.ok(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) = 120")
        self.ok(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) >= 120")
        self.bad(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 120")
        self.bad(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) < 0")
        preds, _, _ = self.ok(f"SELECT 1 FROM {DEM} WHERE date_diff('year', p.birth_date, d.diag_date) >= 112")
        self.assertIn("diag_date", [p.column for p in preds])  # the event is moved late enough for an age that still exists

    def test_dx_rules(self):
        self.ok(f"SELECT 1 FROM {DEM} WHERE date_diff('year', p.birth_date, current_date) >= 25 AND d.code LIKE 'P27%'")
        self.bad(f"SELECT 1 FROM {DEM} WHERE date_diff('year', p.birth_date, current_date) > 40 AND d.code LIKE 'Z38%'")
        self.ok(f"SELECT 1 FROM {DEM} WHERE p.sex = 1 AND regexp_like(d.code, '^(O[0-9]{{2}}|Z3[3-7]|N7[0-7]|N8[0-9]|N9[0-8]|D2[5-7]|C5[1-8]|R10)')")
        self.bad(f"SELECT 1 FROM {DEM} WHERE p.sex = 1 AND regexp_like(d.code, '^(O8|C5[1-8])')")
        self.bad(f"SELECT 1 FROM {D}.pathology_diagnostic x JOIN {D}.demographics p ON p.patient_ref = x.patient_ref WHERE p.sex = 2 AND x.diag_code LIKE 'C61%'")

    def test_contradictions_that_were_not_detected(self):
        for sql in (f"SELECT 1 FROM {D}.labs l WHERE l.result_num IS NULL AND l.result_num > 2",
                    f"SELECT 1 FROM {D}.labs l WHERE l.result_num IS NULL AND l.result_num IS NOT NULL",
                    f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'I21%' AND d.code NOT LIKE 'I2%'",
                    f"SELECT 1 FROM {D}.diagnostics d WHERE regexp_like(d.code, '^I21') AND NOT regexp_like(d.code, '^I2')",
                    f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('day', c.start_date, c.end_date) >= 7 AND date_diff('day', c.start_date, c.end_date) < 3",
                    f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('day', c.end_date, c.start_date) > 0",
                    f"SELECT 1 FROM {D}.episodes e WHERE e.start_date > current_timestamp"):
            self.bad(sql)
        self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE d.code LIKE 'I2%' AND d.code NOT LIKE 'I21%'")
        self.ok(f"SELECT 1 FROM {D}.care_levels c WHERE date_diff('day', c.start_date, c.end_date) >= 3 AND date_diff('day', c.start_date, c.end_date) < 7")

    def test_impossible_branch_and_unextractable_branch_is_not_implausible(self):
        _, _, alts = self.ok(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 30000 OR length(p.postcode) = 5")
        self.assertEqual(alts, [])
        self.bad(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 200 OR year(current_date) - year(p.birth_date) > 150")

    def test_infinite_literals_and_long_chains(self):
        self.bad(f"SELECT 1 FROM {D}.labs l WHERE l.result_num > 1e400")
        self.bad(f"SELECT 1 FROM {D}.demographics p WHERE date_diff('year', p.birth_date, current_date) > 1e400")
        self.ok(f"SELECT 1 FROM {D}.labs l WHERE l.result_num < 1e400 AND l.lab_sap_ref = 'LAB110'")
        ors = " OR ".join("d.code = 'C%04d'" % i for i in range(1200))
        _, _, alts = self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE d.poa = 'Y' AND ({ors})")
        self.assertEqual(len(alts[0]), 1200)
        ands = " AND ".join("d.code <> 'C%04d'" % i for i in range(1200))
        self.assertEqual(len(self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE {ands}")[0]), 1200)

    def test_case_functions_with_impossible_literals(self):
        self.bad(f"SELECT 1 FROM {D}.diagnostics d WHERE upper(d.code) LIKE 'i21%'")
        self.bad(f"SELECT 1 FROM {D}.diagnostics d WHERE lower(d.diag_descr) = 'Neumonia'")
        preds, _, _ = self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE upper(d.code) NOT LIKE 'i21%' AND d.poa = 'Y'")
        self.assertEqual([p.column for p in preds], ["poa"])

    def test_substr_literals_with_wildcards_and_case(self):
        preds, _, _ = self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE substr(d.code, 1, 3) = 'I_%'")
        (p,) = preds
        self.assertTrue(P.satisfies(p, "I_%5", "varchar"))
        self.assertFalse(P.satisfies(p, "IX95", "varchar"))
        (p,) = self.ok(f"SELECT 1 FROM {D}.diagnostics d WHERE substr(lower(d.code), 1, 3) = 'i50'")[0]
        self.assertTrue(p.ci and P.satisfies(p, "I50.9", "varchar"))


class SolveTypeTests(unittest.TestCase):
    """C22, C23 and the "N/A" bullet: solved values have the column's type."""

    def setUp(self):
        self.rng = random.Random(3)

    def test_c22_varchar_date_column_gets_a_formatted_string(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.clinical_reports_gestor cr WHERE date(cr.creation_date) = date '2025-03-04'")
        for tpl in (None, "2020-01-05"):
            ok, v = P.solve(preds, "varchar", tpl, self.rng)
            self.assertEqual((ok, v), (True, "2025-03-04"), tpl)
        preds, _, _ = extract(f"SELECT 1 FROM {D}.clinical_reports_gestor cr WHERE date(cr.creation_date) BETWEEN date '2025-01-01' AND date '2025-12-31'")
        ok, v = P.solve(preds, "varchar", None, self.rng)
        self.assertTrue(ok and isinstance(v, str) and len(v) == 10 and v.startswith("2025-"), v)

    def test_not_equal_on_integer_columns_never_gives_text(self):
        for preds, ctype in (([P.Pred("demographics", "sex", "ne", 2)], "integer"), ([P.Pred("demographics", "sex", "nin", (1, 2))], "integer"),
                             ([P.Pred("labs", "result_num", "ne", 5.0)], "double"), ([P.Pred("t", "c", "nlike", "a%")], "bigint")):
            ok, v = P.solve(preds, ctype, None, self.rng)
            self.assertTrue(ok, preds)
            self.assertIsInstance(v, (int, float), preds)
            self.assertTrue(all(P.satisfies(p, v, ctype) for p in preds))
        ok, v = P.solve([P.Pred("episodes", "start_date", "ne", dt.datetime(2024, 1, 1))], "timestamp(3)", None, self.rng)
        self.assertTrue(ok and isinstance(v, dt.datetime))
        ok, v = P.solve([P.Pred("episodes", "start_date", "notnull")], "timestamp(3)", None, self.rng)
        self.assertTrue(ok and isinstance(v, dt.datetime))

    def test_c23_substring_of_a_timestamp_cast_is_a_range(self):
        for sql in (f"SELECT 1 FROM {D}.episodes e WHERE substr(CAST(e.start_date AS varchar), 1, 7) = '2024-05'",
                    f"SELECT 1 FROM {D}.episodes e WHERE CAST(e.start_date AS varchar) LIKE '2024-05%'"):
            preds, _, _ = extract(sql)
            self.assertEqual(sorted((p.op, p.value) for p in preds), [("ge", dt.datetime(2024, 5, 1)), ("lt", dt.datetime(2024, 6, 1))], sql)
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e WHERE substr(CAST(e.start_date AS varchar), 1, 4) = '2023'")
        self.assertEqual(sorted((p.op, p.value) for p in preds), [("ge", dt.datetime(2023, 1, 1)), ("lt", dt.datetime(2024, 1, 1))])
        ok, v = P.solve(preds, "timestamp(3)", None, self.rng)
        self.assertTrue(ok and isinstance(v, dt.datetime) and v.year == 2023)


class OuterJoinTests(unittest.TestCase):
    """C11, C12: ON conditions of outer joins and IS [NOT] NULL."""

    def test_c11_on_of_an_ordinary_outer_join_is_not_a_filter(self):
        for sql in (f"SELECT e.patient_ref FROM {D}.episodes e LEFT JOIN {D}.exitus x ON x.patient_ref = e.patient_ref AND e.episode_type_ref = 'HOSP' "
                    f"WHERE e.start_date >= DATE '2025-01-01'",
                    f"SELECT e.patient_ref, l.result_num FROM {D}.episodes e LEFT JOIN {D}.labs l ON l.episode_ref = e.episode_ref "
                    f"AND l.lab_sap_ref = 'LAB2467' WHERE e.start_date >= DATE '2025-01-01'"):
            preds, _, _ = extract(sql)
            self.assertEqual([(p.table, p.column) for p in preds], [("episodes", "start_date")], sql)
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e RIGHT JOIN {D}.labs l ON l.episode_ref = e.episode_ref AND e.episode_type_ref = 'HOSP' "
                              f"WHERE l.lab_sap_ref = 'LAB110'")
        self.assertEqual([(p.table, p.column) for p in preds], [("labs", "lab_sap_ref")])

    def test_c11_where_on_the_outer_side_makes_the_join_inner(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e LEFT JOIN {D}.labs l ON l.episode_ref = e.episode_ref AND l.lab_sap_ref = 'LAB2467' "
                              f"WHERE e.episode_type_ref = 'HOSP' AND l.result_num > 3")
        self.assertEqual(sorted((p.table, p.column) for p in preds), [("episodes", "episode_type_ref"), ("labs", "lab_sap_ref"), ("labs", "result_num")])

    def test_c11_anti_join_drops_conditions_on_the_preserved_side(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.episodes e LEFT JOIN {D}.labs l ON l.episode_ref = e.episode_ref AND l.lab_sap_ref = 'LAB2467' "
                              f"AND e.episode_type_ref = 'HOSP' WHERE l.episode_ref IS NULL")
        self.assertEqual([(p.table, p.column) for p in neg(preds)], [("labs", "lab_sap_ref")])
        self.assertTrue(all(p.partial for p in neg(preds)))
        self.assertEqual(pos(preds), [])

    def test_c12_is_null_on_an_outer_joined_column_is_not_a_row_with_null(self):
        preds, _, alts = extract(f"SELECT 1 FROM {D}.episodes e LEFT JOIN {D}.exitus x ON x.patient_ref = e.patient_ref "
                                 f"WHERE e.episode_type_ref = 'HOSP' AND (x.exitus_date IS NULL OR x.exitus_date > e.end_date + INTERVAL '30' DAY)")
        every = list(preds) + [p for alt in alts for br in alt for p in br]
        self.assertFalse([p for p in every if p.op == "isnull"])

    def test_c12_is_not_null_on_an_id_column_is_not_an_id_filter(self):
        preds, _, _ = extract(f"SELECT 1 FROM {D}.labs l WHERE l.episode_ref IS NOT NULL AND l.lab_sap_ref = 'LAB110'")
        self.assertFalse([p for p in preds if p.column in P.IDENTITY_COLUMNS])


class DeadCodeTests(unittest.TestCase):
    def test_num_has_no_unused_parameter_and_flipped_is_gone(self):
        import ast
        self.assertEqual(list(inspect.signature(P._num).parameters), ["ctype", "value"])
        names = {n.id for n in ast.walk(ast.parse(inspect.getsource(P))) if isinstance(n, ast.Name)}
        self.assertNotIn("flipped", names)


if __name__ == "__main__":
    unittest.main()
