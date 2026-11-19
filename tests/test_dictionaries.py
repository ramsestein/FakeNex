"""The laboratory vocabulary must be the DataNex dictionary in dicc/, not an invented one."""
import collections
import unittest

from datanex_fake import catalogs as C
from datanex_fake import dictionaries as D
from datanex_fake.generator import generate
from datanex_fake.sim import Config


def _sim():
    return generate(Config(n_patients=30, seed=42))


class LaboratoryDictionaryTests(unittest.TestCase):
    """`dic_lab_loinc` and the `labs` events have to agree with the exported dictionary."""

    @classmethod
    def setUpClass(cls):
        cls.sim = _sim()
        cls.dict_rows = D.rows("dic_lab_loinc_descr")
        cls.by_ref = {}
        for row in cls.dict_rows:
            cls.by_ref.setdefault(row["lab_sap_ref"], row)

    def test_every_catalogued_parameter_exists_in_the_dictionary(self):
        used = [(key, v[0], v[1], v[3]) for key, v in C.LABS.items()]
        used += [(ref, ref, descr, loinc) for ref, descr, loinc, *_ in C.CATEGORICAL_LABS]
        for key, ref, descr, loinc in used:
            self.assertIn(ref, self.by_ref, "%s: %r is not a DataNex laboratory parameter" % (key, ref))
            self.assertEqual(descr, self.by_ref[ref]["lab_descr"], "%s: description drifted from dic_lab_loinc" % key)
            self.assertEqual(loinc, self.by_ref[ref]["loinc_code"], "%s: LOINC drifted from dic_lab_loinc" % key)

    def test_dic_lab_loinc_table_is_the_exported_dictionary(self):
        generated = {(r["lab_sap_ref"], r["lab_descr"], r["units"], r["loinc_code"]) for r in self.sim.t["dic_lab_loinc"]}
        exported = {(r["lab_sap_ref"], r["lab_descr"], r["units"], r["loinc_code"]) for r in self.dict_rows}
        self.assertEqual(generated, exported)

    def test_lab_results_reference_dictionary_parameters(self):
        missing = {r["lab_sap_ref"] for r in self.sim.t["labs"]} - set(self.by_ref)
        self.assertEqual(missing, set(), "labs rows referencing parameters absent from dic_lab_loinc")

    def test_only_the_documented_units_differ_from_the_canonical_ones(self):
        """The reports print the LIS unit, the dictionary carries the canonical one. Everywhere else
        they are the same; the two exceptions are parameters the dictionary only lists in another
        unit (CRP is mg/dL there, lactate mg/dL there), and converting them would contradict the
        already versioned text."""
        differs = {}
        for key, (ref, descr, units, _loinc, *_rest) in C.LABS.items():
            canonical = self.by_ref[ref]["units"]
            if units.lower() != canonical.lower():
                differs[key] = (units, canonical)
        self.assertEqual(differs, {"crp": ("mg/L", "mg/dL"), "lact": ("mmol/L", "mg/dL")})

    def test_rows_returns_fresh_lists_of_fresh_dicts(self):
        """rows() is documented as a list of dicts the caller may modify: changing one must not leak into the cache."""
        a = D.rows("dic_lab_loinc_descr")
        self.assertIsInstance(a, list)
        a[0]["lab_descr"] = "changed"
        a.pop()
        b = D.rows("dic_lab_loinc_descr")
        self.assertEqual(len(b), len(self.dict_rows))
        self.assertNotEqual(b[0]["lab_descr"], "changed")

    def test_cells_are_whitespace_normalised(self):
        """The module docstring promises normalised cells (no line breaks, no double spaces, no trailing backslash)."""
        for row in self.dict_rows:
            for v in row.values():
                self.assertEqual(v, " ".join(v.split()))
                self.assertFalse(v.endswith("\\"))

    def test_lab_lookup_keeps_the_first_row_of_a_repeated_code(self):
        """dictionaries.lab and this test file index a repeated lab_sap_ref the same way (first row)."""
        repeated = [ref for ref, n in collections.Counter(r["lab_sap_ref"] for r in self.dict_rows).items() if n > 1]
        self.assertTrue(repeated)
        for ref in repeated:
            first = self.by_ref[ref]
            self.assertEqual(D.lab(ref), (first["lab_descr"], first["units"], first["loinc_code"]))


if __name__ == "__main__":
    unittest.main()
