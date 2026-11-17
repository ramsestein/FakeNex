"""HIS 2.0 mockup dataset: 100 patients with complete histories, LES and EPID cohorts and a census cut at a demo instant.

How it is built (all inside one ``His2Sim``, a subclass of the regular ``generator.Sim``, so every row is written by the
same emitters and with the same codes as the base generator):

1. ``run()``: the regular simulation of a pool of patients (``--pool``, default 600) over ``cfg.start`` .. ``cfg.end``.
   ``cfg.end`` is set 45 days after the demo instant so that events keep happening until the day before it.
2. ``_select()``: 100 patients alive and not admitted at the demo instant: 20 LES (women 20-58), 20 EPID (45-82),
   25 general inpatients (14 Medicina Interna, 11 Neumologia) and 35 other outpatients with chronic conditions.
3. Cohort histories (``_les``, ``_epid``): diagnosis in health_issues, outpatient visits (AM episodes with the
   programme's agenda in encounters.agen_ref), labs before every visit (real dictionary codes for anti-DNA, C3, C4 and
   the protein/creatinine ratio), outpatient prescriptions (prescr_env_ref = catalog.ENV_AMB, no administrations),
   PFR values in dynamic_forms, TACAR / screening provisions, vaccination and cardiovascular-risk forms.  Each patient
   has a scenario label (catalog.LES_SCENARIOS / EPID_SCENARIOS) that shapes the last visits so that the mockup's
   alert rules fire on purpose.
4. Census (``_admit``): 30 patients (the 25 general inpatients + 2 LES + 3 EPID) are admitted through the regular
   ``process_acute`` (ED -> ward) between 0.4 and 7.5 days before the demo instant, with a module copy that forces
   admission, no ICU, no death and the ward of the census unit; an attempt whose stay does not cross the demo instant
   is rolled back and retried.
5. ``_cut()``: everything after the demo instant is removed; intervals that cross it stay open (end NULL); lab results
   not yet reported become pending (result NULL); discharge-time rows of open episodes (END motive, DRG, coding) go.
6. ``_filter()``: only the 100 selected patients are kept (newborns of the pool are dropped).

The base generator is not modified: the extra provisions are appended to ``catalogs.PROVISIONS`` only after the base
simulation has run, so ``python -m datanex_fake`` keeps producing byte-identical output.
"""
import datetime as dt
import json
from collections import defaultdict

from .. import catalogs as C
from .. import dictionaries as DICT
from ..generator import Sim
from ..modules import MODULES
from ..sim import D, H, M
from . import catalog as K

GENERAL_LABS = ["hb", "wbc", "plt", "crea", "alt", "ast", "glu"]
EPID_LABS = ["hb", "wbc", "plt", "crea", "alt", "ast"]


def egfr(crea, age, sex):
    """eGFR (mL/min/1.73 m2) with CKD-EPI 2021 (race-free).  sex: 2 female, anything else male."""
    female = sex == 2
    k, a = (0.7, -0.241) if female else (0.9, -0.302)
    ratio = crea / k
    v = 142 * min(ratio, 1) ** a * max(ratio, 1) ** -1.200 * 0.9938 ** age
    return v * (1.012 if female else 1.0)


def midnight(t):
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


class His2Sim(Sim):
    """Pool simulation + selection + cohorts + census, see the module docstring."""

    def __init__(self, cfg, now):
        super().__init__(cfg)
        self.now = now
        self.roles = {}  # patient_ref -> {"group", "program", "scenario", "unit"}

    # ------------------------------------------------------------------ entry point
    def build(self):
        self.run()
        for key, value in K.PROVISIONS.items():
            C.PROVISIONS.setdefault(key, value)
        self.stays = defaultdict(list)
        for e in self.t["episodes"]:
            if e["episode_type_ref"] != "AM":
                self.stays[e["patient_ref"]].append((e["start_date"], e["end_date"]))
        groups = self._select()
        for p, scen in groups["les"]:
            self._les(p, scen)
        for p, prog, scen in groups["epid"]:
            self._epid(p, prog, scen)
        for p, spec in groups["census"]:
            self._admit(p, spec)
        self._pending_labs([p for p, _s in groups["census"]])
        self._cut()
        self._filter()
        return self

    # ------------------------------------------------------------------ helpers
    def _eligible(self, p):
        now = self.now
        if p.death is not None and p.death <= now + D(60):
            return False
        for s, e in self.stays[p.pid]:
            if s <= now and (e is None or e > now - D(1)):
                return False
        return True

    def _free(self, pid, t, margin=D(1)):
        if t < self.start or t >= self.now:
            return False
        for s, e in self.stays[pid]:
            if s - margin <= t <= (e or self.now) + margin:
                return False
        return True

    def _slot(self, t):
        """A weekday outpatient slot (08:00-13:50, 10-minute grid) on the calendar day of ``t``."""
        return self.weekday_day(midnight(t)) + H(self.r.randint(8, 13)) + M(10 * self.r.randint(0, 5))

    def _issue(self, p, dxkey, t):
        code, descr, sn, snd, med = K.DX[dxkey]
        self.add("health_issues", patient_ref=p.pid, episode_ref=None, snomed_ref=sn, snomed_descr=snd, ou_med_ref=med,
                 start_date=midnight(t), end_date=None, end_motive=None, load_date=self.load(min(t, self.now)))

    def _visit(self, p, prog, tv, first, dxkey):
        """One outpatient visit of a cohort programme: an AM episode with its encounter, provision and diagnosis."""
        pg = K.PROGRAMS[prog]
        ep = self.uid("e")
        self.add("episodes", patient_ref=p.pid, episode_ref=ep, episode_type_ref="AM", start_date=tv, end_date=tv,
                 load_date=self.load(tv))
        self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=tv, load_date=self.load(tv), ou_med_ref=pg["med"],
                 ou_loc_ref=pg["loc"], encounter_type="PV" if first else "VS", agen_ref=pg["agenda"], act_type_ref=None)
        self.provision(p, ep, "visit_first" if first else "visit_next", tv, pg["med"], exec_unit=pg["loc"])
        code, descr = K.DX[dxkey][:2]
        self.diag_row(p, ep, code, descr, "A", "-", 13, tv)
        p.seen_spec.add(pg["med"])
        p.busy = max(p.busy, tv)
        return ep

    def _lab_time(self, pid, tv):
        """Extraction 2-7 days before the visit, 08:00-09:30, never inside a stay; falls back to the visit morning."""
        for _ in range(6):
            lt = midnight(tv - D(self.r.randint(2, 7))) + H(8) + M(self.r.randint(0, 90))
            if self._free(pid, lt, margin=H(6)):
                return lt
        return midnight(tv) + H(7) + M(self.r.randint(30, 59))

    def _extra_lab(self, p, ep, key, value, t_ex, t_res, med):
        ref, units, dec, grp = K.LABS[key]
        descr = DICT.lab(ref)[0]
        v = round(value, dec) if dec else float(round(value))
        self.add("labs", patient_ref=p.pid, episode_ref=ep, extrac_date=t_ex, result_date=t_res, load_date=self.load(t_res),
                 ou_med_ref=med, care_level_ref=None, lab_sap_ref=ref, lab_descr=descr, result_num=v, result_txt=None,
                 units=units, lab_group_ref=grp)

    def _patch_lab(self, ep, key, value):
        """Overwrite the value of catalogs.LABS[key] emitted for episode ``ep`` (scenario values)."""
        ref = C.LABS[key][0]
        dec = C.LABS[key][8]
        for row in reversed(self.t["labs"]):
            if row["episode_ref"] == ep and row["lab_sap_ref"] == ref:
                row["result_num"] = round(value, dec)
                return
        raise KeyError("no %s row for episode %s" % (key, ep))

    def _rx(self, p, ep, key, t0, t1, med, loc, dose=None):
        ref, descr, atc, atcd, route, ph, unit, dose0, freq, prn = K.DRUGS[key]
        rref, rdescr = C.ROUTES[route]
        phref, phdescr = C.PHFORMS[ph]
        self.add("prescriptions", patient_ref=p.pid, episode_ref=ep, treatment_ref=self.new_treat(), prn="X" if prn else None,
                 freq_ref=freq, phform_ref=phref, phform_descr=phdescr, prescr_env_ref=K.ENV_AMB, adm_route_ref=rref,
                 route_descr=rdescr, atc_ref=atc, atc_descr=atcd, ou_loc_ref=loc, ou_med_ref=med, start_drug_date=t0,
                 end_drug_date=t1, load_date=self.load(t0), drug_ref=ref, drug_descr=descr, enum="0",
                 dose=float(dose if dose is not None else dose0), unit=unit, care_level_ref=None)

    def _form(self, p, ep, form, sec, sec_d, q, q_d, t, num=None, text=None, descr=None, date=None, med=None, loc=None):
        cls, cls_d, fref, fd, tab, tab_d = form
        self.add("dynamic_forms", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, status="CO",
                 class_ref=cls, class_descr=cls_d, form_ref=fref, form_descr=fd, form_date=t, tab_ref=tab, tab_descr=tab_d,
                 section_ref=sec, section_descr=sec_d, question_ref=q, question_descr=q_d, value_num=num, value_text=text,
                 value_date=date, value_descr=descr, load_date=self.load(t))

    def _schedule(self, pid, first, last, weeks):
        """Visit times every ``weeks`` (+-15 %) from ``first`` while before ``last``, skipping hospital stays."""
        times, t = [], first
        while t < last:
            tv = self._slot(t)
            if tv < last and self._free(pid, tv):
                times.append(tv)
            t += D(weeks * 7 * self.r.uniform(0.85, 1.15))
        return times

    def _recent_visit(self, pid, times, lo_days, hi_days):
        """Make sure the last visit falls lo..hi days before the demo instant (appending one if needed)."""
        for _ in range(10):
            tv = self._slot(self.now - D(self.r.randint(lo_days, hi_days)))
            if self._free(pid, tv) and tv < self.now - H(2):
                times = [t for t in times if t < tv - D(21)]
                return times + [tv]
        return times

    # ------------------------------------------------------------------ selection
    def _select(self):
        now, r = self.now, self.r
        free = [p for p in self.patients if self._eligible(p)]
        used = set()

        def age(p):
            return p.age_at(now)

        def take(pred, n, key=None, what=""):
            cand = [p for p in free if p.pid not in used and pred(p)]
            r.shuffle(cand)
            if key:
                cand.sort(key=key)
            if len(cand) < n:
                raise RuntimeError("his2: only %d candidates for %s (need %d); raise --pool" % (len(cand), what, n))
            out = cand[:n]
            used.update(p.pid for p in out)
            return out

        def can_admit(p):
            return p.busy < now - D(12)

        les = take(lambda p: p.sex == 2 and 20 <= age(p) <= 58, len(K.LES_SCENARIOS),
                   key=lambda p: (not can_admit(p), len(p.chronic)), what="LES")
        n_epid = sum(len(v) for v in K.EPID_SCENARIOS.values())
        epid = take(lambda p: p.sex in (1, 2) and 45 <= age(p) <= 82 and "COPD" not in p.chronic, n_epid,
                    key=lambda p: (not can_admit(p), len(p.chronic) > 3), what="EPID")
        gen_nml = take(lambda p: 55 <= age(p) <= 92 and can_admit(p), K.N_GENERAL_INPATIENTS["NML"],
                       key=lambda p: "COPD" not in p.chronic, what="inpatients NML")
        gen_min = take(lambda p: 55 <= age(p) <= 95 and can_admit(p), K.N_GENERAL_INPATIENTS["MIN"], what="inpatients MIN")
        specs = {"CAR", "END", "NEF", "MIN", "NML"}
        others = take(lambda p: 35 <= age(p) <= 90 and any(C.CHRONIC[k][7] in specs for k in p.chronic),
                      K.N_OTHER_OUTPATIENTS, what="other outpatients")

        groups = {"les": [], "epid": [], "census": []}
        # inpatient scenarios go to the patients that can be admitted (sorted first by ``take``)
        les_scen = sorted(K.LES_SCENARIOS, key=lambda s: s != "ingressat")
        for p, scen in zip(les, les_scen):
            groups["les"].append((p, scen))
            self.roles[p.pid] = {"group": "inpatient" if scen == "ingressat" else "outpatient", "program": "LES",
                                 "scenario": scen, "unit": None}
            if scen == "ingressat":
                groups["census"].append((p, "MIN"))
        epid_scen = sorted(((prog, s) for prog, ss in K.EPID_SCENARIOS.items() for s in ss), key=lambda x: x[1] != "ingressat")
        for p, (prog, scen) in zip(epid, epid_scen):
            groups["epid"].append((p, prog, scen))
            self.roles[p.pid] = {"group": "inpatient" if scen == "ingressat" else "outpatient", "program": prog,
                                 "scenario": scen, "unit": None}
            if scen == "ingressat":
                groups["census"].append((p, "NML"))
        for p in gen_min:
            self.roles[p.pid] = {"group": "inpatient", "program": None, "scenario": "ingressat", "unit": None}
            groups["census"].append((p, "MIN"))
        for p in gen_nml:
            self.roles[p.pid] = {"group": "inpatient", "program": None, "scenario": "ingressat", "unit": None}
            groups["census"].append((p, "NML"))
        for p in others:
            self.roles[p.pid] = {"group": "outpatient", "program": None, "scenario": "consulta_externa", "unit": None}
        for p in les + epid + gen_min + gen_nml + others:
            p.death = None  # alive at the demo instant (a later death would only add rows after it, which _cut drops)
        return groups

    # ------------------------------------------------------------------ LES cohort
    def _les(self, p, scen):
        r, now = self.r, self.now
        pg = K.PROGRAMS["LES"]
        med, loc = pg["med"], pg["loc"]
        dx_t = now - D(r.uniform(1.5, 15) * 365.25)
        self._issue(p, "LES", dx_t)
        if scen == "R-DAT-01":
            # Incomplete record: the LES problem and an HCQ prescription made by another service exist, but there is no
            # visit of the programme (the mockup shows "No consta" and raises a data-quality alert).
            am = [e for e in self.t["episodes"] if e["patient_ref"] == p.pid and e["episode_type_ref"] == "AM"]
            if am:
                e = am[-1]
                self._rx(p, e["episode_ref"], "hcq", e["start_date"], None, "MIN", "MINCE")
            return
        until = now - D(12) if scen == "ingressat" else now
        immuno = {"R-LES-01-taronja": "mmf", "R-LES-04": "aza", "R-LES-01-groc": None, "estable-cyc": "mmf",
                  "estable-rtx": "rituximab"}.get(
            scen, r.choice([None, None, "mmf", "mmf", "aza", "mtx", "belimumab"]))
        hcq = scen == "R-LES-09" or r.random() < 0.92
        pred = scen != "R-LES-01-groc" and r.random() < 0.4
        weeks = 12 if immuno else r.uniform(16, 24)
        first = max(self.start + D(r.uniform(0, 90)), dx_t + D(21))
        last = until
        if scen == "R-LES-01-taronja":
            last = now - D(7 * 14 + r.randint(0, 5))
        elif scen == "R-LES-01-groc":
            last = now - D(7 * 26 + r.randint(0, 5))
        times = self._schedule(p.pid, first, last, weeks)
        if scen in ("R-LES-02", "R-LES-03", "R-LES-05", "R-LES-06", "R-LES-07", "R-LES-08", "R-LES-09", "estable",
                    "estable-cyc", "estable-rtx"):
            times = self._recent_visit(p.pid, times, 7, 40 if scen.startswith("estable") else 20)
        if scen == "R-LES-04":
            # AZA started 6 weeks ago; control labs 5 days ago show ALT > ULN
            times = [t for t in times if t < now - D(70)]
            for d in (42, 5):
                tv = self._slot(now - D(d))
                if self._free(p.pid, tv):
                    times.append(tv)
        if scen == "R-LES-01-taronja" and len(times) < 2:
            times = self._schedule(p.pid, now - D(400), last, 10)
        if not times:
            return
        # LES activity: stable per-patient baselines; noise per visit
        base = {"antidna": r.uniform(5, 60), "c3": r.uniform(0.85, 1.3), "c4": r.uniform(0.12, 0.30), "upcr": r.uniform(60, 180)}
        eps = []
        for i, tv in enumerate(times):
            ep = self._visit(p, "LES", tv, first=(i == 0), dxkey="LES")
            eps.append(ep)
            lt = self._lab_time(p.pid, tv)
            self.emit_lab_set(p, ep, GENERAL_LABS, lt, {}, 0.0, med)
            res = lt + D(r.randint(1, 3))
            res = min(res, tv - H(1))
            self._extra_lab(p, ep, "antidna", base["antidna"] * r.uniform(0.75, 1.3), lt, res, med)
            self._extra_lab(p, ep, "c3", base["c3"] + r.gauss(0, 0.06), lt, res, med)
            self._extra_lab(p, ep, "c4", base["c4"] + r.gauss(0, 0.02), lt, res, med)
            self._extra_lab(p, ep, "upcr", base["upcr"] * r.uniform(0.8, 1.2), lt, res, med)
        # scenario values on the last visits (previous value kept comparable)
        last_ep, prev_ep = eps[-1], (eps[-2] if len(eps) > 1 else None)
        age = p.age_at(times[-1])
        if scen == "R-LES-02":
            self._set_extra(last_ep, "upcr", 610)
            if prev_ep:
                self._set_extra(prev_ep, "upcr", 240)
        elif scen == "R-LES-03":
            if prev_ep:
                self._patch_lab(prev_ep, "crea", 0.78)
            crea = 0.9
            while egfr(crea, age, p.sex) >= 56:
                crea += 0.02
            self._patch_lab(last_ep, "crea", crea)
        elif scen == "R-LES-04":
            if prev_ep:
                self._patch_lab(prev_ep, "alt", 22)
            self._patch_lab(last_ep, "alt", 56)
        elif scen == "R-LES-05":
            if prev_ep:
                self._patch_lab(prev_ep, "plt", 190)
            self._patch_lab(last_ep, "plt", 85)
        elif scen == "R-LES-06":
            if prev_ep:
                self._patch_lab(prev_ep, "hb", 12.6)
            self._patch_lab(last_ep, "hb", 8.6)
        # treatments
        if hcq:
            self._rx(p, eps[0], "hcq", times[0], None, med, loc, dose=r.choice([200, 400]))
        if pred:
            stop = r.random() < 0.4 and len(times) > 3
            self._rx(p, eps[0], "prednisona", times[0], times[len(times) // 2] if stop else None, med, loc,
                     dose=r.choice([5, 5, 7.5, 10]))
        if immuno:
            if scen == "R-LES-01-taronja":
                k = max(0, len(times) - 2)
            elif scen == "R-LES-04":
                k = len(times) - 2 if len(times) > 1 else 0
            else:
                k = min(len(times) - 1, r.randint(0, max(0, len(times) // 2)))
            self._rx(p, eps[k], immuno, times[k], None, med, loc)
        if scen == "estable-cyc" and len(times) > 4:
            # lupus nephritis induced with 6 monthly cyclophosphamide pulses at the start of follow-up, then MMF
            self._rx(p, eps[0], "cyc", times[0], times[0] + D(170), med, loc)
        self._serologies(p, eps, times, med, scen)
        self._adverse(p, eps, times, scen, immuno, med, loc)
        # screenings: ophthalmology for HCQ (yearly), cervical cytology (yearly), DMO every 3 years with prednisone
        if hcq:
            oft_last = now - D(r.randint(450, 480)) if scen == "R-LES-09" else now - D(r.randint(30, 300))
            self._screen(p, "oft_hcq", oft_last, times, eps, 365, med)
        self._screen(p, "citol", now - D(r.randint(30, 330)), times, eps, 365, med)
        if pred:
            self._screen(p, "dmo", now - D(r.randint(60, 900)), times, eps, 1095, med)
        # vaccination status and cardiovascular risk, recorded at the last visit
        t_form = times[-1] + M(20)
        for q, qd in K.VACCINES:
            if scen == "R-LES-08" and q == "PNEUMO":
                self._form(p, last_ep, K.FORM_VAC, "VAC", "Vacunes", q, qd, t_form, descr="No administrada", med=med, loc=loc)
                continue
            if q == "GRIP":
                vdate = dt.datetime(now.year, 10, r.randint(5, 30), 10, 0) if t_form.month >= 10 and t_form.year == now.year \
                    else midnight(t_form - D(r.randint(20, 300)))
            else:
                vdate = midnight(t_form - D(r.randint(200, 2500)))
            self._form(p, last_ep, K.FORM_VAC, "VAC", "Vacunes", q, qd, t_form, descr="Administrada",
                       date=min(vdate, midnight(t_form)), med=med, loc=loc)
        if scen == "R-LES-07":
            score, cat = round(r.uniform(10.5, 14.5), 1), "Elevat"
        else:
            score = round(r.uniform(0.5, 4.5), 1)
            cat = "Baix" if score < 2.5 else "Moderat"
        self._form(p, last_ep, K.FORM_RCV, "RCV", "Risc cardiovascular", "SCORE2", "SCORE2 (risc a 10 anys, %)", t_form,
                   num=score, descr=cat, med=med, loc=loc)

    def _serologies(self, p, eps, times, med, scen):
        """Baseline syphilis (VDRL, real codes) and IGRA (QuantiFERON, lab_microbiologia) before immunosuppression."""
        if scen == "R-LES-01-groc":
            return  # left without serologies on purpose: shown as "No consta"
        i = 0
        t = midnight(times[i] - D(self.r.randint(3, 6))) + H(8) + M(self.r.randint(0, 50))
        if not self._free(p.pid, t, margin=H(6)):
            t = times[i] - H(2)
        res = t + D(self.r.randint(2, 5))
        ref, units, grp = K.SEROLOGY_LABS["vdrl"]
        self.add("labs", patient_ref=p.pid, episode_ref=eps[i], extrac_date=t, result_date=res, load_date=self.load(res),
                 ou_med_ref=med, care_level_ref=None, lab_sap_ref=ref, lab_descr=DICT.lab(ref)[0], result_num=None,
                 result_txt="No reactiu", units=units, lab_group_ref=grp)
        sref, sdescr, method, mref, mdescr = K.IGRA
        result = "Indeterminat" if scen == "estable-rtx" else "Negatiu"
        self.add("lab_microbiologia", patient_ref=p.pid, episode_ref=eps[i], extrac_date=t, res_date=res, ou_med_ref=med,
                 mue_ref=sref, mue_descr=sdescr, method_descr=self.enc(method), micro_ref=mref, micro_descr=self.enc(mdescr),
                 result=self.enc(result))

    def _adverse(self, p, eps, times, scen, immuno, med, loc):
        """Adverse drug reactions recorded by the team for some patients (dynamic_forms RAM)."""
        ram = None
        if scen == "R-LES-04":
            ram = ("AZATIOPRINA", "Elevació de transaminases (ALT 56 U/L)", "Moderada", "Pendent de valorar")
        elif immuno == "mmf" and scen in ("estable", "estable-cyc") and self.r.random() < 0.5:
            ram = ("MICOFENOLAT DE MOFETIL", "Diarrea", "Lleu", "Resolta sense canvis")
        if not ram:
            return
        t = times[-1] + M(25)
        for q, qd, val in (("FARMAC", "Fàrmac", ram[0]), ("REACCIO", "Reacció", ram[1]), ("GRAVETAT", "Gravetat", ram[2]),
                           ("ESTAT", "Estat", ram[3])):
            self._form(p, eps[-1], K.FORM_RAM, "RAM", "Reaccions adverses", q, qd, t, text=val, med=med, loc=loc)

    def _set_extra(self, ep, key, value):
        ref = K.LABS[key][0]
        for row in reversed(self.t["labs"]):
            if row["episode_ref"] == ep and row["lab_sap_ref"] == ref:
                row["result_num"] = float(value)
                return
        raise KeyError("no %s row for episode %s" % (key, ep))

    def _screen(self, p, key, last_t, times, eps, every_days, med):
        """Provisions of a periodic screening ending at ``last_t``, each attached to the nearest visit episode."""
        t = last_t
        while t >= self.start and t >= times[0] - D(30):
            i = min(range(len(times)), key=lambda j: abs((times[j] - t).total_seconds()))
            tv = self._slot(t)
            if self._free(p.pid, tv) and tv <= self.now - H(2):
                self.provision(p, eps[i], key, tv, med)
            t -= D(every_days * self.r.uniform(0.92, 1.08))

    # ------------------------------------------------------------------ EPID cohort
    def _epid(self, p, prog, scen):
        r, now = self.r, self.now
        pg = K.PROGRAMS[prog]
        med, loc = pg["med"], pg["loc"]
        dxkey = {"NMOINT": "FPI" if r.random() < 0.7 else "NINE", "NMOCE": "EPID_MAS", "NMOSAR": "SARC"}[prog]
        if scen == "R-EPID-08":
            dx_t = now - D(r.randint(50, 60))
        else:
            dx_t = now - D(r.uniform(1.2, 8) * 365.25)
        self._issue(p, dxkey, dx_t)
        until = now - D(12) if scen == "ingressat" else now
        weeks = 26 if prog == "NMOSAR" else r.uniform(13, 17)
        if scen == "R-EPID-08":
            first_t = self._slot(dx_t + D(1))
            times = [first_t] if self._free(p.pid, first_t) else [self._slot(dx_t + D(3))]
        else:
            first = max(self.start + D(r.uniform(0, 120)), dx_t + D(14))
            times = self._schedule(p.pid, first, until, weeks)
            if scen != "ingressat":
                times = self._recent_visit(p.pid, times, 5, 18 if scen == "R-EPID-07" else 45)
        if not times:
            return
        # lung function model (% predicted) and predicted FVC in litres (simplified reference equation)
        sarc = dxkey == "SARC"
        fvc0 = r.uniform(75, 100) if sarc else r.uniform(62, 88)
        dlco0 = r.uniform(60, 90) if sarc else r.uniform(40, 70)
        rate = {"FPI": 3.5, "NINE": 1.5, "EPID_MAS": 2.0, "SARC": 0.0}[dxkey]
        drug = {"FPI": r.choice(["nintedanib", "pirfenidona"]), "NINE": "mmf", "EPID_MAS": "mmf",
                "SARC": r.choice(["prednisona", "prednisona", "mtx", None])}[dxkey]
        if drug in ("nintedanib", "pirfenidona"):
            rate = 2.0

        def pfr_at(t):
            yrs = max(0.0, (t - dx_t).days / 365.25)
            return fvc0 - rate * yrs + r.gauss(0, 1.2), dlco0 - rate * 1.2 * yrs + r.gauss(0, 1.8)

        eps = []
        pfr_done, tacar_done = [], []
        last_pfr_cut = now - D(r.randint(235, 250)) if scen == "R-EPID-01" else now
        last_tacar_cut = now - D(r.randint(425, 440)) if scen == "R-EPID-02" else now
        for i, tv in enumerate(times):
            ep = self._visit(p, prog, tv, first=(i == 0), dxkey=dxkey)
            eps.append(ep)
            lt = self._lab_time(p.pid, tv)
            self.emit_lab_set(p, ep, EPID_LABS, lt, {}, 0.0, med)
            need_pfr = not pfr_done or (tv - pfr_done[-1]).days >= 160 or (scen == "R-EPID-07" and i == len(times) - 1)
            if need_pfr and tv <= last_pfr_cut:
                t_pfr = tv - M(90)
                fvc, dlco = pfr_at(t_pfr)
                if scen == "R-EPID-07" and i == len(times) - 1:
                    # same reference as the mockup rule R-EPID-07: the PFR closest to 12 months before, within 6-15 months
                    cands = [row for row in self.t["dynamic_forms"] if row["patient_ref"] == p.pid and row["question_ref"] == "FVC_PCT"
                             and 180 <= (t_pfr - row["form_date"]).days <= 456]
                    ref = sorted(cands, key=lambda row: abs((t_pfr - row["form_date"]).days - 365))[:1]
                    if ref:
                        fvc = ref[0]["value_num"] - 6.5
                        dref = [row for row in self.t["dynamic_forms"] if row["patient_ref"] == p.pid
                                and row["question_ref"] == "DLCO_PCT" and row["form_date"] == ref[0]["form_date"]]
                        dlco = (dref[-1]["value_num"] if dref else dlco) - 8.0
                self._pfr(p, ep, t_pfr, fvc, dlco, med, loc)
                pfr_done.append(tv)
            need_tacar = not tacar_done or (tv - tacar_done[-1]).days >= 330
            if need_tacar and tv <= last_tacar_cut and scen != "R-EPID-04":
                self.provision(p, ep, "tacar", tv - H(3), med)
                tacar_done.append(tv)
            elif scen == "R-EPID-04" and need_tacar and tv < now - D(400):
                self.provision(p, ep, "tacar", tv - H(3), med)
                tacar_done.append(tv)
        if scen == "R-EPID-04":
            # TACAR requested 75 days ago, planned for 45 days ago and never performed (start_date NULL)
            req = self._slot(now - D(75))
            plan = self._slot(now - D(45))
            ep_req = min(zip(times, eps), key=lambda x: abs((x[0] - req).total_seconds()))[1]
            pr = C.PROVISIONS["tacar"]
            self.add("provisions", patient_ref=p.pid, episode_ref=ep_req, ou_med_ref_order=med, prov_ref=pr[0],
                     prov_descr=pr[1], level_1_ref=pr[2], level_1_descr=pr[3], level_2_ref=pr[4], level_2_descr=pr[5],
                     level_3_ref=pr[6], level_3_descr=pr[7], category=pr[8], start_date=None, end_date=None,
                     accession_number="%d%08d" % (req.year, self.uid("acc", 10_000_000, 99_999_999)),
                     ou_med_ref_exec=pr[9], start_date_plan=plan, end_date_plan=plan + M(20))
        if drug:
            k = min(1, len(times) - 1)
            dose = {"prednisona": r.choice([5, 10]), "mtx": 15}.get(drug)
            self._rx(p, eps[k], drug, times[k], None, med, loc, dose=dose)
            if dxkey == "EPID_MAS" and r.random() < 0.5:
                self._rx(p, eps[k], "prednisona", times[k], None, med, loc, dose=5)
            ram = {"nintedanib": ("NINTEDANIB", "Diarrea", "Moderada", "Tractada amb loperamida"),
                   "pirfenidona": ("PIRFENIDONA", "Fotosensibilitat cutània", "Lleu", "Fotoprotecció")}.get(drug)
            if ram and len(times) > k + 1 and r.random() < 0.6:
                t = times[k + 1] + M(25)
                for q, qd, val in (("FARMAC", "Fàrmac", ram[0]), ("REACCIO", "Reacció", ram[1]), ("GRAVETAT", "Gravetat", ram[2]),
                                   ("ESTAT", "Estat", ram[3])):
                    self._form(p, eps[k + 1], K.FORM_RAM, "RAM", "Reaccions adverses", q, qd, t, text=val, med=med, loc=loc)

    def _pfr(self, p, ep, t, fvc_pct, dlco_pct, med, loc):
        h = p.height or 165.0
        a = p.age_at(t)
        pred = (0.0576 * h - 0.026 * a - 4.34) if p.sex == 1 else (0.0443 * h - 0.026 * a - 2.89)
        fvc_pct = max(35.0, min(110.0, fvc_pct))
        dlco_pct = max(20.0, min(105.0, dlco_pct))
        fvc_l = max(0.8, pred * fvc_pct / 100)
        ratio = self.r.uniform(80, 88)
        values = {"FVC_L": round(fvc_l, 2), "FVC_PCT": round(fvc_pct), "FEV1_L": round(fvc_l * ratio / 100, 2),
                  "FEV1_FVC": round(ratio), "DLCO_PCT": round(dlco_pct)}
        self.provision(p, ep, "spiro", t, med, exec_unit="NML")
        self.provision(p, ep, "dlco", t + M(20), med, exec_unit="NML")
        for sec, sec_d, q, q_d in K.PFR_QUESTIONS:
            self._form(p, ep, K.FORM_PFR, sec, sec_d, q, q_d, t + M(40), num=float(values[q]), med=med, loc=loc)

    # ------------------------------------------------------------------ census
    def _admit(self, p, spec):
        """Admit ``p`` to the ward of ``spec`` so that the stay crosses the demo instant (retries with rollback)."""
        r, now = self.r, self.now
        unit_loc = C.SPECIALTIES[spec][2]
        mods = K.CENSUS_UNITS[spec]["modules"]
        if spec == "NML":
            mods = ["copd_exac"] if "COPD" in p.chronic else ["pneumonia"]
        elif "HF" in p.chronic:
            mods = ["heart_failure"]
        name = r.choice(mods)
        state = (p.busy, p.death, set(p.chronic), set(p.seen_spec), p.mdr, p.height, p.weight)
        for _attempt in range(40):
            snap = {t: len(rows) for t, rows in self.t.items()}
            t0 = now - D(r.uniform(0.4, 7.5))
            if t0 < p.busy + D(1):
                continue
            m = dict(MODULES[name], admit=1.0, hah=0.0, icu=0.0, mort=0.0, spec=spec, surgery=None)
            p.death = None
            self.cur_heap, self.seq = [], 0
            self.update_body(p, t0)
            self.process_acute(p, name, m, t0)
            new_eps = self.t["episodes"][snap.get("episodes", 0):]
            hosp = [e for e in new_eps if e["episode_type_ref"].startswith("HOSP")]
            ok = False
            if hosp and hosp[0]["end_date"] > now + H(8) and hosp[0]["start_date"] < now - H(1):
                ep = hosp[0]["episode_ref"]
                for mv in self.t["movements"][snap.get("movements", 0):]:
                    if mv["episode_ref"] == ep and mv["start_date"] <= now < mv["end_date"] and mv["ou_loc_ref"] == unit_loc:
                        ok = True
            if ok:
                self.roles[p.pid]["unit"] = unit_loc
                self.roles[p.pid]["module"] = name
                return
            for t, rows in self.t.items():
                del rows[snap.get(t, 0):]
            p.busy, p.death, p.chronic, p.seen_spec, p.mdr, p.height, p.weight = state[0], state[1], set(state[2]), \
                set(state[3]), state[4], state[5], state[6]
        raise RuntimeError("his2: could not admit patient %s to %s" % (p.pid, unit_loc))

    def _pending_labs(self, census):
        """This morning's extraction for about a third of the inpatients, reported after the demo instant (pending)."""
        now = self.now
        for p in census:
            if self.r.random() > 0.35:
                continue
            hosp = [e for e in self.t["episodes"] if e["patient_ref"] == p.pid and e["episode_type_ref"].startswith("HOSP")
                    and e["end_date"] > now]
            if not hosp:
                continue
            ep = hosp[-1]["episode_ref"]
            med = C.SPECIALTIES[[s for s, v in C.SPECIALTIES.items() if v[2] == self.roles[p.pid]["unit"]][0]][0]
            t = now - M(self.r.randint(15, 70))
            n0 = len(self.t["labs"])
            self.emit_lab_set(p, ep, ["hb", "wbc", "plt", "crea", "na", "k", "crp"], t, {}, 0.0, med)
            for row in self.t["labs"][n0:]:
                row["result_date"] = now + M(self.r.randint(30, 150))

    # ------------------------------------------------------------------ cut and filter
    def _cut(self):
        now, T = self.now, self.t
        late, open_eps, am_cross = set(), set(), {}
        for e in T["episodes"]:
            if e["start_date"] > now:
                late.add(e["episode_ref"])
            elif e["end_date"] is not None and e["end_date"] > now:
                if e["episode_type_ref"] == "AM":
                    am_cross[e["episode_ref"]] = e
                else:
                    e["end_date"] = None
                    open_eps.add(e["episode_ref"])

        def keep(table, fn):
            T[table] = [row for row in T[table] if fn(row)]

        for table in list(T):
            if T[table] and "episode_ref" in T[table][0]:
                keep(table, lambda row: row.get("episode_ref") not in late)
        points = {"encounters": "date", "diagnostics": "diag_date", "administrations": "administration_date",
                  "rc": "result_date", "dynamic_forms": "form_date", "procedures": "start_date",
                  "surgery_timestamps": "event_timestamp", "pathology_sample": "case_date",
                  "pathology_diagnostic": "case_date", "surgery_waiting_list": "registration_date"}
        for table, col in points.items():
            keep(table, lambda row: row.get(col) is None or row[col] <= now)
        keep("exitus", lambda row: row["exitus_date"] <= now.date())
        intervals = {"care_levels": ("start_date", "end_date"), "movements": ("start_date", "end_date"),
                     "perfusions": ("start_date", "end_date"), "special_records": ("start_date", "end_date"),
                     "tags": ("start_date", "end_date"), "health_issues": ("start_date", "end_date"),
                     "provisions": ("start_date", "end_date"), "surgery": ("start_date", "end_date"),
                     "prescriptions": ("start_drug_date", "end_drug_date")}
        for table, (a, b) in intervals.items():
            rows = []
            for row in T[table]:
                if row.get(a) is not None and row[a] > now:
                    continue
                if row.get(b) is not None and row[b] > now:
                    row[b] = None
                    if table == "health_issues":
                        row["end_motive"] = None
                rows.append(row)
            T[table] = rows
        # laboratory: extracted after now -> gone; reported after now -> pending (NULL result)
        keep("labs", lambda row: row["extrac_date"] <= now)
        for row in T["labs"]:
            if row["result_date"] is not None and row["result_date"] > now:
                row["result_date"], row["result_num"], row["result_txt"] = None, None, None
        for table, (ex, res) in {"micro": ("extrac_date", "res_date"), "antibiograms": ("extrac_date", "result_date"),
                                 "lab_microbiologia": ("extrac_date", "res_date")}.items():
            keep(table, lambda row: row[ex] <= now and (row.get(res) is None or row[res] <= now))
        # discharge-time rows of the episodes that are still open
        keep("adm_disch", lambda row: not (row["episode_ref"] in open_eps and row["mot_type"] == "END"))
        keep("diagnostic_related_groups", lambda row: row["episode_ref"] not in open_eps)
        # outpatient blocks crossing now end at their last visit up to now
        last_enc = {}
        for row in T["encounters"]:
            if row["episode_ref"] in am_cross:
                last_enc[row["episode_ref"]] = max(last_enc.get(row["episode_ref"], row["date"]), row["date"])
        for ep, e in am_cross.items():
            e["end_date"] = last_enc.get(ep, e["start_date"])
        # referential clean-up after the removals
        treats = {row["treatment_ref"] for row in T["prescriptions"]}
        keep("administrations", lambda row: row["treatment_ref"] in treats)
        keep("perfusions", lambda row: row["treatment_ref"] in treats)
        surg = {row["surgery_ref"] for row in T["surgery"]}
        keep("surgery_team", lambda row: row["surgery_ref"] in surg)
        keep("surgery_timestamps", lambda row: row["surgery_ref"] in surg)
        abg = {row["antibiogram_ref"] for row in T["antibiograms"]}
        keep("micro", lambda row: row.get("antibiogram_ref") in (None, "") or row["antibiogram_ref"] in abg)
        samples = {row["sample_ref"] for row in T["pathology_sample"]}
        keep("pathology_diagnostic", lambda row: row["sample_ref"] in samples)
        for table, rows in T.items():
            for row in rows:
                ld = row.get("load_date")
                if isinstance(ld, dt.datetime) and ld > now:
                    row["load_date"] = now
        self.open_episodes = open_eps

    def _filter(self):
        keep_ids = set(self.roles)
        for table in list(self.t):
            rows = self.t[table]
            if rows and "patient_ref" in rows[0]:
                self.t[table] = [row for row in rows if row["patient_ref"] in keep_ids]

    # ------------------------------------------------------------------ manifest
    def manifest(self):
        beds = {C.SPECIALTIES[s][2]: {"specialty": s, "descr": C.SPECIALTIES[s][3], "beds": v["beds"]}
                for s, v in K.CENSUS_UNITS.items()}
        return {"demo_now": self.now.isoformat(timespec="minutes"), "seed": self.cfg.seed, "pool": self.cfg.n_patients,
                "period": [self.cfg.start.isoformat(), self.now.date().isoformat()], "programs": K.PROGRAMS,
                "census_units": beds, "env_amb": K.ENV_AMB,
                "patients": [dict(patient_ref=pid, **role) for pid, role in sorted(self.roles.items())]}


def write_manifest(sim, out_dir):
    path = "%s/his2_manifest.json" % out_dir
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(sim.manifest(), fh, ensure_ascii=False, indent=1)
    return path
