import tempfile
import unittest
from pathlib import Path

from datanex_fake.text import audit
from datanex_fake.text.style import SeedIndex, build_profile

SEED = ("Paciente ingresado por cuadro de disnea progresiva con edemas en miembros inferiores y ortopnea. "
        "Se inicia tratamiento diurético intravenoso con buena respuesta clínica y diuresis adecuada. "
        "Referencia interna ZX9981234 del archivo.")
META = {"birth_date": "1950-03-04", "sex": "2"}
FACTS = {"episodio": {"exitus": False, "ingreso": "2022-01-10"}, "diagnostico_principal": {"codigo": "I50.9", "descripcion": "Insuficiencia cardiaca"}}
KEYS = ["MOTIV_CONS", "PROC_ACTL"]


def seeds(n):
    d = tempfile.TemporaryDirectory()
    for i in range(n):
        Path(d.name, "d%d.txt" % i).write_text(SEED + " Doc %d." % i, encoding="utf-8")
    return d


class TextAuditTests(unittest.TestCase):
    def test_profile_hidden_below_k(self):
        with seeds(3) as d:
            p = build_profile(d)
            self.assertEqual(p["n_docs"], 3)
            self.assertIsNone(p["words"])
            self.assertEqual(p["abbreviations"], [])

    def test_profile_has_no_seed_text(self):
        with seeds(6) as d:
            blob = str(build_profile(d))
            self.assertIsNotNone(build_profile(d)["words"])
            self.assertNotIn("disnea", blob)

    def test_seed_copy_is_rejected(self):
        with seeds(2) as d:
            idx = SeedIndex(d)
            secs = {"MOTIV_CONS": SEED, "PROC_ACTL": "Insuficiencia cardiaca I50.9."}
            fails, _ = audit.audit_report(secs, KEYS, FACTS, META, idx)
            self.assertTrue(any(f.startswith("seed_overlap") for f in fails))
            self.assertTrue(any(f.startswith("seed_rare_tokens") for f in fails))

    def test_pii_and_contradictions(self):
        with seeds(1) as d:
            idx = SeedIndex(d)
            secs = {"MOTIV_CONS": "Dr. García. Tel 612 345 678. Nacida el 04/03/1950. Hospital Clínic. Varón de edad.",
                    "PROC_ACTL": "Exitus. Insuficiencia cardiaca I50.9."}
            fails, _ = audit.audit_report(secs, KEYS, FACTS, META, idx)
            for k in ("pii:person_title", "pii:phone", "pii:birth_date", "pii:real_centre", "sex_contradiction", "death_contradiction"):
                self.assertIn(k, fails)

    def test_clean_report_passes(self):
        with seeds(1) as d:
            secs = {"MOTIV_CONS": "Ingresa por descompensación de insuficiencia cardiaca I50.9.", "PROC_ACTL": "Evolución favorable."}
            fails, _ = audit.audit_report(secs, KEYS, FACTS, META, SeedIndex(d))
            self.assertEqual(fails, [])

    def test_negated_death_is_not_a_contradiction(self):
        with seeds(1) as d:
            secs = {"MOTIV_CONS": "Insuficiencia cardiaca I50.9. No exitus.", "PROC_ACTL": "Sin fallecimiento durante el ingreso."}
            fails, _ = audit.audit_report(secs, KEYS, FACTS, META, SeedIndex(d))
            self.assertNotIn("death_contradiction", fails)

    def test_new_grounding_rules(self):
        facts = {"episodio": {"exitus": False}, "diagnostico_principal": {"codigo": "I50.9", "descripcion": "Insuficiencia cardiaca"},
                 "constantes_ultimas_24h": {"temperatura_max_C": 38.4}, "tratamiento": ["FUROSEMIDA 40 MG COMP"]}
        with seeds(1) as d:
            secs = {"MOTIV_CONS": "Insuficiencia cardiaca I50.9. Sin alergias conocidas. Afebril.",
                    "PROC_ACTL": "Furosemida 40 mg y 180 mg de otro fármaco. Fecha 2022-01-10."}
            fails, warns = audit.audit_report(secs, KEYS, facts, META, SeedIndex(d))
            self.assertIn("ungrounded_allergy", fails)
            self.assertTrue(any(f.startswith("number_not_in_facts") and "180" in f for f in fails))
            self.assertTrue(any(f.startswith("afebrile_but_tmax") for f in fails))
            self.assertIn("iso_date_in_text", warns)
            ok = {"MOTIV_CONS": "Insuficiencia cardiaca I50.9. Temperatura máxima 38,4 ºC.", "PROC_ACTL": "Furosemida 40 mg."}
            self.assertEqual(audit.audit_report(ok, KEYS, facts, META, SeedIndex(d))[0], [])

    def test_prompt_with_seed_text_is_blocked(self):
        with seeds(1) as d:
            msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "Hechos (JSON):\n" + SEED}]
            self.assertIn("prompt:seed_overlap", audit.audit_prompt(msgs, SeedIndex(d), "1950-03-04"))


if __name__ == "__main__":
    unittest.main()
