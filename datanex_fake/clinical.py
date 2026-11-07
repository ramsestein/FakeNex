"""Row emitters for clinical-event tables (labs, rc, drugs, micro, forms, surgery...).

Where this file sits in the pipeline
------------------------------------
``ClinicalMixin`` is one of the three classes combined in ``generator.Sim`` (``Sim(InpatientMixin, ClinicalMixin,
SimBase)``). It decides nothing about *whether* something happens: its callers (``inpatient.InpatientMixin`` for ED
visits and admissions, ``sim.SimBase.process_am`` for outpatient visits) choose the event, the time and the context,
and each method here turns that into rows in the DataNex shape, filling the coded columns from ``catalogs.py``.
It relies on ``SimBase`` for ``self.r`` (the single seeded ``random.Random``), ``self.add`` (append a row dict to
``self.t[table]``), ``self.load`` (load_date = event + 0.3-14 h, capped), ``uid`` (unique random ids), ``norm`` /
``lognorm`` / ``choice_w``, ``diag_ref``, ``enc`` (the documented double encoding), ``self.cfg`` (quirks / mojibake
switches), ``self.staff`` (employee pools) and ``self.case_counter`` (pathology case numbers).

Tables filled: diagnostics, provisions (+ encounters of type PR for imaging), labs, rc, prescriptions,
administrations, perfusions, micro, antibiograms, lab_microbiologia, dynamic_forms, special_records, surgery,
surgery_team, surgery_timestamps, pathology_sample, pathology_diagnostic.

Common parameters: ``p`` is a ``sim.Patient``; ``ep`` an episode_ref; ``t`` / ``t0`` / ``t1`` datetimes; ``groups`` the
care-level groups of the current episode (dicts with "start", "end", "cl"; see inpatient.emit_levels) or None outside
EM/HOSP*/HAH episodes; ``loc`` / ``med`` the ou_loc_ref / ou_med_ref written on the row; ``sev`` / ``sev_fn`` the
dimensionless severity (0 = patient baseline, 1 = module peak) or its trajectory (inpatient.sev_factory).

Documented quirks reproduced here (README "Rarezas documentadas", switched off with --no-quirks / --no-mojibake):
trailing newline in prov_descr, ``_inferido`` level_1_ref, duplicated accession numbers, monitor artefacts (TAS = 1,
SpO2 = 4), PES = 0.0, noradrenaline bag as 'N.D.' without ATC since 2022-11-23, perfusion bag filed under the diluent
ATC, surgery with NULL start/end and mov_ref = 0, double-encoded text in micro / lab_microbiologia, rc keys always NULL.
Because ``self.cfg.quirks and self.r.random() < x`` short-circuits, switching quirks off also removes those draws and
changes the rest of the random stream.
"""
import datetime as dt

from . import catalogs as C
from .sim import D, H, M

# from this date on (quirks on) the noradrenaline bag is prescribed with drug_descr 'N.D.' and atc_ref NULL
# (context file, prescriptions caveat)
NORAD_QUIRK_DATE = dt.datetime(2022, 11, 23)


class ClinicalMixin:
    """Row emitters shared by the ED, inpatient and outpatient pathways (no state of its own; see module docstring)."""
    # ------------------------------------------------------------- helpers
    @staticmethod
    def cl_at(groups, t):
        """care_level_ref of the care-level group that contains ``t`` (both limits inclusive), or None.

        groups: list of group dicts or None/empty (outpatient rows). At the exact boundary between two consecutive
        groups the earlier one wins. Outside every group (before admission, after discharge) the result is None,
        as the context file describes for labs requested after the end of the episode.
        """
        if not groups:
            return None
        for g in groups:
            if g["start"] <= t <= g["end"]:
                return g["cl"]
        return None

    def new_treat(self):
        """New unique treatment_ref (8-digit integer) linking prescriptions, administrations and perfusions."""
        return self.uid("tr", 20_000_000, 89_999_999)

    def staff_id(self, role):
        """Random employee id from the pool of ``role`` (surgeon, anest, nurse, tech, path, physician; sim.SimBase).

        Draws with replacement, so two tasks of the same surgery can get the same employee.
        """
        return self.r.choice(self.staff[role])

    # ------------------------------------------------------------- diagnostics / provisions
    def diag_row(self, p, ep, code, descr, cls, poa, catalog, t):
        """Append one diagnostics row.

        code / descr: ICD-10 code and description. cls: class (P, S, H, E, A; context file). poa: Present-On-Admission
        flag (Y, N, "-"). catalog: 12 (CIE10 MC) or 13 (CIE10 outpatients). t: diag_date. diag_ref is a per-code
        number assigned on first use (SimBase.diag_ref).
        """
        self.add("diagnostics", patient_ref=p.pid, episode_ref=ep, diag_date=t, diag_ref=self.diag_ref(code), catalog=catalog,
                 code=code, diag_descr=descr, class_=cls, poa=poa, load_date=self.load(t))

    def provision(self, p, ep, key, t, order_med, exec_unit=None, planned=True):
        """Append one provisions row (a visit, test or imaging study) and, for imaging, its PR encounter.

        key: catalogs.PROVISIONS key. t: start_date. order_med: requesting unit (ou_med_ref_order). exec_unit:
        executing unit; defaults to the catalogue's unit, then to order_med. planned: whether the provision may carry
        a schedule (60% of planned ones get start/end_date_plan equal to the actual times).

        Duration 15-40 min for imaging (category 6), 10-30 min otherwise. accession_number = year + 8 random digits,
        unique per call; with quirks on, 4% of the rows are written twice 1-90 s apart with the same accession
        number (README quirk, ~4% duplicates), 50% get a trailing newline in prov_descr and 3% an ``_inferido``
        level_1_ref. Imaging also writes an encounters row of type PR (agen_ref TCP1 for CT, RXP1 for any other
        category-6 study, including the echocardiogram).
        """
        pr = C.PROVISIONS[key]
        ref, descr, l1, l1d, l2, l2d, l3, l3d, cat, ex = pr
        dur = self.r.randint(15, 40) if cat == 6 else self.r.randint(10, 30)  # minutes
        acc = "%d%08d" % (t.year, self.uid("acc", 10_000_000, 99_999_999))
        sched = planned and self.r.random() < 0.6  # no draw when planned is False
        row = dict(patient_ref=p.pid, episode_ref=ep, ou_med_ref_order=order_med, prov_ref=ref,
                   prov_descr=descr + ("\n" if self.cfg.quirks and self.r.random() < 0.5 else ""),
                   level_1_ref=l1 + ("_inferido" if self.cfg.quirks and self.r.random() < 0.03 else ""), level_1_descr=l1d,
                   level_2_ref=l2, level_2_descr=l2d, level_3_ref=l3, level_3_descr=l3d, category=cat, start_date=t,
                   end_date=t + M(dur), accession_number=acc, ou_med_ref_exec=exec_unit or ex or order_med,
                   start_date_plan=t if sched else None, end_date_plan=t + M(dur) if sched else None)
        self.add("provisions", **row)
        if self.cfg.quirks and self.r.random() < 0.04:
            # duplicated accession number: same row, start 1-90 s later (end_date and plan dates unchanged)
            dup = dict(row)
            dup["start_date"] = t + dt.timedelta(seconds=self.r.randint(1, 90))
            self.add("provisions", **dup)
        if cat == 6:
            self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=t, load_date=self.load(t), ou_med_ref=order_med,
                     ou_loc_ref=None, encounter_type="PR", agen_ref="TCP1" if key == "ct" else "RXP1", act_type_ref="CNRL")

    # ------------------------------------------------------------- laboratory
    def emit_lab_set(self, p, ep, keys, t, _unused, peaks, sev, ou_med, groups=None, cat=False):
        """Append one extraction's worth of labs rows (one per parameter, all with the same times).

        keys: list of catalogs.LABS keys. t: extrac_date. _unused: always passed as None, never read. peaks:
        {LABS key: value at severity 1} (a module's labs_peak, or {} for baseline sets). sev: severity at t (float,
        normally 0-1.3). ou_med: ordering unit. groups: care-level groups used for care_level_ref (None outside
        EM/HOSP*/HAH). cat: also write the blood group (LAB1111) and Rh (LAB1112) text results.

        Value model: baseline p.base[key] (fixed per patient, sim.set_baselines); with a peak, the value moves
        toward peak * U(0.85, 1.15) in proportion to sev; then Gaussian noise with 30% of the population sd, clipped
        to the catalogue's plausible range and rounded. Because the +-15% jitter is multiplicative, it is wide for
        parameters with a narrow physiological range: a pH peak of 7.12 can be drawn as up to 8.19, which then moves
        the value above the baseline (alkalaemia) instead of below it. result_date: 25 min - 8 h after extraction
        (lognormal, mean 110 min), shared by the whole set. Blood group and Rh come from p.abo, so they are constant
        per patient.
        """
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
            # the catalogue's value lists / weights are not used here: the patient's own ABO / Rh is reported
            for ref, descr, _loinc, vals, w in C.CATEGORICAL_LABS:
                v = p.abo[0] if ref == "LAB1111" else p.abo[1]
                self.add("labs", patient_ref=p.pid, episode_ref=ep, extrac_date=t, result_date=res, load_date=self.load(res),
                         ou_med_ref=ou_med, care_level_ref=cl, lab_sap_ref=ref, lab_descr=descr, result_num=None, result_txt=v,
                         units="N.D.", lab_group_ref="G_IMH")

    # ------------------------------------------------------------- clinical records (rc)
    def vitals_set(self, p, t, sev, peaks, icu=False, loc=None, med=None):
        """Append one set of vital signs to rc (TAS, TAD, FC, TEMP, PULSIOX, FR, sometimes FIO2 and two coded items).

        t: result_date. sev: severity at t. peaks: {VITALS key: value at severity 1} (a module's vit_peak). icu: ICU
        monitor set (measurement-type mix, FIO2 always present, +10 points of FIO2). loc / med: unit written only on
        manual rows (meas_type_ref 0), as the context file describes.

        Each value moves from the patient's baseline (p.vbase) toward its peak in proportion to sev, plus Gaussian
        noise with the catalogue sd, clipped to the plausible range. episode_ref and care_level_ref are always NULL
        (README quirk: rc keys are NULL in DataNex). FIO2 and PULSIOX are percentages.
        """
        vb = p.vbase
        vals = {}
        for key in ("TAS", "TAD", "FC", "TEMP", "PULSIOX", "FR"):
            base = vb[key]
            pk = peaks.get(key)
            if pk is None and key == "TAD" and "TAS" in peaks:
                pk = base + (peaks["TAS"] - vb["TAS"]) * 0.45  # diastolic follows 45% of the systolic shift
            v = base if pk is None else base + (pk - base) * sev
            spec = C.VITALS[key]  # (rc_sap_ref, descr, units, mean, sd, lo, hi, decimals)
            v = min(max(v + self.r.gauss(0, spec[4]), spec[5]), spec[6])
            vals[key] = round(v, spec[7])
        # oxygen: FIO2 (%) recorded in ICU and whenever SpO2 < 92%: 21% + 3.2 points per SpO2 point below 94, +10 in ICU
        if icu or vals["PULSIOX"] < 92:
            vals["FIO2"] = round(min(100, max(21, 21 + max(0, 94 - vals["PULSIOX"]) * 3.2 + (10 if icu else 0))), 0)
        # monitor artefacts (README quirk): 0.15% of the sets get TAS = 1 mmHg or SpO2 = 4% (after FIO2 was derived)
        if self.cfg.quirks and self.r.random() < 0.0015:
            if self.r.random() < 0.5:
                vals["TAS"] = 1
            else:
                vals["PULSIOX"] = 4
        # meas_type_ref: 0 manual, 1 machine not validated, 2 machine validated. ICU 80/5/15% (2/1/0); ward 85% manual
        if icu:
            meas = self.choice_w([2, 1, 0], [0.8, 0.05, 0.15])
        else:
            meas = 0 if self.r.random() < 0.85 else 2
        for key, v in vals.items():
            spec = C.VITALS[key]
            self.add("rc", patient_ref=p.pid, episode_ref=None, result_date=t, meas_type_ref=str(meas),
                     ou_loc_ref=loc if meas == 0 else None, ou_med_ref=med if meas == 0 else None, rc_sap_ref=spec[0],
                     rc_descr=spec[1], result_num=v, result_txt=None, units=spec[2], care_level_ref=None, load_date=self.load(t))
        # 30% of the manual sets add two coded observations (no dictionary, as in DataNex): consciousness level 1-3
        # from the severity (> 0.6 -> 2, > 0.9 -> 3) and abdominal distension 2 with probability 0.15, else 1
        if meas == 0 and self.r.random() < 0.3:
            level = 1 + int(sev > 0.6) + int(sev > 0.9)
            for ref, descr, txt in (("ESTADO_CONCIENC", "Estado de conciencia", "ESTADO_CONCIENC_%d" % level),
                                    ("ABDOMEN_DIST", "Distensión abdominal", "ABDOMEN_DIST_%d" % (1 + int(self.r.random() < 0.15)))):
                self.add("rc", patient_ref=p.pid, episode_ref=None, result_date=t, meas_type_ref="0", ou_loc_ref=loc, ou_med_ref=med,
                         rc_sap_ref=ref, rc_descr=descr, result_num=None, result_txt=txt, units=None, care_level_ref=None,
                         load_date=self.load(t))

    def rc_weight(self, p, t, loc, med):
        """Append one manual weight row to rc (rc_sap_ref PESO, kg): p.weight + N(0, 0.4) kg, rounded to 0.1 kg.

        p.weight is set once by sim.set_body at the start of the simulation and not updated with age afterwards.
        """
        self.add("rc", patient_ref=p.pid, episode_ref=None, result_date=t, meas_type_ref="0", ou_loc_ref=loc, ou_med_ref=med,
                 rc_sap_ref="PESO", rc_descr="Peso", result_num=round(p.weight + self.r.gauss(0, 0.4), 1), result_txt=None,
                 units="kg", care_level_ref=None, load_date=self.load(t))

    # ------------------------------------------------------------- drugs
    def prescribe(self, p, ep, key, t0, t1, groups, loc, med, env=4):
        """Write one prescription and its scheduled administrations; return the treatment_ref.

        key: catalogs.DRUGS key. t0 / t1: start_drug_date / end_drug_date. groups: care-level groups (care_level_ref
        of each row). loc / med: prescribing units. env: prescr_env_ref (always the default 4 in the callers).

        Administrations: for each calendar day from t0's day while the day starts <= t1, one slot per hour in
        catalogs.FREQ[freq] (jittered -10..+25 min); PRN drugs instead get one dose on 50% of the days at a random
        hour 07-22. Only slots inside [t0, t1] are written, so nothing is given before the prescription starts or
        after it ends. At most 21 calendar days are scheduled: prescriptions longer than that have no
        administrations after day 21. 3.5% of the doses are "not given": given = 'X' (in DataNex 'X' means NOT
        administered), a reason 1/3/7 and quantity 0.0; otherwise reason 0 and the full dose.
        """
        ref, descr, atc, atcd, route, ph, unit, dose, freq, prn = C.DRUGS[key]
        rref, rdescr = C.ROUTES[route]
        phref, phdescr = C.PHFORMS[ph]
        treat = self.new_treat()
        # prescriptions.enum is varchar ("0") and administrations.enum integer (0), as typed in the context file
        self.add("prescriptions", patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, prn="X" if prn else None, freq_ref=freq,
                 phform_ref=phref, phform_descr=phdescr, prescr_env_ref=env, adm_route_ref=rref, route_descr=rdescr, atc_ref=atc,
                 atc_descr=atcd, ou_loc_ref=loc, ou_med_ref=med, start_drug_date=t0, end_drug_date=t1, load_date=self.load(t0),
                 drug_ref=ref, drug_descr=descr, enum="0", dose=float(dose), unit=unit, care_level_ref=self.cl_at(groups, t0))
        hours = C.FREQ[freq]  # clock hours of the scheduled doses (hour 0 = midnight at the start of the day)
        day = t0.replace(hour=0, minute=0, second=0, microsecond=0)
        n_days = 0
        while day <= t1 and n_days < 21:
            # scheduled slots are always drawn (keeping the random stream), then replaced for PRN drugs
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
        """Write one continuous perfusion (noradrenaline or insulin) from t0 to t1.

        key: catalogs.PERFUSIONS key. groups: care-level groups. loc / med: prescribing units. sev_fn: severity
        trajectory, which drives the noradrenaline dose.

        Rows: two prescriptions rows sharing the treatment_ref (enum "0" = the pharmacy bag, dose in mL, filed under
        the ATC of the diluent B05BB91 as the context file describes; enum "1" = the active ampoule, with its own ATC
        and dose in mg / UI); perfusions rows, one per rate period of 1-4 h (infusion_rate in mL/h, a new
        rate_change_counter per period even when the rate does not change, always with an end_date); and an
        administrations row (quantity = bag volume in mL) at the start and whenever a bag would be empty at the
        current rate.

        Quirk (quirks on): noradrenaline started on or after NORAD_QUIRK_DATE gets drug_descr 'N.D.' and atc_ref NULL,
        but only on the bag prescription row. The ampoule prescription row (atc_ref C01CA03, "NORADRENALINA ...
        AMPOLLA") and the bag administrations (original bag description, diluent ATC) are unchanged, so the drug stays
        findable by ATC C01CA03 and by text in this data, before and after the quirk date.
        """
        ref, bag, atc, atcd, amp, amp_atc, mg, vol, rng = C.PERFUSIONS[key]  # rng: noradrenaline dose range, None for insulin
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
        t, n, bag_t = t0, 1, t0  # n: rate_change_counter (1-based); bag_t: time the current bag was hung
        d0 = self.r.uniform(*rng) if rng else 0.1  # noradrenaline starting dose (ug/kg/min); the 0.1 for insulin is unused
        while t < t1:
            step = M(self.r.randint(60, 240))
            tn = min(t + step, t1)
            s = sev_fn(t)
            if rng:
                frac = (t - t0) / max(t1 - t0, M(1))  # elapsed fraction of the perfusion (0..1)
                wean = 1 - 0.85 * max(0.0, frac - 0.5) * 2         # weaning over the second half
                # dose (ug/kg/min) = starting dose x (0.5 + 1.2 x severity) x weaning, capped at the range maximum
                dose_u = min(rng[1], d0 * (0.5 + 1.2 * s) * wean)
                rate = max(0.5, dose_u * p.weight * 60 / conc)  # mL/h = ug/kg/min x kg x 60 min/h / (ug/mL); >= 0.5
            else:
                rate = max(1.0, 0.1 * p.weight * self.r.uniform(0.6, 1.4) / conc)  # insulin ~0.1 U/kg/h (x0.6-1.4) in mL/h
            rate = round(rate, 2)
            self.add("perfusions", patient_ref=p.pid, episode_ref=ep, treatment_ref=treat, infusion_rate=rate, rate_change_counter=n,
                     start_date=t, end_date=tn, load_date=self.load(tn), care_level_ref=self.cl_at(groups, t))
            # new bag at the start and when the hours since the last bag reach volume / current rate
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
        """Write one culture to micro (and its antibiograms when positive).

        skey: catalogs.SAMPLES key (blood, urine, resp, stool, wound...). t_draw: extrac_date. org_key:
        catalogs.ORGANISMS key of the isolate, or None for a negative culture. groups: care-level groups. med:
        ordering unit. icu: ICU context (raises resistance in ``antibiogram``). extra: not used.

        Result time: 36-100 h after the draw for blood, 22-70 h for other samples. A negative culture is one micro row
        with positive NULL and a "no growth" text. A positive one gets one row per organism (num_micro 1, 2...), each
        with positive = 'X', its own antibiogram_ref and an antibiogram; urine / wound samples get a second organism
        15% of the time, drawn from a fixed list that can repeat the first one. method_descr and result_text go
        through ``enc`` (documented double encoding); mue_descr and micro_descr stay clean.
        """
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
            orgs.append(self.r.choice(["efae", "ecoli", "kpneu", "pmirab"]))  # may equal org_key: same organism twice
        for i, ok in enumerate(orgs, 1):
            oref, oname, panel = C.ORGANISMS[ok]
            ab = str(self.uid("su", 40_000_000, 89_999_999))  # antibiogram_ref (varchar); "su" pool, range disjoint from surgery_ref
            verb = "Creixement de: " if skey == "blood" else "Surten abundants colònies de: "
            self.add("micro", positive="X", antibiogram_ref=ab, micro_ref=oref, micro_descr=oname, num_micro=i,
                     result_text=self.enc(" " + verb + oname), **base)
            self.antibiogram(p, ep, mref, mdescr, ab, oref, oname, panel, t_draw, res, cl, icu)

    def antibiogram(self, p, ep, sref, sdescr, ab, oref, oname, panel, t_draw, res, cl, icu):
        """Write the antibiograms rows (one per antibiotic of the organism's panel) of one isolate.

        sref / sdescr: sample code and description. ab: antibiogram_ref. oref / oname: organism code and name. panel:
        catalogs.ANTIBIOTIC_PANELS key (gn, pa, sa, ef, sp). t_draw / res: extraction and culture result times. cl:
        care_level_ref. icu: ICU context; together with p.mdr it marks the isolate as MDR-prone.

        Gram-negatives: ESBL with probability 0.07 (+0.08 when MDR-prone) -> resistant to cefotaxime / ceftazidime,
        and ampicillin / amoxicillin-clavulanate are resistant if ESBL or by their own probability. Every other
        antibiotic is resistant with its panel probability (+0.08 when MDR-prone, capped at 0.85). The MIC printed
        is the panel's S or R value. result_date is 6-20 h after the culture result, but load_date is computed from
        the culture result time, so it usually precedes result_date.
        """
        mdr = icu or p.mdr
        res_ab = res + H(self.r.uniform(6, 20))
        esbl = panel == "gn" and self.r.random() < (0.07 + 0.08 * mdr)
        amc_r = None  # not used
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
        """Draw the cultures listed in a module's ``micro`` entry (called from the ED of admitted patients).

        m: module dict; each m["micro"] item is (sample key, P(sample drawn), P(positive), organism keys). t_draw:
        reference time (ED arrival); each sample is drawn 5-90 min later. Negative blood cultures are reported as
        coagulase-negative staphylococcus (contaminant) 3% of the time.
        """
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
        """Multidrug-resistance screen on ICU admission: one stool and one respiratory culture.

        t: ICU entry; each sample is drawn 30-300 min later. Each is positive (K. pneumoniae, S. aureus or E. coli)
        with probability 0.08, which also sets ``p.mdr = True`` for the rest of the patient's life (later empiric
        antibiotic choice in hospital_drugs and resistance in antibiogram). The context file notes that these screens
        show colonisation, not infection.
        """
        for skey in ("stool", "resp"):
            td = t + M(self.r.randint(30, 300))
            if self.r.random() < 0.08:
                p.mdr = True
                self.culture(p, ep, skey, td, self.r.choice(["kpneu", "saur", "ecoli"]), groups, med, True)
            else:
                self.culture(p, ep, skey, td, None, groups, med, True)

    def lab_micro(self, p, ep, t, key, positive, med):
        """Write one lab_microbiologia row: a single determination (PCR, dipstick, toxin...) with a free-text result.

        t: extrac_date. key: catalogs.MICRO_DETERMINATIONS key. positive: bool, decided by the caller. med: ordering
        unit. The result text mixes Catalan / Spanish and casing on purpose (context file caveats): counts with glued
        units ("200 eri/µL", "cel/µl"), Positiu / POSITIVO, Negatiu / NEGATIVO, Detectat / Indetectable / No
        detectat; 3% NULL and ~1% "No procedeix" / "Prova no realitzada" regardless of ``positive``. Result 2-30 h
        after extraction. method_descr, micro_descr and result go through ``enc``; mue_descr stays clean. The table
        has no load_date column. The "hcv" method text is only reached if a module lists "hcv" (none does).
        """
        skey, dref, ddescr, kind = C.MICRO_DETERMINATIONS[key]
        sref, sdescr, method = C.SAMPLES[skey]
        res_t = t + H(self.r.uniform(2, 30))
        method = {"covid": "Detecció PCR Covid-19", "flu": "Detecció PCR virus respiratoris", "cdiff": "Femta. PCR enteropatògens",
                  "hcv": "Perfil donant teixits. Sèrum."}.get(key, method)
        if key.startswith("urine") and self.r.random() < 0.1:
            method = "Ori. miccio espontania"  # spelling variant of the same method (context file)
        if kind == "count_uL":
            unit = "eri/µL" if key == "urine_ery" else "cel/µl"
            result = ("%d %s" % (self.r.choice([25, 50, 150, 200, 250, 500]), unit) if positive
                      else self.r.choice(["Negatiu", "10 " + unit, "Negatiu"]))
        elif kind == "negpos":
            result = self.r.choice(["Positiu", "POSITIVO"]) if positive else self.r.choice(["Negatiu", "NEGATIVO", "Negatiu"])
        else:
            result = "Detectat" if positive else self.r.choice(["Indetectable", "Indetectable", "No detectat"])
        # "not a result" values (context file: not negatives): 3% NULL, then 1% of the rest "not done"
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
        """Append one dynamic_forms row: one answered question of one saved form.

        loc / med: ou_loc_ref / ou_med_ref (note the order: unit first). t: form_date. cls / cls_d: class_ref and its
        description (EF physical exam, ES scales, AL alerts...). form, tab, sec, q (+ their _d descriptions):
        form_ref, tab_ref, section_ref, question_ref. num / text / descr: value_num, value_text, value_descr
        (value_date is always NULL here; let_form writes its date question itself). status: "CO" / "EC"; when not
        given, 97% "CO" (completed) and 3% "EC" (in process).
        """
        self.add("dynamic_forms", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med,
                 status=status or ("CO" if self.r.random() > 0.03 else "EC"), class_ref=cls, class_descr=cls_d, form_ref=form,
                 form_descr=form_d, form_date=t, tab_ref=tab, tab_descr=tab_d, section_ref=sec, section_descr=sec_d, question_ref=q,
                 question_descr=q_d, value_num=num, value_text=text, value_date=None, value_descr=descr, load_date=self.load(t))

    def dynamic_anthro(self, p, ep, t, med, loc):
        """Anthropometry form (dynamic_forms ANTROP): weight PES (kg) and height TALLA (cm), both in value_num.

        Note the argument order (med before loc), the reverse of ``dyn``; every caller passes them in this order.
        Weight is p.weight + N(0, 0.5) kg; with quirks on, 0.5% of the forms record PES = 0.0 (README quirk). Height
        and weight are the values set by sim.set_body at the start of the simulation, not updated with age, so a
        child keeps its starting size in later years.
        """
        w = round(p.weight + self.r.gauss(0, 0.5), 1)
        if self.cfg.quirks and self.r.random() < 0.005:
            w = 0.0
        for q, qd, v in (("PES", "peso", w), ("TALLA", "talla", p.height)):
            self.dyn(p, ep, loc, med, t, "EF", "Exploración física", "ANTROP", "Antropometría", "ANTROP", "Antropometría",
                     "MEDIDES", "Medidas", q, qd, num=v)

    def scales(self, p, ep, t, loc, med, sev, icu, neuro=False):
        """Clinical scales on admission (dynamic_forms class ES).

        t: form_date. sev: severity (hospital_extras passes sev0). icu: the stay has an ICU group. neuro: neurological module
        (stroke). Glasgow (ICU or neuro): total 15 - sev x 6 (ICU) or x 3 (neuro) + N(0, 1), clipped 3-15; the three
        components are proportional shares of it and GCS_TOT is written as their sum (which can differ from the
        drawn total by rounding). Patients aged 70+: Barthel 0-100 in steps of 5 (lower with severity and age) and
        Braden 6-23 (lower with severity and age).
        """
        a = p.age_at(t)
        if icu or neuro:
            gcs = max(3, min(15, round(15 - sev * (6 if icu else 3) + self.r.gauss(0, 1))))
            # eye (1-4), verbal (1-5), motor (1-6) components as the same fraction of their maximum as gcs / 15
            comps = {"GCS_O": min(4, max(1, round(gcs / 15 * 4))), "GCS_V": min(5, max(1, round(gcs / 15 * 5))),
                     "GCS_M": min(6, max(1, round(gcs / 15 * 6)))}
            for q, v in comps.items():
                self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_GCS", "Escala de Glasgow", "GLASGOW", "Glasgow", "ESCALA_GCS",
                         "Escala", q, q.lower(), num=float(v))
            self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_GCS", "Escala de Glasgow", "GLASGOW", "Glasgow", "ESCALA_GCS",
                     "Escala", "GCS_TOT", "total glasgow", num=float(sum(comps.values())))
        if a >= 70:
            # Barthel ~ N(80 - 20 x sev - (age - 70), 15) rounded to a multiple of 5 in 0-100;
            # Braden ~ N(19 - 4 x sev - (age - 70) / 12, 2.5) rounded and clipped to 6-23
            self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_BARTHEL", "Índice de Barthel", "BARTHEL", "Barthel", "ESCALA_BAR",
                     "Escala", "BARTHEL_TOT", "total barthel", num=float(max(0, min(100, round(self.norm(80 - 20 * sev - (a - 70), 15) / 5) * 5))))
            self.dyn(p, ep, loc, med, t, "ES", "Escalas", "ESC_BRADEN", "Escala de Braden", "BRADEN", "Braden", "ESCALA_BRA",
                     "Escala", "BRADEN_TOT", "total braden", num=float(max(6, min(23, round(self.norm(19 - 4 * sev - (a - 70) / 12, 2.5))))))

    def let_form(self, p, ep, t, loc, med, intubation):
        """Limitation-of-therapeutic-effort form (dynamic_forms CAMP_LET, as in the context file's example rows).

        t: form_date (and value_date of the decision). intubation: bool answer to LET_1 ("-Sí-" / "-No-"); LET_2
        (non-invasive ventilation) is always "-No-". Three rows, all with the same form_date; the LET_DATA row is
        always status "CO" while the other two use dyn's 97/3% CO/EC draw.
        """
        for q, qd, v in (("LET_1", "intubacion", intubation), ("LET_2", "vmni", False)):
            self.dyn(p, ep, loc, med, t, "AL", "Alertas", "CAMP_LET", "aet", "CAMP_LET", "aet", "PREG_LET", "preguntas aet", q, qd,
                     text="-Sí-" if v else "-No-", descr="Sí" if v else "No")
        self.add("dynamic_forms", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, status="CO", class_ref="AL",
                 class_descr="Alertas", form_ref="CAMP_LET", form_descr="aet", form_date=t, tab_ref="CAMP_LET", tab_descr="aet",
                 section_ref="PREG_LET", section_descr="preguntas aet", question_ref="LET_DATA", question_descr="fecha decision",
                 value_num=None, value_text=None, value_date=t, value_descr=None, load_date=self.load(t))

    def special_wound(self, p, ep, t, loc, med):
        """Pressure-ulcer nursing record (special_records REGISTRES / ESP_FERID): four question rows at time t.

        Questions: wound number (value_text zero-padded, value_descr plain), start date (dd/mm/YYYY in value_descr),
        general location (sacrum / heel / trochanter) and stage. Each row has its own end_date 0.2-1.5 h after t.
        The stage's value_text and value_descr come from two independent draws, so they usually disagree
        (e.g. value_text "2" with value_descr "Estadio 3").
        """
        loc_gen = self.r.choice([("70", "Sacro"), ("71", "Talón"), ("72", "Trocánter")])
        n = str(self.r.randint(1, 3))  # wound number 1-3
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
        """ICU fluid balance (special_records BALANC_HID): diuresis and intake per 8-hour shift, in mL.

        start / end: ICU stay limits. Shifts start at the hour of ``start`` (truncated, so the first shift begins up
        to 59 min before ICU entry) and continue while the shift start is before ``end``; the last shift therefore
        ends up to 8 h after ``end`` (after discharge from ICU, or after the death). Per shift: diuresis
        N(1500, 450) clipped 100-4000, divided by 3; intake N(2200, 500) clipped 500-5000, divided by 3
        (daily-volume draws split into three shifts).
        """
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
        """Write one surgical intervention: surgery, surgery_team and surgery_timestamps rows.

        skey: catalogs.SURGERY key. t_in: OR entry (ENTRADAQ). mov_seq: value for surgery.mov_ref (process_acute
        passes -1 and patches it to the OR movement index after emit_levels). units: not used.

        Timeline: incision (surgery.start_date) 20 min after OR entry; duration N(nominal, 22%) minutes with a 25-min
        floor (nominal 45-190 min per procedure); SUTURA = surgery.end_date; SORTIDAQ 8-20 min after the suture.
        With quirks on, 2% of the surgeries have NULL start/end and mov_ref = 0 (README quirk), while the timestamps
        keep the real times. Team: the five catalogs.SURGERY_TASKS roles plus a second assistant (AY2) for colectomy,
        hip fixation, knee arthroplasty and caesarean; employees drawn with replacement from the staff pools (the same
        surgeon can appear in two roles).
        Returns (incision time, OR movement end = suture + 20 min, i.e. after SORTIDAQ, surgery_ref).
        """
        qcode, qdescr, spec = C.SURGERY[skey]  # spec is not used (ou_med_ref is always the OR unit CIR)
        dur = {"appendectomy": 55, "cholecystectomy": 75, "hip_fixation": 85, "colectomy": 190, "tka": 105, "cesarean": 45}[skey]
        dur = max(25, int(self.norm(dur, dur * 0.22)))  # minutes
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
        pool = {"CI": "surgeon", "AY1": "surgeon", "AY2": "surgeon", "AN": "anest", "EC": "nurse", "TCDI": "tech"}  # task -> staff pool
        for task, tdescr in roles:
            self.add("surgery_team", patient_ref=p.pid, episode_ref=ep, surgery_ref=sref, task_ref=task, task_descr=tdescr,
                     employee=str(self.staff_id(pool[task])))
        # ENTRADAQ < SUTURA < SORTIDAQ (checked by validate.py)
        for lab, descr, ts in (("ENTRADAQ", "Entrada a quirófano", t_in), ("SUTURA", "Sutura", t_end),
                               ("SORTIDAQ", "Salida de quirófano", t_end + M(self.r.randint(8, 20)))):
            self.add("surgery_timestamps", patient_ref=p.pid, episode_ref=ep, event_label=lab, event_descr=descr,
                     event_timestamp=ts, surgery_ref=sref)
        return t_start, t_end + M(20), sref

    def pathology(self, p, ep, spec, t_surg, n_samples=1):
        """Write one pathology case: pathology_sample rows and two pathology_diagnostic rows (L and M) per sample.

        spec: not a specialty but the module's ``path`` tuple (location key for snomed_loc, location name,
        morphology name). t_surg: case_date (incision or endoscopy time). n_samples: samples A, B... (always 1 from
        the callers). Case number "Byy-nnnnnn" from the increasing self.case_counter. Each sample gets a location
        (diag_type L) and a morphology (M) SNOMED code, as the context file describes, validated 2-9 days later
        (08-17 h) by one pathologist.
        """
        loc_name, morph_name = spec[1], spec[2]
        self.case_counter += self.r.randint(1, 30)  # case numbers grow with gaps, in generation order
        case = "B%02d-%06d" % (t_surg.year % 100, self.case_counter)
        val = self.staff_id("path")
        for i in range(n_samples):
            sample = "%s-%s" % (case, chr(65 + i))  # sample suffix A, B, ...
            self.add("pathology_sample", patient_ref=p.pid, episode_ref=ep, case_ref=case, case_date=t_surg, sample_ref=sample,
                     sample_descr=loc_name.lower(), validated_by=val)
            dd = t_surg + D(self.r.randint(2, 9)) + H(self.r.randint(8, 17))  # diagnosis date (whole hours are added)
            for typ, code, descr in (("L", str(self.snomed_loc(spec[0])), loc_name.lower()), ("M", str(self.snomed_morph(morph_name)), morph_name.lower())):
                self.add("pathology_diagnostic", patient_ref=p.pid, episode_ref=ep, case_ref=case, case_date=t_surg, sample_ref=sample,
                         diag_type=typ, diag_code=code, diag_date=dd, diag_descr=descr, validated_by=val)

    @staticmethod
    def snomed_loc(key):
        """SNOMED code written as diag_code of the location (L) row for a location key (123037004 when unknown)."""
        return {"appendix": 66754008, "gallbladder": 28231008, "colon": 71854001, "stomach": 69695003}.get(key, 123037004)

    @staticmethod
    def snomed_morph(name):
        """SNOMED code written as diag_code of the morphology (M) row for a morphology name (400177003 when unknown)."""
        return {"Apendicitis aguda": 85189001, "Colecistitis crónica litiásica": 82403002, "Adenocarcinoma": 35917007,
                "Gastritis crónica": 8493009}.get(name, 400177003)
