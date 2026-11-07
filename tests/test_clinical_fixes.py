"""Regression tests for the clinical-coherence fixes in inpatient.py / clinical.py (review of November 2026, G4-G11 and the
low-severity generator findings).

Two kinds of tests:
* dataset-wide invariants on one generated population (``DatasetInvariants``, 500 patients, seed 5);
* forced scenarios that run one module for a fresh patient through ``process_acute`` (the way runtime/grow.py does),
  or call a row emitter directly, so that rare paths (deliveries, HAH, ICU, deaths, the noradrenaline quirk date) are
  exercised many times without a large population.
"""
import datetime as dt
import statistics
import unittest
from collections import defaultdict

from datanex_fake.generator import Sim, generate
from datanex_fake.modules import MODULES
from datanex_fake.sim import COVID_WINDOW, Config, D, H, M


def fresh_sim(seed=1, **cfg):
    """A Sim with no population, ready for process_acute calls (cur_heap exists for schedule_followup)."""
    sim = Sim(Config(n_patients=0, seed=seed, **cfg))
    sim.cur_heap, sim.seq = [], 0
    return sim


def run_module(sim, name, t0, age=60.0, death=None, **override):
    """Run module `name` (optionally with some keys overridden) for a fresh patient at t0; return the patient."""
    m = dict(MODULES[name], **override)
    p = sim.make_patient(age=age)
    p.death = death
    p.busy = sim.start
    sim.emit_patient(p)
    sim.process_acute(p, name, m, t0)
    return p


def rows(sim, table, **eq):
    """Rows of sim.t[table] whose columns equal the given values."""
    return [r for r in sim.t[table] if all(r.get(k) == v for k, v in eq.items())]


def episodes_by_ref(sim):
    return {e["episode_ref"]: e for e in sim.t["episodes"]}


def starts(day, n, step_days=3, hour=11):
    """n event datetimes from `day`, `step_days` apart, at `hour`:17."""
    return [dt.datetime.combine(day, dt.time(hour, 17)) + D(step_days * i) for i in range(n)]


class DatasetInvariants(unittest.TestCase):
    """Invariants on one generated population."""

    @classmethod
    def setUpClass(cls):
        cls.sim = generate(Config(n_patients=500, seed=5))
        cls.t = cls.sim.t
        cls.ep = episodes_by_ref(cls.sim)
        cls.died = {r["episode_ref"] for r in cls.t["adm_disch"] if r["mot_type"] == "END" and r["mot_descr"] == "Exitus"}
        # patient -> in-hospital death time
        cls.death = {cls.ep[e]["patient_ref"]: cls.ep[e]["end_date"] for e in cls.died}

    def test_ed_workup_inside_the_visit(self):
        # G5: every ED test starts (and every ED imaging study ends) before the EM episode ends
        em = {k: e for k, e in self.ep.items() if e["episode_type_ref"] == "EM"}
        for table, col in (("labs", "extrac_date"), ("provisions", "start_date"), ("provisions", "end_date"),
                           ("lab_microbiologia", "extrac_date"), ("micro", "extrac_date")):
            late = [r for r in self.t[table] if r["episode_ref"] in em and r[col] > em[r["episode_ref"]]["end_date"]]
            self.assertEqual(late, [], "%s.%s after the ED end" % (table, col))
        # ED vitals (rc has no episode_ref): each URG1 row lies inside an EM episode of its patient
        spans = defaultdict(list)
        for e in em.values():
            spans[e["patient_ref"]].append((e["start_date"], e["end_date"]))
        out = [r for r in self.t["rc"] if r["ou_loc_ref"] == "URG1"
               and not any(s <= r["result_date"] <= e for s, e in spans[r["patient_ref"]])]
        self.assertEqual(out, [])

    def test_covid_pcr_only_with_the_virus(self):
        # G10: no SARS-CoV-2 PCR before the COVID window, and no positive outside it
        cov = [r for r in self.t["lab_microbiologia"] if r["micro_ref"] == "MICNCOVA"]
        self.assertTrue(cov)
        self.assertEqual([r for r in cov if r["extrac_date"] < COVID_WINDOW[0]], [])
        self.assertEqual([r for r in cov if r["result"] == "Detectat" and not COVID_WINDOW[0] <= r["extrac_date"] <= COVID_WINDOW[1] + D(1)], [])

    def test_hah_rows_inside_the_home_stay(self):
        # G11: HAH labs and HAH vitals lie inside their HAH episode
        hah = {k: e for k, e in self.ep.items() if e["episode_type_ref"] == "HAH"}
        self.assertTrue(hah)
        bad = [r for r in self.t["labs"] if r["episode_ref"] in hah
               and not hah[r["episode_ref"]]["start_date"] <= r["extrac_date"] <= hah[r["episode_ref"]]["end_date"]]
        self.assertEqual(bad, [])
        spans = defaultdict(list)
        for e in hah.values():
            spans[e["patient_ref"]].append((e["start_date"], e["end_date"]))
        bad = [r for r in self.t["rc"] if r["ou_loc_ref"] == "HAH" and not any(s <= r["result_date"] <= e for s, e in spans[r["patient_ref"]])]
        self.assertEqual(bad, [])

    def test_nothing_recorded_after_an_in_hospital_death(self):
        self.assertTrue(self.death)
        for table, col in (("rc", "result_date"), ("labs", "extrac_date"), ("administrations", "administration_date"),
                           ("special_records", "end_date"), ("dynamic_forms", "form_date"), ("perfusions", "end_date"),
                           ("procedures", "start_date"), ("lab_microbiologia", "extrac_date"), ("micro", "extrac_date")):
            late = [r for r in self.t[table] if r["patient_ref"] in self.death and r[col] > self.death[r["patient_ref"]]]
            self.assertEqual(late, [], table)

    def test_hospital_rows_inside_their_episode(self):
        hosp = {k: e for k, e in self.ep.items() if e["episode_type_ref"] in ("HOSP", "HOSP_IQ", "HAH")}
        for table, col in (("labs", "extrac_date"), ("provisions", "start_date"), ("lab_microbiologia", "extrac_date"),
                           ("micro", "extrac_date"), ("procedures", "start_date"), ("dynamic_forms", "form_date")):
            late = [r for r in self.t[table] if r["episode_ref"] in hosp and r[col] > hosp[r["episode_ref"]]["end_date"]]
            self.assertEqual(late, [], table)

    def test_care_levels_cover_the_episode_without_gaps(self):
        by_ep = defaultdict(list)
        for c in self.t["care_levels"]:
            by_ep[c["episode_ref"]].append(c)
        for e, cls in by_ep.items():
            cls.sort(key=lambda c: c["start_date"])
            self.assertEqual(cls[0]["start_date"], self.ep[e]["start_date"])
            self.assertEqual(cls[-1]["end_date"], self.ep[e]["end_date"])
            for a, b in zip(cls, cls[1:]):
                self.assertEqual(a["end_date"], b["start_date"])

    def test_acute_problem_closed_by_death_and_loaded_after_closure(self):
        # low finding: the acute health_issues row never ends after the death, and is loaded after its end_date
        exitus = {r["patient_ref"]: r["exitus_date"] for r in self.t["exitus"]}
        acute = [r for r in self.t["health_issues"] if r["end_motive"] == "03"]
        self.assertTrue(acute)
        for r in acute:
            if r["end_date"] is not None:
                self.assertGreaterEqual(r["load_date"], r["end_date"])
                if r["patient_ref"] in exitus:
                    self.assertLessEqual(r["end_date"].date(), exitus[r["patient_ref"]])

    def test_antibiograms_loaded_after_their_result(self):
        self.assertTrue(self.t["antibiograms"])
        self.assertEqual([r for r in self.t["antibiograms"] if r["load_date"] < r["result_date"] and r["load_date"] < self.sim.load_cap], [])

    def test_surgical_block_procedures_only_with_a_surgery(self):
        # G8
        operated = {r["episode_ref"] for r in self.t["surgery"]}
        self.assertEqual([r for r in self.t["procedures"] if r["place_ref"] == "1" and r["episode_ref"] not in operated], [])

    def test_one_class_p_procedure_per_episode(self):
        n_p = defaultdict(int)
        eps = set()
        for r in self.t["procedures"]:
            eps.add(r["episode_ref"])
            n_p[r["episode_ref"]] += r["class_"] == "P"
        self.assertTrue(eps)
        self.assertEqual({e for e in eps if n_p[e] != 1}, set())

    def test_stent_only_after_a_catheterisation(self):
        by_ep = defaultdict(dict)
        for r in self.t["procedures"]:
            by_ep[r["episode_ref"]][r["code"]] = r["start_date"]
        for codes in by_ep.values():
            if "027034Z" in codes:
                self.assertIn("4A023N6", codes)
                self.assertGreater(codes["027034Z"], codes["4A023N6"])

    def test_nobody_in_two_roles_of_one_operation(self):
        team = defaultdict(list)
        for r in self.t["surgery_team"]:
            team[r["surgery_ref"]].append(r["employee"])
        self.assertTrue(team)
        self.assertEqual([s for s, emps in team.items() if len(set(emps)) != len(emps)], [])

    def test_manual_vitals_carry_their_unit(self):
        # ICU manual sets included (they used to have NULL ou_loc_ref)
        self.assertEqual([r for r in self.t["rc"] if r["meas_type_ref"] == "0" and r["ou_loc_ref"] is None], [])

    def test_fluid_balance_inside_the_icu_for_every_icu_stay(self):
        icu = {c["episode_ref"]: c for c in self.t["care_levels"] if c["care_level_type_ref"] == "ICU"}
        bh = [r for r in self.t["special_records"] if r["form_ref"] == "BALANC_HID"]
        self.assertTrue(bh)
        for r in bh:
            c = icu[r["episode_ref"]]
            self.assertGreaterEqual(r["start_date"], c["start_date"])
            self.assertLessEqual(r["end_date"], c["end_date"])
        with_bh = {r["episode_ref"] for r in bh}
        long_icu = [e for e, c in icu.items() if c["end_date"] - c["start_date"] > D(1)]
        self.assertEqual([e for e in long_icu if e not in with_bh], [])

    def test_birth_motives(self):
        # G9: deliveries and newborns start with ADM_MOTIVES["birth"] (13 "Nacimiento")
        st = {r["episode_ref"]: r for r in self.t["adm_disch"] if r["mot_type"] == "ST"}
        births = {r["episode_ref"] for r in self.t["diagnostics"] if r["class_"] == "P" and r["code"] in ("O80", "O82")}
        rn = {e for e, x in self.ep.items() if x["episode_type_ref"] == "HOSP_RN"}
        self.assertTrue(births and rn)
        self.assertEqual({st[e]["mot_ref"] for e in births | rn}, {13})

    def test_let_forms_inside_the_icu(self):
        icu = {c["episode_ref"]: c for c in self.t["care_levels"] if c["care_level_type_ref"] == "ICU"}
        let = [r for r in self.t["dynamic_forms"] if r["form_ref"] == "CAMP_LET"]
        for r in let:
            self.assertTrue(icu[r["episode_ref"]]["start_date"] <= r["form_date"] <= icu[r["episode_ref"]]["end_date"])

    def test_outpatient_provisions_not_before_their_episode(self):
        # staging CT / colonoscopy of elective surgery used to be dated 7-30 days before its pre-anaesthesia episode
        am = {k: e for k, e in self.ep.items() if e["episode_type_ref"] == "AM"}
        self.assertEqual([r for r in self.t["provisions"] if r["episode_ref"] in am and r["start_date"] < am[r["episode_ref"]]["start_date"]], [])


class ForcedScenarios(unittest.TestCase):
    """One module at a time, for fresh patients."""

    def test_delivery_stays_keep_the_module_length(self):
        # G4: no age factor for deliveries (vaginal mean 2.4 d, caesarean 4.0 d)
        sim = fresh_sim(3)
        for name, lo in (("birth_vaginal", 1.9), ("birth_cesarean", 3.3)):
            n0 = len(sim.t["episodes"])
            for t0 in starts(dt.date(2021, 2, 1), 120, step_days=2):
                run_module(sim, name, t0, age=27.0)
            stays = [e for e in sim.t["episodes"][n0:] if e["episode_type_ref"] in ("HOSP", "HOSP_IQ")]
            los = [(e["end_date"] - e["start_date"]).total_seconds() / 86400 for e in stays]
            self.assertGreater(statistics.median(los), lo, name)

    def test_vaginal_birth_time_is_the_delivery_procedure_time(self):
        sim = fresh_sim(4)
        for t0 in starts(dt.date(2022, 1, 10), 30):
            run_module(sim, "birth_vaginal", t0, age=30.0)
        proc = {r["start_date"] for r in sim.t["procedures"] if r["code"] == "10E0XZZ"}
        births = {e["start_date"] for e in sim.t["episodes"] if e["episode_type_ref"] == "HOSP_RN"}
        self.assertTrue(proc)
        self.assertEqual(proc, births)

    def test_noradrenaline_invisible_by_atc_and_text_after_the_quirk_date(self):
        # G6: bag, ampoule and administrations all lose the drug name and ATC from 2022-11-23
        sim = fresh_sim(5)
        p = sim.make_patient(age=60)
        sev = lambda t: 0.8
        for t0, hidden in ((dt.datetime(2022, 11, 22, 10), False), (dt.datetime(2022, 11, 23, 10), True)):
            n_rx, n_ad = len(sim.t["prescriptions"]), len(sim.t["administrations"])
            sim.perfuse(p, 1, "noradrenalina", t0, t0 + D(2), None, "ICU", "ANE", sev)
            rx, ad = sim.t["prescriptions"][n_rx:], sim.t["administrations"][n_ad:]
            self.assertEqual(len(rx), 2)
            self.assertTrue(ad)
            named = [r for r in rx + ad if r["atc_ref"] or "NORADRENALINA" in (r["drug_descr"] or "")]
            if hidden:
                self.assertEqual(named, [])
                self.assertEqual({r["drug_descr"] for r in rx + ad}, {"N.D."})
                self.assertEqual({r["atc_descr"] for r in rx + ad}, {None})
            else:
                self.assertIn("C01CA03", {r["atc_ref"] for r in rx})
        # without quirks the drug keeps its names at any date
        sim = fresh_sim(5, quirks=False)
        p = sim.make_patient(age=60)
        sim.perfuse(p, 1, "noradrenalina", dt.datetime(2024, 1, 1), dt.datetime(2024, 1, 2), None, "ICU", "ANE", sev)
        self.assertNotIn("N.D.", {r["drug_descr"] for r in sim.t["prescriptions"]})

    def test_ph_peak_jitter_keeps_its_direction(self):
        # G7: the +-15 % jitter scales (peak - baseline), so an acidotic peak never yields alkalaemia
        sim = fresh_sim(6)
        p = sim.make_patient(age=40)
        p.base["ph"] = 7.40
        for sev in (0.3, 1.0, 1.3):
            n0 = len(sim.t["labs"])
            for i in range(300):
                sim.emit_lab_set(p, 1, ["ph"], dt.datetime(2021, 1, 1) + H(i), {"ph": 7.12}, sev, "ANE")
            vals = [r["result_num"] for r in sim.t["labs"][n0:]]
            self.assertLess(max(vals), 7.43)
            self.assertGreaterEqual(min(vals), 6.9)

    def test_cholecystitis_without_surgery_codes_no_cholecystectomy(self):
        # G8
        sim = fresh_sim(7)
        for t0 in starts(dt.date(2021, 3, 1), 25):
            run_module(sim, "cholecystitis", t0, admit=1.0, surg_p=1e-9)
        self.assertEqual(sim.t["surgery"], [])
        self.assertEqual([r for r in sim.t["procedures"] if r["code"] == "0FT44ZZ"], [])

    def test_pcr_positive_only_inside_the_covid_window(self):
        # G10
        sim = fresh_sim(8)
        m = MODULES["pneumonia"]
        for t in (dt.datetime(2019, 6, 1), COVID_WINDOW[0] - H(1), COVID_WINDOW[1] + D(2), dt.datetime(2024, 1, 1)):
            self.assertFalse(any(sim.pcr_positive("pneumonia", m, "covid", t) for _ in range(500)))
        self.assertTrue(any(sim.pcr_positive("pneumonia", m, "covid", dt.datetime(2021, 1, 15)) for _ in range(500)))
        # an ED pneumonia visit before 2020-03 requests no SARS-CoV-2 PCR, even with probability 1
        for t0 in starts(dt.date(2019, 1, 7), 15):
            run_module(sim, "pneumonia", t0, labmicro=[("covid", 1.0)])
        self.assertEqual([r for r in sim.t["lab_microbiologia"] if r["micro_ref"] == "MICNCOVA"], [])

    def test_hah_monitoring_inside_the_stay_also_after_a_death_at_home(self):
        # G11
        sim = fresh_sim(9)
        for i, t0 in enumerate(starts(dt.date(2021, 5, 3), 20, step_days=10, hour=17)):
            run_module(sim, "pneumonia", t0, admit=1.0, hah=1.0, mort=0.6 if i % 2 else 0.0)
        hah = [e for e in sim.t["episodes"] if e["episode_type_ref"] == "HAH"]
        self.assertTrue(hah)
        span = {e["patient_ref"]: (e["start_date"], e["end_date"]) for e in hah}
        for r in sim.t["rc"]:
            if r["ou_loc_ref"] == "HAH":
                s, e = span[r["patient_ref"]]
                self.assertTrue(s <= r["result_date"] <= e)
        for r in sim.t["labs"]:
            if r["episode_ref"] in {e["episode_ref"] for e in hah}:
                s, e = span[r["patient_ref"]]
                self.assertTrue(s <= r["extrac_date"] <= e)

    def test_acute_problem_closed_at_the_in_hospital_death(self):
        sim = fresh_sim(10)
        t0 = dt.datetime(2021, 2, 1, 10)
        p = run_module(sim, "pneumonia", t0, admit=1.0, hah=0.0, death=t0 + D(4), los=(12.0, 1.0))
        hi = rows(sim, "health_issues", patient_ref=p.pid, end_motive="03")
        self.assertEqual(len(hi), 1)
        self.assertEqual(hi[0]["end_date"], p.death.replace(hour=0, minute=0, second=0, microsecond=0))

    def test_earlier_acute_problem_closed_by_a_later_death(self):
        sim = fresh_sim(11)
        t0 = dt.datetime(2021, 2, 1, 10)
        p = run_module(sim, "pneumonia", t0, admit=1.0, hah=0.0, mort=0.0, icu=0.0)
        hi = rows(sim, "health_issues", patient_ref=p.pid, end_motive="03")[0]
        stay_end = max(e["end_date"] for e in rows(sim, "episodes", patient_ref=p.pid))
        self.assertGreater(hi["end_date"], stay_end + D(19))
        p.death = stay_end + D(5)  # e.g. an in-hospital death in a later stay
        sim.close_acute_problems(p)
        self.assertEqual(hi["end_date"], p.death.replace(hour=0, minute=0, second=0, microsecond=0))

    def test_wound_stage_text_matches_its_description(self):
        sim = fresh_sim(12)
        p = sim.make_patient(age=80)
        for i in range(60):
            sim.special_wound(p, 1, dt.datetime(2021, 1, 1) + D(i), "G011", "MIN")
        st = [r for r in sim.t["special_records"] if r["question_ref"] == "ESTADI"]
        self.assertEqual(len(st), 60)
        self.assertTrue(all(r["value_descr"] == "Estadio " + r["value_text"] for r in st))
        self.assertGreater(len({r["value_text"] for r in st}), 1)

    def test_long_prescription_administered_until_its_end(self):
        sim = fresh_sim(13)
        p = sim.make_patient(age=70)
        t0 = dt.datetime(2021, 1, 1, 8, 30)
        tr = sim.prescribe(p, 1, "enoxaparina", t0, t0 + D(40), None, "G011", "MIN")
        last = max(r["administration_date"] for r in sim.t["administrations"] if r["treatment_ref"] == tr)
        self.assertGreater(last, t0 + D(38))

    def test_postoperative_icu_starts_when_leaving_the_or(self):
        sim = fresh_sim(14)
        for t0 in starts(dt.date(2021, 4, 5), 20, step_days=20):
            run_module(sim, "hip_fracture", t0, age=70.0, icu=1.0, mort=0.0)
        cir = {r["episode_ref"]: r for r in sim.t["movements"] if r["ou_med_ref"] == "CIR"}
        icu = {r["episode_ref"]: r for r in sim.t["care_levels"] if r["care_level_type_ref"] == "ICU"}
        self.assertTrue(cir)
        for e, mv in cir.items():
            self.assertEqual(icu[e]["start_date"], mv["end_date"])
        # survivors get a ward stay after the ICU (no 30-minute stub before discharge)
        wards = [c for c in sim.t["care_levels"] if c["care_level_type_ref"] == "WARD" and c["episode_ref"] in icu
                 and c["start_date"] == icu[c["episode_ref"]]["end_date"]]
        self.assertTrue(wards)
        self.assertFalse([c for c in wards if c["end_date"] - c["start_date"] == M(30)])

    def test_no_operation_after_a_background_death(self):
        # forced corner case (runtime/grow.py can pass any death): a background death 14 h after an ED arrival for hip
        # fracture, often before the planned OR time. The patient is then not operated; when operated, the whole
        # operation lies inside the stay (and before the death)
        operated = cancelled = 0
        for seed in range(60):
            sim = fresh_sim(100 + seed)
            t0 = dt.datetime(2021, 5, 3, 10, 0)
            p = run_module(sim, "hip_fracture", t0, age=50.0, death=t0 + H(14))
            eps = rows(sim, "episodes", episode_type_ref="HOSP_IQ") + rows(sim, "episodes", episode_type_ref="HOSP")
            self.assertEqual(len(eps), 1)
            end = eps[0]["end_date"]
            stamps = sim.t["surgery_timestamps"]
            operated += bool(stamps)
            cancelled += eps[0]["episode_type_ref"] == "HOSP"
            for r in stamps:
                self.assertLessEqual(r["event_timestamp"], min(end, p.death))
            for r in rows(sim, "movements", ou_med_ref="CIR"):
                self.assertLessEqual(r["end_date"], end)
        self.assertGreater(operated, 0)
        self.assertGreater(cancelled, 0)

    def test_let_form_inside_short_icu_stays(self):
        # short admissions with an ICU stay: the LET form of a patient over 75 used to fall 1 day after ICU entry
        sim = fresh_sim(20)
        for i in range(300):
            run_module(sim, "af", dt.datetime(2021, 1, 4, 11) + D(i), age=80.0, admit=1.0, icu=1.0, mort=0.0)
        icu = {c["episode_ref"]: c for c in sim.t["care_levels"] if c["care_level_type_ref"] == "ICU"}
        let = [r for r in sim.t["dynamic_forms"] if r["form_ref"] == "CAMP_LET"]
        self.assertTrue(let)
        for r in let:
            self.assertTrue(icu[r["episode_ref"]]["start_date"] <= r["form_date"] <= icu[r["episode_ref"]]["end_date"])

    def test_no_overlapping_drugs(self):
        sim = fresh_sim(15)
        for name in ("af", "heart_failure", "copd_exac", "dka"):
            for t0 in starts(dt.date(2021, 1, 4), 25, step_days=12):
                run_module(sim, name, t0, age=72.0 if name != "dka" else 30.0, admit=1.0, hah=0.0, mort=0.0)
        by_ep = defaultdict(dict)
        for r in sim.t["prescriptions"]:
            by_ep[r["episode_ref"]].setdefault(r["drug_ref"], (r["start_drug_date"], r["end_drug_date"]))

        def overlap(a, b):
            return a[0] < b[1] and b[0] < a[1]
        seen = defaultdict(int)
        for drugs in by_ep.values():
            for a, b in (("MED000161", "MED000111"), ("MED000120", "MED000121"), ("MED000130", "MED000131"), ("MED000202", "MED000142")):
                if a in drugs and b in drugs:
                    seen[(a, b)] += 1
                    self.assertFalse(overlap(drugs[a], drugs[b]), (a, b))
            self.assertFalse("MED000161" in drugs and "MED000111" in drugs)  # apixaban and enoxaparin never together
        self.assertTrue(seen[("MED000120", "MED000121")] and seen[("MED000202", "MED000142")])  # the switches happen

    def test_hba1c_once_per_dka_event(self):
        sim = fresh_sim(16)
        for t0 in starts(dt.date(2021, 1, 4), 15, step_days=15):
            run_module(sim, "dka", t0, age=25.0, icu=1.0, mort=0.0)
        per_patient = defaultdict(int)
        for r in sim.t["labs"]:
            if r["lab_sap_ref"] == "LABHG3":
                per_patient[r["patient_ref"]] += 1
                self.assertGreater(r["result_num"], 80)  # the poor control the module describes, whatever the severity
        self.assertTrue(per_patient)
        self.assertEqual(set(per_patient.values()), {1})

    def test_second_organism_differs_from_the_first(self):
        sim = fresh_sim(17)
        p = sim.make_patient(age=60)
        for i in range(400):
            sim.culture(p, 1, "urine", dt.datetime(2021, 1, 1) + H(i), "ecoli", None, "MIN")
        by_sample = defaultdict(list)
        for r in sim.t["micro"]:
            by_sample[r["extrac_date"]].append(r["micro_ref"])
        self.assertTrue([s for s in by_sample.values() if len(s) == 2])
        self.assertFalse([s for s in by_sample.values() if len(set(s)) != len(s)])

    def test_coding_uses_the_real_length_of_stay(self):
        sim = fresh_sim(18)
        p = sim.make_patient(age=60)
        m = dict(MODULES["pneumonia"], dx_s=[], drg=(139, 1.0, "4"), tag=None)
        h0 = dt.datetime(2021, 1, 1)
        sim.hospital_coding(p, "pneumonia", m, 1, [{"type": "WARD"}], h0, h0 + D(30), False, False, 0.5, 60.0)
        w = sim.t["diagnostic_related_groups"][-1]["weight"]
        self.assertTrue(0.93 * 1.45 <= w <= 1.07 * 1.45, w)  # 1 + 0.015 x 30 days

    def test_elective_staging_study_not_before_its_episode(self):
        sim = fresh_sim(19)
        for t0 in starts(dt.date(2021, 3, 1), 20, step_days=21, hour=7):
            run_module(sim, "colorectal_ca", t0, age=65.0)
        ep = episodes_by_ref(sim)
        studies = [r for r in sim.t["provisions"] if r["prov_ref"] in ("9618A", "ENDCOL") and ep[r["episode_ref"]]["episode_type_ref"] == "AM"]
        self.assertTrue(studies)
        for r in studies:
            self.assertGreaterEqual(r["start_date"], ep[r["episode_ref"]]["start_date"])


if __name__ == "__main__":
    unittest.main()
