import json
import os
import tempfile
import unittest
from pathlib import Path

from datanex_fake.generator import generate
from datanex_fake.schema import tabular_schema
from datanex_fake.sim import Config
from datanex_fake.trino_export import check_text_refs
from datanex_fake.writer import write_all

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get("FULL"), "slow (~1-2 min): run with FULL=1")
class ReproducibilityTests(unittest.TestCase):
    """The Docker image regenerates the tabular data at build time and the versioned text must still match it."""

    def test_default_dataset_matches_expected_counts_and_text(self):
        expected = json.loads((ROOT / "data" / "expected_row_counts.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as d:
            sim = generate(Config(n_patients=2000, seed=42))
            write_all(sim, tabular_schema(ROOT / "context_2026-09-09.txt"), d)
            got = {t: len(rows) for t, rows in sim.t.items()}
            for t, n in got.items():
                self.assertEqual(n, expected[t], t)
            check_text_refs(d, ROOT / "data" / "text" / "clinical_reports_gestor.jsonl")


if __name__ == "__main__":
    unittest.main()
