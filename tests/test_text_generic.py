"""The llm rule and the generic text phase (datanex_fake/text/generic.py) on a non-DataNex document."""
import csv
import json
import tempfile
import unittest
from pathlib import Path

from datanex_fake import cli, rules as R
from datanex_fake.text import generic as G
from test_compose import TOY

NOTES = """
### notes

**Synthetic table:** `rows=per(visits, 1..1)`

| Column | Type | Key | Description | Synthetic |
|---|---|---|---|---|
| note_id | integer | PK | note id | `seq` |
| vid | integer | FK | visit | |
| pid | integer | FK | patient | |
| note_type | varchar |  | type of note | `enum(DISCHARGE\\|PROGRESS)` |
| note_date | timestamp(3) |  | when it was written | `after(end_ts, 0..12 h)` |
| note_text | varchar |  | Breve nota clínica en español que resume la visita | `llm` |
"""


def _rows(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


class LlmRule(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(R.parse_rule("llm").term, "llm")
        with self.assertRaises(R.RuleError):
            R.parse_rule("llm(x)")


class GenericText(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.ctx = d / "toy.md"
        self.ctx.write_text(TOY + NOTES, encoding="utf-8")
        self.data = d / "out"
        self.assertEqual(cli.main(["--context", str(self.ctx), "--out", str(self.data), "--patients", "30"]), 0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_generator_leaves_llm_columns_empty(self):
        notes = _rows(self.data / "notes.csv")
        self.assertTrue(notes)
        self.assertEqual({r["note_text"] for r in notes}, {""})

    def test_fill_with_mock(self):
        m = G.run(self.ctx, self.data, Path(self.tmp.name) / "text", G.Mock(), log=lambda *_: None)
        self.assertEqual(m["root"], "patients")
        self.assertEqual(m["columns"], {"notes": ["note_text"]})
        notes = _rows(self.data / "notes.csv")
        self.assertTrue(all(r["note_text"].startswith("Breve nota clínica") for r in notes))
        self.assertEqual(m["counts"]["notes"]["accepted"], len(notes))
        audit = [json.loads(l) for l in (Path(self.tmp.name) / "text" / "text_audit.jsonl").read_text().splitlines()]
        self.assertEqual(len(audit), len(notes))
        self.assertTrue(all(a["status"] == "accepted" and a["prompt_sha256"] for a in audit))
        # the other columns are untouched and the file still has the generator's header
        self.assertEqual(list(notes[0]), ["note_id", "vid", "pid", "note_type", "note_date", "note_text"])

    def test_facts_are_dated_and_without_identifiers(self):
        plan = G.Plan(__import__("datanex_fake.spec", fromlist=["parse_spec"]).parse_spec(self.ctx))
        facts = G.Facts(plan, self.data)
        note = _rows(self.data / "notes.csv")[0]
        sheet, fields = facts.build("notes", note)
        self.assertEqual(fields["type of note"], note["note_type"])
        self.assertNotIn("note id", fields)
        visits = sheet.get("visits", [])
        self.assertTrue(visits and all(v["start"] <= note["note_date"] for v in visits))
        self.assertEqual(sum(1 for v in visits if v.get("current") == "yes"), 1)
        flat = json.dumps(sheet)
        self.assertNotIn('"visit id"', flat)
        self.assertNotIn('"patient id"', flat)

    def test_limit_and_rejections(self):
        class Leaky(G.Mock):
            name, deterministic = "leaky", False

            def complete(self, messages):
                return json.dumps({"text": "Contacto: juan.perez@example.com"}), {}
        m = G.run(self.ctx, self.data, Path(self.tmp.name) / "t2", Leaky(), limit=3, log=lambda *_: None)
        self.assertEqual(m["counts"]["notes"], {"accepted": 0, "rejected": 3, "blocked": 0})
        self.assertEqual({r["note_text"] for r in _rows(self.data / "notes.csv")}, {""})

    def test_document_without_root_key_in_text_table(self):
        bad = NOTES.replace("| pid | integer | FK | patient | |\n", "")
        self.ctx.write_text(TOY + bad, encoding="utf-8")
        with self.assertRaises(G.TextSpecError):
            G.Plan(__import__("datanex_fake.spec", fromlist=["parse_spec"]).parse_spec(self.ctx))


if __name__ == "__main__":
    unittest.main()
