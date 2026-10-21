import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("fakenex_query", Path(__file__).resolve().parents[1] / "tools" / "fakenex_query.py")
fq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fq)

NAMES = ["tipo", "n"]
ROWS = [["AM", 19269], ["EM", None]]


class RenderTests(unittest.TestCase):
    def test_network_errors_tell_the_agent_to_ask_for_permission_not_to_invent(self):
        import urllib.error
        import urllib.request
        from unittest import mock

        for exc in (urllib.error.URLError("Temporary failure in name resolution"), TimeoutError("timed out"),
                    urllib.error.HTTPError("http://x", 403, "Forbidden", {}, None)):
            with mock.patch.object(urllib.request, "urlopen", side_effect=exc):
                with self.assertRaises(SystemExit) as cm:
                    fq._call(urllib.request.Request("http://x"), 1)
            msg = str(cm.exception)
            self.assertIn("DO NOT invent", msg)
            self.assertIn("fakenex.sliplane.app", msg)
        with mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError("http://x", 500, "boom", {}, None)):
            with self.assertRaises(SystemExit) as cm:
                fq._call(urllib.request.Request("http://x"), 1)
        self.assertNotIn("DO NOT invent", str(cm.exception))  # a real server error is not a network block

    def test_table_aligns_columns_and_shows_null_as_empty(self):
        out = fq.render(NAMES, ROWS).splitlines()
        self.assertEqual(len(out), 4)
        self.assertTrue(out[0].startswith("tipo"))
        self.assertIn("19269", out[2])
        self.assertTrue(out[3].rstrip().endswith("|"))

    def test_csv_and_json(self):
        self.assertEqual(fq.render(NAMES, ROWS, "csv").splitlines(), ["tipo,n", "AM,19269", "EM,"])
        self.assertIn('"tipo": "AM"', fq.render(NAMES, ROWS, "json"))

    def test_long_cells_and_newlines_are_cut_in_table_only(self):
        long = "x" * 300 + "\nmas"
        table = fq.render(["t"], [[long]], width=50)
        self.assertNotIn("\nmas", table)
        self.assertTrue(all(len(line) <= 50 for line in table.splitlines()))
        self.assertIn("x" * 300, fq.render(["t"], [[long]], "csv").replace("\n", ""))

    def test_nested_values_are_serialised(self):
        self.assertIn('"a": 1', fq.render(["r"], [[{"a": 1}]]))


if __name__ == "__main__":
    unittest.main()
