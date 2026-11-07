"""datanex_fake.trino_check without a Trino server: the refusal checks and the reporting, with `run` replaced by fakes."""
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from datanex_fake import trino_check as TC
from datanex_fake.schema import parse_schema

CONTEXT = Path(__file__).resolve().parents[1] / "context_2026-09-09.txt"


class RefusalTests(unittest.TestCase):
    def check(self, outcome):
        with mock.patch.object(TC, "run_query", side_effect=outcome):
            return TC.refused("DROP TABLE x", "http://h")

    def test_only_an_access_denied_error_counts_as_refused(self):
        self.assertTrue(self.check(RuntimeError("Access Denied: Cannot drop table datascope_gestor_prod.tags"))[0])
        for outcome in (RuntimeError("line 1:1: mismatched input 'DROP'"),  # a syntax error proves nothing
                        RuntimeError("Non-managed Hive table writes are disabled"),  # the catalog setting, not the rules
                        urllib.error.URLError("connection refused"),
                        urllib.error.HTTPError("http://h", 502, "Bad Gateway", {}, None)):
            ok, detail = self.check(outcome)
            self.assertFalse(ok, outcome)
            self.assertTrue(detail)
        ok, detail = self.check(lambda *a, **k: ([], "q1"))
        self.assertFalse(ok)
        self.assertIn("succeeded", detail)

    def test_the_refusal_list_covers_the_review_statements(self):
        sqls = " ".join(sql for _name, sql, _h in TC.REFUSED)
        for word in ("DROP TABLE", "INSERT INTO", "DELETE FROM", "ALTER TABLE", "CREATE TABLE", "CREATE VIEW", "SET SESSION", "CALL ",
                     "system.runtime.queries"):
            self.assertIn(word, sqls)
        self.assertTrue(any(h and "X-Trino-Session" in h for _n, _s, h in TC.REFUSED))
        # nothing in the list can change data if a rule were missing: DELETE matches no row, the probes use their own names
        self.assertIn("WHERE 1 = 0", sqls)


class ReportTests(unittest.TestCase):
    def test_mismatch_is_not_reported_as_a_match(self):
        schema = parse_schema(CONTEXT)
        tables = sorted(schema)

        def fake_run(sql, url, user="practice", headers=None, path="/v1/statement"):
            if sql == "SHOW TABLES":
                return [[t] for t in tables], "q"
            if sql.startswith("SELECT count(*) FROM datascope_gestor_prod."):
                return [[0]], "q"  # every count differs from the expected counts below
            if "information_schema.columns" in sql:
                t = sql.split("table_name = '")[1].split("'")[0]
                return [[c[0], c[1]] for c in schema[t]], "q"
            raise RuntimeError("Access Denied: probe")

        with tempfile.TemporaryDirectory() as d:
            counts = Path(d) / "counts.json"
            counts.write_text(json.dumps({t: 1 for t in tables}), encoding="utf-8")
            with mock.patch.object(TC, "run_query", side_effect=fake_run), mock.patch.object(TC, "BATTERY", []), \
                    mock.patch.object(TC, "EXTRA", []), mock.patch("sys.stdout", new=io.StringIO()) as out:
                status = TC.main(["--context", str(CONTEXT), "--counts", str(counts)])
        text = out.getvalue()
        self.assertEqual(status, 1)
        self.assertNotIn("match the context for", text)
        self.assertIn("MISMATCH in %d of %d tables" % (len(tables), len(tables)), text)

    def test_no_dead_conditional_in_the_battery(self):
        src = Path(TC.__file__).read_text(encoding="utf-8")
        self.assertFalse("if False" in src or "labs_view_dummy" in src)


if __name__ == "__main__":
    unittest.main()
