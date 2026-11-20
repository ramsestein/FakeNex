"""Regression tests for the text-pipeline fixes of the internal review of November 2026 (P1-P4, T1-T8,
the low-severity text items and the dead code of text/).

Everything here is offline: the pipeline only runs with the mock backend or with in-process fake backends, the Phase 1
tables are a tiny hand-written fixture (so the tests do not depend on the simulator) and the seed documents are
synthetic strings written to temporary folders.
"""
import csv
import json
import os
import shutil
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from datanex_fake.text import audit, pipeline, prompts, style
from datanex_fake.text import facts as F
from datanex_fake.text.llm import Mock
from datanex_fake.text.style import SeedIndex, build_profile, read_seeds

META = {"birth_date": "1950-03-04", "sex": "2"}
FACTS = {"episodio": {"exitus": False}, "diagnostico_principal": {"codigo": "I50.9", "descripcion": "Insuficiencia cardiaca"}}
CREA, HB, CRP = F.KEY_LABS[0], F.KEY_LABS[1], F.KEY_LABS[3]


def no_seeds():
    """An existing but empty seed folder (no seed rules)."""
    return tempfile.TemporaryDirectory()


def audit_text(text, facts=FACTS, meta=META):
    with no_seeds() as d:
        return audit.audit_report({"A": text}, facts, meta, SeedIndex(d))


# ----------------------------------------------------------------------------------------------- Phase 1 fixture
def _write(d, table, cols, rows):
    with open(Path(d) / (table + ".csv"), "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        w.writerows(rows)


def write_fixture(d):
    """Two patients, four episodes.  Episode 5001 (HOSP_IQ, 10-20 Jan 2019, death) has a surgery on 12 Jan, an ICU stay
    from day 5, labs / drugs / cultures before and after the surgery, and the patient has health issues that start or
    end before, during and after the stay."""
    _write(d, "demographics", ["patient_ref", "birth_date", "sex", "natio_ref"],
           [["1001", "1950-03-04", "2", "ESP"], ["1002", "1960-01-01", "1", "ESP"]])
    _write(d, "episodes", ["patient_ref", "episode_ref", "episode_type_ref", "start_date", "end_date"],
           [["1001", "5001", "HOSP_IQ", "2019-01-10 08:00:00", "2019-01-20 10:00:00"],
            ["1001", "5002", "AM", "2019-03-01 09:00:00", "2019-03-01 10:00:00"],
            ["1002", "5003", "HOSP", "2020-05-01 12:00:00", "2020-05-04 12:00:00"],
            ["1002", "5004", "HOSP", "2021-02-01 12:00:00", "2021-02-02 06:00:00"]])
    _write(d, "diagnostics", ["patient_ref", "episode_ref", "class", "code", "diag_descr", "poa"],
           [["1001", "5001", "P", "I50.9", "Insuficiencia cardiaca", "Y"],
            ["1001", "5001", "S", "E11.9", "Diabetes mellitus tipo 2", "Y"],
            ["1001", "5001", "S", "J95.89", "Complicacion respiratoria postoperatoria", "N"],
            ["1001", "5002", "A", "K21.9", "Reflujo gastroesofagico", "-"],
            ["1002", "5003", "P", "J18.9", "Neumonia", "Y"],
            ["1002", "5004", "P", "N39.0", "Infeccion urinaria", "Y"]])
    _write(d, "procedures", ["patient_ref", "episode_ref", "descr", "start_date"],
           [["1001", "5001", "Ecocardiografia", "2019-01-11 10:00:00"], ["1001", "5001", "Traqueostomia", "2019-01-17 10:00:00"]])
    _write(d, "surgery", ["patient_ref", "episode_ref", "surgery_ref", "surgery_code_descr", "start_date", "end_date"],
           [["1001", "5001", "S1", "colecistectomia laparoscopica", "2019-01-12 10:00:00", "2019-01-12 11:30:00"]])
    _write(d, "surgery_timestamps", ["patient_ref", "episode_ref", "surgery_ref", "event_label", "event_timestamp"],
           [["1001", "5001", "S1", "ENTRADAQ", "2019-01-12 09:50:00"], ["1001", "5001", "S1", "SORTIDAQ", "2019-01-12 11:40:00"]])
    _write(d, "labs", ["patient_ref", "episode_ref", "extrac_date", "lab_descr", "result_num", "units"],
           [["1001", "5001", "2019-01-10 09:00:00", CREA, "1.1", "mg/dL"],   # within 6 h of admission
            ["1001", "5001", "2019-01-11 06:00:00", HB, "12.5", "g/dL"],     # within 24 h
            ["1001", "5001", "2019-01-11 12:00:00", CREA, "1.3", "mg/dL"],   # after "now" of a day-1 note
            ["1001", "5001", "2019-01-12 08:00:00", CREA, "1.4", "mg/dL"],   # before the end of the surgery
            ["1001", "5001", "2019-01-15 08:00:00", CRP, "180", "mg/L"],     # first CRP of the episode, on day 5
            ["1001", "5001", "2019-01-16 08:00:00", CREA, "2.9", "mg/dL"]])  # after the surgery
    _write(d, "prescriptions", ["patient_ref", "episode_ref", "drug_descr", "start_drug_date"],
           [["1001", "5001", "FUROSEMIDA 40 MG COMP", "2019-01-10 09:00:00"],
            ["1001", "5001", "CEFAZOLINA 2 G VIAL", "2019-01-12 09:30:00"],
            ["1001", "5001", "MEROPENEM 1 G VIAL", "2019-01-16 10:00:00"]])
    _write(d, "micro", ["patient_ref", "episode_ref", "extrac_date", "res_date", "mue_descr", "micro_descr", "positive"],
           [["1001", "5001", "2019-01-10 10:00:00", "2019-01-11 10:00:00", "Hemocultivo", "Escherichia coli", "X"],
            ["1001", "5001", "2019-01-16 10:00:00", "2019-01-18 10:00:00", "Esputo", "Pseudomonas aeruginosa", "X"]])
    _write(d, "health_issues", ["patient_ref", "snomed_descr", "start_date", "end_date"],
           [["1001", "Hipertension arterial", "2005-01-01 00:00:00", ""],
            ["1001", "Cardiopatia isquemica", "2024-09-23 00:00:00", ""],
            ["1001", "Fractura de cadera", "2018-12-01 00:00:00", "2019-06-01 00:00:00"],
            ["1001", "Neumonia previa", "2010-01-01 00:00:00", "2010-02-01 00:00:00"]])
    _write(d, "care_levels", ["patient_ref", "episode_ref", "care_level_type_ref", "start_date", "end_date"],
           [["1001", "5001", "WARD", "2019-01-10 08:00:00", "2019-01-15 08:00:00"],
            ["1001", "5001", "ICU", "2019-01-15 08:00:00", "2019-01-18 08:00:00"],
            ["1001", "5001", "WARD", "2019-01-18 08:00:00", "2019-01-20 10:00:00"]])
    _write(d, "adm_disch", ["patient_ref", "episode_ref", "mot_type", "mot_descr"],
           [["1001", "5001", "END", "Exitus"], ["1002", "5003", "END", "Alta a domicilio"], ["1002", "5004", "END", "Alta a domicilio"]])
    _write(d, "provisions", ["patient_ref", "episode_ref", "category", "prov_descr", "start_date", "ou_med_ref_order"],
           [["1001", "5001", "6", "Radiografia de torax\n", "2019-01-10 10:00:00", "URG"],
            ["1001", "5002", "1", "Consulta", "2019-03-01 09:00:00", "DIG"]])
    _write(d, "rc", ["patient_ref", "result_date", "rc_sap_ref", "result_num"],
           [["1001", "2019-01-10 09:00:00", c, v] for c, v in (("TEMP", "37.2"), ("PULSIOX", "95"), ("TAS", "120"), ("FC", "80"), ("FR", "16"))]
           + [["1001", "2019-01-20 08:00:00", "TEMP", "36.8"], ["1002", "2020-05-01 13:00:00", "TEMP", "38.5"]])


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.data = Path(cls._tmp.name) / "csv"
        cls.data.mkdir()
        write_fixture(cls.data)
        cls.fx = F.Facts(str(cls.data))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()


# ----------------------------------------------------------------------------------------------------- privacy
class PrivacyTests(unittest.TestCase):
    SEED = ("HOSPITAL CLÍNIC\nINFORME DE ALTA\nCURSO CLÍNICO\nPaciente con HTA y DM2 en seguimiento por GARCÍA, ECG sin "
            "cambios.\nPAGE BREAK\nFirmado PÉREZ, colegiado.\n")

    def seeds(self, n, text=None):
        d = tempfile.TemporaryDirectory()
        for i in range(n):
            Path(d.name, "s%d.txt" % i).write_text((text or self.SEED) + "Documento %d.\n" % i + "palabra " * (20 * i), encoding="utf-8")
        return d

    def test_p1_upper_case_surnames_and_artefacts_are_not_abbreviations(self):
        with self.seeds(6) as d:
            ab = build_profile(d)["abbreviations"]
        self.assertEqual(ab, ["CLÍNIC", "ECG", "HTA"])  # allowlisted, in >= 5 documents; the centre name on purpose
        for w in ("GARCÍA", "PÉREZ", "PAGE", "BREAK", "DE", "ALTA", "CURSO"):
            self.assertNotIn(w, ab)

    def test_p1_surnames_never_reach_the_prompt(self):
        with self.seeds(6) as d:
            msgs, _ = prompts.build_messages("IA_ALTA", FACTS, build_profile(d))
        user = msgs[1]["content"]
        self.assertIn("CLÍNIC", user)
        for w in ("GARCÍA", "PÉREZ", "PAGE", "BREAK"):
            self.assertNotIn(w, user)

    def test_p1_allowlist_is_well_formed(self):
        self.assertIn("CLÍNIC", style.CLINICAL_ABBR)
        for a in style.CLINICAL_ABBR:
            self.assertTrue(style.ABBR.fullmatch(a), a)
        for name in ("ANA", "EVA", "MIR", "MAS", "BAS", "GARCÍA", "PÉREZ", "PAGE", "BREAK", "DE", "ALTA", "CURSO"):
            self.assertNotIn(name, style.CLINICAL_ABBR)

    def test_p1_prompt_audit_blocks_a_non_allowlisted_abbreviation(self):
        with no_seeds() as d:
            prof = {"abbreviations": ["HTA", "GARCÍA"]}
            msgs, _ = prompts.build_messages("IA_ALTA", FACTS, prof)
            self.assertIn("prompt:abbreviation_not_allowlisted", audit.audit_prompt(msgs, SeedIndex(d), "1950-03-04"))
            msgs, _ = prompts.build_messages("IA_ALTA", FACTS, {"abbreviations": ["HTA", "CLÍNIC"]})
            self.assertEqual(audit.audit_prompt(msgs, SeedIndex(d), "1950-03-04"), [])

    def test_p2_titles_in_capitals_are_caught(self):
        for s in ("DR. GARCIA", "DRA. PÉREZ", "Dra. López", "dr. García", "Dr.García", "SR. MARTÍNEZ", "Sra. Puig"):
            self.assertIn("person_title", audit.scan_pii("Valorado por %s en planta." % s), s)

    def test_p2_no_new_false_positives(self):
        for s in ("DRENAJE pleural", "Dr de guardia", "SRA renal", "el doctor de guardia", "drenaje por la DRA",
                  "Se pauta DONEPEZILO", "Sin incidencias."):
            self.assertNotIn("person_title", audit.scan_pii(s), s)

    def test_p2_upper_case_centre_passes_on_purpose(self):
        self.assertNotIn("real_centre", audit.scan_pii("Ingreso a cargo de CLÍNIC."))
        self.assertIn("real_centre", audit.scan_pii("Trasladado al Hospital Clínic."))

    def test_p3_lengths_are_aggregates_of_k_documents(self):
        with self.seeds(5) as d:
            docs = read_seeds(d)
            prof = build_profile(d)
        lengths = sorted(len(x["text"].split()) for x in docs)
        self.assertNotIn(prof["words"]["p10"], lengths)
        self.assertEqual(prof["words"]["p10"] % 10, 0)
        self.assertEqual(set(prof["words"]), {"p10", "p50"})

    def test_p3_manifest_has_no_per_document_hashes_nor_headings(self):
        with self.seeds(6) as d:
            prof = build_profile(d)
            docs = read_seeds(d)
        blob = json.dumps(prof)
        for x in docs:
            self.assertNotIn(x["id"], blob)
        self.assertNotIn("headings", prof)
        self.assertNotIn("doc_ids", prof)
        self.assertEqual(len(prof["seed_set_id"]), 16)
        self.assertEqual(set(docs[0]), {"id", "text"})  # the unused "name" is gone

    def test_p4_failure_codes_do_not_quote_report_text(self):
        fails, _ = audit_text("Insuficiencia cardiaca I50.9. Furosemida 180 mg y 77 mg/dl.")
        codes = [f for f in fails if f.startswith("number_not_in_facts")]
        self.assertEqual(codes, ["number_not_in_facts:2"])


# --------------------------------------------------------------------------------------------- prompt template
class TemplateHashTests(unittest.TestCase):
    def test_t1_hash_covers_type_descr_layout_and_length_rules(self):
        h0 = prompts.template_hash()
        old = prompts.TYPE_DESCR["NOTA_CLIN"]
        prompts.TYPE_DESCR["NOTA_CLIN"] = "otra cosa"
        try:
            self.assertNotEqual(prompts.template_hash(), h0)
        finally:
            prompts.TYPE_DESCR["NOTA_CLIN"] = old
        self.assertEqual(prompts.template_hash(), h0)
        for name, value in (("LEN_LO_FACTOR", 1.2), ("LEN_HI_SLACK", 61), ("USER_TEMPLATE", prompts.USER_TEMPLATE + " ")):
            old = getattr(prompts, name)
            setattr(prompts, name, value)
            try:
                self.assertNotEqual(prompts.template_hash(), h0, name)
            finally:
                setattr(prompts, name, old)


# ------------------------------------------------------------------------------------------------- fact sheets
class FactsTests(Fixture):
    def test_t2_antecedentes_are_the_issues_active_at_admission(self):
        f, _, _ = self.fx.build("IA_ALTA", "5001")
        self.assertEqual(f["paciente"]["antecedentes"], ["Fractura de cadera", "Hipertension arterial"])

    def test_t3_surgical_report_is_cut_at_the_surgery(self):
        f, _, meta = self.fx.build("IQ", "5001")
        self.assertEqual(meta["creation_date"], "2019-01-12")
        self.assertNotIn("exitus", f["episodio"])
        self.assertNotIn("alta", f["episodio"])
        self.assertNotIn("motivo_fin", f["episodio"])
        crea = [a for a in f["analitica"] if a["parametro"] == CREA][0]
        self.assertEqual(crea["ultima"], 1.4)
        self.assertNotIn(CRP, [a["parametro"] for a in f["analitica"]])
        self.assertEqual(f["tratamiento"], ["CEFAZOLINA 2 G VIAL", "FUROSEMIDA 40 MG COMP"])
        self.assertEqual([m["microorganismo"] for m in f["microbiologia"]], ["Escherichia coli"])
        self.assertEqual(f["procedimientos"], ["Ecocardiografia"])
        self.assertEqual([d["codigo"] for d in f["diagnosticos_secundarios"]], ["E11.9"])
        self.assertEqual(len(f["cirugia"]), 1)
        self.assertEqual(f["cirugia"][0]["minutos_en_quirofano"], 110)
        # the surgeon's report must not be required to mention the later death
        with no_seeds() as d:
            fails, _ = audit.audit_report({"A": "I50.9 Insuficiencia cardiaca."}, f, meta, SeedIndex(d))
        self.assertEqual(fails, [])

    def test_bajas_course_note_only_knows_the_past(self):
        f, _, meta = self.fx.build("NOTA_CLIN", "5001", 1)
        self.assertEqual(meta["creation_date"], "2019-01-11")
        self.assertEqual(f["uci_dias"], 0)
        self.assertEqual(f["tratamiento"], ["FUROSEMIDA 40 MG COMP"])
        self.assertEqual([d["codigo"] for d in f["diagnosticos_secundarios"]], ["E11.9"])
        f6, _, _ = self.fx.build("NOTA_CLIN", "5001", 6)  # now = 16 Jan 08:00: one ICU day so far
        self.assertEqual(f6["uci_dias"], 1.0)

    def test_bajas_initial_assessment_uses_the_admission_labs(self):
        f, _, _ = self.fx.build("IA_VAL_INI", "5001")
        got = {a["parametro"]: a["primera"] for a in f["analitica_ingreso"]}
        self.assertEqual(got, {CREA: 1.1, HB: 12.5})

    def test_bajas_source_refs_list_provisions(self):
        _, refs, _ = self.fx.build("IR_IMAGE", "5001")
        self.assertEqual(refs["tables"]["provisions"], 1)
        _, refs, _ = self.fx.build("NOTA_CLIN", "5001", 1)
        self.assertEqual(refs["labs_rows"], 2)  # rows inside the note's window (of 6 in the episode)

    def test_t7_every_type_has_limit_mode_candidates(self):
        got = {k: self.fx.candidates(k) for k in prompts.SECTIONS}
        self.assertEqual(got["IA_VAL_INI"], ["5001", "5003", "5004"])
        self.assertEqual(got["NOTA_CLIN"], [("5001", 10), ("5003", 3)])
        self.assertEqual(got["IA_INTR"], ["5002"])

    def test_t7_make_jobs_limit_and_per_patient_honour_types(self):
        import random
        a = Namespace(per_patient=0, types=["NOTA_CLIN", "IA_INTR"], limit=5, patients=10, max_course=1, allow_short=False)
        jobs = pipeline.make_jobs(a, self.fx, random.Random(1))
        self.assertEqual(sorted((k, e) for k, e, _ in jobs), [("IA_INTR", "5002"), ("NOTA_CLIN", "5001"), ("NOTA_CLIN", "5003")])
        for k, e, day in jobs:
            if k == "NOTA_CLIN":
                self.assertTrue(1 <= day <= dict(self.fx.candidates("NOTA_CLIN"))[e])
        a = Namespace(per_patient=2, types=["IA_ALTA"], limit=5, patients=10, max_course=1, allow_short=True)
        jobs = pipeline.make_jobs(a, self.fx, random.Random(1))
        self.assertTrue(jobs)
        self.assertEqual({k for k, _, _ in jobs}, {"IA_ALTA"})


# --------------------------------------------------------------------------------------------------- audit rules
class AuditRuleTests(unittest.TestCase):
    def test_t8_percentages_are_checked(self):
        facts = dict(FACTS, constantes_ultimas_24h={"saturacion_O2_min_pct": 93})
        for txt in ("Sat O2 41 %.", "Sat O2 41%.", "(Sat O2 41 %)"):
            fails, _ = audit_text("Insuficiencia cardiaca I50.9. " + txt, facts)
            self.assertIn("number_not_in_facts:1", fails, txt)
        fails, _ = audit_text("Insuficiencia cardiaca I50.9. Sat O2 93 %.", facts)
        self.assertEqual(fails, [])

    def test_t8_accented_allergy_words_are_caught(self):
        for txt in ("Alérgica a penicilina.", "alérgico a AINE", "Alergia a látex."):
            self.assertIn("ungrounded_allergy", audit_text("Insuficiencia cardiaca I50.9. " + txt)[0], txt)
        facts = dict(FACTS, alergias=["Alérgica a penicilina"])
        self.assertNotIn("ungrounded_allergy", audit_text("I50.9. Alérgica a penicilina.", facts)[0])

    def test_bajas_longer_negations_of_death(self):
        for txt in ("No se produjo exitus.", "Sin riesgo de fallecimiento.", "No se ha producido el exitus."):
            self.assertNotIn("death_contradiction", audit_text("Insuficiencia cardiaca I50.9. " + txt)[0], txt)
        died = dict(FACTS, episodio={"exitus": True})
        for txt in ("No procede seguimiento por exitus.", "No procede seguimiento tras el exitus.", "Exitus el día 20."):
            self.assertNotIn("death_not_mentioned", audit_text("Insuficiencia cardiaca I50.9. " + txt, died)[0], txt)

    def test_bajas_dosing_is_not_an_address(self):
        for s in ("Paracetamol 1 g c/ 8 h", "Enoxaparina 40 mg c/ 24 h", "Omeprazol 20 mg c/día", "c/8h"):
            self.assertNotIn("postcode_addr", audit.scan_pii(s), s)
        for s in ("C/ Villarroel 170", "Calle Mayor 3", "CP 08036", "C.P. 08036"):
            self.assertIn("postcode_addr", audit.scan_pii(s), s)

    def test_bajas_birth_date_needs_digit_boundaries(self):
        self.assertNotIn("birth_date", audit.scan_pii("Control el 14/3/1950.", "1950-03-04"))
        self.assertIn("birth_date", audit.scan_pii("Nacida el 4/3/1950.", "1950-03-04"))
        with no_seeds() as d:
            msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "Hechos (JSON):\n{\"f\": \"14/3/1950\"}"}]
            self.assertEqual(audit.audit_prompt(msgs, SeedIndex(d), "1950-03-04"), [])

    def test_bajas_decimal_with_leading_zero(self):
        facts = dict(FACTS, analitica=[{"parametro": "x", "ultima": 0.15}])
        self.assertEqual(audit_text("I50.9 Insuficiencia cardiaca. Troponina 0,150 ng/ml.", facts)[0], [])
        facts = dict(FACTS, analitica=[{"parametro": "x", "ultima": 1200}])
        self.assertEqual(audit_text("I50.9 Insuficiencia cardiaca. Valor 1.200 mg/l.", facts)[0], [])


# ---------------------------------------------------------------------------------------------- pipeline runs
class FakeBackend:
    """In-process backend: replies come from a list of callables (one per call)."""
    name, model, deterministic = "fake", "fake-1", False

    def __init__(self, replies):
        self.replies = list(replies)

    def complete(self, messages):
        return self.replies.pop(0)(messages)


def mock_reply(usage):
    return lambda m: (Mock().complete(m)[0], usage)


class PipelineTests(Fixture):
    def setUp(self):
        self._out = tempfile.TemporaryDirectory()
        self._seeds = tempfile.TemporaryDirectory()
        self.out = Path(self._out.name)
        self._orig_backend = getattr(pipeline, "make_backend", None)

    def tearDown(self):
        if self._orig_backend is not None:
            pipeline.make_backend = self._orig_backend
        self._out.cleanup()
        self._seeds.cleanup()

    def argv(self, *extra, seeds=None):
        return ["--data", str(self.data), "--seeds", seeds or self._seeds.name, "--out", str(self.out), "--backend", "mock",
                "--workers", "2", "--passes", "1", *extra]

    def lines(self, name):
        p = self.out / name
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def test_t4_resume_with_other_types_does_not_duplicate(self):
        pipeline.main(self.argv("--types", "IA_ALTA", "IQ", "--limit", "2"))
        # One more type in front shifts every report id by one position.
        pipeline.main(self.argv("--types", "IR_IMAGE", "IA_ALTA", "IQ", "--limit", "2", "--resume"))
        rows = self.lines("clinical_reports_gestor.jsonl")
        keys = [(r["type"], r["episode_ref"]) for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        self.assertEqual(sorted(k[0] for k in keys), ["IA_ALTA", "IA_ALTA", "IQ", "IR_IMAGE"])
        self.assertTrue(all("day" in r for r in self.lines("reports_audit.jsonl")))

    def test_t4_resume_does_not_skip_a_job_whose_id_was_taken(self):
        # IQ and IR_IMAGE have one candidate each, so both runs draw the same first report id.
        pipeline.main(self.argv("--types", "IQ", "--limit", "1"))
        pipeline.main(self.argv("--types", "IR_IMAGE", "--limit", "1", "--resume"))
        rows = self.lines("clinical_reports_gestor.jsonl")
        self.assertEqual(sorted(r["type"] for r in rows), ["IQ", "IR_IMAGE"])
        self.assertEqual(len({r["id"] for r in rows}), 2)

    def test_t5_deterministic_problems_are_not_retried_and_fresh_runs_reset_attempts(self):
        seeds = Path(self._seeds.name)
        (seeds / "s.txt").write_text("Tipo de documento: informe de prueba de imagen. Secciones.", encoding="utf-8")
        argv = self.argv("--types", "IR_IMAGE", "--limit", "5")
        argv[argv.index("--passes") + 1] = "3"
        self.assertEqual(pipeline.main(argv), 2)
        self.assertEqual(self.lines("reports_audit_attempts.jsonl"), [])
        pipeline.main(self.argv("--types", "IR_IMAGE", "--limit", "5", "--resume"))
        self.assertTrue(self.lines("reports_audit_attempts.jsonl"))
        pipeline.main(self.argv("--types", "IR_IMAGE", "--limit", "5"))
        self.assertEqual(self.lines("reports_audit_attempts.jsonl"), [])

    def test_t5_passes_is_the_total_and_stops_when_nothing_is_retryable(self):
        calls, orig = [], pipeline._run
        seq = [(0, 3), (0, 1), (0, 0), (0, 0)]
        pipeline._run = lambda ns: (calls.append(ns.resume), seq.pop(0))[1]
        try:
            argv = self.argv()
            argv[argv.index("--passes") + 1] = "3"
            pipeline.main(argv)
            self.assertEqual(calls, [False, True, True])
            calls.clear()
            seq[:] = [(2, 0)]
            self.assertEqual(pipeline.main(argv), 2)
            self.assertEqual(calls, [False])
        finally:
            pipeline._run = orig

    def test_t6_null_content_is_retried_and_usage_accumulates(self):
        u1 = {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10}
        u2 = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        be = FakeBackend([lambda m: (None, u1), mock_reply(u2)])
        pipeline.make_backend = lambda a: be
        pipeline.main(self.argv("--types", "IR_IMAGE", "--limit", "1", "--workers", "1"))
        rec = self.lines("reports_audit.jsonl")[0]
        self.assertEqual(rec["status"], "accepted")
        self.assertEqual(rec["usage"]["total_tokens"], 25)
        self.assertEqual(rec["llm_calls"], 2)
        self.assertEqual(len(rec["response_sha256_all"]), 2)

    def test_t6_error_record_keeps_provenance(self):
        def boom(m):
            raise RuntimeError("DeepSeek HTTP 503")
        be = FakeBackend([lambda m: ("no es json", {"total_tokens": 7}), boom])
        pipeline.make_backend = lambda a: be
        pipeline.main(self.argv("--types", "IR_IMAGE", "--limit", "1", "--workers", "1"))
        rec = self.lines("reports_audit.jsonl")[0]
        self.assertEqual(rec["status"], "error")
        self.assertEqual(rec["failures"], ["RuntimeError"])
        self.assertEqual(rec["model"], "fake-1")
        self.assertIn("prompt_sha256", rec)
        self.assertEqual(rec["usage"]["total_tokens"], 7)

    def test_t7_cli_validates_types(self):
        with self.assertRaises(SystemExit):
            pipeline.main(self.argv("--types", "NOTA"))
        pipeline.main(self.argv("--types", "NOTA_CLIN", "IA_INTR", "--limit", "5"))
        self.assertEqual(sorted(r["type"] for r in self.lines("clinical_reports_gestor.jsonl")), ["IA_INTR", "NOTA_CLIN", "NOTA_CLIN"])

    def test_bajas_misspelt_seeds_folder_is_an_error(self):
        with self.assertRaises(SystemExit):
            pipeline.main(self.argv("--types", "IA_ALTA", seeds=str(self.out / "no_such_folder")))
        argv = [a for a in self.argv("--types", "IA_ALTA") if a not in ("--seeds", self._seeds.name)] + ["--no-seeds"]
        self.assertEqual(pipeline.main(argv), 0)

    def test_synthetic_seeds_give_a_profile_but_no_seed_audit(self):
        # Seeds made of earlier synthetic reports (the reports of a first run) share every phrase with the new reports: the
        # seed rules would reject them all, --seeds-synthetic keeps the profile and skips those rules.
        argv = [a for a in self.argv("--types", "IA_ALTA", "--limit", "2") if a not in ("--seeds", self._seeds.name)]
        pipeline.main(argv + ["--no-seeds"])
        texts = ["\n\n".join(s["section_text"] for s in r["sections"]) for r in self.lines("clinical_reports_gestor.jsonl")]
        self.assertEqual(len(texts), 2)
        for i in range(6):
            Path(self._seeds.name, "s%d.txt" % i).write_text(texts[i % 2], encoding="utf-8")
        shutil.rmtree(self.out)
        pipeline.main(self.argv("--types", "IA_ALTA", "--limit", "2"))
        audited = [r["status"] for r in self.lines("reports_audit.jsonl")]
        self.assertNotIn("accepted", audited)  # the real-seed audit rejects or blocks the copies
        shutil.rmtree(self.out)
        pipeline.main(self.argv("--types", "IA_ALTA", "--limit", "2", "--seeds-synthetic"))
        self.assertEqual([r["status"] for r in self.lines("reports_audit.jsonl")], ["accepted", "accepted"])
        man = json.loads((self.out / "run_manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(man["seed_docs"]["synthetic"])
        self.assertEqual(man["style_profile"]["n_docs"], 6)
        self.assertIn("p10", man["style_profile"]["words"])

    def test_style_profile_file_is_rechecked_and_used(self):
        # An old-format profile inside a manifest: per-document ids, p90, headings and junk abbreviations must not survive.
        old = {"style_profile": {"n_docs": 15, "k_threshold": 5, "doc_ids": ["b", "a"], "words": {"p10": 168, "p50": 260, "p90": 687},
                                 "avg_sentence_words": 11.4, "headings": ["CURSO CLÍNICO"],
                                 "abbreviations": ["AAS", "BREAK", "CLÍNIC", "DE", "GARCÍA", "PAGE", "TC"]}}
        src = self.out / "old_manifest.json"
        src.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        prof = style.load_profile(src)
        self.assertEqual(prof["words"], {"p10": 170, "p50": 260})
        self.assertEqual(prof["abbreviations"], ["AAS", "CLÍNIC", "TC"])
        self.assertNotIn("headings", prof)
        self.assertNotIn("doc_ids", prof)
        self.assertEqual(prof, style.load_profile(src))
        argv = [a for a in self.argv("--types", "IA_ALTA", "--limit", "1") if a not in ("--seeds", self._seeds.name)]
        pipeline.main(argv + ["--no-seeds", "--style-profile", str(src)])
        man = json.loads((self.out / "run_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man["style_profile"], prof)
        self.assertEqual(man["style_profile_source"], str(src))
        self.assertEqual(man["seed_docs"]["n"], 0)  # no seed document was read in this run
        prompt = self.lines("reports_audit.jsonl")[0]
        self.assertEqual(prompt["status"], "accepted")
        with self.assertRaises(SystemExit):
            style.load_profile(self.out / "missing.json")

    def test_bajas_resume_without_previous_outputs(self):
        self.assertEqual(pipeline.main(self.argv("--types", "IA_ALTA", "--resume")), 0)
        self.assertEqual(len(self.lines("clinical_reports_gestor.jsonl")), 3)

    def test_bajas_resume_survives_a_kill(self):
        pipeline.main(self.argv("--types", "IA_ALTA", "IR_IMAGE"))
        rows = (self.out / "clinical_reports_gestor.jsonl").read_text(encoding="utf-8").splitlines()
        lost = json.loads(rows[0])
        # a hard kill: the first row never reached the disk and both files end in a truncated line
        (self.out / "clinical_reports_gestor.jsonl").write_text("\n".join(rows[1:]) + "\n{\"id\": 12", encoding="utf-8")
        with open(self.out / "reports_audit.jsonl", "a", encoding="utf-8") as fh:
            fh.write("{\"report_id\": 3")
        self.assertEqual(pipeline.main(self.argv("--types", "IA_ALTA", "IR_IMAGE", "--resume")), 0)
        got = self.lines("clinical_reports_gestor.jsonl")
        self.assertEqual(len(got), len(rows))
        self.assertIn((lost["type"], lost["episode_ref"]), {(r["type"], r["episode_ref"]) for r in got})

    def test_manifest_is_honest(self):
        pipeline.main(self.argv("--types", "IA_ALTA"))
        man = json.loads((self.out / "run_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man["params"]["types"], ["IA_ALTA"])
        self.assertNotIn("ids", man["seed_docs"])
        self.assertNotIn("headings", man["style_profile"])


if __name__ == "__main__":
    unittest.main()


class OpenAICompatibleBackendTests(unittest.TestCase):
    """--backend openai: any OpenAI-compatible server (cloud or local); DeepSeek's request is unchanged."""

    def _capture(self):
        import io
        import json as _json
        import urllib.request
        sent = []

        def fake(req, timeout=0):
            sent.append((req.full_url, dict(req.header_items()), _json.loads(req.data)))
            return io.BytesIO(_json.dumps({"choices": [{"message": {"content": "{}"}}], "usage": {}}).encode())
        orig = urllib.request.urlopen
        urllib.request.urlopen = fake
        self.addCleanup(setattr, urllib.request, "urlopen", orig)
        return sent

    def test_local_server_without_key(self):
        from datanex_fake.text.llm import OpenAICompatible
        sent = self._capture()
        with tempfile.TemporaryDirectory() as d:
            be = OpenAICompatible("llama3.1", "http://localhost:11434/v1/", env_path=str(Path(d) / "none.env"),
                                  key_env="FAKENEX_TEST_NO_SUCH_KEY")
        be.complete([{"role": "user", "content": "x"}])
        url, headers, payload = sent[0]
        self.assertEqual(url, "http://localhost:11434/v1/chat/completions")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(payload["model"], "llama3.1")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertNotIn("thinking", payload)
        self.assertEqual(be.name, "openai")

    def test_key_and_json_mode_off(self):
        from datanex_fake.text.llm import OpenAICompatible
        sent = self._capture()
        os.environ["FAKENEX_TEST_KEY"] = "secret"
        self.addCleanup(os.environ.pop, "FAKENEX_TEST_KEY", None)
        be = OpenAICompatible("gpt-x", "https://example.org/v1/chat/completions", key_env="FAKENEX_TEST_KEY",
                              json_mode=False)
        be.complete([{"role": "user", "content": "x"}])
        url, headers, payload = sent[0]
        self.assertEqual(url, "https://example.org/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer secret")
        self.assertNotIn("response_format", payload)

    def test_deepseek_request_unchanged(self):
        from datanex_fake.text.llm import DeepSeek
        sent = self._capture()
        os.environ["DEEPSEEK_API_KEY"] = "k"
        self.addCleanup(os.environ.pop, "DEEPSEEK_API_KEY", None)
        DeepSeek().complete([{"role": "user", "content": "x"}])
        url, _, payload = sent[0]
        self.assertEqual(url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(list(payload), ["model", "messages", "temperature", "max_tokens", "response_format", "thinking"])
        self.assertEqual(payload["model"], "deepseek-flash")

    def test_openai_needs_model_and_url(self):
        from datanex_fake.text.llm import OpenAICompatible
        with self.assertRaises(ValueError):
            OpenAICompatible(None, "http://localhost:8000/v1")
        with self.assertRaises(ValueError):
            OpenAICompatible("m", None)
