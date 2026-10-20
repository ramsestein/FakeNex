"""Admission pathway: ED -> hospitalisation / HAH / surgery / delivery, with all linked clinical data."""
import datetime as dt
import math

from . import catalogs as C
from .modules import ADM_MOTIVES, DRG_NAMES, HOME_MEDS, TAGS
from .sim import (ACUTE_SNOMED, COVID_WINDOW, D, H, M, NEW_CHRONIC)

PLACE_DESCR = {"1": "Bloque quirúrgico", "2": "Gabinete diagnóstico y terapéutico", "3": "Cirugía menor",
               "4": "Radiología intervencionista o medicina nuclear", "5": "Sala de no intervención", "6": "Bloque obstétrico"}
WAITING_LIST = {"CGD": "Q041", "TRA": "Q051", "OBS": "Q061"}
INPATIENT_IMAGES = {"endo", "echo", "colono", "mri"}
EXCLUSIVE_ABX = ["ceftriaxona", "pip_taz", "meropenem"]


class InpatientMixin:
    # ------------------------------------------------------------- structure helpers
    def emit_levels(self, p, ep, groups):
        seq, or_seq = 0, 0
        for g in groups:
            self.add("care_levels", patient_ref=p.pid, episode_ref=ep, care_level_ref=g["cl"], start_date=g["start"], end_date=g["end"],
                     load_date=self.load(g["end"]), care_level_type_ref=g["type"])
            for sk, s, e in g["movs"]:
                seq += 1
                med, med_d, loc, loc_d = C.SPECIALTIES[sk]
                self.add("movements", patient_ref=p.pid, episode_ref=ep, start_date=s, end_date=e,
                         place_ref=self.r.randint(10 ** 9, 9 * 10 ** 9), ou_med_ref=med, ou_med_descr=med_d, ou_loc_ref=loc,
                         ou_loc_descr=loc_d, care_level_type_ref=g["type"], facility=C.FACILITY, load_date=self.load(e),
                         care_level_ref=g["cl"])
                if sk == "CIR":
                    or_seq = seq
        return or_seq

    def mk_group(self, typ, s, e, spec):
        return {"type": typ, "start": s, "end": e, "cl": self.new_cl(), "movs": [(spec, s, e)]}

    def episode_row(self, p, typ, s, e):
        ep = self.uid("e")
        self.add("episodes", patient_ref=p.pid, episode_ref=ep, episode_type_ref=typ, start_date=s, end_date=e, load_date=self.load(e))
        return ep

    def adm_disch(self, p, ep, start_key, end_key, s, e):
        for typ, key, t in (("ST", start_key, s), ("END", end_key, e)):
            ref, descr = ADM_MOTIVES[key]
            self.add("adm_disch", patient_ref=p.pid, episode_ref=ep, mot_ref=ref, mot_descr=descr, mot_type=typ, load_date=self.load(t))

    @staticmethod
    def sev_factory(t_ref, total_days, sev0, died):
        total = max(total_days, 0.5)
        tau = total / 2.2

        def f(t):
            d = max(0.0, (t - t_ref).total_seconds() / 86400)
            return min(1.3, sev0 * (1 + 0.35 * d / total)) if died else sev0 * math.exp(-d / tau)
        return f

    # ------------------------------------------------------------- main entry point
    def process_acute(self, p, name, m, t0):
        r = self.r
        age = p.age_at(t0)
        spec = m["spec"]
        sev0 = min(1.0, max(0.2, self.norm(0.62, 0.18)) + 0.08 * (age > 80) + 0.04 * len(p.chronic))
        skey = m.get("surgery")
        if skey and m.get("surg_p") and r.random() > m["surg_p"]:
            skey = None
        mode = m["mode"]
        ed_ep, ed_groups, h_start = None, None, t0
        admitted = mode != "ed" or r.random() < m["admit"]
        if mode == "ed":
            ed_ep, ed_groups, ed_end = self.ed_episode(p, name, m, t0, admitted, sev0)
            if not admitted:
                p.busy = ed_end
                return
            h_start = ed_end
        elif mode == "elective":
            self.elective_prelude(p, name, m, skey, t0, sev0)

        # ---- stay length, outcome, level of care
        setting = "HOSP_IQ" if skey else ("HAH" if r.random() < m["hah"] else "HOSP")
        los = max(0.5, self.lognorm(*m["los"]) * (1 + 0.012 * (age - 70)))
        if setting == "HAH":
            los = max(3.0, los * 1.4)
        icu = setting != "HAH" and r.random() < m["icu"] * (1.3 if age > 80 else 1.0)
        pdie = min(0.6, m["mort"] * math.exp(0.035 * (age - 70)) * (1.7 if icu else 0.5) * (1 + 0.1 * len(p.chronic)))
        died = r.random() < pdie
        if died and not icu and setting != "HAH" and r.random() < 0.4:
            icu = True
        if died:
            los *= 0.75
        h_end = h_start + D(los)
        or_in = or_out = surg_ref = None
        if skey:
            gap = H(r.uniform(2, 14)) if mode == "ed" else H(r.uniform(2.5, 4.5))
            or_in = h_start + gap
            h_end = max(h_end, or_in + H(8 + 24 * (skey != "appendectomy")))
        if p.death and p.death < h_end:
            h_end, died = max(p.death, h_start + H(6)), True
            p.death = h_end
        h_end = min(h_end, self.end)
        total_days = (h_end - t0).total_seconds() / 86400

        # ---- levels of care
        groups = self.build_levels(p, setting, spec, skey, h_start, h_end, icu, died, mode, or_in)
        ep = self.episode_row(p, setting, h_start, h_end)
        icu_g = next((g for g in groups if g["type"] == "ICU"), None)
        icu = icu_g is not None
        sev_fn = self.sev_factory(t0, total_days, sev0, died)
        wmed, _wd, wloc, _wld = C.SPECIALTIES[spec]
        if setting == "HAH":
            wmed, wloc = C.SPECIALTIES["HAH"][0], C.SPECIALTIES["HAH"][2]
        start_key = {"ed": "ed_admit", "elective": "elective", "direct": "ed_walkin"}[mode]
        end_key = "exitus" if died else ("voluntary" if r.random() < 0.03 else "transfer_out" if r.random() < 0.04 else "home")
        self.adm_disch(p, ep, start_key, end_key, h_start, h_end)

        # ---- surgery
        or_t_start = None
        if skey:
            or_t_start, or_t_out, surg_ref = self.surgery(p, ep, skey, or_in, -1, None)
            # place OR movement inside first ward group (rebuilt now that exact times are known)
            self.insert_or(groups, or_in, or_t_out)
        or_seq = self.emit_levels(p, ep, groups)
        if skey:
            for row in reversed(self.t["surgery"]):
                if row["surgery_ref"] == surg_ref:
                    if row["mov_ref"] == -1:
                        row["mov_ref"] = or_seq
                    break

        # ---- clinical content
        self.hospital_monitoring(p, ep, groups, h_start, h_end, m, sev_fn, died, mode, wloc, wmed, age)
        self.hospital_drugs(p, ep, name, m, groups, h_start, h_end, sev_fn, sev0, icu_g, setting, wloc, wmed, died)
        self.hospital_extras(p, ep, name, m, groups, h_start, h_end, or_t_start, sev_fn, sev0, died, wloc, wmed, age, icu_g, spec,
                             setting, skey, t0)
        self.hospital_coding(p, name, m, ep, groups, h_start, h_end, died, icu, sev0, age, setting, spec, los, t0)

        p.busy = h_end
        if not died:
            self.after_stay(p, name, m, ep, h_start, h_end, spec, skey, age, setting)
        elif p.death is None or p.death > h_end:
            p.death = h_end
        if mode == "direct":
            self.newborn(p, name, h_start, h_end, or_t_start, died)

    # ------------------------------------------------------------- levels
    def build_levels(self, p, setting, spec, skey, h_start, h_end, icu, died, mode, or_in):
        if setting == "HAH":
            return [self.mk_group("HAH", h_start, h_end, "HAH")]
        total = h_end - h_start
        typ = "SHORT" if (total < D(1) and not icu) else "WARD"
        if not icu:
            return [self.mk_group(typ, h_start, h_end, spec)]
        if skey:
            icu_s = or_in + H(7)
        elif mode == "ed" and self.r.random() < 0.5:
            icu_s = h_start
        else:
            icu_s = h_start + D(self.r.uniform(0.3, max(0.35, min(3, total.total_seconds() / 86400 * 0.6))))
        icu_s = min(icu_s, h_end - H(3)) if h_end - H(3) > h_start else h_start
        icu_len = D(min(max(0.7, self.lognorm(3.5, 2.5)), 25))
        icu_e = h_end if died else min(h_end - M(30), icu_s + icu_len)
        if icu_e <= icu_s + M(30):
            icu_e = min(h_end, icu_s + H(6))
        groups = []
        if icu_s - h_start > M(20):
            groups.append(self.mk_group("WARD", h_start, icu_s, spec))
        groups.append(self.mk_group("ICU", icu_s, icu_e, "UCI"))
        if h_end - icu_e > M(20):
            groups.append(self.mk_group("WARD", icu_e, h_end, spec))
        return groups

    def insert_or(self, groups, t_in, t_out):
        for g in groups:
            if g["type"] != "ICU" and g["start"] <= t_in and g["end"] >= t_out:
                sk, s, e = g["movs"][0]
                movs = []
                if t_in - s > M(5):
                    movs.append((sk, s, t_in))
                movs.append(("CIR", t_in, t_out))
                if e - t_out > M(1):
                    movs.append((sk, t_out, e))
                g["movs"] = movs
                return
        g = groups[0]
        sk, s, e = g["movs"][0]
        g["movs"] = [("CIR", s, min(e, s + M(90))), (sk, min(e, s + M(90)), e)]

    # ------------------------------------------------------------- ED
    def ed_episode(self, p, name, m, t0, admitted, sev0):
        r = self.r
        dur = min(30, max(1.0, self.lognorm(9 if admitted else (3.5 if name == "ed_minor" else 4.5), 4)))
        ed_end = t0 + H(dur)
        ep = self.episode_row(p, "EM", t0, ed_end)
        g = self.mk_group("EM", t0, ed_end, "URG")
        groups = [g]
        self.emit_levels(p, ep, groups)
        self.adm_disch(p, ep, "ed_walkin", "admitted" if admitted else "home", t0, ed_end)
        self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=t0, load_date=self.load(t0), ou_med_ref="URG", ou_loc_ref="URG1",
                 encounter_type="UR", agen_ref=None, act_type_ref=None)
        if m.get("ed_dx"):
            code, descr = m["ed_dx"]
        else:
            pool = m["ed_dx_pool"]
            code, descr, _w = self.choice_w(pool, [x[2] for x in pool])
        self.diag_row(p, ep, code, descr, "E", "-", 12, ed_end)
        # labs
        do_labs = admitted or r.random() < (0.35 if name == "ed_minor" else 0.8)
        peaks = m["labs_peak"]
        if do_labs:
            keys = list(dict.fromkeys(C.PANELS[m["panel"]] + [k for k in peaks if k in C.LABS]))
            if name == "ed_minor":
                keys = C.PANELS["basic"]
            self.emit_lab_set(p, ep, keys, t0 + M(r.randint(25, 90)), None, peaks, sev0, "URG", groups, cat=admitted and r.random() < 0.7)
        # vitals (manual)
        for k in range(r.randint(1, 3)):
            self.vitals_set(p, t0 + M(10 + 70 * k + r.randint(0, 20)), sev0 * (1 - 0.15 * k), m["vit_peak"], False, "URG1", "URG")
        # imaging / ECG
        for key, pr in m["images"]:
            if key in INPATIENT_IMAGES or r.random() > pr:
                continue
            self.provision(p, ep, key, t0 + M(r.randint(35, 200)), "URG", planned=False)
        if admitted and m["micro"]:
            self.micro_for_module(p, ep, m, t0, groups, "URG", False)
        for key, pr in m["labmicro"]:
            if r.random() < pr:
                self.lab_micro(p, ep, t0 + M(r.randint(20, 90)), key, self.pcr_positive(name, m, key, t0), "URG")
        return ep, groups, ed_end

    def pcr_positive(self, name, m, key, t):
        if key in m.get("force_positive", ()):
            return True
        if key == "covid":
            return self.r.random() < (0.12 if COVID_WINDOW[0] <= t <= COVID_WINDOW[1] else 0.005)
        if key == "flu":
            return self.r.random() < (0.12 if t.month in (12, 1, 2, 3) else 0.01)
        if name == "urosepsis":
            return self.r.random() < 0.8
        return self.r.random() < 0.05

    # ------------------------------------------------------------- elective pre-admission
    def elective_prelude(self, p, name, m, skey, t_adm, sev0):
        r = self.r
        spec = m["spec"]
        med = C.SPECIALTIES[spec][0]
        reg = (t_adm - D(r.randint(30, 150))).replace(hour=0, minute=0, second=0)
        dec = None
        if reg > p.busy and not (p.death and reg >= p.death):
            res = self.process_am(p, reg + H(10), spec=spec, reason=m["dx_p"], block=False)
            dec = res[0] if res else None
        pre_t = self.weekday_day((t_adm - D(r.randint(6, 15))).replace(hour=0, minute=0, second=0)) + H(r.randint(9, 15))
        pre_t = min(max(pre_t, p.busy + H(1)), t_adm - H(3))
        pre_ep = self.uid("e")
        self.add("episodes", patient_ref=p.pid, episode_ref=pre_ep, episode_type_ref="AM", start_date=pre_t, end_date=pre_t,
                 load_date=self.load(pre_t))
        self.add("encounters", patient_ref=p.pid, episode_ref=pre_ep, date=pre_t, load_date=self.load(pre_t), ou_med_ref="ANE",
                 ou_loc_ref="ANECE", encounter_type="PA", agen_ref=None, act_type_ref=None)
        self.provision(p, pre_ep, "visit_first", pre_t, "ANE", exec_unit="ANECE")
        self.diag_row(p, pre_ep, m["dx_p"][0], m["dx_p"][1], "A", "-", 13, pre_t)
        self.emit_lab_set(p, pre_ep, C.PANELS["preop"], pre_t - H(r.randint(1, 4)), None, {}, 0.0, "ANE", None)
        self.provision(p, pre_ep, "ecg", pre_t, "ANE", exec_unit="CAR")
        if p.age_at(pre_t) > 60 and r.random() < 0.7:
            self.provision(p, pre_ep, "cxr", pre_t, "ANE", exec_unit="RAD")
        self.dynamic_anthro(p, pre_ep, pre_t, "ANE", "ANECE")
        for key, pr in m["images"]:
            if key in ("ct", "colono") and r.random() < pr:
                self.provision(p, pre_ep, key, pre_t - D(r.randint(7, 30)), med)
        qcode = C.SURGERY[skey][0]
        self.add("surgery_waiting_list", patient_ref=p.pid, episode_ref=dec or pre_ep, surgeon_code=self.staff_id("surgeon"),
                 waiting_list=WAITING_LIST.get(spec, "Q041"), planned_date=t_adm.replace(hour=8 + r.randint(0, 1), minute=0, second=0),
                 proc_ref=qcode if r.random() < 0.6 else None, registration_date=reg, requesting_physician=self.staff_id("physician"),
                 priority=self.choice_w([1, 2, 3, 9], [0.1, 0.25, 0.3, 0.35]))
        p.busy = max(p.busy, pre_t)

    # ------------------------------------------------------------- monitoring: labs & vitals
    def hospital_monitoring(self, p, ep, groups, h_start, h_end, m, sev_fn, died, mode, loc, med, age):
        r = self.r
        peaks, extras = m["labs_peak"], [k for k in m["labs_peak"] if k in C.LABS]
        if mode != "ed":
            keys = list(dict.fromkeys(C.PANELS["full"] + extras))
            self.emit_lab_set(p, ep, keys, h_start + H(1), None, peaks, sev_fn(h_start), med, groups, cat=True)
        self.rc_weight(p, h_start + M(30), loc, med)
        for g in groups:
            s, e, typ = g["start"], g["end"], g["type"]
            if typ == "ICU":
                t = s + H(1)
                while t < e:
                    keys = C.PANELS["icu"] + [k for k in extras if k not in C.PANELS["icu"]]
                    self.emit_lab_set(p, ep, keys, t, None, peaks, sev_fn(t), "ANE", groups)
                    t += H(8)
                t = s
                n = 0
                while t < e:
                    self.vitals_set(p, t, sev_fn(t), m["vit_peak"], True)
                    t += H(1) if n < 48 else H(2)
                    n += 1
            elif typ == "HAH":
                t = s + D(1)
                while t < e:
                    self.emit_lab_set(p, ep, C.PANELS["basic"], t.replace(hour=9), None, peaks, sev_fn(t), med, groups)
                    t += D(2)
                t = s + H(2)
                while t < e:
                    self.vitals_set(p, t.replace(hour=10, minute=r.randint(0, 40)) if t.hour != 10 else t, sev_fn(t), m["vit_peak"], False, loc, med)
                    t += D(1)
            else:
                day = (s + D(1)).replace(hour=6, minute=r.randint(0, 40), second=0, microsecond=0) if s.hour >= 5 else s.replace(hour=6)
                n = 0
                while day < e - H(1):
                    if r.random() < (0.9 if n < 7 else 0.6):
                        keys = list(dict.fromkeys(C.PANELS["basic"] + (extras if n < 4 else [])))
                        self.emit_lab_set(p, ep, keys, day, None, peaks, sev_fn(day), med, groups)
                    day += D(1)
                    n += 1
                step = H(6) if typ == "SHORT" else H(8)
                t = s + H(1)
                while t < e:
                    self.vitals_set(p, t + M(r.randint(-25, 25)), sev_fn(t), m["vit_peak"], False, loc, med)
                    t += step

    # ------------------------------------------------------------- drugs & perfusions
    def hospital_drugs(self, p, ep, name, m, groups, h_start, h_end, sev_fn, sev0, icu_g, setting, loc, med, died):
        r = self.r
        drugs = list(m["drugs"])
        abx = [d for d in drugs if d in EXCLUSIVE_ABX]
        if len(abx) > 1:
            keep = ("meropenem" if (sev0 > 0.88 or p.mdr or r.random() < 0.15) else "pip_taz" if sev0 > 0.7 else "ceftriaxona")
            keep = keep if keep in abx else abx[0]
            drugs = [d for d in drugs if d not in EXCLUSIVE_ABX or d == keep]
        total = h_end - h_start
        taken = set()
        for key in drugs:
            if r.random() > 0.9:
                continue
            atc = C.DRUGS[key][2]
            t_s = h_start + H(r.uniform(0.2, 3))
            if t_s >= h_end:
                continue
            dur = total
            if atc.startswith("J01"):
                dur = D(r.uniform(5, 9)) if key != "cefazolina" else D(1)
            elif key in ("metilpred", "dexametasona", "prednisona"):
                dur = D(r.uniform(5, 10))
            elif key in ("oxitocina", "ondansetron"):
                dur = D(1)
            self.prescribe(p, ep, key, t_s, min(h_end, t_s + dur), groups, loc, med)
            taken.add(key)
        for c in sorted(p.chronic):
            for hm in HOME_MEDS.get(c, []):
                if hm not in taken and r.random() < 0.75:
                    self.prescribe(p, ep, hm, h_start + H(r.uniform(1, 6)), h_end, groups, loc, med)
                    taken.add(hm)
        if icu_g and r.random() < m["shock"] and setting != "HAH":
            t_s = icu_g["start"] + H(r.uniform(0, 8))
            t_e = min(icu_g["end"], t_s + D(min(8, max(0.3, self.lognorm(2.0, 1.5)))))
            if t_e > t_s + M(30):
                self.perfuse(p, ep, "noradrenalina", t_s, t_e, groups, "ICU", "ANE", sev_fn)
        for pf in m.get("perf", []):
            t_s = h_start + H(r.uniform(0.5, 2))
            t_e = min(h_end, t_s + D(r.uniform(0.75, 1.3)))
            if t_e > t_s + H(2):
                self.perfuse(p, ep, pf, t_s, t_e, groups, loc, med, sev_fn)

    # ------------------------------------------------------------- everything else inside the stay
    def hospital_extras(self, p, ep, name, m, groups, h_start, h_end, or_start, sev_fn, sev0, died, loc, med, age, icu_g, spec,
                        setting, skey, t0):
        r = self.r
        days = (h_end - h_start).total_seconds() / 86400
        self.dynamic_anthro(p, ep, h_start + H(1), med, loc)
        self.scales(p, ep, h_start + H(2), loc, med, sev0, icu_g is not None, neuro=(name == "stroke"))
        if icu_g:
            self.icu_screen(p, ep, icu_g["start"], groups, "ANE")
            if days < 9:
                self.special_balance(p, ep, icu_g["start"], icu_g["end"], "ICU", "ANE")
            if (died and r.random() < 0.7) or (age > 75 and r.random() < 0.1):
                self.let_form(p, ep, icu_g["end"] - D(r.uniform(0.1, 1)) if died else icu_g["start"] + D(1), "ICU", "ANE", intubation=r.random() < 0.2)
        if m.get("form_ira"):
            self.dyn(p, ep, loc, med, h_start + H(3), "AL", "Alertas", "TIPUS_IRA", "Tipus d'IRA", "TIPUS_IRA", "Tipus d'IRA",
                     "P_TIPUS_IR", "preguntes IRA", "TIPUS_1", "causa ingres", text="13-Ingrés per altra causa amb IRA-",
                     descr="Ingrés per altra causa amb IRA")
        if age > 70 and days > 4 and setting == "HOSP" and r.random() < 0.12:
            self.special_wound(p, ep, h_start + D(r.uniform(2, max(2.1, days - 1))), loc, med)
        # inpatient-only studies
        proc_t = {}
        for key, pr in m["images"]:
            if key in INPATIENT_IMAGES and r.random() < pr:
                tt = h_start + H(r.uniform(2, min(36, days * 24 * 0.8 + 3)))
                self.provision(p, ep, key, tt, med, planned=False)
                proc_t[key] = tt
        # procedures
        for i, (code, descr, place, pr) in enumerate(m["proc"]):
            if r.random() > pr:
                continue
            if place == "1" and or_start:
                tt = or_start
            elif place == "6":
                tt = h_start + H(r.uniform(3, 9))
            else:
                tt = h_start + H(r.uniform(1, max(2, min(48, days * 24 * 0.5))))
            self.add("procedures", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, catalog="10", code=code,
                     descr=descr, text=self.r.choice(["Abordaje laparoscópico", "Sin incidencias", "Anestesia general"])
                     if r.random() < 0.3 and place == "1" else None, place_ref=place, place_descr=PLACE_DESCR.get(place),
                     class_="P" if i == 0 else "S",
                     start_date=tt, load_date=self.load(tt))
        # pathology
        if skey and m.get("path") and or_start:
            self.pathology(p, ep, m["path"], or_start)
        elif m.get("path_endo") and "endo" in proc_t and r.random() < 0.3:
            self.pathology(p, ep, ("stomach", "Estómago", "Gastritis crónica"), proc_t["endo"] + H(1))
        # follow-up microbiology of the stay
        if m["micro"] and name == "urosepsis" and days > 3 and r.random() < 0.3:
            self.culture(p, ep, "blood", h_start + D(2) + H(r.uniform(0, 8)), None, groups, med)
        if name in ("pneumonia", "covid") and r.random() < 0.02:
            self.lab_micro(p, ep, h_start + D(r.uniform(2, max(2.1, days))), "cdiff", r.random() < 0.3, med)

    # ------------------------------------------------------------- coding: dx, DRG, tags, problem list
    def hospital_coding(self, p, name, m, ep, groups, h_start, h_end, died, icu, sev0, age, setting, spec, los, t0):
        r = self.r
        td = max(h_start + H(1), h_end - H(r.uniform(1, 8)))
        seen = set()

        def dx(code, descr, cls, poa):
            if code in seen:
                return
            seen.add(code)
            self.diag_row(p, ep, code, descr, cls, poa, 12, td)

        dx(*m["dx_p"], "P", "Y")
        for code, descr, pr, poa in m["dx_s"]:
            if r.random() < pr * (1.3 if icu else 1.0):
                dx(code, descr, "S" if r.random() < 0.9 else "H", poa)
        comorb = sorted(p.chronic)
        r.shuffle(comorb)
        for key in comorb[:5]:
            if r.random() < 0.55:
                dx(C.CHRONIC[key][2], C.CHRONIC[key][3], "S", "Y")
        if age > 78 and los > 5 and r.random() < 0.12:
            dx("F05", "Delirium debido a afección fisiológica conocida", "S", "N")
        if died and icu and r.random() < 0.3:
            dx("R57.9", "Shock no especificado", "S", "N")
        if m["drg"]:
            base, w, mdc = m["drg"]
            soi = min(4, 1 + (sev0 > 0.55) + icu + (age > 85 or died))
            rom = min(4, 1 + (age > 75) + icu + died)
            weight = round(w * (1 + 0.35 * (sev0 - 0.5) + 0.4 * icu + 0.015 * los) * r.uniform(0.93, 1.07), 4)
            self.add("diagnostic_related_groups", patient_ref=p.pid, episode_ref=ep, weight=weight, drg_ref=base, severity_ref=str(soi),
                     severity_descr=DRG_NAMES[soi], mortality_risk_ref=str(rom), mortality_risk_descr=DRG_NAMES[rom], mdc_ref=mdc,
                     load_date=self.load(h_end))
        tags = []
        if m.get("tag"):
            tags.append(m["tag"])
        if died and age > 75 and r.random() < 0.3:
            tags.append("PAL")
        if icu and groups[0]["type"] == "ICU" and r.random() < 0.4:
            tags.append("UGO")
        if name == "heart_failure" and len(p.chronic) >= 3:
            tags.append("CRON")
        for tg in dict.fromkeys(tags):
            ref, grp, sub, descr = TAGS[tg]
            active = r.random() < 0.6
            self.add("tags", patient_ref=p.pid, episode_ref=ep, tag_ref=ref, tag_group=grp, tag_subgroup=sub, tag_descr=descr,
                     inactive_atr=0 if active else 1, start_date=h_start, end_date=None if active else h_end, load_date=self.load(h_end))
        acute = ACUTE_SNOMED.get(name)
        if acute:
            self.add("health_issues", patient_ref=p.pid, episode_ref=ep, snomed_ref=acute[0], snomed_descr=acute[1],
                     ou_med_ref=C.SPECIALTIES[spec][0], start_date=h_start.replace(hour=0, minute=0, second=0),
                     end_date=(h_end + D(r.randint(20, 60))).replace(hour=0, minute=0, second=0), end_motive="03", load_date=self.load(h_end))

    # ------------------------------------------------------------- after discharge
    def after_stay(self, p, name, m, ep, h_start, h_end, spec, skey, age, setting):
        r = self.r
        key = NEW_CHRONIC.get(name)
        if key:
            self.add_chronic(p, key, ep, h_start)
        if age > 75 and r.random() < m["mort"] * 0.6:
            td = h_end + D(r.uniform(3, 30))
            if td < self.end and (p.death is None or td < p.death):
                p.death = td
        if p.death and p.death < h_end + D(60):
            return
        if r.random() < (0.85 if skey else 0.3) and spec in C.OUTPATIENT_LOC:
            self.schedule_followup(h_end + D(r.randint(14, 60)), spec, m["dx_p"])

    # ------------------------------------------------------------- newborn
    def newborn(self, mother, name, h_start, h_end, or_start, died):
        r = self.r
        t_birth = or_start + M(r.randint(10, 35)) if or_start else h_start + H(r.uniform(3, 9))
        baby = self.make_patient(birth=t_birth.date(), sex=1 if r.random() < 0.51 else 2)
        baby.death = None
        self.emit_patient(baby)
        end = max(h_end, t_birth + H(36))
        ep = self.episode_row(baby, "HOSP_RN", t_birth, end)
        g = self.mk_group("WARD", t_birth, end, "NEO")
        self.emit_levels(baby, ep, [g])
        self.adm_disch(baby, ep, "ed_walkin", "home", t_birth, end)
        code = "Z38.01" if or_start else "Z38.00"
        self.diag_row(baby, ep, code, "Recién nacido único, nacido en hospital, por cesárea" if or_start else
                      "Recién nacido único, nacido en hospital, parto vaginal", "P", "Y", 12, end - H(2))
        self.add("diagnostic_related_groups", patient_ref=baby.pid, episode_ref=ep, weight=round(0.22 * r.uniform(0.95, 1.05), 4),
                 drg_ref=626, severity_ref="1", severity_descr="Minor", mortality_risk_ref="1", mortality_risk_descr="Minor",
                 mdc_ref="15", load_date=self.load(end))
        self.dyn(baby, ep, "ELE1", "NEO", t_birth + H(1), "EF", "Exploración física", "ANTROP", "Antropometría", "ANTROP",
                 "Antropometría", "MEDIDES", "Medidas", "PES", "peso", num=round(self.norm(3.3, 0.45, 2.0, 4.8), 2))
