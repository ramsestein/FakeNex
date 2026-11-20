"""The context document as generation spec: rule language, composer, generic checks and the rule drafter."""
import csv
import hashlib
import tempfile
import textwrap
import unittest
from pathlib import Path

from datanex_fake import cli, rules as R
from datanex_fake.compose import ComposeError, compose, spec_is_native
from datanex_fake.describe import propose, write_rules
from datanex_fake.schema import parse_schema, tabular_schema
from datanex_fake.sim_model import SIM_COLUMNS
from datanex_fake.spec import parse_spec

ROOT = Path(__file__).resolve().parents[1]
CONTEXT = ROOT / "context_2026-09-09.txt"

TOY = textwrap.dedent("""\
    # Toy hospital

    ## Tables

    ### patients

    **Synthetic table:** `rows=patients`

    | Column | Type | Key | Description | Synthetic |
    |---|---|---|---|---|
    | pid | integer | PK | patient id | `seq(100)` |
    | sex | varchar |  | sex | `enum(F:55\\|M:45)` |
    | birth | date |  | birth date | `date(1930-01-01..2020-12-31)` |
    | region | varchar |  | region | `examples; null=0.1` |

    **Example rows (synthetic)**

    | pid | sex | birth | region |
    | --- | --- | --- | --- |
    | 100 | F | 1950-02-03 | North |
    | 101 | M | 1960-07-08 | South |

    ### visits

    **Synthetic table:** `rows=per(patients, 1..4)`

    | Column | Type | Key | Description | Synthetic |
    |---|---|---|---|---|
    | vid | integer | PK | visit id | |
    | pid | integer | FK | patient | |
    | start_ts | timestamp(3) |  | start | `timestamp(2020-01-01..2024-12-31)` |
    | end_ts | timestamp(3) |  | end | `after(start_ts, 1..48 h)` |
    | ward | varchar |  | ward | `pattern(W@#)` |
    | score | double |  | score | `normal(50, 10, 1); min=0; max=100` |

    ### lab_codes

    **Synthetic table:** `rows=20`

    | Column | Type | Key | Description | Synthetic |
    |---|---|---|---|---|
    | code | varchar | PK | code | `pattern(L###); unique` |

    ### results

    **Synthetic table:** `rows=per(visits, 0..3, p=0.5)`

    | Column | Type | Key | Description | Synthetic |
    |---|---|---|---|---|
    | vid | integer | FK | visit | |
    | pid | integer | FK | patient | `parent(pid)` |
    | code | varchar | FK | lab code | `ref(lab_codes.code)` |
    | value | double |  | value | `float(0..10, 2)` |
    """)


def _read(d, table):
    with open(Path(d) / (table + ".csv"), newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _digest(d):
    return {f.name: hashlib.md5(f.read_bytes()).hexdigest() for f in sorted(Path(d).glob("*.csv"))}


class RuleLanguage(unittest.TestCase):
    def test_terms(self):
        self.assertEqual(R.parse_rule("enum(a:3|b)").args, [["a", "b"], [3.0, 1.0]])
        self.assertEqual(R.parse_rule("int(1..5); null=0.2").null, 0.2)
        self.assertTrue(R.parse_rule("pattern(X##); unique").unique)
        r = R.parse_rule("after(a, 0..2 h)")
        self.assertEqual(r.args, ["a", 0.0, 7200.0])
        self.assertIsNone(R.parse_rule(""))

    def test_sim_or(self):
        r = R.parse_rule("sim or enum(x|y)")
        self.assertEqual((r.term, r.fallback.term), ("sim", "enum"))
        d = R.parse_directive("sim or rows=per(t, 1..2, p=0.5)")
        self.assertEqual((d.kind, d.fallback.kind, d.fallback.p), ("sim", "per", 0.5))

    def test_errors_name_the_rule(self):
        for bad in ("magic()", "int(5..1)", "enum()", "after(x, 1..2 weeks)", "int(1..2); nul=0.1", "sim or sim"):
            with self.assertRaises(R.RuleError, msg=bad):
                R.parse_rule(bad)
        for bad in ("rows=many", "rows=per(t, 3..1)"):
            with self.assertRaises(R.RuleError, msg=bad):
                R.parse_directive(bad)


class DataNexDocument(unittest.TestCase):
    def test_document_is_the_simulator_model(self):
        spec = parse_spec(CONTEXT)
        self.assertTrue(spec_is_native(spec))
        tab = tabular_schema(CONTEXT)
        self.assertEqual({t: tuple(c[0] for c in cols) for t, cols in tab.items()}, SIM_COLUMNS)

    def test_every_rule_and_directive_parses(self):
        spec = parse_spec(CONTEXT)
        for t in spec.values():
            if t.name == "clinical_reports_gestor":
                continue
            self.assertTrue(t.directive.startswith("sim or "), t.name)
            R.parse_directive(t.directive)
            for c in t.columns:
                self.assertTrue(c.rule.startswith("sim"), "%s.%s" % (t.name, c.name))
                R.parse_rule(c.rule)
            self.assertTrue(t.examples, t.name)

    def test_synthetic_column_does_not_change_the_schema(self):
        for cols in parse_schema(CONTEXT).values():
            for name, typ, key in cols:
                self.assertIn(key, ("", "PK", "FK"))
                self.assertNotIn("`", typ)

    def test_generic_engine_builds_the_whole_model_from_the_document(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(cli.main(["--out", d, "--patients", "60", "--engine", "generic"]), 0)
            self.assertEqual(len(list(Path(d).glob("*.csv"))), 30)
            pats = {r["patient_ref"] for r in _read(d, "demographics")}
            self.assertEqual(len(pats), 60)
            self.assertTrue({r["patient_ref"] for r in _read(d, "episodes")} <= pats)


class ToyDocument(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ctx = Path(self.tmp.name) / "toy.md"
        self.ctx.write_text(TOY, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, out, *extra):
        return cli.main(["--context", str(self.ctx), "--out", str(out), "--patients", "40", *extra])

    def test_rules_only(self):
        spec = parse_spec(self.ctx)
        self.assertFalse(spec_is_native(spec))
        out = Path(self.tmp.name) / "out"
        self.assertEqual(self.run_cli(out), 0)
        p = _read(out, "patients")
        self.assertEqual([r["pid"] for r in p], [str(i) for i in range(100, 140)])
        self.assertTrue({r["sex"] for r in p} <= {"F", "M"})
        self.assertTrue({r["region"] for r in p} <= {"North", "South", ""})
        v = _read(out, "visits")
        self.assertTrue(40 <= len(v) <= 160)
        self.assertEqual(len({r["vid"] for r in v}), len(v))
        self.assertTrue({r["pid"] for r in v} <= {r["pid"] for r in p})
        for r in v:
            self.assertLessEqual(r["start_ts"], r["end_ts"])
            self.assertRegex(r["ward"], r"^W[A-Z]\d$")
            self.assertTrue(0 <= float(r["score"]) <= 100)
        codes = [r["code"] for r in _read(out, "lab_codes")]
        self.assertEqual(len(set(codes)), 20)
        vis = {r["vid"]: r["pid"] for r in v}
        for r in _read(out, "results"):
            self.assertEqual(vis[r["vid"]], r["pid"])
            self.assertIn(r["code"], codes)

    def test_same_document_and_seed_same_files(self):
        a, b = Path(self.tmp.name) / "a", Path(self.tmp.name) / "b"
        self.run_cli(a, "--seed", "3")
        self.run_cli(b, "--seed", "3")
        self.assertEqual(_digest(a), _digest(b))

    def test_unknown_parent_is_reported(self):
        self.ctx.write_text(TOY.replace("rows=per(patients, 1..4)", "rows=per(nobody, 1..4)"), encoding="utf-8")
        with self.assertRaises(ComposeError):
            self.run_cli(Path(self.tmp.name) / "x")


class SimulatorMix(unittest.TestCase):
    """A document that reuses simulator tables under other names and adds columns: simulator + rules together."""

    DOC = textwrap.dedent("""\
        ## Tables

        ### persons

        **Synthetic table:** `sim(demographics)`

        | Column | Type | Key | Description | Synthetic |
        |---|---|---|---|---|
        | person_id | integer | PK | id | `sim(patient_ref)` |
        | sex | integer |  | sex | |
        | blood_group | varchar |  | new column | `enum(A|B|AB|O)` |

        ### stays

        **Synthetic table:** `sim(episodes)`

        | Column | Type | Key | Description | Synthetic |
        |---|---|---|---|---|
        | person_id | integer | FK | person | `sim(patient_ref)` |
        | stay_id | integer | PK | stay | `sim(episode_ref)` |
        | kind | varchar |  | type | `sim(episode_type_ref)` |
        | start_date | timestamp(3) |  | start | |

        ### notes

        **Synthetic table:** `rows=per(stays, 0..2)`

        | Column | Type | Key | Description | Synthetic |
        |---|---|---|---|---|
        | stay_id | integer | FK | stay | |
        | written | timestamp(3) |  | when | `after(start_date, 0..5 d)` |
        """)

    def test_mix(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = Path(d) / "mix.md"
            ctx.write_text(self.DOC.replace("A|B|AB|O", "A\\|B\\|AB\\|O"), encoding="utf-8")
            out = Path(d) / "out"
            self.assertEqual(cli.main(["--context", str(ctx), "--out", str(out), "--patients", "50"]), 0)
            persons = _read(out, "persons")
            self.assertGreaterEqual(len(persons), 50)
            self.assertTrue({r["blood_group"] for r in persons} <= {"A", "B", "AB", "O"})
            ids = {r["person_id"] for r in persons}
            stays = _read(out, "stays")
            self.assertTrue(stays and {r["person_id"] for r in stays} <= ids)
            notes = _read(out, "notes")
            self.assertTrue({r["stay_id"] for r in notes} <= {r["stay_id"] for r in stays})
            # after(start_date, ...) reads the parent stay's start_date, as notes has no start_date column
            start = {r["stay_id"]: r["start_date"] for r in stays}
            self.assertTrue(notes)
            for r in notes:
                self.assertGreaterEqual(r["written"], start[r["stay_id"]])


class Describe(unittest.TestCase):
    def test_roundtrip_on_toy_output(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = Path(d) / "toy.md"
            ctx.write_text(TOY, encoding="utf-8")
            out = Path(d) / "out"
            cli.main(["--context", str(ctx), "--out", str(out), "--patients", "300"])
            prop = propose(parse_spec(ctx), out, min_count=5)
            self.assertEqual(prop["visits"][0].split(",")[0], "rows=per(patients")
            self.assertTrue(prop["results"][0].startswith("rows=per(visits"))
            self.assertEqual(prop["results"][1]["pid"], "parent(pid)")
            self.assertEqual(prop["results"][1]["code"], "ref(lab_codes.code)")
            self.assertTrue(prop["patients"][1]["sex"].startswith("enum("))
            self.assertTrue(prop["visits"][1]["end_ts"].startswith("after(start_ts"))
            # a blank document (no Synthetic column) gets the column and the directives
            blank = Path(d) / "blank.md"
            text = "\n".join(l.rsplit("|", 2)[0] + "|" if l.startswith("|") and "Synthetic" not in l and "---|" not in l
                             and l.count("|") == 6 else l for l in TOY.split("\n"))
            blank.write_text(text, encoding="utf-8")
            write_rules(blank, prop, overwrite=True, dest=blank.with_suffix(".out.md"))
            re = parse_spec(blank.with_suffix(".out.md"))
            self.assertTrue(re["results"].directive.startswith("rows=per(visits"))
            self.assertEqual(re["results"].column("code").rule, "ref(lab_codes.code)")

    def test_enum_hides_rare_values(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = Path(d) / "c.md"
            ctx.write_text("## Tables\n\n### t\n\n| Column | Type | Key | Description |\n|---|---|---|---|\n"
                           "| x | varchar |  | x |\n", encoding="utf-8")
            (Path(d) / "t.csv").write_text("x\n" + "a\n" * 60 + "b\n" * 39 + "rare\n", encoding="utf-8")
            rule = propose(parse_spec(ctx), d, min_count=10)["t"][1]["x"]
            self.assertNotIn("rare", rule)
            self.assertTrue(rule.startswith("enum(a:"))


if __name__ == "__main__":
    unittest.main()
