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
2. Stay. Setting (HOSP / HOSP_IQ with surgery / HAH), length of stay, ICU and death are drawn; the episode and the
   surgery rows are written, then the care levels are built around the operation (``build_levels``: WARD, SHORT, ICU,
   HAH; a post-operative ICU stay starts when the patient leaves the OR), the OR movement is cut into them
   (``insert_or``) and written with the episode's adm_disch rows.
3. Clinical content of the stay: labs and vitals (``hospital_monitoring``), prescriptions, administrations and
   perfusions (``hospital_drugs``), forms, scales, ICU screen, inpatient imaging, procedures, pathology, follow-up
   microbiology (``hospital_extras``), discharge coding: diagnostics, DRG, tags (``hospital_coding``).
4. After discharge (survivors): new chronic condition, possible death 3-30 days later, outpatient follow-up
   (``after_stay``); then the acute problem of the problem list (``acute_problem``, closed at the latest on the day of
   death); for deliveries, a newborn patient with its own HOSP_RN episode (``newborn``).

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
- Care levels of an episode are contiguous and cover it; movements lie inside their care level and their episode.
- Work-up, monitoring, drugs, forms, records, procedures and surgery of an episode are dated inside that episode
  (they start before its end; results and load dates may come later), so nothing is recorded after an in-hospital
  death. Exceptions kept on purpose: pre-operative labs drawn 1-4 h before the pre-anaesthesia visit they belong to.
- One class P diagnosis per hospital episode (``hospital_coding`` de-duplicates codes), and the first coded
  procedure of an episode is its class P procedure.
- Administrations lie between the prescription start and end, which never exceed the stay end.
- A death ends the stay: the stay end is the death time and the END motive is "Exitus".

Time helpers (from sim.py): ``D(days)``, ``H(hours)``, ``M(minutes)`` build ``datetime.timedelta`` objects from
floats, so in-memory timestamps carry microseconds (the CSV writer and grow.py drop them).
"""
import math

from . import catalogs as C
from .clinical import SLOW_LABS, SURGERY_MINUTES
from .modules import ADM_MOTIVES, DRG_NAMES, HOME_MEDS, TAGS
from .sim import ACUTE_SNOMED, COVID_WINDOW, D, H, M, NEW_CHRONIC

# procedures.place_ref -> place_descr: the codes the context file lists for procedures.place_ref ("EX", external, unused)
PLACE_DESCR = {"1": "Bloque quirúrgico", "2": "Gabinete diagnóstico y terapéutico", "3": "Cirugía menor",
               "4": "Radiología intervencionista o medicina nuclear", "5": "Sala de no intervención", "6": "Bloque obstétrico"}
# responsible specialty -> surgery_waiting_list.waiting_list code (any other specialty falls back to "Q041")
WAITING_LIST = {"CGD": "Q041", "TRA": "Q051", "OBS": "Q061"}
# provision keys (catalogs.PROVISIONS) done only during the admission: ed_episode skips them, hospital_extras draws them
INPATIENT_IMAGES = {"endo", "echo", "colono", "mri"}
# empiric antibiotics of which a module keeps a single one (hospital_drugs picks it by severity / MDR status)
EXCLUSIVE_ABX = ["ceftriaxona", "pip_taz", "meropenem"]
# catalogs.DRUGS keys never given together in one stay: the first one planned (module drugs first, then home
# medication) is prescribed and the others are held. An anticoagulated patient gets no prophylactic enoxaparin on top,
# and home apixaban is held while a module's enoxaparin covers the stay.
EXCLUSIVE_DRUGS = [("apixaban", "enoxaparina")]
# IV drug -> oral drug of the same class that replaces it. When both are planned in one stay the IV one stops 2-4 days
# after it started and the oral one starts at that moment (IV -> oral switch); without room for at least 12 h of the
# oral drug before its planned end, only the IV drug is given.
IV_TO_ORAL = {"furosemida_iv": "furosemida", "metilpred": "prednisona"}
# subcutaneous insulin -> hours, relative to the end of an insulin perfusion, at which it may start: basal glargine 2 h
# before the drip is stopped (the usual overlap of the transition), rapid aspart only once the drip is off. A dose that
# could not start at least 1 h before its planned end is not prescribed.
AFTER_INSULIN_DRIP = {"insulina_gl": -2.0, "insulina_rap": 0.0}
# procedure code -> code that must have been coded earlier in the same stay (a coronary stent is placed during a left
# heart catheterisation). hospital_extras draws the dependent procedure only when its prerequisite was coded, with
# probability p / p(prerequisite) so that its overall frequency stays the module's p, and dates it 10-45 min after it.
PROC_REQUIRES = {"027034Z": "4A023N6"}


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
        """Build the severity trajectory ``sev_fn(t)`` of one admission (README "What is simulated").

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
            skey = None  # managed without surgery (cholecystitis: 20%): no OR, and no surgical-block procedure is coded
        mode = m["mode"]
        h_start = t0  # start of the admission: t0, or the ED end when there is an ED visit
        admitted = mode != "ed" or r.random() < m["admit"]  # elective / direct are always admitted (no draw for them)
        if mode == "ed":
            ed_end = self.ed_episode(p, name, m, t0, admitted, sev0)
            if not admitted:
                p.busy = ed_end  # discharged from the ED: the event ends here
                return
            h_start = ed_end  # the admission starts exactly when the EM episode ends (two episodes, linked by time)
        elif mode == "elective":
            self.elective_prelude(p, m, skey, t0)

        # ---- stay length, outcome, level of care
        # surgery -> HOSP_IQ; otherwise hospital at home with probability m["hah"] (no draw when there is surgery)
        setting = "HOSP_IQ" if skey else ("HAH" if r.random() < m["hah"] else "HOSP")
        # length of stay in days: module lognormal, +1.2% per year of age above 70 (shorter below 70), at least 12 h.
        # Deliveries keep the module's own length: the age factor (0.40-0.70 for mothers aged 20-45) would halve the
        # obstetric stays the birth modules describe (means 2.4 days vaginal, 4.0 days caesarean)
        age_factor = 1.0 if mode == "direct" else 1 + 0.012 * (age - 70)
        los = max(0.5, self.lognorm(*m["los"]) * age_factor)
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
        or_in = None  # OR entry (surgery_timestamps ENTRADAQ) when there is a surgery
        if skey:
            # OR entry: 2-14 h after an admission from the ED, 2.5-4.5 h after an elective / delivery admission
            gap = H(r.uniform(2, 14)) if mode == "ed" else H(r.uniform(2.5, 4.5))
            or_in = h_start + gap
            # the stay lasts at least 8 h after OR entry for an appendectomy and 32 h for any other surgery
            h_end = max(h_end, or_in + H(8 + 24 * (skey != "appendectomy")))
        if p.death and p.death < h_end:
            # the background death (sim.sample_death) falls inside the stay: the stay ends at that death (at least 6 h
            # after admission) and becomes an in-hospital death
            h_end, died = max(p.death, h_start + H(6)), True
            p.death = h_end
        h_end = min(h_end, self.end)  # never beyond the end of the simulated window
        if skey and or_in + M(40 + 2 * SURGERY_MINUTES[skey]) > h_end:
            # the stay ends (that death, or the end of the window) before the longest possible operation would be over:
            # the patient is not operated, and the admission is a medical one
            skey, or_in, setting = None, None, "HOSP"
        total_days = (h_end - t0).total_seconds() / 86400  # includes the ED time: the trajectory starts at t0

        # ---- episode, surgery and levels of care
        ep = self.episode_row(p, setting, h_start, h_end)  # episode_type_ref = setting (HOSP / HOSP_IQ / HAH)
        or_t_start = or_t_out = surg_ref = None  # incision time (surgery.start_date) and OR movement end
        if skey:
            # surgery rows are written with mov_ref = -1 and patched below once the OR movement index is known
            or_t_start, or_t_out, surg_ref = self.surgery(p, ep, skey, or_in, -1)
        groups = self.build_levels(setting, spec, h_start, h_end, icu, died, mode, or_t_out)
        if skey:
            self.insert_or(groups, or_in, or_t_out)  # OR movement inside the ward group that precedes it
        icu_g = next((g for g in groups if g["type"] == "ICU"), None)  # the ICU group (at most one), or None
        icu = icu_g is not None
        sev_fn = self.sev_factory(t0, total_days, sev0, died)
        # ward units of the responsible specialty (ou_med_ref, ou_loc_ref) used for most rows of the stay; HAH unit for HAH
        wmed, _wd, wloc, _wld = C.SPECIALTIES[spec]
        if setting == "HAH":
            wmed, wloc = C.SPECIALTIES["HAH"][0], C.SPECIALTIES["HAH"][2]
        # ST motive of the admission: from the ED, scheduled, or "birth" (13 "Nacimiento") for deliveries, which are
        # admitted directly to the obstetric ward without an ED episode
        start_key = {"ed": "ed_admit", "elective": "elective", "direct": "birth"}[mode]
        # END motive: exitus for deaths; otherwise voluntary discharge 3%, then transfer 4% of the rest, else home
        end_key = "exitus" if died else ("voluntary" if r.random() < 0.03 else "transfer_out" if r.random() < 0.04 else "home")
        self.adm_disch(p, ep, start_key, end_key, h_start, h_end)
        or_seq = self.emit_levels(p, ep, groups)
        if skey:
            # patch the surgery row just written; mov_ref = 0 (documented NULL-start quirk) is left untouched
            for row in reversed(self.t["surgery"]):
                if row["surgery_ref"] == surg_ref:
                    if row["mov_ref"] == -1:
                        row["mov_ref"] = or_seq
                    break
        # birth time of a delivery: 10-35 min after the caesarean incision, or 3-9 h after a vaginal-delivery admission
        # (and at least 30 min before the end of the stay); shared by the delivery procedure and the newborn
        t_birth = None
        if mode == "direct":
            t_birth = (or_t_start + M(r.randint(10, 35)) if or_t_start
                       else min(h_start + H(r.uniform(3, 9)), h_end - M(30)))

        # ---- clinical content
        self.hospital_monitoring(p, ep, groups, h_start, m, sev_fn, mode, wloc, wmed)
        self.hospital_drugs(p, ep, m, groups, h_start, h_end, sev_fn, sev0, icu_g, wloc, wmed)
        self.hospital_extras(p, ep, name, m, groups, h_start, h_end, or_t_start, sev0, died, wloc, wmed, age, icu_g,
                             setting, skey, t_birth)
        self.hospital_coding(p, name, m, ep, groups, h_start, h_end, died, icu, sev0, age)

        p.busy = h_end  # no new event for this patient before the end of the stay
        if not died:
            self.after_stay(p, name, m, ep, h_start, h_end, spec, skey, age)
        elif p.death is None or p.death > h_end:
            p.death = h_end  # in-hospital death: the exitus date (SimBase.finish) is the end of the stay
        self.acute_problem(p, name, ep, h_start, h_end, spec)  # after after_stay, which may move p.death earlier
        if mode == "direct":
            self.newborn(h_end, t_birth, or_t_start is not None)  # deliveries create the newborn patient

    # ------------------------------------------------------------- levels
    def build_levels(self, setting, spec, h_start, h_end, icu, died, mode, or_out):
        """Return the care-level groups of the stay (see ``emit_levels`` for the dict layout); nothing is written yet.

        setting: "HOSP", "HOSP_IQ" or "HAH". spec: SPECIALTIES key of the ward. h_start / h_end: stay limits
        (datetimes). icu: whether an ICU stay was drawn. died: whether the stay ends in death. mode: module mode
        ("ed", "elective", "direct"). or_out: end of the OR movement (``surgery``'s second value) when the patient is
        operated, else None.

        Shapes produced: HAH -> one HAH group (in the HAH unit); no ICU -> one group, SHORT when the stay is shorter
        than a day, WARD otherwise; ICU -> [WARD before] + ICU + [WARD after]. A ward piece of 20 min or less is
        absorbed by the ICU group, so the groups always cover the stay without gaps. Apart from the care_level_ref
        draws of ``new_cl``, random draws happen only on the ICU path.
        """
        if setting == "HAH":
            return [self.mk_group("HAH", h_start, h_end, "HAH")]
        total = h_end - h_start
        typ = "SHORT" if (total < D(1) and not icu) else "WARD"  # SHORT = short stay (< 24 h) care level
        if not icu:
            return [self.mk_group(typ, h_start, h_end, spec)]
        r = self.r
        if or_out is not None:
            # post-operative ICU: straight from the operating room (the OR movement sits in the ward group before it;
            # process_acute only keeps an operation that ends before h_end)
            icu_s = or_out
        else:
            # ED admissions go straight to ICU half of the time; otherwise 0.3 .. min(3, 0.6 * LOS) days after
            # admission (upper bound at least 0.35 days)
            if mode == "ed" and r.random() < 0.5:
                icu_s = h_start
            else:
                icu_s = h_start + D(r.uniform(0.3, max(0.35, min(3, total.total_seconds() / 86400 * 0.6))))
            # ICU must start at least 3 h before the end of the stay (or at admission if the stay is shorter than 3 h)
            icu_s = min(icu_s, h_end - H(3)) if h_end - H(3) > h_start else h_start
        icu_len = D(min(max(0.7, self.lognorm(3.5, 2.5)), 25))  # ICU length: lognormal mean 3.5 d, clipped to 0.7-25 d
        if died:
            icu_e = h_end  # deaths stay in ICU until death
        else:
            # survivors go back to the ward for 12-48 h before discharge (at most half of the time left after ICU
            # entry, so a short stay shortens the ICU part rather than the ward part)
            tail = min(H(r.uniform(12, 48)), (h_end - icu_s) / 2)
            icu_e = min(icu_s + icu_len, h_end - tail)
        if icu_e <= icu_s + M(30):
            icu_e = min(h_end, icu_s + H(6))  # degenerate ICU (<= 30 min): make it 6 h, within the stay
        if icu_s - h_start <= M(20):
            icu_s = h_start  # no ward piece of 20 min or less before the ICU
        if h_end - icu_e <= M(20):
            icu_e = h_end  # ... nor after it
        groups = []
        if icu_s > h_start:
            groups.append(self.mk_group("WARD", h_start, icu_s, spec))
        groups.append(self.mk_group("ICU", icu_s, icu_e, "UCI"))  # "UCI" key = ANE / ICU units
        if icu_e < h_end:
            groups.append(self.mk_group("WARD", icu_e, h_end, spec))
        return groups

    def insert_or(self, groups, t_in, t_out):
        """Cut the operating-room movement [t_in, t_out] into the care-level groups (mutates ``groups`` in place).

        groups: output of ``build_levels``. t_in: OR entry (surgery_timestamps ENTRADAQ). t_out: OR movement end as
        returned by ``surgery`` (20 min after the end of surgery, i.e. after SORTIDAQ).

        The first non-ICU group that contains the whole interval gets its single movement split into ward -> "CIR"
        -> ward, all in the same care level; a ward piece shorter than 5 min before / 1 min after is dropped, so the
        care level then starts / ends a few minutes without a movement (a post-operative ICU stay starts exactly at
        t_out, so the ward group before it ends with the "CIR" movement). process_acute only keeps an operation that
        ends before the stay does and build_levels starts a post-operative ICU at t_out, so such a group always
        exists; the fallback below (a "CIR" movement on the first 90 min of the first group, whose times would not
        match the surgery rows) only guards against a caller that breaks those rules.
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
        """Write one emergency-department visit (EM episode) and its work-up; return the ED end time.

        p: Patient. name: module key. m: module dict. t0: ED arrival (datetime). admitted: bool, already decided by
        process_acute (it changes the ED length, the END motive, the blood group test and whether cultures are drawn).
        sev0: initial severity in [0.2, 1.0], used as a constant severity during the ED stay.

        Rows: episodes (EM), care_levels + movements (one EM group in URG), adm_disch (ST ed_walkin, END admitted or
        home), encounters (UR), diagnostics (class E), labs, rc (manual vitals), provisions (+ PR encounters for
        imaging), micro / antibiograms (admitted only) and lab_microbiologia. The ED end is also the admission start
        when the patient is admitted.

        Work-up times are drawn as offsets from the arrival (labs 25-90 min, vitals up to ~170 min, imaging 35-200
        min, PCR / dipstick 20-90 min, cultures 5-90 min) and multiplied by k = min(1, (ED minutes - 40) / 200): a
        visit of 4 h or more keeps them as drawn, a shorter one has its work-up compressed so that every test starts
        at least 40 min before the patient leaves (an imaging study, 15-40 min long, also ends inside the visit).
        Results (labs 25 min - 8 h, cultures 1-4 days) may still arrive after the visit.
        """
        r = self.r
        # ED length in hours: lognormal with mean 9 h if admitted, 3.5 h for ed_minor, 4.5 h for other discharges
        # (sd 4 h), clipped to [1, 30] h
        dur = min(30, max(1.0, self.lognorm(9 if admitted else (3.5 if name == "ed_minor" else 4.5), 4)))
        ed_end = t0 + H(dur)
        k = min(1.0, max(0.1, (dur * 60 - 40) / 200))  # work-up compression factor (0.1 for the 1-hour floor)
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
            keys = list(dict.fromkeys(C.PANELS[m["panel"]] + [k_ for k_ in peaks if k_ in C.LABS]))
            if name == "ed_minor":
                keys = C.PANELS["basic"]
            # one extraction 25-90 min after arrival; blood group / Rh (cat) for 70% of the admitted patients
            self.emit_lab_set(p, ep, keys, t0 + M(r.randint(25, 90) * k), peaks, sev0, "URG", groups,
                              cat=admitted and r.random() < 0.7)
        # vitals (manual)
        # 1-3 manual sets about 70 min apart starting 10-30 min after arrival; severity falls 15% per set
        for j in range(r.randint(1, 3)):
            self.vitals_set(p, t0 + M((10 + 70 * j + r.randint(0, 20)) * k), sev0 * (1 - 0.15 * j), m["vit_peak"], False, "URG1", "URG")
        # imaging / ECG
        # each ED-eligible study with its module probability, 35-200 min after arrival (inpatient-only studies skipped)
        for key, pr in m["images"]:
            if key in INPATIENT_IMAGES or r.random() > pr:
                continue
            self.provision(p, ep, key, t0 + M(r.randint(35, 200) * k), "URG", planned=False)
        # cultures only for admitted patients, drawn 5-90 min after arrival (see micro_for_module)
        if admitted and m["micro"]:
            self.micro_for_module(p, ep, m, t0, groups, "URG", False, scale=k)
        # PCR / dipstick determinations with their module probability (also for discharged patients). The SARS-CoV-2
        # PCR is only requested from the start of sim.COVID_WINDOW (no test, and no virus, before 2020-03)
        for key, pr in m["labmicro"]:
            if key == "covid" and t0 < COVID_WINDOW[0]:
                continue
            if r.random() < pr:
                self.lab_micro(p, ep, t0 + M(r.randint(20, 90) * k), key, self.pcr_positive(name, m, key, t0), "URG")
        return ed_end

    def pcr_positive(self, name, m, key, t):
        """Whether an ED microbiology determination is positive (bool).

        name / m: module key and dict. key: catalogs.MICRO_DETERMINATIONS key. t: datetime of the visit.
        Keys in m["force_positive"] are always positive (the covid module, whose patients have COVID-19 by
        definition); otherwise the COVID-19 PCR is positive 12% of the time inside sim.COVID_WINDOW and never outside
        it (no random draw then); influenza PCR 12% in Dec-Mar, 1% otherwise; any other determination (urine
        dipstick) 80% in urosepsis and 5% elsewhere.
        """
        if key in m.get("force_positive", ()):
            return True
        if key == "covid":
            return COVID_WINDOW[0] <= t <= COVID_WINDOW[1] and self.r.random() < 0.12
        if key == "flu":
            return self.r.random() < (0.12 if t.month in (12, 1, 2, 3) else 0.01)
        if name == "urosepsis":
            return self.r.random() < 0.8
        return self.r.random() < 0.05

    # ------------------------------------------------------------- elective pre-admission
    def elective_prelude(self, p, m, skey, t_adm):
        """Pre-admission work-up of an elective surgical admission: decision visit, pre-anaesthesia and waiting list.

        p: Patient. m: module dict. skey: catalogs.SURGERY key (must not be None: the elective modules always
        operate; a None would raise KeyError at C.SURGERY[skey]). t_adm: admission datetime (weekday, 07:xx).

        Steps: waiting-list registration at midnight 30-150 days before admission, with an outpatient decision visit
        that day (SimBase.process_am, non-blocking) when nothing blocking happened after it and the patient is alive;
        a pre-anaesthesia AM episode 6-15 days before admission with its PA encounter, first-visit provision, class A
        diagnosis, pre-op labs, ECG, chest X-ray (over 60, 70%) and anthropometry; the module's staging CT /
        colonoscopy; finally the surgery_waiting_list row. Side effect: ``p.busy`` is raised to the pre-anaesthesia
        visit time.
        """
        r = self.r
        spec = m["spec"]
        med = C.SPECIALTIES[spec][0]  # ou_med_ref of the surgical specialty (orders the CT / colonoscopy)
        reg = (t_adm - D(r.randint(30, 150))).replace(hour=0, minute=0, second=0)  # waiting-list registration (midnight)
        dec = dec_t = None  # episode_ref and time of the decision visit, when one is written
        # the decision visit is only written if no blocking activity ended after `reg` and the patient is alive then
        # (`reg` itself may precede the simulated window; the waiting-list row keeps it anyway)
        if reg > p.busy and not (p.death and reg >= p.death):
            res = self.process_am(p, reg + H(10), spec=spec, reason=m["dx_p"], block=False)
            if res:
                dec, dec_t = res  # single-visit AM episode: its end is the visit itself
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
        # pre-op labs extracted 1-4 h before the visit (so before the AM episode start), at baseline (no peaks, sev 0);
        # never inside the previous blocking activity (at least 1 h after p.busy) nor before the simulated window, and
        # at the visit itself when those bounds leave no earlier slot
        lt = min(pre_t, max(pre_t - H(r.randint(1, 4)), p.busy + H(1), self.start))
        self.emit_lab_set(p, pre_ep, C.PANELS["preop"], lt, {}, 0.0, "ANE", None)
        self.provision(p, pre_ep, "ecg", pre_t, "ANE", exec_unit="CAR")
        if p.age_at(pre_t) > 60 and r.random() < 0.7:
            self.provision(p, pre_ep, "cxr", pre_t, "ANE", exec_unit="RAD")
        self.dynamic_anthro(p, pre_ep, pre_t, "ANE", "ANECE")
        # staging CT / colonoscopy of the module, ordered by the surgical specialty: done at the decision visit (weeks
        # before surgery) when there is one, otherwise at the pre-anaesthesia visit; either way on the episode of that
        # visit and at its time, never before that episode starts. Other image keys of elective modules are not used
        for key, pr in m["images"]:
            if key in ("ct", "colono") and r.random() < pr:
                if dec:
                    self.provision(p, dec, key, dec_t, med)
                else:
                    self.provision(p, pre_ep, key, pre_t, med)
        qcode = C.SURGERY[skey][0]  # local Q code of the planned surgery
        # waiting-list row on the decision visit (or on the pre-anaesthesia episode when there is none); planned for
        # 08:00 or 09:00 of the admission day; proc_ref filled 60% of the time; priority 1/2/3/9 with 10/25/30/35%
        self.add("surgery_waiting_list", patient_ref=p.pid, episode_ref=dec or pre_ep, surgeon_code=self.staff_id("surgeon"),
                 waiting_list=WAITING_LIST.get(spec, "Q041"), planned_date=t_adm.replace(hour=8 + r.randint(0, 1), minute=0, second=0),
                 proc_ref=qcode if r.random() < 0.6 else None, registration_date=reg, requesting_physician=self.staff_id("physician"),
                 priority=self.choice_w([1, 2, 3, 9], [0.1, 0.25, 0.3, 0.35]))
        p.busy = max(p.busy, pre_t)

    # ------------------------------------------------------------- monitoring: labs & vitals
    def hospital_monitoring(self, p, ep, groups, h_start, m, sev_fn, mode, loc, med):
        """Laboratory sets and vital signs of the stay, care level by care level (rows in labs and rc).

        p: Patient. ep: episode_ref. groups: care-level groups (see emit_levels). h_start: stay start. m: module dict
        (labs_peak, vit_peak). sev_fn: severity trajectory (sev_factory). mode: module mode; without an ED visit a
        full admission panel is drawn 1 h after admission. loc / med: ward ou_loc_ref / ou_med_ref (HAH unit for
        HAH), used for ward/HAH labs and manual vitals.

        Schedules (every row lies inside its care level, so nothing is recorded after discharge or death): one weight
        (rc PESO) 30 min after admission; ICU: labs (ICU panel + peaked labs, ordered by ANE) every 8 h from 1 h
        after ICU entry, monitor vitals every hour for the first 48 sets and every 2 h afterwards, the manual ones
        (meas_type 0) with the ICU units (ANE / ICU); HAH: basic panel at 09:xx every other day from the day after the
        HAH start, an admission vitals set 2 h after the start (or the next morning at 10:00-10:40 for a night-time
        start) and then one set a day at 10:00-10:40; WARD / SHORT: a
        morning lab (06:xx) each day with probability 0.9 for the first 7 days and 0.6 afterwards (peaked labs on the
        first 4 days), and manual vitals every 8 h (6 h in SHORT) with +-25 min of jitter. SLOW_LABS (HbA1c) are
        measured once per stay (ED or admission panel), not in these repeated sets.
        """
        r = self.r
        peaks, extras = m["labs_peak"], [k for k in m["labs_peak"] if k in C.LABS]  # extras: peaked labs that exist in LABS
        repeat = [k for k in extras if k not in SLOW_LABS]  # peaked labs that are repeated during the stay
        if mode != "ed":
            # no ED labs to rely on: full panel + peaked labs + blood group 1 h after admission
            keys = list(dict.fromkeys(C.PANELS["full"] + extras))
            self.emit_lab_set(p, ep, keys, h_start + H(1), peaks, sev_fn(h_start), med, groups, cat=True)
        self.rc_weight(p, h_start + M(30), loc, med)
        icu_med, _imd, icu_loc, _ild = C.SPECIALTIES["UCI"]
        for g in groups:
            s, e, typ = g["start"], g["end"], g["type"]
            if typ == "ICU":
                # ICU labs every 8 h from 1 h after ICU entry while inside the ICU (t < e), ordering unit ANE
                t = s + H(1)
                while t < e:
                    keys = C.PANELS["icu"] + [k for k in repeat if k not in C.PANELS["icu"]]
                    self.emit_lab_set(p, ep, keys, t, peaks, sev_fn(t), "ANE", groups)
                    t += H(8)
                # monitor vitals hourly for 48 sets, then every 2 h; the manual sets (meas_type 0) carry the ICU units
                t = s
                n = 0
                while t < e:
                    self.vitals_set(p, t, sev_fn(t), m["vit_peak"], True, icu_loc, icu_med)
                    t += H(1) if n < 48 else H(2)
                    n += 1
            elif typ == "HAH":
                # basic panel every other day at 09:xx (minutes/seconds of the HAH start kept), from the day after the
                # start (which is always later than the start itself) while before the HAH end
                t = (s + D(1)).replace(hour=9)
                while t < e:
                    self.emit_lab_set(p, ep, C.PANELS["basic"], t, peaks, sev_fn(t), med, groups)
                    t += D(2)
                # admission visit 2 h after the HAH start when that is daytime (08:00-20:59), otherwise at 10:00-10:40
                # of the next morning; then the daily home visit at 10:00-10:40 of each later day
                t = s + H(2)
                if not 8 <= t.hour <= 20:
                    t10 = t.replace(hour=10, minute=r.randint(0, 40), second=0, microsecond=0)
                    t = t10 if t10 >= t else t10 + D(1)
                if t < e:
                    self.vitals_set(p, t, sev_fn(t), m["vit_peak"], False, loc, med)
                day = t.replace(hour=0, minute=0, second=0, microsecond=0) + D(1)
                while day + H(10) < e:
                    tv = day + H(10) + M(r.randint(0, 40))
                    if tv < e:
                        self.vitals_set(p, tv, sev_fn(tv), m["vit_peak"], False, loc, med)
                    day += D(1)
            else:
                # WARD / SHORT. First morning lab: next day 06:00-06:40 when the group starts at 05:00 or later, else
                # 06:mm of the same day (minutes of s kept); then daily while at least 1 h before the group end
                day = (s + D(1)).replace(hour=6, minute=r.randint(0, 40), second=0, microsecond=0) if s.hour >= 5 else s.replace(hour=6)
                n = 0  # day index within this group
                while day < e - H(1):
                    if r.random() < (0.9 if n < 7 else 0.6):
                        keys = list(dict.fromkeys(C.PANELS["basic"] + (repeat if n < 4 else [])))
                        self.emit_lab_set(p, ep, keys, day, peaks, sev_fn(day), med, groups)
                    day += D(1)
                    n += 1
                # manual vitals every 6 h (SHORT) / 8 h (WARD) from 1 h after the group start, each jittered by
                # +-25 min; a set whose jittered time falls after the group end (discharge, death or ICU transfer) is
                # not recorded
                step = H(6) if typ == "SHORT" else H(8)
                t = s + H(1)
                while t < e:
                    tv = t + M(r.randint(-25, 25))
                    if tv < e:
                        self.vitals_set(p, tv, sev_fn(t), m["vit_peak"], False, loc, med)
                    t += step

    # ------------------------------------------------------------- drugs & perfusions
    def hospital_drugs(self, p, ep, m, groups, h_start, h_end, sev_fn, sev0, icu_g, loc, med):
        """Prescriptions, administrations and perfusions of the stay (via ``prescribe`` / ``perfuse`` in clinical.py).

        p: Patient (p.chronic for home medication, p.mdr for the antibiotic choice). ep: episode_ref. m: module dict
        (drugs, shock, perf). groups: care-level groups. h_start / h_end: stay limits. sev_fn: severity trajectory
        (perfusion doses). sev0: initial severity (antibiotic choice). icu_g: the ICU group or None. loc / med: ward
        units for the prescriptions.

        Steps: (1) the module perfusions (insulin in DKA) are timed; (2) the module drugs (each with probability 0.9)
        and the home medication of the chronic conditions (0.75 each, unless the same key is already planned) are
        planned with their start and end; (3) the plan is made coherent: of EXCLUSIVE_DRUGS only the first planned
        member stays (no apixaban + enoxaparin), IV_TO_ORAL pairs become an IV -> oral switch (no oral and IV
        furosemide, or IV methylprednisolone and oral prednisone, at the same time) and AFTER_INSULIN_DRIP insulins
        wait for the insulin perfusion to end (no aspart during the drip); (4) everything is prescribed, then the
        noradrenaline of an ICU stay and the module perfusions. Every prescription starts after h_start and ends at
        or before h_end, so administrations never fall outside the stay.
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
        # (1) module perfusions (insulin in DKA): start 0.5-2 h after admission, last 18-31 h, cut at the stay end;
        # skipped if that leaves 2 h or less
        perfs = []
        for pf in m.get("perf", []):
            t_s = h_start + H(r.uniform(0.5, 2))
            t_e = min(h_end, t_s + D(r.uniform(0.75, 1.3)))
            if t_e > t_s + H(2):
                perfs.append((pf, t_s, t_e))
        drip_end = max((te for pf, _ts, te in perfs if pf == "insulina_perf"), default=None)
        # (2) plan: [drug key, start, end] in prescription order
        plan = []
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
            plan.append([key, t_s, min(h_end, t_s + dur)])
        planned = {x[0] for x in plan}  # membership only, never iterated
        # home medication of the chronic conditions (sorted for determinism), each continued with probability 0.75,
        # starting 1-6 h after admission until discharge
        for c in sorted(p.chronic):
            for hm in HOME_MEDS.get(c, []):
                if hm not in planned and r.random() < 0.75:
                    plan.append([hm, h_start + H(r.uniform(1, 6)), h_end])
                    planned.add(hm)
        # (3) coherence of the plan
        for grp in EXCLUSIVE_DRUGS:
            first = next((x[0] for x in plan if x[0] in grp), None)
            plan = [x for x in plan if x[0] not in grp or x[0] == first]
        by_key = {x[0]: x for x in plan}  # the same lists as in `plan`: editing them edits the plan
        for iv, oral in IV_TO_ORAL.items():
            if iv in by_key and oral in by_key:
                a, b = by_key[iv], by_key[oral]
                switch = min(a[2], a[1] + D(r.uniform(2, 4)))  # IV for 2-4 days (or its planned end, if earlier)
                a[2] = switch
                if b[2] - switch < H(12):
                    plan.remove(b)  # no room left for the oral drug: IV only
                else:
                    b[1] = switch
        if drip_end is not None:
            for key, rel in AFTER_INSULIN_DRIP.items():
                x = by_key.get(key)
                if x is None:
                    continue
                x[1] = max(x[1], drip_end + H(rel))
                if x[2] - x[1] < H(1):
                    plan.remove(x)  # the stay ends (almost) with the drip: no subcutaneous dose to give
        # (4) prescriptions, then perfusions
        for key, t_s, t_e in plan:
            self.prescribe(p, ep, key, t_s, t_e, groups, loc, med)
        # noradrenaline with probability m["shock"] for ICU stays: starts 0-8 h after ICU entry, lasts a lognormal
        # 2 +- 1.5 days clipped to 0.3-8 days and to the ICU end; skipped if that leaves 30 min or less
        if icu_g and r.random() < m["shock"]:
            t_s = icu_g["start"] + H(r.uniform(0, 8))
            t_e = min(icu_g["end"], t_s + D(min(8, max(0.3, self.lognorm(2.0, 1.5)))))
            if t_e > t_s + M(30):
                self.perfuse(p, ep, "noradrenalina", t_s, t_e, groups, "ICU", "ANE", sev_fn)
        for pf, t_s, t_e in perfs:
            self.perfuse(p, ep, pf, t_s, t_e, groups, loc, med, sev_fn)

    # ------------------------------------------------------------- everything else inside the stay
    def hospital_extras(self, p, ep, name, m, groups, h_start, h_end, or_start, sev0, died, loc, med, age, icu_g,
                        setting, skey, t_birth):
        """Everything else recorded during the stay: forms, scales, ICU records, imaging, procedures, pathology, micro.

        p: Patient. ep: episode_ref. name: module key. m: module dict. groups: care-level groups. h_start / h_end:
        stay limits. or_start: incision time (surgery.start_date) or None. sev0: initial severity (scales). died:
        in-hospital death. loc / med: ward units. age: years at the event. icu_g: ICU group or None. setting: HOSP /
        HOSP_IQ / HAH. skey: surgery key or None. t_birth: birth time of a delivery (process_acute), else None.

        Rows: dynamic_forms (anthropometry, Glasgow / Barthel / Braden, LET, TIPUS_IRA), micro / antibiograms (ICU
        admission screen, urosepsis follow-up blood culture), special_records (ICU fluid balance, pressure ulcer),
        provisions (inpatient imaging), procedures, pathology_sample / pathology_diagnostic and lab_microbiologia
        (C. difficile). Every row is dated inside the stay (and the ICU rows inside the ICU stay). Side effect:
        ``icu_screen`` may set ``p.mdr``.
        """
        r = self.r
        days = (h_end - h_start).total_seconds() / 86400  # length of the stay in days (float)
        self.dynamic_anthro(p, ep, h_start + H(1), med, loc)
        # scales 2 h after admission; the Glasgow scale is recorded with its ICU weighting when the stay has an ICU
        # group at any point (even one that starts days later), and for strokes
        self.scales(p, ep, h_start + H(2), loc, med, sev0, icu_g is not None, neuro=(name == "stroke"))
        if icu_g:
            i0, i1 = icu_g["start"], icu_g["end"]
            self.icu_screen(p, ep, i0, groups, "ANE", t_end=i1)  # MDR colonisation screen on ICU admission
            # fluid balance per nursing shift for the whole ICU stay, whatever the length of the admission
            self.special_balance(p, ep, i0, i1, "ICU", "ANE")
            # limitation of therapeutic effort (LET) form: 70% of the ICU deaths, 0.1-1 day before the ICU end (= death);
            # 10% of the other patients over 75, 1 day after ICU entry; both kept inside the ICU stay (no earlier than
            # its start, no later than its midpoint for the second case). Intubation answered "Sí" 20% of the time
            if (died and r.random() < 0.7) or (age > 75 and r.random() < 0.1):
                t_let = max(i0, i1 - D(r.uniform(0.1, 1))) if died else min(i0 + D(1), i0 + (i1 - i0) / 2)
                self.let_form(p, ep, t_let, "ICU", "ANE", intubation=r.random() < 0.2)
        if m.get("form_ira"):
            # acute kidney injury alert form 3 h after admission (values as in the context file's example row)
            self.dyn(p, ep, loc, med, h_start + H(3), "AL", "Alertas", "TIPUS_IRA", "Tipus d'IRA", "TIPUS_IRA", "Tipus d'IRA",
                     "P_TIPUS_IR", "preguntes IRA", "TIPUS_1", "causa ingres", text="13-Ingrés per altra causa amb IRA-",
                     descr="Ingrés per altra causa amb IRA")
        # pressure-ulcer record for 12% of medical (HOSP) stays over 4 days in patients over 70, from day 2 on
        if age > 70 and days > 4 and setting == "HOSP" and r.random() < 0.12:
            self.special_wound(p, ep, h_start + D(r.uniform(2, max(2.1, days - 1))), loc, med)
        # inpatient-only studies
        # each inpatient study of the module with its probability, 2 h .. min(36 h, 80% of the stay) after admission
        # (stays are at least 6 h long, so the window always lies inside the stay); proc_t remembers when each one was done
        proc_t = {}
        for key, pr in m["images"]:
            if key in INPATIENT_IMAGES and r.random() < pr:
                tt = h_start + H(r.uniform(2, max(2.0, min(36, days * 24 * 0.8))))
                self.provision(p, ep, key, tt, med, planned=False)
                proc_t[key] = tt
        # procedures
        # each coded procedure with its probability. Surgical-block procedures (place "1") only when the operation
        # took place, at the incision; obstetric block ("6") at the birth; a PROC_REQUIRES procedure only after its
        # prerequisite, 10-45 min later; others 1 h .. min(48 h, half the stay) after admission (at least a 2 h window).
        # The first procedure actually coded in the stay is class P, the rest S
        p_of = {code: pr for code, _d, _pl, pr in m["proc"]}
        done = {}  # code -> time of the procedures coded so far in this stay
        for code, descr, place, pr in m["proc"]:
            if place == "1" and not or_start:
                continue  # not operated (cholecystitis managed medically): no surgical procedure to code
            need = PROC_REQUIRES.get(code)
            if need in p_of:
                if need not in done:
                    continue
                pr = min(1.0, pr / p_of[need])  # conditional probability: overall frequency stays the module's pr
            if r.random() > pr:
                continue
            if place == "1":
                tt = or_start
            elif need in done:
                tt = done[need] + M(r.randint(10, 45))
            elif place == "6" and t_birth:
                tt = t_birth
            else:
                tt = h_start + H(r.uniform(1, max(2, min(48, days * 24 * 0.5))))
            # catalog "10" as a string: the context file says procedures.catalog really holds '09' / '10' / '9';
            # free text for 30% of the surgical-block procedures (the random draw happens for every procedure)
            self.add("procedures", patient_ref=p.pid, episode_ref=ep, ou_loc_ref=loc, ou_med_ref=med, catalog="10", code=code,
                     descr=descr, text=self.r.choice(["Abordaje laparoscópico", "Sin incidencias", "Anestesia general"])
                     if r.random() < 0.3 and place == "1" else None, place_ref=place, place_descr=PLACE_DESCR.get(place),
                     class_="S" if done else "P", start_date=tt, load_date=self.load(tt))
            done[code] = tt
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
        # pneumonia / COVID-19 stays over 2 days: 2% get a C. difficile test (30% positive) between day 2 and discharge
        if name in ("pneumonia", "covid") and days > 2 and r.random() < 0.02:
            self.lab_micro(p, ep, h_start + D(r.uniform(2, days)), "cdiff", r.random() < 0.3, med)

    # ------------------------------------------------------------- coding: dx, DRG, tags
    def hospital_coding(self, p, name, m, ep, groups, h_start, h_end, died, icu, sev0, age):
        """Discharge coding of the stay: diagnostics, DRG and tags.

        p: Patient. name: module key. m: module dict (dx_p, dx_s, drg, tag). ep: episode_ref. groups: care-level groups
        (only groups[0] is read, for the UGO tag). h_start / h_end: stay limits; the length of stay used by the coding
        rules (delirium, DRG weight) is the real one, h_end - h_start, after the surgical minimum, a background death
        or the end of the window. died / icu: outcome flags. sev0: initial severity. age: years.

        Rows: diagnostics (one class P, secondary S/H, comorbidities, catalog 12, all dated near discharge),
        diagnostic_related_groups (when m["drg"]) and tags. The acute problem of the problem list is ``acute_problem``.
        """
        r = self.r
        los = (h_end - h_start).total_seconds() / 86400  # real length of stay in days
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
        # delirium: 12% of the patients over 78 with a stay over 5 days (complication, poa N)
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
            tags.append(m["tag"])  # e.g. CRON for heart failure (whatever the number of chronic conditions)
        if died and age > 75 and r.random() < 0.3:
            tags.append("PAL")  # palliative: 30% of the in-hospital deaths over 75
        if icu and groups[0]["type"] == "ICU" and r.random() < 0.4:
            tags.append("UGO")  # high-complexity ED case: 40% of the stays that start directly in ICU
        for tg in dict.fromkeys(tags):  # ordered dedup
            ref, grp, sub, descr = TAGS[tg]
            # 60% still active (inactive_atr 0, no end_date); the rest closed at discharge (inactive_atr 1)
            active = r.random() < 0.6
            self.add("tags", patient_ref=p.pid, episode_ref=ep, tag_ref=ref, tag_group=grp, tag_subgroup=sub, tag_descr=descr,
                     inactive_atr=0 if active else 1, start_date=h_start, end_date=None if active else h_end, load_date=self.load(h_end))

    def acute_problem(self, p, name, ep, h_start, h_end, spec):
        """Acute problem of the stay in the problem list (health_issues, SNOMED from sim.ACUTE_SNOMED), if the module has one.

        p: Patient (p.death already final for this stay: process_acute calls this after the in-hospital death and
        after_stay). name: module key. ep: episode_ref. h_start / h_end: stay limits. spec: responsible specialty
        (ou_med_ref).

        The problem starts at midnight of the admission day and is closed (end_motive "03") at midnight 20-60 days after
        discharge, or at midnight of the day of death when the patient dies before that (in hospital or after
        discharge). A closure later than the end of the simulated window is not known yet at extraction, so the
        problem is then still open (end_date NULL, end_motive "03" as in the context file's example rows).
        load_date follows the closure (or the discharge for an open problem), so a row is never loaded before its
        end_date. (.replace keeps the microseconds; the writers drop them.) Whatever the module, the patient's earlier
        acute problems are then re-closed at the day of death if a death that came later (in this stay or after it)
        precedes their planned end (``close_acute_problems``).
        """
        acute = ACUTE_SNOMED.get(name)
        if acute:
            midnight = dict(hour=0, minute=0, second=0, microsecond=0)
            end = (h_end + D(self.r.randint(20, 60))).replace(**midnight)
            if p.death and p.death < end:
                end = p.death.replace(**midnight)
            if end > self.end:
                end = None
            self.add("health_issues", patient_ref=p.pid, episode_ref=ep, snomed_ref=acute[0], snomed_descr=acute[1],
                     ou_med_ref=C.SPECIALTIES[spec][0], start_date=h_start.replace(**midnight), end_date=end, end_motive="03",
                     load_date=self.load(end or h_end))
            self._acute_rows().setdefault(p.pid, []).append(self.t["health_issues"][-1])
        self.close_acute_problems(p)

    def _acute_rows(self):
        """patient_ref -> health_issues row dicts written by ``acute_problem`` in this run (created on first use)."""
        rows = getattr(self, "acute_rows", None)
        if rows is None:
            rows = self.acute_rows = {}
        return rows

    def close_acute_problems(self, p):
        """Close every acute problem of ``p`` at midnight of the day of death when the death comes before its end.

        A problem written at the discharge of an earlier stay was closed 20-60 days later, or left open past the end of
        the window, using the death known then; a later in-hospital or post-discharge death can come first. Such a row
        gets end_date = the death day; an open one also gets a load_date after that closure (one ``load`` draw). Deaths
        after the end of the simulated window change nothing (they are not in the data).
        """
        if not p.death or p.death > self.end:
            return
        dm = p.death.replace(hour=0, minute=0, second=0, microsecond=0)
        for row in self._acute_rows().get(p.pid, []):
            if row["end_date"] is None:
                row["end_date"], row["load_date"] = dm, self.load(dm)
            elif row["end_date"] > dm:
                row["end_date"] = dm  # the load_date, after the old closure, is still after the new one

    # ------------------------------------------------------------- after discharge
    def after_stay(self, p, name, m, ep, h_start, h_end, spec, skey, age):
        """Consequences of a stay the patient survived: new chronic condition, later death, outpatient follow-up.

        p: Patient. name: module key. m: module dict (mort, dx_p). ep: episode_ref of the stay. h_start / h_end: stay
        limits. spec: responsible specialty. skey: surgery key or None. age: years.

        Side effects: ``add_chronic`` (health_issues row + p.chronic) for the modules in sim.NEW_CHRONIC, dated at
        admission; possibly ``p.death`` 3-30 days after discharge; a follow-up AM event pushed on the patient's heap
        (``schedule_followup``) 14-60 days after discharge, which SimBase.run later turns into an AM episode.
        """
        r = self.r
        key = NEW_CHRONIC.get(name)  # e.g. ami -> CAD, stroke -> CVA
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
    def newborn(self, h_end, t_birth, cesarean):
        """Create the newborn of a delivery as a new patient with a HOSP_RN episode (README "What is simulated").

        h_end: end of the mother's stay. t_birth: birth time, drawn by process_acute (10-35 min after the caesarean
        incision, or 3-9 h after a vaginal-delivery admission, the time of the delivery procedure). cesarean: whether
        the baby was born by caesarean section (Z38.01 instead of Z38.00).

        Rows: demographics (emit_patient), episodes (HOSP_RN from birth to the later of the mother's discharge and
        birth + 36 h), one WARD care level and movement in neonatology (NEO / ELE1), adm_disch (ST "birth" =
        13 "Nacimiento", END home), diagnostics Z38.0x (class P), DRG 626 and one birth-weight PES form. The baby is
        created and discharged home whatever happened to the mother. It is not added to ``self.patients``, so it has
        no later events and never dies; its make_patient death is overwritten with None.
        """
        r = self.r
        # sex 1 (male) 51%, else 2; make_patient keeps a given sex
        baby = self.make_patient(birth=t_birth.date(), sex=1 if r.random() < 0.51 else 2)
        baby.death = None
        self.emit_patient(baby)
        end = max(h_end, t_birth + H(36))  # stays at least 36 h, and until the mother leaves
        ep = self.episode_row(baby, "HOSP_RN", t_birth, end)
        g = self.mk_group("WARD", t_birth, end, "NEO")
        self.emit_levels(baby, ep, [g])
        self.adm_disch(baby, ep, "birth", "home", t_birth, end)
        code = "Z38.01" if cesarean else "Z38.00"  # single liveborn, born in hospital: by caesarean / vaginal
        self.diag_row(baby, ep, code, "Recién nacido único, nacido en hospital, por cesárea" if cesarean else
                      "Recién nacido único, nacido en hospital, parto vaginal", "P", "Y", 12, end - H(2))
        # healthy-newborn DRG 626, weight 0.22 +-5%, SOI / ROM 1, MDC 15
        self.add("diagnostic_related_groups", patient_ref=baby.pid, episode_ref=ep, weight=round(0.22 * r.uniform(0.95, 1.05), 4),
                 drg_ref=626, severity_ref="1", severity_descr="Minor", mortality_risk_ref="1", mortality_risk_descr="Minor",
                 mdc_ref="15", load_date=self.load(end))
        # birth weight (kg) 1 h after birth: N(3.3, 0.45) clipped to 2.0-4.8, independent of baby.weight from make_patient
        self.dyn(baby, ep, "ELE1", "NEO", t_birth + H(1), "EF", "Exploración física", "ANTROP", "Antropometría", "ANTROP",
                 "Antropometría", "MEDIDES", "Medidas", "PES", "peso", num=round(self.norm(3.3, 0.45, 2.0, 4.8), 2))
