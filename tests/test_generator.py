import hashlib
import tempfile
import unittest
from pathlib import Path

from datanex_fake.generator import generate
from datanex_fake.schema import tabular_schema
from datanex_fake.sim import Config
from datanex_fake.validate import validate_dir
from datanex_fake.writer import write_all

CONTEXT = Path(__file__).resolve().parents[1] / "context_2026-09-09.txt"


def build(out, seed=3, patients=120, **kw):
    cfg = Config(n_patients=patients, seed=seed, **kw)
    sim = generate(cfg)
    schema = tabular_schema(CONTEXT)
    write_all(sim, schema, out)
    return cfg, schema, sim


class GeneratorTests(unittest.TestCase):
    def test_schema_has_30_tabular_tables(self):
        schema = tabular_schema(CONTEXT)
        self.assertEqual(len(schema), 30)
        self.assertNotIn("clinical_reports_gestor", schema)

    def test_output_validates_cleanly(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, schema, _ = build(d)
            rep = validate_dir(d, schema, cfg)
            self.assertEqual(rep.errors, [], rep.render())

    def test_same_seed_same_output(self):
        def digest(d):
            return {f.name: hashlib.md5(f.read_bytes()).hexdigest() for f in sorted(Path(d).glob("*.csv"))}
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            build(a, seed=11)
            build(b, seed=11)
            self.assertEqual(digest(a), digest(b))

    def test_no_placeholder_values(self):
        with tempfile.TemporaryDirectory() as d:
            build(d)
            for name in ("demographics", "episodes", "labs"):
                text = (Path(d) / (name + ".csv")).read_text(encoding="utf-8")
                self.assertNotIn("2099-", text)
                self.assertNotIn("NaT", text)

    def test_mojibake_toggle(self):
        with tempfile.TemporaryDirectory() as d:
            build(d, patients=300, mojibake=True)
            self.assertIn("\u00c3", (Path(d) / "micro.csv").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as d:
            build(d, patients=300, mojibake=False)
            self.assertNotIn("\u00c3", (Path(d) / "micro.csv").read_text(encoding="utf-8"))

    def test_rc_keys_are_null(self):
        with tempfile.TemporaryDirectory() as d:
            build(d)
            lines = (Path(d) / "rc.csv").read_text(encoding="utf-8").splitlines()[1:50]
            self.assertTrue(lines)
            for ln in lines:
                self.assertEqual(ln.split(",")[1], "")  # episode_ref


if __name__ == "__main__":
    unittest.main()
