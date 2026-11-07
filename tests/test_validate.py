"""datanex_fake.validate on a small generated dataset with one defect injected per case: every defect must become a report
error (never an exception), and runs without surgeries or without patients must validate."""
import shutil
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from datanex_fake.generator import generate
from datanex_fake.schema import tabular_schema
from datanex_fake.sim import Config
from datanex_fake.validate import validate_dir
from datanex_fake.writer import write_all

CONTEXT = Path(__file__).resolve().parents[1] / "context_2026-09-09.txt"
SCHEMA = tabular_schema(CONTEXT)


def generate_to(out, **kw):
    cfg = Config(**kw)
    write_all(generate(cfg), SCHEMA, out)
    return cfg


class MutationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="fnx_val_"))
        cls.base = cls.tmp / "base"
        cls.cfg = generate_to(cls.base, n_patients=120, seed=3)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def mutated(self, table, change, cfg=None):
        """Copy of the base dataset with `change(DataFrame) -> DataFrame` applied to one table; returns the validation report."""
        d = Path(tempfile.mkdtemp(dir=self.tmp))
        for f in self.base.glob("*.csv"):
            shutil.copy(f, d / f.name)
        df = pd.read_csv(d / (table + ".csv"), dtype=str, keep_default_na=False, encoding="utf-8")
        change(df.copy()).to_csv(d / (table + ".csv"), index=False, encoding="utf-8")
        return validate_dir(d, SCHEMA, cfg)

    def assertError(self, rep, text):
        self.assertTrue(any(text in e for e in rep.errors), "%r not in %s" % (text, rep.errors))

    @staticmethod
    def dup_first(df):
        return pd.concat([df, df.iloc[:1]], ignore_index=True)

    @staticmethod
    def set_first(col, value, where=None):
        def change(df):
            i = df.index[where(df)][0] if where else df.index[0]
            df.loc[i, col] = value
            return df
        return change

    def test_round_trip_is_clean(self):
        self.assertEqual(self.mutated("tags", lambda df: df).errors, [])

    def test_duplicate_keys_are_errors_not_exceptions(self):
        for table, col in (("episodes", "episode_ref"), ("care_levels", "care_level_ref"), ("demographics", "patient_ref"),
                           ("exitus", "patient_ref")):
            self.assertError(self.mutated(table, self.dup_first), "%s.%s: 1 duplicate primary keys" % (table, col))

    def test_impossible_calendar_dates_are_format_errors(self):
        self.assertError(self.mutated("episodes", self.set_first("end_date", "2021-02-30 10:00:00")), "episodes.end_date: 1 values not valid")
        self.assertError(self.mutated("demographics", self.set_first("birth_date", "1950-02-30")), "demographics.birth_date: 1 values not valid")
        self.assertError(self.mutated("labs", self.set_first("extrac_date", "2021-01-01 25:00:00")), "labs.extrac_date: 1 values not valid")

    def test_integers_outside_their_type_range(self):
        self.assertError(self.mutated("episodes", self.set_first("episode_ref", "3000000000")), "episodes.episode_ref: 1 values outside the integer range")
        rep = self.mutated("episodes", self.set_first("episode_ref", "-2147483648"))  # the smallest int32 is still valid
        self.assertFalse(any("outside the integer range" in e for e in rep.errors), rep.errors)

    def test_duplicate_prescription_rows_and_shared_treatments(self):
        self.assertError(self.mutated("prescriptions", self.dup_first), "prescriptions: 1 duplicate (treatment_ref, enum) pairs")

        def shared(df):
            other = df.index[df.episode_ref != df.episode_ref.iloc[0]][0]
            df.loc[other, "treatment_ref"] = df.treatment_ref.iloc[0]
            df.loc[other, "enum"] = "7"
            return df
        self.assertError(self.mutated("prescriptions", shared), "prescriptions: 1 treatment_ref used by more than one episode")

    def test_rc_care_level_ref_must_be_null(self):
        self.assertError(self.mutated("rc", self.set_first("care_level_ref", "123")), "rc: care_level_ref must be NULL")

    def test_null_weight_is_not_an_exception(self):
        rep = self.mutated("dynamic_forms", self.set_first("value_num", "", lambda df: df.question_ref == "PES"))
        self.assertEqual(rep.errors, [])

    def test_quirk_values_are_errors_when_the_run_had_quirks_off(self):
        zero = self.set_first("value_num", "0.0", lambda df: df.question_ref == "PES")
        self.assertEqual(self.mutated("dynamic_forms", zero, self.cfg).errors, [])
        self.assertError(self.mutated("dynamic_forms", zero, Config(n_patients=120, seed=3, quirks=False)),
                         "zero weights although the run had quirks off")  # the base data were generated with quirks on
        artefact = self.set_first("result_num", "1", lambda df: df.rc_sap_ref == "TAS")
        self.assertError(self.mutated("rc", artefact, Config(n_patients=120, seed=3, quirks=False)), "monitor artefacts")
        enc = self.set_first("micro_descr", "EritrÃ²cits", lambda df: df.micro_descr != "")
        self.assertError(self.mutated("lab_microbiologia", enc, Config(n_patients=120, seed=3, mojibake=False)), "double-encoded")
        self.assertEqual(self.mutated("lab_microbiologia", enc, self.cfg).errors, [])


class SmallRunTests(unittest.TestCase):
    def test_runs_without_surgery_or_without_patients_validate(self):
        # validate_dir used to raise KeyError('ENTRADAQ') when no surgery had been generated (--patients 3 / --patients 0)
        for n in (0, 3):
            with tempfile.TemporaryDirectory() as d:
                cfg = generate_to(d, n_patients=n, seed=42)
                rep = validate_dir(d, SCHEMA, cfg)
                self.assertEqual(rep.errors, [], (n, rep.errors))


if __name__ == "__main__":
    unittest.main()
