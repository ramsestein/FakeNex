"""datanex_fake.trino_export.check_text_refs on small hand-written fixtures (never on the versioned data/text, which belongs to the
default dataset), and the export CLI defaults."""
import ast
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from datanex_fake import trino_export as TE

DEMOGRAPHICS = "patient_ref,birth_date,sex,natio_ref\n1,1950-03-04,2,ESP\n2,1980-01-01,1,MAR\n"
EPISODES = ("patient_ref,episode_ref,episode_type_ref,start_date,end_date\n"
            "1,10,HOSP,2021-05-01 10:00:00,2021-05-08 12:00:00\n"
            "1,11,AM,2022-01-10 09:00:00,\n"  # open episode (no end)
            "2,20,HOSP_IQ,2023-02-01 08:00:00,2023-02-05 08:00:00\n")
# provisions: an imaging request (category 6) of episode 20 placed 12 days before it (the pre-operative CT case), with a line
# break inside its description; an imaging request inside episode 10; a non-imaging provision (category 1) inside episode 20.
PROVISIONS = ("patient_ref,episode_ref,prov_descr,category,start_date\n"
              '2,20,"TC abdominal\n",6,2023-01-20 11:00:00\n'
              "1,10,Rx torax,6,2021-05-02 09:00:00\n"
              "2,20,Interconsulta,1,2023-02-02 10:00:00\n")


def report(**kw):
    r = {"id": 1, "version": 1, "creation_date": "2021-05-08", "type": "IA_ALTA", "patient_ref": 1, "episode_ref": 10,
         "demographic_data": {"birth_date": "1950-03-04", "sex": "2", "nation": "ESP"}, "sections": []}
    dd = kw.pop("demographic_data", {})
    r.update(kw)
    r["demographic_data"] = dict(r["demographic_data"], **dd)
    return json.dumps(r)


P2 = {"birth_date": "1980-01-01", "sex": "1", "nation": "MAR"}


class CheckTextRefsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "demographics.csv").write_text(DEMOGRAPHICS, encoding="utf-8")
        (self.d / "episodes.csv").write_text(EPISODES, encoding="utf-8")
        (self.d / "provisions.csv").write_text(PROVISIONS, encoding="utf-8", newline="")

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, *lines):
        p = self.d / "reports.jsonl"
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        TE.check_text_refs(self.d, p)

    def assertRejected(self, line, reason):
        with self.assertRaises(SystemExit, msg=reason) as cm:
            self.check(report(), line)
        msg = str(cm.exception)
        self.assertIn("1 text reports", msg, reason)
        self.assertIn(reason + ": 1", msg, reason)

    def test_matching_reports_pass_and_blank_lines_are_skipped(self):
        self.check(report(), "", "   ", report(creation_date="2021-05-01", type="IA_VAL_INI"),
                   report(episode_ref=11, creation_date="2024-06-01", type="IA_INTR"),  # open episode: no upper bound
                   report(patient_ref=2, episode_ref=20, creation_date="2023-02-05", type="IQ", demographic_data=P2),
                   report(creation_date="2021-05-02", type="IR_IMAGE"))

    def test_imaging_report_carries_the_date_of_an_imaging_request(self):
        # IR_IMAGE is dated by an imaging provisions row of its episode, which the generator can place outside the episode
        self.check(report(patient_ref=2, episode_ref=20, creation_date="2023-01-20", type="IR_IMAGE", demographic_data=P2))
        for day in ("2023-01-21",  # no provision that day
                    "2023-02-02",  # inside the episode, but that day's provision is not imaging (category 1)
                    "2023-02-03"):  # inside the episode, no provision at all
            self.assertRejected(report(patient_ref=2, episode_ref=20, creation_date=day, type="IR_IMAGE", demographic_data=P2),
                                "date of no imaging request")

    def test_each_kind_of_mismatch_is_reported(self):
        cases = (("unknown patient", report(patient_ref=3)),
                 ("episode missing or of another patient", report(episode_ref=20)),
                 ("birth date", report(demographic_data={"birth_date": "04.03.1950"})),  # the JSONL keeps ISO dates
                 ("sex", report(demographic_data={"sex": "1"})),
                 ("nation", report(demographic_data={"nation": "FRA"})),
                 ("creation_date not YYYY-MM-DD", report(creation_date="2021-05-08 10:00:00")),
                 ("date outside its episode", report(creation_date="2021-05-09")),
                 ("date outside its episode", report(creation_date="2021-04-30", type="NOTA_CLIN")))
        for reason, line in cases:
            self.assertRejected(line, reason)

    def test_counts_every_bad_report(self):
        with self.assertRaises(SystemExit) as cm:
            self.check(report(patient_ref=3), report(demographic_data={"sex": "-1"}), report())
        self.assertIn("2 text reports", str(cm.exception))


class CliTests(unittest.TestCase):
    def test_text_defaults_to_the_versioned_copy(self):
        with mock.patch.object(TE, "export", return_value={}) as ex, mock.patch("builtins.print"):
            TE.main([])
        self.assertEqual(ex.call_args[0][2], "data/text")

    def test_every_import_is_used(self):
        tree = ast.parse(Path(TE.__file__).read_text(encoding="utf-8"))
        imported = {(a.asname or a.name).split(".")[0] for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertEqual(imported - used, set())


if __name__ == "__main__":
    unittest.main()
