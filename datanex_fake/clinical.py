"""Row emitters for clinical-event tables (labs, rc, drugs, micro, forms, surgery...)."""
import datetime as dt

from . import catalogs as C
from .sim import D, H, M

NORAD_QUIRK_DATE = dt.datetime(2022, 11, 23)


class ClinicalMixin:
    # ------------------------------------------------------------- helpers
    @staticmethod
    def cl_at(groups, t):
        if not groups:
            return None
        for g in groups:
            if g["start"] <= t <= g["end"]:
                return g["cl"]
        return None

    def new_treat(self):
        return self.uid("tr", 20_000_000, 89_999_999)

    def staff_id(self, role):
        return self.r.choice(self.staff[role])

    # ------------------------------------------------------------- diagnostics / provisions
    def diag_row(self, p, ep, code, descr, cls, poa, catalog, t):
        self.add("diagnostics", patient_ref=p.pid, episode_ref=ep, diag_date=t, diag_ref=self.diag_ref(code), catalog=catalog,
                 code=code, diag_descr=descr, class_=cls, poa=poa, load_date=self.load(t))

    def provision(self, p, ep, key, t, order_med, exec_unit=None, planned=True):
        pr = C.PROVISIONS[key]
        ref, descr, l1, l1d, l2, l2d, l3, l3d, cat, ex = pr
        dur = self.r.randint(15, 40) if cat == 6 else self.r.randint(10, 30)
        acc = "%d%08d" % (t.year, self.uid("acc", 10_000_000, 99_999_999))
        sched = planned and self.r.random() < 0.6
        row = dict(patient_ref=p.pid, episode_ref=ep, ou_med_ref_order=order_med, prov_ref=ref,
                   prov_descr=descr + ("\n" if self.cfg.quirks and self.r.random() < 0.5 else ""),
                   level_1_ref=l1 + ("_inferido" if self.cfg.quirks and self.r.random() < 0.03 else ""), level_1_descr=l1d,
                   level_2_ref=l2, level_2_descr=l2d, level_3_ref=l3, level_3_descr=l3d, category=cat, start_date=t,
                   end_date=t + M(dur), accession_number=acc, ou_med_ref_exec=exec_unit or ex or order_med,
                   start_date_plan=t if sched else None, end_date_plan=t + M(dur) if sched else None)
        self.add("provisions", **row)
        if self.cfg.quirks and self.r.random() < 0.04:
            dup = dict(row)
            dup["start_date"] = t + dt.timedelta(seconds=self.r.randint(1, 90))
            self.add("provisions", **dup)
        if cat == 6:
            self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=t, load_date=self.load(t), ou_med_ref=order_med,
                     ou_loc_ref=None, encounter_type="PR", agen_ref="TCP1" if key == "ct" else "RXP1", act_type_ref="CNRL")

    # ------------------------------------------------------------- laboratory
    def emit_lab_set(self, p, ep, keys, t, _unused, peaks, sev, ou_med, groups=None, cat=False):
        res = t + M(min(480, max(25, self.lognorm(110, 70))))
        cl = self.cl_at(groups, t)
        for key in keys:
            ref, descr, units, loinc, mean, sd, lo, hi, dec, grp = C.LABS[key]
            base = p.base[key]
            pk = peaks.get(key)
            v = base if pk is None else base + (pk * self.r.uniform(0.85, 1.15) - base) * sev
            v += self.r.gauss(0, sd * 0.3)
            v = round(min(max(v, lo), hi), dec)
            self.add("labs", patient_ref=p.pid, episode_ref=ep, extrac_date=t, result_date=res, load_date=self.load(res),
                     ou_med_ref=ou_med, care_level_ref=cl, lab_sap_ref=ref, lab_descr=descr, result_num=v, result_txt=None,
                     units=units, lab_group_ref=grp)
        if cat:
            for ref, descr, _loinc, vals, w in C.CATEGORICAL_LABS:
                v = p.abo[0] if ref == "LAB1111" else p.abo[1]
                self.add("labs", patient_ref=p.pid, episode_ref=ep, extrac_date=t, result_date=res, load_date=self.load(res),
                         ou_med_ref=ou_med, care_level_ref=cl, lab_sap_ref=ref, lab_descr=descr, result_num=None, result_txt=v,
                         units="N.D.", lab_group_ref="G_IMH")

    # ------------------------------------------------------------- clinical records (rc)
    def vitals_set(self, p, t, sev, peaks, icu=False, loc=None, med=None):
        vb = p.vbase
        vals = {}
        for key in ("TAS", "TAD", "FC", "TEMP", "PULSIOX", "FR"):
            base = vb[key]
            pk = peaks.get(key)
            if pk is None and key == "TAD" and "TAS" in peaks:
                pk = base + (peaks["TAS"] - vb["TAS"]) * 0.45
            v = base if pk is None else base + (pk - base) * sev
            spec = C.VITALS[key]
            v = min(max(v + self.r.gauss(0, spec[4]), spec[5]), spec[6])
            vals[key] = round(v, spec[7])
        if icu or vals["PULSIOX"] < 92:
            vals["FIO2"] = round(min(100, max(21, 21 + max(0, 94 - vals["PULSIOX"]) * 3.2 + (10 if icu else 0))), 0)
        if self.cfg.quirks and self.r.random() < 0.0015:
            if self.r.random() < 0.5:
                vals["TAS"] = 1
            else:
                vals["PULSIOX"] = 4
        if icu:
            meas = self.choice_w([2, 1, 0], [0.8, 0.05, 0.15])
        else:
            meas = 0 if self.r.random() < 0.85 else 2
        for key, v in vals.items():
            spec = C.VITALS[key]
            self.add("rc", patient_ref=p.pid, episode_ref=None, result_date=t, meas_type_ref=str(meas),
                     ou_loc_ref=loc if meas == 0 else None, ou_med_ref=med if meas == 0 else None, rc_sap_ref=spec[0],
                     rc_descr=spec[1], result_num=v, result_txt=None, units=spec[2], care_level_ref=None, load_date=self.load(t))
        if meas == 0 and self.r.random() < 0.3:
            level = 1 + int(sev > 0.6) + int(sev > 0.9)
            for ref, descr, txt in (("ESTADO_CONCIENC", "Estado de conciencia", "ESTADO_CONCIENC_%d" % level),
                                    ("ABDOMEN_DIST", "Distensión abdominal", "ABDOMEN_DIST_%d" % (1 + int(self.r.random() < 0.15)))):
                self.add("rc", patient_ref=p.pid, episode_ref=None, result_date=t, meas_type_ref="0", ou_loc_ref=loc, ou_med_ref=med,
                         rc_sap_ref=ref, rc_descr=descr, result_num=None, result_txt=txt, units=None, care_level_ref=None,
                         load_date=self.load(t))

    def rc_weight(self, p, t, loc, med):
        self.add("rc", patient_ref=p.pid, episode_ref=None, result_date=t, meas_type_ref="0", ou_loc_ref=loc, ou_med_ref=med,
                 rc_sap_ref="PESO", rc_descr="Peso", result_num=round(p.weight + self.r.gauss(0, 0.4), 1), result_txt=None,
                 units="kg", care_level_ref=None, load_date=self.load(t))

    # ------------------------------------------------------------- drugs
    def prescribe(self, p, ep, key, t0, t1, groups, loc, med, env=4):
        ref, descr, atc, atcd, route, ph, unit, dose, freq, prn = C.DRUGS[key]
        rref, rdescr = C.ROUTES[route]
        phref, phdescr = C.PHFORMS[ph]
        treat = self.new_treat()
        self.add("prescriptions", patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, prn="X" if prn else None, freq_ref=freq,
                 phform_ref=phref, phform_descr=phdescr, prescr_env_ref=env, adm_route_ref=rref, route_descr=rdescr, atc_ref=atc,
                 atc_descr=atcd, ou_loc_ref=loc, ou_med_ref=med, start_drug_date=t0, end_drug_date=t1, load_date=self.load(t0),
                 drug_ref=ref, drug_descr=descr, enum="0", dose=float(dose), unit=unit, care_level_ref=self.cl_at(groups, t0))
        hours = C.FREQ[freq]
        day = t0.replace(hour=0, minute=0, second=0, microsecond=0)
        n_days = 0
        while day <= t1 and n_days < 21:
            slots = [day + H(h) + M(self.r.randint(-10, 25)) for h in hours]
            if prn:
                slots = [day + H(self.r.randint(7, 22)) + M(self.r.randint(0, 59))] if self.r.random() < 0.5 else []
            for ts in slots:
                if ts < t0 or ts > t1:
                    continue
                notgiven = self.r.random() < 0.035
                self.add("administrations", patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, administration_date=ts,
                         route_ref=rref, route_descr=rdescr, prn="X" if prn else None, given="X" if notgiven else None,
                         not_given_reason_ref=self.r.choice([1, 3, 7]) if notgiven else 0, drug_ref=ref, drug_descr=descr,
                         atc_ref=atc, atc_descr=atcd, enum=0, quantity=0.0 if notgiven else float(dose), quantity_planing=float(dose),
                         quantity_unit=unit, load_date=self.load(ts), care_level_ref=self.cl_at(groups, ts))
            day += D(1)
            n_days += 1
        return treat

    def perfuse(self, p, ep, key, t0, t1, groups, loc, med, sev_fn):
        ref, bag, atc, atcd, amp, amp_atc, mg, vol, rng = C.PERFUSIONS[key]
        rref, rdescr = C.ROUTES["PERF"]
        phref, phdescr = C.PHFORMS["PERF"]
        treat = self.new_treat()
        conc = mg * 1000 / vol if rng else mg / vol          # ug/mL (noradrenaline) or U/mL (insulin)
        unit_amp = "MG" if rng else "UI"
        bag_descr, bag_atc = bag, atc
        if self.cfg.quirks and key == "noradrenalina" and t0 >= NORAD_QUIRK_DATE:
            bag_descr, bag_atc = "N.D.", None
        common = dict(patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, prn=None, freq_ref="PERF", phform_ref=phref,
                      phform_descr=phdescr, prescr_env_ref=4, adm_route_ref=rref, route_descr=rdescr, ou_loc_ref=loc, ou_med_ref=med,
                      start_drug_date=t0, end_drug_date=t1, load_date=self.load(t0), care_level_ref=self.cl_at(groups, t0))
        self.add("prescriptions", atc_ref=bag_atc, atc_descr=atcd if bag_atc else None, drug_ref=ref, drug_descr=bag_descr, enum="0",
                 dose=vol, unit="ML", **common)
        self.add("prescriptions", atc_ref=amp_atc, atc_descr="Norepinefrina" if rng else "Insulina humana", drug_ref=ref + "A",
                 drug_descr=amp, enum="1", dose=mg, unit=unit_amp, **common)
        t, n, bag_t = t0, 1, t0
        d0 = self.r.uniform(*rng) if rng else 0.1
        while t < t1:
            step = M(self.r.randint(60, 240))
            tn = min(t + step, t1)
            s = sev_fn(t)
            if rng:
                frac = (t - t0) / max(t1 - t0, M(1))
                wean = 1 - 0.85 * max(0.0, frac - 0.5) * 2         # weaning over the second half
                dose_u = min(rng[1], d0 * (0.5 + 1.2 * s) * wean)
                rate = max(0.5, dose_u * p.weight * 60 / conc)
            else:
                rate = max(1.0, 0.1 * p.weight * self.r.uniform(0.6, 1.4) / conc)
            rate = round(rate, 2)
            self.add("perfusions", patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, infusion_rate=rate, rate_change_counter=n,
                     start_date=t, end_date=tn, load_date=self.load(tn), care_level_ref=self.cl_at(groups, t))
            if n == 1 or (t - bag_t).total_seconds() / 3600 >= vol / rate:
                bag_t = t
                self.add("administrations", patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, administration_date=t,
                         route_ref=rref, route_descr=rdescr, prn=None, given=None, not_given_reason_ref=0, drug_ref=ref,
                         drug_descr=bag, atc_ref=atc, atc_descr=atcd, enum=0, quantity=vol, quantity_planing=None,
                         quantity_unit="ML", load_date=self.load(t), care_level_ref=self.cl_at(groups, t))
            n += 1
            t = tn

    # ------------------------------------------------------------- microbiology
    def culture(self, p, ep, skey, t_draw, org_key, groups, med, icu=False, extra=None):
        mref, mdescr, method = C.SAMPLES[skey]
        res = t_draw + H(self.r.uniform(36, 100) if skey == "blood" else self.r.uniform(22, 70))
        cl = self.cl_at(groups, t_draw)
        base = dict(patient_ref=p.pid, episode_ref=ep, extrac_date=t_draw, res_date=res, ou_med_ref=med, mue_ref=mref,
                    mue_descr=mdescr, method_descr=self.enc(method), load_date=self.load(res), care_level_ref=cl)
        if org_key is None:
            self.add("micro", positive=None, antibiogram_ref=None, micro_ref=None, micro_descr=None, num_micro=None,
                     result_text=self.enc(self.r.choice([" Negatiu", " Sense creixement", " No es detecta creixement"])), **base)
            return
        orgs = [org_key]
        if skey in ("urine", "wound") and self.r.random() < 0.15:
            orgs.append(self.r.choice(["efae", "ecoli", "kpneu", "pmirab"]))
        for i, ok in enumerate(orgs, 1):
            oref, oname, panel = C.ORGANISMS[ok]
            ab = str(self.uid("su", 40_000_000, 89_999_999))
            verb = "Creixement de: " if skey == "blood" else "Surten abundants colònies de: "
            self.add("micro", positive="X", antibiogram_ref=ab, micro_ref=oref, micro_descr=oname, num_micro=i,
                     result_text=self.enc(" " + verb + oname), **base)
            self.antibiogram(p, ep, mref, mdescr, ab, oref, oname, panel, t_draw, res, cl, icu)

    def antibiogram(self, p, ep, sref, sdescr, ab, oref, oname, panel, t_draw, res, cl, icu):
        mdr = icu or p.mdr
        res_ab = res + H(self.r.uniform(6, 20))
        esbl = panel == "gn" and self.r.random() < (0.07 + 0.08 * mdr)
        amc_r = None
        for aref, adescr, rp, mic_s, mic_r in C.ANTIBIOTIC_PANELS[panel]:
            if panel == "gn" and aref in ("MICCTX", "MICCAZ"):
                resistant = esbl
            elif panel == "gn" and aref in ("MICAMP", "MICAMC"):
                resistant = esbl or self.r.random() < rp
            else:
                resistant = self.r.random() < min(0.85, rp + (0.08 if mdr else 0))
            self.add("antibiograms", patient_ref=p.pid, episode_ref=ep, extrac_date=t_draw, result_date=res_ab,
                     sample_ref=sref, sample_descr=sdescr, antibiogram_ref=ab, micro_ref=oref, micro_descr=oname, antibiotic_ref=aref,
                     antibiotic_descr=adescr, result=mic_r if resistant else mic_s, sensitivity="R" if resistant else "S",
                     load_date=self.load(res), care_level_ref=cl)

    def micro_for_module(self, p, ep, m, t_draw, groups, med, icu):
        for skey, p_s, p_pos, orgs in m["micro"]:
            if self.r.random() > p_s:
                continue
            td = t_draw + M(self.r.randint(5, 90))
            if self.r.random() < p_pos:
                self.culture(p, ep, skey, td, self.r.choice(orgs), groups, med, icu)
            elif skey == "blood" and self.r.random() < 0.03:
                self.culture(p, ep, skey, td, "scn", groups, med, icu)
            else:
                self.culture(p, ep, skey, td, None, groups, med, icu)

    def icu_screen(self, p, ep, t, groups, med):
        for skey in ("stool", "resp"):
            td = t + M(self.r.randint(30, 300))
            if self.r.random() < 0.08:
                p.mdr = True
                self.culture(p, ep, skey, td, self.r.choice(["kpneu", "saur", "ecoli"]), groups, med, True)
            else:
                self.culture(p, ep, skey, td, None, groups, med, True)

    def lab_micro(self, p, ep, t, key, positive, med):
        skey, dref, ddescr, kind = C.MICRO_DETERMINATIONS[key]
        sref, sdescr, method = C.SAMPLES[skey]
        res_t = t + H(self.r.uniform(2, 30))
        method = {"covid": "Detecció PCR Covid-19", "flu": "Detecció PCR virus respiratoris", "cdiff": "Femta. PCR enteropatògens",
                  "hcv": "Perfil donant teixits. Sèrum."}.get(key, method)
        if key.startswith("urine") and self.r.random() < 0.1:
            method = "Ori. miccio espontania"
        if kind == "count_uL":
            unit = "eri/µL" if key == "urine_ery" else "cel/µl"
            result = ("%d %s" % (self.r.choice([25, 50, 150, 200, 250, 500]), unit) if positive
                      else self.r.choice(["Negatiu", "10 " + unit, "Negatiu"]))
        elif kind == "negpos":
            result = self.r.choice(["Positiu", "POSITIVO"]) if positive else self.r.choice(["Negatiu", "NEGATIVO", "Negatiu"])
        else:
            result = "Detectat" if positive else self.r.choice(["Indetectable", "Indetectable", "No detectat"])
        if self.r.random() < 0.03:
            result = None
        elif self.r.random() < 0.01:
            result = self.r.choice(["No procedeix", "Prova no realitzada"])
        self.add("lab_microbiologia", patient_ref=p.pid, episode_ref=ep, extrac_date=t, res_date=res_t,         ou_med_ref=med, mue_ref=sref,
                         mue_descr=sdescr, method_descr=self.enc(method), micro_ref=dref, micro_descr=self.enc(ddescr),
                         result=self.enc(result))

    # ------------------------------------------------------------- forms
    def dyn(self, p, ep, loc, med, t, cls, cls_d, form, form_d, tab, tab_d, sec, sec_d, q, q_d, num=None, text=None, descr=None,
            status=None):
        self.add("dynamic_forms", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med,
                 status=status or ("CO" if self.r.random() > 0.03 else "EC"), class_ref=cls, class_descr=cls_d, form_ref=form,
                 form_descr=form_d, form_date=t, tab_ref=tab, tab_descr=tab_d, section_ref=sec, section_descr=sec_d, question_ref=q,
                 question_descr=q_d, value_num=num, value_text=text, value_date=None, value_descr=descr, load_date=self.load(t))

    def dynamic_anthro(self, p, ep, t, med, loc):
        w = round(p.weight + self.r.gauss(0, 0.5), 1)
        if self.cfg.quirks and self.r.random() < 0.005:
            w = 0.0
        for q, qd, v in (("PES", "peso", w), ("TALLA", "talla", p.height)):
            self.dyn(p, ep, loc, med, t, "EF", "Exploración física", "ANTROP", "Antropometría", "ANTROP", "Antropometría",
                     "MEDIDES", "Medidas", q, qd, num=v)

    def scales(self, p, ep, t, loc, med, sev, icu, neuro=False):
        a = p.age_at(t)
        if icu or neuro:
            gcs = max(3, min(15, round(15 - sev * (6 if icu else 3) + self.r.gauss(0, 1))))
            comps = {"GCS_O": min(4, max(1, round(gcs / 15 * 4))), "GCS_V": min(5, max(1, round(gcs / 15 * 5))),
                     "GCS_M": min(6, max(1, round(gcs / 15 * 6)))}
            for q, v in comps.items():
                self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_GCS", "Escala de Glasgow", "GLASGOW", "Glasgow", "ESCALA_GCS",
                         "Escala", q, q.lower(), num=float(v))
            self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_GCS", "Escala de Glasgow", "GLASGOW", "Glasgow", "ESCALA_GCS",
                     "Escala", "GCS_TOT", "total glasgow", num=float(sum(comps.values())))
        if a >= 70:
            self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_BARTHEL", "Índice de Barthel", "BARTHEL", "Barthel", "ESCALA_BAR",
                     "Escala", "BARTHEL_TOT", "total barthel", num=float(max(0, min(100, round(self.norm(80 - 20 * sev - (a - 70), 15) / 5) * 5))))
            self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_BRADEN", "Escala de Braden", "BRADEN", "Braden", "ESCALA_BRA",
                     "Escala", "BRADEN_TOT", "total braden", num=float(max(6, min(23, round(self.norm(19 - 4 * sev - (a - 70) / 12, 2.5))))))

    def let_form(self, p, ep, t, loc, med, intubation):
        for q, qd, v in (("LET_1", "intubacion", intubation), ("LET_2", "vmni", False)):
            self.dyn(p, ep, loc, med, t, "AL", "Alertas", "CAMP_LET", "aet", "CAMP_LET", "aet", "PREG_LET", "preguntas aet", q, qd,
                     text="-Sí-" if v else "-No-", descr="Sí" if v else "No")
        self.add("dynamic_forms", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, status="CO", class_ref="AL",
                 class_descr="Alertas", form_ref="CAMP_LET", form_descr="aet", form_date=t, tab_ref="CAMP_LET", tab_descr="aet",
                 section_ref="PREG_LET", section_descr="preguntas aet", question_ref="LET_DATA", question_descr="fecha decision",
                 value_num=None, value_text=None, value_date=t, value_descr=None, load_date=self.load(t))

    def special_wound(self, p, ep, t, loc, med):
        loc_gen = self.r.choice([("70", "Sacro"), ("71", "Talón"), ("72", "Trocánter")])
        n = str(self.r.randint(1, 3))
        for q, qd, text, descr in (("NUM_FER_N", "identificador herida", "%03d" % int(n), n),
                                   ("DATA_INSER", "fecha de inicio", None, t.strftime("%d/%m/%Y")),
                                   ("LOC_GEN", "localizacion general", loc_gen[0], loc_gen[1]),
                                   ("ESTADI", "estadio", str(self.r.randint(1, 3)), "Estadio " + str(self.r.randint(1, 3)))):
            self.add("special_records", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, status="CO", class_ref="RE",
                     class_descr="Formularios de registros especiales", form_ref="REGISTRES", form_descr="Registros de enfermería",
                     tab_ref="ESP_FERID", tab_descr="Heridas", section_ref="NAFRES", section_descr="Valoración de heridas",
                     question_ref=q, question_descr=qd, start_date=t, end_date=t + H(self.r.uniform(0.2, 1.5)), value_num=None,
                     value_text=text, value_descr=descr, load_date=self.load(t))

    def special_balance(self, p, ep, start, end, loc, med):
        t = start.replace(minute=0, second=0, microsecond=0)
        while t < end:
            for q, qd, v in (("DIURESI", "diuresis", self.norm(1500, 450, 100, 4000) / 3), ("INGRESSOS", "aportes", self.norm(2200, 500, 500, 5000) / 3)):
                self.add("special_records", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, status="CO",
                         class_ref="RE", class_descr="Formularios de registros especiales", form_ref="BALANC_HID",
                         form_descr="Balance hídrico", tab_ref="BH", tab_descr="Balance", section_ref="BH_TORN", section_descr="Turno",
                         question_ref=q, question_descr=qd, start_date=t, end_date=t + H(8), value_num=round(v), value_text=None,
                         value_descr="mL", load_date=self.load(t + H(8)))
            t += H(8)

    # ------------------------------------------------------------- surgery & pathology
    def surgery(self, p, ep, skey, t_in, mov_seq, units):
        qcode, qdescr, spec = C.SURGERY[skey]
        dur = {"appendectomy": 55, "cholecystectomy": 75, "hip_fixation": 85, "colectomy": 190, "tka": 105, "cesarean": 45}[skey]
        dur = max(25, int(self.norm(dur, dur * 0.22)))
        t_start = t_in + M(20)
        t_end = t_start + M(dur)
        sref = self.uid("su", 30_000_000, 39_999_999)
        room = self.r.choice(C.OPERATING_ROOMS)
        missing = self.cfg.quirks and self.r.random() < 0.02
        self.add("surgery", patient_ref=p.pid, episode_ref=ep, mov_ref=0 if missing else mov_seq, ou_med_ref="CIR", ou_loc_ref="BQUIR",
                 operating_room=room, start_date=None if missing else t_start, end_date=None if missing else t_end, surgery_ref=sref,
                 surgery_code=qcode, surgery_code_descr=qdescr)
        roles = list(C.SURGERY_TASKS)
        if skey in ("colectomy", "hip_fixation", "tka", "cesarean"):
            roles.append(("AY2", "Ayudante 2"))
        pool = {"CI": "surgeon", "AY1": "surgeon", "AY2": "surgeon", "AN": "anest", "EC": "nurse", "TCDI": "tech"}
        for task, tdescr in roles:
            self.add("surgery_team", patient_ref=p.pid, episode_ref=ep, surgery_ref=sref, task_ref=task, task_descr=tdescr,
                     employee=str(self.staff_id(pool[task])))
        for lab, descr, ts in (("ENTRADAQ", "Entrada a quirófano", t_in), ("SUTURA", "Sutura", t_end),
                               ("SORTIDAQ", "Salida de quirófano", t_end + M(self.r.randint(8, 20)))):
            self.add("surgery_timestamps", patient_ref=p.pid, episode_ref=ep, event_label=lab, event_descr=descr,
                     event_timestamp=ts, surgery_ref=sref)
        return t_start, t_end + M(20), sref

    def pathology(self, p, ep, spec, t_surg, n_samples=1):
        loc_name, morph_name = spec[1], spec[2]
        self.case_counter += self.r.randint(1, 30)
        case = "B%02d-%06d" % (t_surg.year % 100, self.case_counter)
        val = self.staff_id("path")
        for i in range(n_samples):
            sample = "%s-%s" % (case, chr(65 + i))
            self.add("pathology_sample", patient_ref=p.pid, episode_ref=ep, case_ref=case, case_date=t_surg, sample_ref=sample,
                     sample_descr=loc_name.lower(), validated_by=val)
            dd = t_surg + D(self.r.randint(2, 9)) + H(self.r.randint(8, 17))
            for typ, code, descr in (("L", str(self.snomed_loc(spec[0])), loc_name.lower()), ("M", str(self.snomed_morph(morph_name)), morph_name.lower())):
                self.add("pathology_diagnostic", patient_ref=p.pid, episode_ref=ep, case_ref=case, case_date=t_surg, sample_ref=sample,
                         diag_type=typ, diag_code=code, diag_date=dd, diag_descr=descr, validated_by=val)

    @staticmethod
    def snomed_loc(key):
        return {"appendix": 66754008, "gallbladder": 28231008, "colon": 71854001, "stomach": 69695003}.get(key, 123037004)

    @staticmethod
    def snomed_morph(name):
        return {"Apendicitis aguda": 85189001, "Colecistitis crónica litiásica": 82403002, "Adenocarcinoma": 35917007,
                "Gastritis crónica": 8493009}.get(name, 400177003)
