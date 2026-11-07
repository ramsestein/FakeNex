"""Admission pathway: ED -> hospitalisation / HAH / surgery / delivery, with all linked clinical data.

Where this file sits in the pipeline
------------------------------------
``InpatientMixin`` is one of the three classes combined in ``generator.Sim`` (``Sim(InpatientMixin, ClinicalMixin,
SimBase)``): it relies on ``SimBase`` (sim.py) for the random stream ``self.r``, ids (``uid``, ``new_cl``), random
helpers (``norm``, ``lognorm``, ``choice_w``), ``add`` (append a row dict to ``self.t[table]``), ``load`` (load_date),
``process_am``, ``add_chronic``, ``make_patient`` / ``emit_patient``, ``schedule_followup`` and ``weekday_day``; and on
``ClinicalMixin`` (clinical.py) for every clinical row emitter. ``SimBase.run`` pops each patient's events from a heap
in time order and calls ``process_acute`` for every acute event it does not skip (patient still busy with an earlier
stay, already dead, or dying within the next 36 h). ``runtime/grow.py`` also calls ``process_acute`` directly, for one
fresh patient, when the database is grown at query time.

Flow of one acute event (``process_acute``)
-------------------------------------------
1. Entry. mode "ed": EM episode with its care level, movement, adm_disch, UR encounter, class E diagnosis, labs, vitals,
   imaging, cultures and PCRs (``ed_episode``); a patient who is not admitted stops here. mode "elective": waiting-list
   registration, decision visit and pre-anaesthesia AM episode before the admission (``elective_prelude``). mode
   "direct" (deliveries): straight to the obstetric admission.
2. Stay. Setting (HOSP / HOSP_IQ with surgery / HAH), length of stay, ICU and death are drawn; care levels are built
   (``build_levels``: WARD, SHORT, ICU, HAH), the OR movement is cut into them (``insert_or``) and written with the
   episode and its adm_disch rows.
3. Clinical content of the stay: labs and vitals (``hospital_monitoring``), prescriptions, administrations and
   perfusions (``hospital_drugs``), forms, scales, ICU screen, inpatient imaging, procedures, pathology, follow-up
   microbiology (``hospital_extras``), discharge coding: diagnostics, DRG, tags, acute health issue (``hospital_coding``).
4. After discharge (survivors): new chronic condition, possible death 3-30 days later, outpatient follow-up
   (``after_stay``); for deliveries, a newborn patient with its own HOSP_RN episode (``newborn``).

Tables written here directly: episodes, care_levels, movements, adm_disch, encounters, surgery_waiting_list, procedures,
diagnostic_related_groups, tags, health_issues (acute problem). Through clinical.py: labs, rc, provisions,
prescriptions, administrations, perfusions, micro, antibiograms, lab_microbiologia, dynamic_forms, special_records,
surgery, surgery_team, surgery_timestamps, pathology_sample, pathology_diagnostic, diagnostics. Through sim.py:
demographics (newborn), AM episodes/encounters/provisions (decision visit) and health_issues (new chronic condition).

Patient state mutated: ``p.busy`` (end of the latest blocking activity; ``run`` skips events that start before it),
``p.death`` (in-hospital death = stay end; post-discharge death), ``p.chronic`` (``add_chronic``), ``p.mdr`` (set by
``icu_screen``), ``p.seen_spec`` (via ``process_am``). The exitus row itself is written later by ``SimBase.finish``
from ``p.death``.

Invariants the code maintains (most are checked by validate.py)
- The ED visit and the admission are two episodes linked only by patient and time: the admission starts exactly at
  the ED end (context file: "Emergency-to-admission creates two separate episodes").
- Care levels of an episode are contiguous and movements lie inside their care level and their episode.
- One class P diagnosis per hospital episode (``hospital_coding`` de-duplicates codes).
- Administrations lie between the prescription start and end, which never exceed the stay end.
- A death ends the stay: the stay end is the death time and the END motive is "Exitus".
Places where the generated rows depart from these ideas (ED work-up timed after the ED discharge, HAH rows snapped to
fixed hours, etc.) are described next to the code that produces them.

Time helpers (from sim.py): ``D(days)``, ``H(hours)``, ``M(minutes)`` build ``datetime.timedelta`` objects from
floats, so in-memory timestamps carry microseconds (the CSV writer and grow.py drop them).
"""
import datetime as dt
import math

from . import catalogs as C
from .modules import ADM_MOTIVES, DRG_NAMES, HOME_MEDS, TAGS
from .sim import (ACUTE_SNOMED, COVID_WINDOW, D, H, M, NEW_CHRONIC)

# procedures.place_ref -> place_descr: the codes the context file lists for procedures.place_ref ("EX", external, unused)
PLACE_DESCR = {"1": "Bloque quirúrgico", "2": "Gabinete diagnóstico y terapéutico", "3": "Cirugía menor",
               "4": "Radiología intervencionista o medicina nuclear", "5": "Sala de no intervención", "6": "Bloque obstétrico"}
# responsible specialty -> surgery_waiting_list.waiting_list code (any other specialty falls back to "Q041")
WAITING_LIST = {"CGD": "Q041", "TRA": "Q051", "OBS": "Q061"}
# provision keys (catalogs.PROVISIONS) done only during the admission: ed_episode skips them, hospital_extras draws them
INPATIENT_IMAGES = {"endo", "echo", "colono", "mri"}
# empiric antibiotics of which a module keeps a single one (hospital_drugs picks it by severity / MDR status)
EXCLUSIVE_ABX = ["ceftriaxona", "pip_taz", "meropenem"]


class InpatientMixin:
    """Admission pathway of the simulator: ED visit, pre-admission work-up, stay, coding and newborn.

    A mixin without state of its own: every method works on ``self`` (the combined ``Sim``) and on the ``Patient``
    passed in. Rows are appended to ``self.t`` through ``self.add``; nothing is returned unless documented.
    """
    # ------------------------------------------------------------- structure helpers
    def emit_levels(self, p, ep, groups):
        """Write the care_levels and movements rows of one episode and return the OR movement position.

        p: Patient. ep: episode_ref of an EM / HOSP* / HAH episode. groups: list of care-level dicts built by
        ``mk_group`` / ``build_levels`` (possibly edited by ``insert_or``)::

            {"type": care_level_type_ref (EM, WARD, SHORT, ICU, HAH), "start": datetime, "end": datetime,
             "cl": care_level_ref, "movs": [(catalogs.SPECIALTIES key, start, end), ...]}

        Writes one care_levels row per group and one movements row per (specialty, start, end); every movement gets
        a fresh random 10-digit place_ref (bed). Returns the 1-based position, counted over all the movements of the
        episode, of the last movement in specialty "CIR" (the operating room), or 0 when there is none; process_acute
        stores it in surgery.mov_ref (README: movements has no mov_ref column, so surgery.mov_ref is that index).
        """
        seq, or_seq = 0, 0  # seq: running movement index within the episode; or_seq: index of the OR movement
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
        """New care-level group of type ``typ`` covering [s, e] with a single movement in specialty ``spec``.

        Allocates a new care_level_ref (``new_cl``, an increasing counter) but writes nothing; see ``emit_levels``.
        """
        return {"type": typ, "start": s, "end": e, "cl": self.new_cl(), "movs": [(spec, s, e)]}

    def episode_row(self, p, typ, s, e):
        """Append one episodes row of type ``typ`` (EM, HOSP, HOSP_IQ, HOSP_RN, HAH) from s to e; return its episode_ref."""
        ep = self.uid("e")
        self.add("episodes", patient_ref=p.pid, episode_ref=ep, episode_type_ref=typ, start_date=s, end_date=e, load_date=self.load(e))
        return ep

    def adm_disch(self, p, ep, start_key, end_key, s, e):
        """Append the two adm_disch rows of an episode: the ST motive ``start_key`` and the END motive ``end_key``.

        start_key / end_key: modules.ADM_MOTIVES keys. s / e: episode start and end, used only for load_date.
        mot_type is "ST" / "END" as the context file's column description says (README: its example rows show START).
        """
        for typ, key, t in (("ST", start_key, s), ("END", end_key, e)):
            ref, descr = ADM_MOTIVES[key]
            self.add("adm_disch", patient_ref=p.pid, episode_ref=ep, mot_ref=ref, mot_descr=descr, mot_type=typ, load_date=self.load(t))

    @staticmethod
    def sev_factory(t_ref, total_days, sev0, died):
        """Build the severity trajectory ``sev_fn(t)`` of one admission (README "Gravedad dinámica").

        t_ref: datetime origin of the trajectory (process_acute passes the ED arrival / admission time t0).
        total_days: float, days from t_ref to the end of the stay (floored at 0.5 to avoid dividing by ~0).
        sev0: initial severity in [0.2, 1.0]. died: bool, whether the stay ends in death.

        Severity is dimensionless: 0 = patient baseline, 1 = the module peak (labs_peak / vit_peak). Survivors decay
        exponentially, sev0 * exp(-d / tau) with tau = total / 2.2, i.e. about 11% of sev0 (e^-2.2) at discharge.
        Patients who die worsen linearly to sev0 * 1.35 at the end of the stay, capped at 1.3. Values above 1
        extrapolate beyond the peak in emit_lab_set / vitals_set. Times before t_ref are treated as d = 0.
        Used for the labs and vitals of the stay and for the noradrenaline dose in ``perfuse`` (the ED itself uses sev0).
        """
        total = max(total_days, 0.5)
        tau = total / 2.2  # decay constant (days) chosen so that exp(-total / tau) = e^-2.2 at the end of the stay

        def f(t):
            """Severity at datetime ``t`` (float, see sev_factory)."""
            d = max(0.0, (t - t_ref).total_seconds() / 86400)  # days since t_ref, never negative
            return min(1.3, sev0 * (1 + 0.35 * d / total)) if died else sev0 * math.exp(-d / tau)
        return f

    # ------------------------------------------------------------- main entry point
    def process_acute(self, p, name, m, t0):
        """Simulate one acute event of patient ``p`` end to end (ED and/or admission and everything linked to it).

        p: Patient (sim.Patient); must be alive and free at t0 (SimBase.run guarantees it, grow.py uses a fresh patient).
        name: module key (modules.MODULES, plus birth_vaginal / birth_cesarean from sim.py).
        m: the module dict MODULES[name] (keys documented in modules.py).
        t0: datetime of the event: ED arrival (mode "ed"), 07:xx elective admission or delivery admission.

        Returns None. Side effects: rows in nearly every table (see the module docstring); ``p.busy`` is set to the end
        of the ED visit (not admitted) or of the stay; ``p.death`` is set to the stay end when the patient dies in
        hospital (or moved there when a background death fell inside the stay) and may be set by ``after_stay``.
        For deliveries a newborn patient is created. The random draws happen in a fixed order, so the same seed gives
        the same rows.
        """
        r = self.r
        age = p.age_at(t0)  # years (float)
        spec = m["spec"]
        # initial severity: N(0.62, 0.18) floored at 0.2, +0.08 over 80 years, +0.04 per chronic condition, capped at 1.0
        sev0 = min(1.0, max(0.2, self.norm(0.62, 0.18)) + 0.08 * (age > 80) + 0.04 * len(p.chronic))
        skey = m.get("surgery")  # catalogs.SURGERY key or None
        if skey and m.get("surg_p") and r.random() > m["surg_p"]:
            skey = None  # managed without surgery (cholecystitis: 20%); the module's `proc` list is still coded below
        mode = m["mode"]
        # h_start: start of the admission (t0 unless there is an ED visit); ed_ep / ed_groups are not used after the ED
        ed_ep, ed_groups, h_start = None, None, t0
        admitted = mode != "ed" or r.random() < m["admit"]  # elective / direct are always admitted (no draw for them)
        if mode == "ed":
            ed_ep, ed_groups, ed_end = self.ed_episode(p, name, m, t0, admitted, sev0)
            if not admitted:
                p.busy = ed_end  # discharged from the ED: the event ends here
                return
            h_start = ed_end  # the admission starts exactly when the EM episode ends (two episodes, linked by time)
        elif mode == "elective":
            self.elective_prelude(p, name, m, skey, t0, sev0)

        # ---- stay length, outcome, level of care
        # surgery -> HOSP_IQ; otherwise hospital at home with probability m["hah"] (no draw when there is surgery)
        setting = "HOSP_IQ" if skey else ("HAH" if r.random() < m["hah"] else "HOSP")
        # length of stay in days: module lognormal, +1.2% per year of age above 70 (shorter below 70), at least 12 h
        los = max(0.5, self.lognorm(*m["los"]) * (1 + 0.012 * (age - 70)))
        if setting == "HAH":
            los = max(3.0, los * 1.4)  # home stays are longer: x1.4, at least 3 days
        # ICU: module probability, x1.3 over 80 years; never in HAH (and no random draw for HAH)
        icu = setting != "HAH" and r.random() < m["icu"] * (1.3 if age > 80 else 1.0)
        # in-hospital death probability: module base at 70 years, x e^(0.035 per year), x1.7 with ICU / x0.5 without,
        # +10% per chronic condition, capped at 0.6
        pdie = min(0.6, m["mort"] * math.exp(0.035 * (age - 70)) * (1.7 if icu else 0.5) * (1 + 0.1 * len(p.chronic)))
        died = r.random() < pdie
        if died and not icu and setting != "HAH" and r.random() < 0.4:
            icu = True  # 40% of the in-hospital deaths outside ICU are moved to an ICU stay
        if died:
            los *= 0.75  # deaths have shorter stays
        h_end = h_start + D(los)  # end of the stay (discharge or death)
        or_in = or_out = surg_ref = None  # or_out is never used afterwards
        if skey:
            # OR entry: 2-14 h after an admission from the ED, 2.5-4.5 h after an elective / delivery admission
            gap = H(r.uniform(2, 14)) if mode == "ed" else H(r.uniform(2.5, 4.5))
            or_in = h_start + gap
            # the stay lasts at least 8 h after OR entry for an appendectomy and 32 h for any other surgery
            h_end = max(h_end, or_in + H(8 + 24 * (skey != "appendectomy")))
        if p.death and p.death < h_end:
            # the background death (sim.sample_death) falls inside the stay: the stay ends at that death (at least 6 h
            # after admission) and becomes an in-hospital death. or_in was fixed above, so when the death comes before
            # or_in the surgery rows still use or_in and fall after the stay end (insert_or then uses its fallback).
            h_end, died = max(p.death, h_start + H(6)), True
            p.death = h_end
        h_end = min(h_end, self.end)  # never beyond the end of the simulated window
        total_days = (h_end - t0).total_seconds() / 86400  # includes the ED time: the trajectory starts at t0

        # ---- levels of care
        groups = self.build_levels(p, setting, spec, skey, h_start, h_end, icu, died, mode, or_in)
        ep = self.episode_row(p, setting, h_start, h_end)  # episode_type_ref = setting (HOSP / HOSP_IQ / HAH)
        icu_g = next((g for g in groups if g["type"] == "ICU"), None)  # the ICU group (at most one), or None
        icu = icu_g is not None
        sev_fn = self.sev_factory(t0, total_days, sev0, died)
        # ward units of the responsible specialty (ou_med_ref, ou_loc_ref) used for most rows of the stay; HAH unit for HAH
        wmed, _wd, wloc, _wld = C.SPECIALTIES[spec]
        if setting == "HAH":
            wmed, wloc = C.SPECIALTIES["HAH"][0], C.SPECIALTIES["HAH"][2]
        # ST motive of the admission. Deliveries ("direct") get ed_walkin ("Acceso a urgencias por demanda propia"),
        # although they have no ED episode; ADM_MOTIVES["birth"] is not used.
        start_key = {"ed": "ed_admit", "elective": "elective", "direct": "ed_walkin"}[mode]
        # END motive: exitus for deaths; otherwise voluntary discharge 3%, then transfer 4% of the rest, else home
        end_key = "exitus" if died else ("voluntary" if r.random() < 0.03 else "transfer_out" if r.random() < 0.04 else "home")
        self.adm_disch(p, ep, start_key, end_key, h_start, h_end)

        # ---- surgery
        or_t_start = None  # incision time (surgery.start_date), used for surgical procedures, pathology and caesarean birth
        if skey:
            # surgery rows are written with mov_ref = -1 and patched below once the OR movement index is known
            or_t_start, or_t_out, surg_ref = self.surgery(p, ep, skey, or_in, -1, None)
            # place OR movement inside first ward group (rebuilt now that exact times are known)
            self.insert_or(groups, or_in, or_t_out)
        or_seq = self.emit_levels(p, ep, groups)
        if skey:
            # patch the surgery row just written; mov_ref = 0 (documented NULL-start quirk) is left untouched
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
        # `los` passed here is the sampled length (after the HAH and death factors), not h_end - h_start: it ignores the
        # surgical minimum stay, the background-death truncation and the clipping at self.end
        self.hospital_coding(p, name, m, ep, groups, h_start, h_end, died, icu, sev0, age, setting, spec, los, t0)

        p.busy = h_end  # no new event for this patient before the end of the stay
        if not died:
            self.after_stay(p, name, m, ep, h_start, h_end, spec, skey, age, setting)
        elif p.death is None or p.death > h_end:
            p.death = h_end  # in-hospital death: the exitus date (SimBase.finish) is the end of the stay
        if mode == "direct":
            self.newborn(p, name, h_start, h_end, or_t_start, died)  # deliveries create the newborn patient

    # ------------------------------------------------------------- levels
    def build_levels(self, p, setting, spec, skey, h_start, h_end, icu, died, mode, or_in):
        """Return the care-level groups of the stay (see ``emit_levels`` for the dict layout); nothing is written yet.

        p: Patient (not used). setting: "HOSP", "HOSP_IQ" or "HAH". spec: SPECIALTIES key of the ward. skey: surgery
        key or None. h_start / h_end: stay limits (datetimes). icu: whether an ICU stay was drawn. died: whether the
        stay ends in death. mode: module mode ("ed", "elective", "direct"). or_in: OR entry time when skey is set.

        Shapes produced: HAH -> one HAH group (in the HAH unit); no ICU -> one group, SHORT when the stay is shorter
        than a day, WARD otherwise; ICU -> [WARD before] + ICU + [WARD after], where a WARD piece is only kept when it
        is longer than 20 min. Apart from the care_level_ref draws of ``new_cl``, random draws happen only on the ICU path.
        """
        if setting == "HAH":
            return [self.mk_group("HAH", h_start, h_end, "HAH")]
        total = h_end - h_start
        typ = "SHORT" if (total < D(1) and not icu) else "WARD"  # SHORT = short stay (< 24 h) care level
        if not icu:
            return [self.mk_group(typ, h_start, h_end, spec)]
        # ICU start: surgical patients 7 h after OR entry, so they spend some hours on the ward between the OR movement
        # and the ICU group; ED admissions go straight to ICU half of the time; otherwise 0.3 .. min(3, 0.6 * LOS)
        # days after admission (upper bound at least 0.35 days)
        if skey:
            icu_s = or_in + H(7)
        elif mode == "ed" and self.r.random() < 0.5:
            icu_s = h_start
        else:
            icu_s = h_start + D(self.r.uniform(0.3, max(0.35, min(3, total.total_seconds() / 86400 * 0.6))))
        # ICU must start at least 3 h before the end of the stay (or at admission if the stay is shorter than 3 h)
        icu_s = min(icu_s, h_end - H(3)) if h_end - H(3) > h_start else h_start
        icu_len = D(min(max(0.7, self.lognorm(3.5, 2.5)), 25))  # ICU length: lognormal mean 3.5 d, clipped to 0.7-25 d
        # deaths stay in ICU until death; survivors leave ICU at least 30 min before discharge (when the ICU length
        # reaches the end of the stay this leaves a 30-minute WARD group just before discharge)
        icu_e = h_end if died else min(h_end - M(30), icu_s + icu_len)
        if icu_e <= icu_s + M(30):
            icu_e = min(h_end, icu_s + H(6))  # degenerate ICU (<= 30 min): make it 6 h, within the stay
        groups = []
        if icu_s - h_start > M(20):
            groups.append(self.mk_group("WARD", h_start, icu_s, spec))
        groups.append(self.mk_group("ICU", icu_s, icu_e, "UCI"))  # "UCI" key = ANE / ICU units
        if h_end - icu_e > M(20):
            groups.append(self.mk_group("WARD", icu_e, h_end, spec))
        return groups

    def insert_or(self, groups, t_in, t_out):
        """Cut the operating-room movement [t_in, t_out] into the care-level groups (mutates ``groups`` in place).

        groups: output of ``build_levels``. t_in: OR entry (surgery_timestamps ENTRADAQ). t_out: OR movement end as
        returned by ``surgery`` (20 min after the end of surgery, i.e. after SORTIDAQ).

        The first non-ICU group that contains the whole interval gets its single movement split into ward -> "CIR"
        -> ward, all in the same care level; a ward piece shorter than 5 min before / 1 min after is dropped, so the
        care level then starts / ends a few minutes without a movement. Fallback when no group contains the interval
        (reachable when a background death shortened the stay below the planned OR time, see process_acute): the
        first group (whatever its type) gets a "CIR" movement on its first 90 min, whose times do not match the
        surgery rows.
        """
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
        """Write one emergency-department visit (EM episode) and its work-up; return ``(ep, groups, ed_end)``.

        p: Patient. name: module key. m: module dict. t0: ED arrival (datetime). admitted: bool, already decided by
        process_acute (it changes the ED length, the END motive, the blood group test and whether cultures are drawn).
        sev0: initial severity in [0.2, 1.0], used as a constant severity during the ED stay.

        Rows: episodes (EM), care_levels + movements (one EM group in URG), adm_disch (ST ed_walkin, END admitted or
        home), encounters (UR), diagnostics (class E), labs, rc (manual vitals), provisions (+ PR encounters for
        imaging), micro / antibiograms (admitted only) and lab_microbiologia. Returns the episode_ref, the care-level
        groups (one EM group) and the ED end time, which is also the admission start when the patient is admitted.

        The work-up times below are drawn from t0 independently of the ED length (labs 25-90 min, vitals up to
        ~170 min, imaging 35-200 min, PCR / dipstick 20-90 min after arrival), so for short visits of discharged
        patients some of these rows are dated after the EM episode has ended.
        """
        r = self.r
        # ED length in hours: lognormal with mean 9 h if admitted, 3.5 h for ed_minor, 4.5 h for other discharges
        # (sd 4 h), clipped to [1, 30] h
        dur = min(30, max(1.0, self.lognorm(9 if admitted else (3.5 if name == "ed_minor" else 4.5), 4)))
        ed_end = t0 + H(dur)
        ep = self.episode_row(p, "EM", t0, ed_end)
        g = self.mk_group("EM", t0, ed_end, "URG")
        groups = [g]
        self.emit_levels(p, ep, groups)
        self.adm_disch(p, ep, "ed_walkin", "admitted" if admitted else "home", t0, ed_end)
        self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=t0, load_date=self.load(t0), ou_med_ref="URG", ou_loc_ref="URG1",
                 encounter_type="UR", agen_ref=None, act_type_ref=None)
        # emergency diagnosis: the module's ed_dx, or a weighted draw from ed_dx_pool (ed_minor)
        if m.get("ed_dx"):
            code, descr = m["ed_dx"]
        else:
            pool = m["ed_dx_pool"]
            code, descr, _w = self.choice_w(pool, [x[2] for x in pool])
        self.diag_row(p, ep, code, descr, "E", "-", 12, ed_end)  # class E, poa "-", catalog 12 (CIE10 MC), at ED end
        # labs
        # always for admitted patients; otherwise 35% of the minor visits and 80% of the others
        do_labs = admitted or r.random() < (0.35 if name == "ed_minor" else 0.8)
        peaks = m["labs_peak"]
        if do_labs:
            # module ED panel plus every peaked lab, order kept and duplicates removed (dict.fromkeys)
            keys = list(dict.fromkeys(C.PANELS[m["panel"]] + [k for k in peaks if k in C.LABS]))
            if name == "ed_minor":
                keys = C.PANELS["basic"]
            # one extraction 25-90 min after arrival; blood group / Rh (cat) for 70% of the admitted patients
            self.emit_lab_set(p, ep, keys, t0 + M(r.randint(25, 90)), None, peaks, sev0, "URG", groups, cat=admitted and r.random() < 0.7)
        # vitals (manual)
        # 1-3 manual sets about 70 min apart starting 10-30 min after arrival; severity falls 15% per set
        for k in range(r.randint(1, 3)):
            self.vitals_set(p, t0 + M(10 + 70 * k + r.randint(0, 20)), sev0 * (1 - 0.15 * k), m["vit_peak"], False, "URG1", "URG")
        # imaging / ECG
        # each ED-eligible study with its module probability, 35-200 min after arrival (inpatient-only studies skipped)
        for key, pr in m["images"]:
            if key in INPATIENT_IMAGES or r.random() > pr:
                continue
            self.provision(p, ep, key, t0 + M(r.randint(35, 200)), "URG", planned=False)
        # cultures only for admitted patients, drawn 5-90 min after arrival (see micro_for_module)
        if admitted and m["micro"]:
            self.micro_for_module(p, ep, m, t0, groups, "URG", False)
        # PCR / dipstick determinations with their module probability (also for discharged patients and at any date:
        # the COVID-19 PCR of pneumonia / COPD visits is drawn before 2020 as well)
        for key, pr in m["labmicro"]:
            if r.random() < pr:
                self.lab_micro(p, ep, t0 + M(r.randint(20, 90)), key, self.pcr_positive(name, m, key, t0), "URG")
        return ep, groups, ed_end

    def pcr_positive(self, name, m, key, t):
        """Whether an ED microbiology determination is positive (bool).

        name / m: module key and dict. key: catalogs.MICRO_DETERMINATIONS key. t: datetime of the visit.
        Keys in m["force_positive"] are always positive; COVID-19 PCR 12% inside sim.COVID_WINDOW and 0.5% outside it
        (including dates before 2020, when it still yields a few positives); influenza PCR 12% in Dec-Mar, 1% otherwise;
        any other determination (urine dipstick) 80% in urosepsis and 5% elsewhere.
        """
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
        """Pre-admission work-up of an elective surgical admission: decision visit, pre-anaesthesia and waiting list.

        p: Patient. name: module key (not used). m: module dict. skey: catalogs.SURGERY key (must not be None: the
        elective modules always operate; a None would raise KeyError at C.SURGERY[skey]). t_adm: admission datetime
        (weekday, 07:xx). sev0: initial severity (not used).

        Steps: waiting-list registration at midnight 30-150 days before admission, with an outpatient decision visit
        that day (SimBase.process_am, non-blocking) when nothing blocking happened after it and the patient is alive;
        a pre-anaesthesia AM episode 6-15 days before admission with its PA encounter, first-visit provision, class A
        diagnosis, pre-op labs, ECG, chest X-ray (over 60, 70%), anthropometry and the module's CT / colonoscopy;
        finally the surgery_waiting_list row. Side effect: ``p.busy`` is raised to the pre-anaesthesia visit time.
        """
        r = self.r
        spec = m["spec"]
        med = C.SPECIALTIES[spec][0]  # ou_med_ref of the surgical specialty (orders the CT / colonoscopy)
        reg = (t_adm - D(r.randint(30, 150))).replace(hour=0, minute=0, second=0)  # waiting-list registration (midnight)
        dec = None  # episode_ref of the decision visit, when one is written
        # the decision visit is only written if no blocking activity ended after `reg` and the patient is alive then
        # (`reg` itself may precede the simulated window; the waiting-list row keeps it anyway)
        if reg > p.busy and not (p.death and reg >= p.death):
            res = self.process_am(p, reg + H(10), spec=spec, reason=m["dx_p"], block=False)
            dec = res[0] if res else None
        # pre-anaesthesia visit: a weekday 6-15 days before admission, 09-15 h; then clipped to at least 1 h after the
        # previous blocking activity and at most 3 h before admission (after the clip it can fall on a weekend)
        pre_t = self.weekday_day((t_adm - D(r.randint(6, 15))).replace(hour=0, minute=0, second=0)) + H(r.randint(9, 15))
        pre_t = min(max(pre_t, p.busy + H(1)), t_adm - H(3))
        pre_ep = self.uid("e")
        # single-visit AM episode: start_date = end_date = the visit (context: AM end_date is the last visit)
        self.add("episodes", patient_ref=p.pid, episode_ref=pre_ep, episode_type_ref="AM", start_date=pre_t, end_date=pre_t,
                 load_date=self.load(pre_t))
        self.add("encounters", patient_ref=p.pid, episode_ref=pre_ep, date=pre_t, load_date=self.load(pre_t), ou_med_ref="ANE",
                 ou_loc_ref="ANECE", encounter_type="PA", agen_ref=None, act_type_ref=None)  # PA = Preanestesia
        self.provision(p, pre_ep, "visit_first", pre_t, "ANE", exec_unit="ANECE")
        self.diag_row(p, pre_ep, m["dx_p"][0], m["dx_p"][1], "A", "-", 13, pre_t)  # class A, catalog 13 (CIE10 outpatients)
        # pre-op labs extracted 1-4 h before the visit (so before the AM episode start), at baseline (no peaks, sev 0)
        self.emit_lab_set(p, pre_ep, C.PANELS["preop"], pre_t - H(r.randint(1, 4)), None, {}, 0.0, "ANE", None)
        self.provision(p, pre_ep, "ecg", pre_t, "ANE", exec_unit="CAR")
        if p.age_at(pre_t) > 60 and r.random() < 0.7:
            self.provision(p, pre_ep, "cxr", pre_t, "ANE", exec_unit="RAD")
        self.dynamic_anthro(p, pre_ep, pre_t, "ANE", "ANECE")
        # staging CT / colonoscopy of the module, dated 7-30 days before the visit but attached to the pre-anaesthesia
        # episode (so they lie before that episode's start); other image keys of elective modules are not used
        for key, pr in m["images"]:
            if key in ("ct", "colono") and r.random() < pr:
                self.provision(p, pre_ep, key, pre_t - D(r.randint(7, 30)), med)
        qcode = C.SURGERY[skey][0]  # local Q code of the planned surgery
        # waiting-list row on the decision visit (or on the pre-anaesthesia episode when there is none); planned for
        # 08:00 or 09:00 of the admission day; proc_ref filled 60% of the time; priority 1/2/3/9 with 10/25/30/35%
        self.add("surgery_waiting_list", patient_ref=p.pid, episode_ref=dec or pre_ep, surgeon_code=self.staff_id("surgeon"),
                 waiting_list=WAITING_LIST.get(spec, "Q041"), planned_date=t_adm.replace(hour=8 + r.randint(0, 1), minute=0, second=0),
                 proc_ref=qcode if r.random() < 0.6 else None, registration_date=reg, requesting_physician=self.staff_id("physician"),
                 priority=self.choice_w([1, 2, 3, 9], [0.1, 0.25, 0.3, 0.35]))
        p.busy = max(p.busy, pre_t)

    # ------------------------------------------------------------- monitoring: labs & vitals
    def hospital_monitoring(self, p, ep, groups, h_start, h_end, m, sev_fn, died, mode, loc, med, age):
        """Laboratory sets and vital signs of the stay, care level by care level (rows in labs and rc).

        p: Patient. ep: episode_ref. groups: care-level groups (see emit_levels). h_start: stay start. h_end, died and
        age: not used. m: module dict (labs_peak, vit_peak). sev_fn: severity trajectory (sev_factory). mode: module
        mode; without an ED visit a full admission panel is drawn 1 h after admission. loc / med: ward ou_loc_ref /
        ou_med_ref (HAH unit for HAH), used for ward/HAH labs and manual vitals.

        Schedules: one weight (rc PESO) 30 min after admission; ICU: labs (ICU panel + peaked labs, ordered by ANE)
        every 8 h from 1 h after ICU entry, monitor vitals every hour for the first 48 sets and every 2 h afterwards;
        HAH: basic panel at 09:xx every other day and one manual vitals set a day at 10:xx; WARD / SHORT: a morning
        lab (06:xx) each day with probability 0.9 for the first 7 days and 0.6 afterwards (peaked labs on the first 4
        days), and manual vitals every 8 h (6 h in SHORT) with +-25 min of jitter.
        """
        r = self.r
        peaks, extras = m["labs_peak"], [k for k in m["labs_peak"] if k in C.LABS]  # extras: peaked labs that exist in LABS
        if mode != "ed":
            # no ED labs to rely on: full panel + peaked labs + blood group 1 h after admission
            keys = list(dict.fromkeys(C.PANELS["full"] + extras))
            self.emit_lab_set(p, ep, keys, h_start + H(1), None, peaks, sev_fn(h_start), med, groups, cat=True)
        self.rc_weight(p, h_start + M(30), loc, med)
        for g in groups:
            s, e, typ = g["start"], g["end"], g["type"]
            if typ == "ICU":
                # ICU labs every 8 h from 1 h after ICU entry while inside the ICU (t < e); peaked labs are repeated
                # every time (e.g. HbA1c in DKA), ordering unit ANE
                t = s + H(1)
                while t < e:
                    keys = C.PANELS["icu"] + [k for k in extras if k not in C.PANELS["icu"]]
                    self.emit_lab_set(p, ep, keys, t, None, peaks, sev_fn(t), "ANE", groups)
                    t += H(8)
                # monitor vitals hourly for 48 sets, then every 2 h; loc / med are not passed, so even the manual ICU rows
                # (meas_type 0) have NULL ou_loc_ref / ou_med_ref
                t = s
                n = 0
                while t < e:
                    self.vitals_set(p, t, sev_fn(t), m["vit_peak"], True)
                    t += H(1) if n < 48 else H(2)
                    n += 1
            elif typ == "HAH":
                # basic panel every other day from day 1, moved to 09:xx of that day (minutes/seconds kept). The move can
                # push the extraction after the end of the HAH stay (also after an in-hospital death at home)
                t = s + D(1)
                while t < e:
                    self.emit_lab_set(p, ep, C.PANELS["basic"], t.replace(hour=9), None, peaks, sev_fn(t), med, groups)
                    t += D(2)
                # one vitals set a day, moved to 10:00-10:40 of the same calendar day (kept as is when already in the 10 h
                # hour). The first one, 2 h after the HAH start, is therefore often dated before the HAH start, and the
                # last one can fall after the HAH end
                t = s + H(2)
                while t < e:
                    self.vitals_set(p, t.replace(hour=10, minute=r.randint(0, 40)) if t.hour != 10 else t, sev_fn(t), m["vit_peak"], False, loc, med)
                    t += D(1)
            else:
                # WARD / SHORT. First morning lab: next day 06:00-06:40 when the group starts at 05:00 or later, else
                # 06:mm of the same day (minutes of s kept); then daily while at least 1 h before the group end
                day = (s + D(1)).replace(hour=6, minute=r.randint(0, 40), second=0, microsecond=0) if s.hour >= 5 else s.replace(hour=6)
                n = 0  # day index within this group
                while day < e - H(1):
                    if r.random() < (0.9 if n < 7 else 0.6):
                        keys = list(dict.fromkeys(C.PANELS["basic"] + (extras if n < 4 else [])))
                        self.emit_lab_set(p, ep, keys, day, None, peaks, sev_fn(day), med, groups)
                    day += D(1)
                    n += 1
                # manual vitals every 6 h (SHORT) / 8 h (WARD) from 1 h after the group start, each jittered by
                # +-25 min (the last set can be up to 25 min after the group end: after discharge / death if it is the
                # last group)
                step = H(6) if typ == "SHORT" else H(8)
                t = s + H(1)
                while t < e:
                    self.vitals_set(p, t + M(r.randint(-25, 25)), sev_fn(t), m["vit_peak"], False, loc, med)
                    t += step

    # ------------------------------------------------------------- drugs & perfusions
    def hospital_drugs(self, p, ep, name, m, groups, h_start, h_end, sev_fn, sev0, icu_g, setting, loc, med, died):
        """Prescriptions, administrations and perfusions of the stay (via ``prescribe`` / ``perfuse`` in clinical.py).

        p: Patient (p.chronic for home medication, p.mdr for the antibiotic choice). ep: episode_ref. name: module key
        (not used). m: module dict (drugs, shock, perf). groups: care-level groups. h_start / h_end: stay limits.
        sev_fn: severity trajectory (perfusion doses). sev0: initial severity (antibiotic choice). icu_g: the ICU group
        or None. setting: HOSP / HOSP_IQ / HAH. loc / med: ward units for the prescriptions. died: not used.

        Every prescription starts after h_start and ends at or before h_end, so administrations never fall outside
        the stay. Module drugs and home medication are deduplicated by drug key only, so pairs such as apixaban +
        prophylactic enoxaparin, or oral + IV furosemide, are often prescribed together.
        """
        r = self.r
        drugs = list(m["drugs"])
        abx = [d for d in drugs if d in EXCLUSIVE_ABX]
        if len(abx) > 1:
            # keep one empiric antibiotic: meropenem when sev0 > 0.88, MDR colonisation, or at random 15%; else
            # piperacillin-tazobactam when sev0 > 0.7; else ceftriaxone (falls back to the first listed if not offered)
            keep = ("meropenem" if (sev0 > 0.88 or p.mdr or r.random() < 0.15) else "pip_taz" if sev0 > 0.7 else "ceftriaxona")
            keep = keep if keep in abx else abx[0]
            drugs = [d for d in drugs if d not in EXCLUSIVE_ABX or d == keep]
        total = h_end - h_start
        taken = set()  # drug keys already prescribed in this stay (membership only, never iterated)
        for key in drugs:
            if r.random() > 0.9:
                continue  # each module drug is prescribed with probability 0.9
            atc = C.DRUGS[key][2]
            t_s = h_start + H(r.uniform(0.2, 3))  # prescription start: 12 min - 3 h after admission
            if t_s >= h_end:
                continue
            # duration: whole stay by default; systemic antibiotics (ATC J01) 5-9 days (cefazolin prophylaxis 1 day);
            # corticosteroids 5-10 days; oxytocin / ondansetron 1 day; always cut at the end of the stay
            dur = total
            if atc.startswith("J01"):
                dur = D(r.uniform(5, 9)) if key != "cefazolina" else D(1)
            elif key in ("metilpred", "dexametasona", "prednisona"):
                dur = D(r.uniform(5, 10))
            elif key in ("oxitocina", "ondansetron"):
                dur = D(1)
            self.prescribe(p, ep, key, t_s, min(h_end, t_s + dur), groups, loc, med)
            taken.add(key)
        # home medication of the chronic conditions (sorted for determinism), each continued with probability 0.75,
        # starting 1-6 h after admission until discharge
        for c in sorted(p.chronic):
            for hm in HOME_MEDS.get(c, []):
                if hm not in taken and r.random() < 0.75:
                    self.prescribe(p, ep, hm, h_start + H(r.uniform(1, 6)), h_end, groups, loc, med)
                    taken.add(hm)
        # noradrenaline with probability m["shock"] for ICU stays: starts 0-8 h after ICU entry, lasts a lognormal
        # 2 +- 1.5 days clipped to 0.3-8 days and to the ICU end; skipped if that leaves 30 min or less.
        # (setting != "HAH" is always true here: HAH stays never have an ICU group)
        if icu_g and r.random() < m["shock"] and setting != "HAH":
            t_s = icu_g["start"] + H(r.uniform(0, 8))
            t_e = min(icu_g["end"], t_s + D(min(8, max(0.3, self.lognorm(2.0, 1.5)))))
            if t_e > t_s + M(30):
                self.perfuse(p, ep, "noradrenalina", t_s, t_e, groups, "ICU", "ANE", sev_fn)
        # module perfusions (insulin in DKA): start 0.5-2 h after admission, last 18-31 h, cut at the stay end;
        # skipped if that leaves 2 h or less
        for pf in m.get("perf", []):
            t_s = h_start + H(r.uniform(0.5, 2))
            t_e = min(h_end, t_s + D(r.uniform(0.75, 1.3)))
            if t_e > t_s + H(2):
                self.perfuse(p, ep, pf, t_s, t_e, groups, loc, med, sev_fn)

    # ------------------------------------------------------------- everything else inside the stay
    def hospital_extras(self, p, ep, name, m, groups, h_start, h_end, or_start, sev_fn, sev0, died, loc, med, age, icu_g, spec,
                        setting, skey, t0):
        """Everything else recorded during the stay: forms, scales, ICU records, imaging, procedures, pathology, micro.

        p: Patient. ep: episode_ref. name: module key. m: module dict. groups: care-level groups. h_start / h_end:
        stay limits. or_start: incision time (surgery.start_date) or None. sev0: initial severity (scales). died:
        in-hospital death. loc / med: ward units. age: years at the event. icu_g: ICU group or None. setting: HOSP /
        HOSP_IQ / HAH. skey: surgery key or None. sev_fn, spec and t0: not used.

        Rows: dynamic_forms (anthropometry, Glasgow / Barthel / Braden, LET, TIPUS_IRA), micro / antibiograms (ICU
        admission screen, urosepsis follow-up blood culture), special_records (ICU fluid balance, pressure ulcer),
        provisions (inpatient imaging), procedures, pathology_sample / pathology_diagnostic and lab_microbiologia
        (C. difficile). Side effect: ``icu_screen`` may set ``p.mdr``.
        """
        r = self.r
        days = (h_end - h_start).total_seconds() / 86400  # length of the stay in days (float)
        self.dynamic_anthro(p, ep, h_start + H(1), med, loc)
        # scales 2 h after admission; the Glasgow scale is recorded with its ICU weighting when the stay has an ICU
        # group at any point (even one that starts days later), and for strokes
        self.scales(p, ep, h_start + H(2), loc, med, sev0, icu_g is not None, neuro=(name == "stroke"))
        if icu_g:
            self.icu_screen(p, ep, icu_g["start"], groups, "ANE")  # MDR colonisation screen on ICU admission
            # 8-hourly fluid balance for the whole ICU stay, but only when the full stay is shorter than 9 days
            # (so no ICU stay of a 9+ day admission gets a balance record)
            if days < 9:
                self.special_balance(p, ep, icu_g["start"], icu_g["end"], "ICU", "ANE")
            # limitation of therapeutic effort (LET) form: 70% of the ICU deaths, 0.1-1 day before the ICU end (= death);
            # 10% of the other patients over 75, 1 day after ICU entry (which can be after the ICU end for short ICU
            # stays). Intubation answered "Sí" 20% of the time
            if (died and r.random() < 0.7) or (age > 75 and r.random() < 0.1):
                self.let_form(p, ep, icu_g["end"] - D(r.uniform(0.1, 1)) if died else icu_g["start"] + D(1), "ICU", "ANE", intubation=r.random() < 0.2)
        if m.get("form_ira"):
            # acute kidney injury alert form 3 h after admission (values as in the context file's example row)
            self.dyn(p, ep, loc, med, h_start + H(3), "AL", "Alertas", "TIPUS_IRA", "Tipus d'IRA", "TIPUS_IRA", "Tipus d'IRA",
                     "P_TIPUS_IR", "preguntes IRA", "TIPUS_1", "causa ingres", text="13-Ingrés per altra causa amb IRA-",
                     descr="Ingrés per altra causa amb IRA")
        # pressure-ulcer record for 12% of medical (HOSP) stays over 4 days in patients over 70, from day 2 on
        if age > 70 and days > 4 and setting == "HOSP" and r.random() < 0.12:
            self.special_wound(p, ep, h_start + D(r.uniform(2, max(2.1, days - 1))), loc, med)
        # inpatient-only studies
        # each inpatient study of the module with its probability, 2 h .. min(36 h, 80% of the stay + 3 h) after
        # admission (the +3 h can exceed stays shorter than ~15 h); proc_t remembers when each one was done
        proc_t = {}
        for key, pr in m["images"]:
            if key in INPATIENT_IMAGES and r.random() < pr:
                tt = h_start + H(r.uniform(2, min(36, days * 24 * 0.8 + 3)))
                self.provision(p, ep, key, tt, med, planned=False)
                proc_t[key] = tt
        # procedures
        # each coded procedure with its probability. Timing: surgical block ("1") at the incision when there was a
        # surgery; obstetric block ("6") 3-9 h after admission (drawn independently of the newborn's birth time);
        # others 1 h .. min(48 h, half the stay) after admission (at least a 2 h window). A place "1" procedure of a
        # patient without surgery (surg_p) is still written, at a random time. Class P only for the first entry of
        # the module list, so when that one is skipped by its probability the episode has only S procedures.
        for i, (code, descr, place, pr) in enumerate(m["proc"]):
            if r.random() > pr:
                continue
            if place == "1" and or_start:
                tt = or_start
            elif place == "6":
                tt = h_start + H(r.uniform(3, 9))
            else:
                tt = h_start + H(r.uniform(1, max(2, min(48, days * 24 * 0.5))))
            # catalog "10" as a string: the context file says procedures.catalog really holds '09' / '10' / '9';
            # free text for 30% of the surgical-block procedures (the random draw happens for every procedure)
            self.add("procedures", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, catalog="10", code=code,
                     descr=descr, text=self.r.choice(["Abordaje laparoscópico", "Sin incidencias", "Anestesia general"])
                     if r.random() < 0.3 and place == "1" else None, place_ref=place, place_descr=PLACE_DESCR.get(place),
                     class_="P" if i == 0 else "S",
                     start_date=tt, load_date=self.load(tt))
        # pathology
        # surgical specimen at the incision time; otherwise 30% of the inpatient gastroscopies (path_endo) give a
        # gastric biopsy case 1 h after the endoscopy
        if skey and m.get("path") and or_start:
            self.pathology(p, ep, m["path"], or_start)
        elif m.get("path_endo") and "endo" in proc_t and r.random() < 0.3:
            self.pathology(p, ep, ("stomach", "Estómago", "Gastritis crónica"), proc_t["endo"] + H(1))
        # follow-up microbiology of the stay
        # urosepsis stays over 3 days: 30% get a negative control blood culture on day 2 (2 days + 0-8 h)
        if m["micro"] and name == "urosepsis" and days > 3 and r.random() < 0.3:
            self.culture(p, ep, "blood", h_start + D(2) + H(r.uniform(0, 8)), None, groups, med)
        # pneumonia / COVID-19: 2% get a C. difficile test (30% positive) from day 2 to the end of the stay; for stays
        # shorter than 2 days the max(2.1, days) bound places it after discharge
        if name in ("pneumonia", "covid") and r.random() < 0.02:
            self.lab_micro(p, ep, h_start + D(r.uniform(2, max(2.1, days))), "cdiff", r.random() < 0.3, med)

    # ------------------------------------------------------------- coding: dx, DRG, tags, problem list
    def hospital_coding(self, p, name, m, ep, groups, h_start, h_end, died, icu, sev0, age, setting, spec, los, t0):
        """Discharge coding of the stay: diagnostics, DRG, tags and the acute problem in the problem list.

        p: Patient. name: module key. m: module dict (dx_p, dx_s, drg, tag). ep: episode_ref. groups: care-level groups
        (only groups[0] is read, for the UGO tag). h_start / h_end: stay limits. died / icu: outcome flags. sev0:
        initial severity. age: years. spec: responsible specialty (health_issues.ou_med_ref). los: sampled length of
        stay in days (see process_acute: not recomputed from h_end). setting and t0: not used.

        Rows: diagnostics (one class P, secondary S/H, comorbidities, catalog 12, all dated near discharge),
        diagnostic_related_groups (when m["drg"]), tags, health_issues (acute SNOMED problem, sim.ACUTE_SNOMED).
        """
        r = self.r
        td = max(h_start + H(1), h_end - H(r.uniform(1, 8)))  # coding date: 1-8 h before discharge, at least 1 h after admission
        seen = set()  # codes already written for this episode (membership only)

        def dx(code, descr, cls, poa):
            """Write one diagnostics row for this episode unless the code was already coded (keeps one P per episode)."""
            if code in seen:
                return
            seen.add(code)
            self.diag_row(p, ep, code, descr, cls, poa, 12, td)

        dx(*m["dx_p"], "P", "Y")  # primary diagnosis, present on admission
        # module secondary diagnoses: probability x1.3 with ICU; class S (validated) 90%, H (not validated) 10%
        for code, descr, pr, poa in m["dx_s"]:
            if r.random() < pr * (1.3 if icu else 1.0):
                dx(code, descr, "S" if r.random() < 0.9 else "H", poa)
        # comorbidities: up to 5 chronic conditions in a shuffled (seeded) order, each coded with probability 0.55
        comorb = sorted(p.chronic)
        r.shuffle(comorb)
        for key in comorb[:5]:
            if r.random() < 0.55:
                dx(C.CHRONIC[key][2], C.CHRONIC[key][3], "S", "Y")
        # delirium: 12% of the patients over 78 with a sampled stay over 5 days (complication, poa N)
        if age > 78 and los > 5 and r.random() < 0.12:
            dx("F05", "Delirium debido a afección fisiológica conocida", "S", "N")
        # shock: 30% of the ICU deaths
        if died and icu and r.random() < 0.3:
            dx("R57.9", "Shock no especificado", "S", "N")
        if m["drg"]:
            base, w, mdc = m["drg"]
            # SOI / ROM levels 1-4 built from booleans: severity > 0.55, ICU, age > 85 or death / age > 75, ICU, death
            soi = min(4, 1 + (sev0 > 0.55) + icu + (age > 85 or died))
            rom = min(4, 1 + (age > 75) + icu + died)
            # cost weight: module base weight x (severity, ICU and +1.5% per day of stay) x U(0.93, 1.07)
            weight = round(w * (1 + 0.35 * (sev0 - 0.5) + 0.4 * icu + 0.015 * los) * r.uniform(0.93, 1.07), 4)
            self.add("diagnostic_related_groups", patient_ref=p.pid, episode_ref=ep, weight=weight, drg_ref=base, severity_ref=str(soi),
                     severity_descr=DRG_NAMES[soi], mortality_risk_ref=str(rom), mortality_risk_descr=DRG_NAMES[rom], mdc_ref=mdc,
                     load_date=self.load(h_end))
        tags = []
        if m.get("tag"):
            tags.append(m["tag"])
        if died and age > 75 and r.random() < 0.3:
            tags.append("PAL")  # palliative: 30% of the in-hospital deaths over 75
        if icu and groups[0]["type"] == "ICU" and r.random() < 0.4:
            tags.append("UGO")  # high-complexity ED case: 40% of the stays that start directly in ICU
        # heart failure already carries the module tag CRON, so this adds nothing after the dedup below
        if name == "heart_failure" and len(p.chronic) >= 3:
            tags.append("CRON")
        for tg in dict.fromkeys(tags):  # ordered dedup
            ref, grp, sub, descr = TAGS[tg]
            # 60% still active (inactive_atr 0, no end_date); the rest closed at discharge (inactive_atr 1)
            active = r.random() < 0.6
            self.add("tags", patient_ref=p.pid, episode_ref=ep, tag_ref=ref, tag_group=grp, tag_subgroup=sub, tag_descr=descr,
                     inactive_atr=0 if active else 1, start_date=h_start, end_date=None if active else h_end, load_date=self.load(h_end))
        acute = ACUTE_SNOMED.get(name)
        if acute:
            # acute problem in the problem list: from admission day (midnight) to midnight 20-60 days after discharge,
            # end_motive "03". Written also when the patient died in hospital, so the problem then "ends" after the
            # death; load_date (near discharge) precedes that end_date. (.replace keeps the microseconds; the
            # writers drop them.)
            self.add("health_issues", patient_ref=p.pid, episode_ref=ep, snomed_ref=acute[0], snomed_descr=acute[1],
                     ou_med_ref=C.SPECIALTIES[spec][0], start_date=h_start.replace(hour=0, minute=0, second=0),
                     end_date=(h_end + D(r.randint(20, 60))).replace(hour=0, minute=0, second=0), end_motive="03", load_date=self.load(h_end))

    # ------------------------------------------------------------- after discharge
    def after_stay(self, p, name, m, ep, h_start, h_end, spec, skey, age, setting):
        """Consequences of a stay the patient survived: new chronic condition, later death, outpatient follow-up.

        p: Patient. name: module key. m: module dict (mort, dx_p). ep: episode_ref of the stay. h_start / h_end: stay
        limits. spec: responsible specialty. skey: surgery key or None. age: years. setting: not used.

        Side effects: ``add_chronic`` (health_issues row + p.chronic) for the modules in sim.NEW_CHRONIC, dated at
        admission; possibly ``p.death`` 3-30 days after discharge; a follow-up AM event pushed on the patient's heap
        (``schedule_followup``) 14-60 days after discharge, which SimBase.run later turns into an AM episode.
        """
        r = self.r
        key = NEW_CHRONIC.get(name)  # e.g. ami -> CAD, stroke -> CVA (modules' own `new_chronic` key is not read)
        if key:
            self.add_chronic(p, key, ep, h_start)
        # post-discharge death for patients over 75 with probability 0.6 * module mortality, 3-30 days after
        # discharge, inside the window and only if earlier than an already sampled death
        if age > 75 and r.random() < m["mort"] * 0.6:
            td = h_end + D(r.uniform(3, 30))
            if td < self.end and (p.death is None or td < p.death):
                p.death = td
        if p.death and p.death < h_end + D(60):
            return  # dies within 60 days of discharge: no follow-up visit
        # follow-up visit in the responsible specialty (85% after surgery, 30% otherwise), only for specialties with
        # an outpatient clinic (catalogs.OUTPATIENT_LOC), reason = the primary diagnosis of the stay
        if r.random() < (0.85 if skey else 0.3) and spec in C.OUTPATIENT_LOC:
            self.schedule_followup(h_end + D(r.randint(14, 60)), spec, m["dx_p"])

    # ------------------------------------------------------------- newborn
    def newborn(self, mother, name, h_start, h_end, or_start, died):
        """Create the newborn of a delivery as a new patient with a HOSP_RN episode (README "partos").

        mother: Patient (only her stay times are used). name: module key (not used). h_start / h_end: the mother's
        stay limits. or_start: caesarean incision time, or None for a vaginal delivery. died: whether the mother died
        (not used: the newborn is created and discharged home either way).

        The baby is born 10-35 min after the incision (caesarean) or 3-9 h after the mother's admission (vaginal,
        drawn independently of the delivery procedure time in hospital_extras). Rows: demographics (emit_patient),
        episodes (HOSP_RN from birth to the later of the mother's discharge and birth + 36 h), one WARD care level and
        movement in neonatology (NEO / ELE1), adm_disch (ST ed_walkin, END home: ADM_MOTIVES["birth"] is not used),
        diagnostics Z38.0x (class P), DRG 626 and one birth-weight PES form. The baby is not added to
        ``self.patients``, so it has no later events and never dies; its make_patient death is overwritten with None.
        """
        r = self.r
        t_birth = or_start + M(r.randint(10, 35)) if or_start else h_start + H(r.uniform(3, 9))
        # sex 1 (male) 51%; make_patient can still turn it into 3 / -1 (its 1.2% unknown-sex draw)
        baby = self.make_patient(birth=t_birth.date(), sex=1 if r.random() < 0.51 else 2)
        baby.death = None
        self.emit_patient(baby)
        end = max(h_end, t_birth + H(36))  # stays at least 36 h, and until the mother leaves
        ep = self.episode_row(baby, "HOSP_RN", t_birth, end)
        g = self.mk_group("WARD", t_birth, end, "NEO")
        self.emit_levels(baby, ep, [g])
        self.adm_disch(baby, ep, "ed_walkin", "home", t_birth, end)
        code = "Z38.01" if or_start else "Z38.00"  # single liveborn, born in hospital: by caesarean / vaginal
        self.diag_row(baby, ep, code, "Recién nacido único, nacido en hospital, por cesárea" if or_start else
                      "Recién nacido único, nacido en hospital, parto vaginal", "P", "Y", 12, end - H(2))
        # healthy-newborn DRG 626, weight 0.22 +-5%, SOI / ROM 1, MDC 15
        self.add("diagnostic_related_groups", patient_ref=baby.pid, episode_ref=ep, weight=round(0.22 * r.uniform(0.95, 1.05), 4),
                 drg_ref=626, severity_ref="1", severity_descr="Minor", mortality_risk_ref="1", mortality_risk_descr="Minor",
                 mdc_ref="15", load_date=self.load(end))
        # birth weight (kg) 1 h after birth: N(3.3, 0.45) clipped to 2.0-4.8, independent of baby.weight from make_patient
        self.dyn(baby, ep, "ELE1", "NEO", t_birth + H(1), "EF", "Exploración física", "ANTROP", "Antropometría", "ANTROP",
                 "Antropometría", "MEDIDES", "Medidas", "PES", "peso", num=round(self.norm(3.3, 0.45, 2.0, 4.8), 2))
