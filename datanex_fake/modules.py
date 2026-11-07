"""Acute clinical modules (Synthea-style disease modules).

Incidence is expressed per 1000 patient-years at age 70 and scaled with exp(k*(age-70)).
Everything here is illustrative: it aims at clinical plausibility, not at reproducing
the case mix of any real hospital.

Where this file sits in the pipeline
------------------------------------
This file is pure data: it holds no logic and writes no rows itself.

* ``sim.SimBase.sample_events`` reads ``MODULES`` to decide *when* a patient has an acute event (incidence,
  age window, season, chronic-condition risk multipliers, sex weights) and ``sim.SimBase.sample_time`` to
  place it in the day (ED arrival hour, or 07:xx on a weekday for elective admissions).
* ``inpatient.InpatientMixin.process_acute`` reads the same dict to decide *what happens* during the event
  (ED or elective entry, admission, length of stay, ICU, death, surgery) and which labs, vitals, drugs,
  cultures, imaging, procedures and codes the row emitters of ``clinical.py`` then write.
* ``sim.py`` adds two more entries at import time, ``birth_vaginal`` and ``birth_cesarean`` (``inc70=0``,
  ``mode="direct"``); the generic sampler skips them (``inc70 <= 0``) and a separate birth sampler in
  ``sample_events`` schedules them for women aged 17-45.
* ``runtime/grow.py`` reads ``MODULES`` to run one module for a fresh patient when the database is grown.
* ``DRG_NAMES``, ``HOME_MEDS``, ``TAGS`` and ``ADM_MOTIVES`` are lookup tables used by ``inpatient.py``
  (``sim.py`` only imports ``MODULES``).

Keys of a module dict
---------------------
Read by ``sim.py`` (event sampling):

* ``inc70``  incidence per 1000 patient-years at age 70; 0 means "never sampled by the generic sampler".
* ``k``      per-year slope of log-incidence: rate = inc70/1000 * exp(k * (min(age, 100) - 70)) per year,
  then multiplied by ``risk``, ``sex_w`` and ``Config.rate_scale``. A negative k favours younger patients.
* ``age``    (lo, hi) inclusive window, in years, for the age at the middle of each simulated year.
* ``season`` None (uniform), ``"winter"`` (Dec-Mar kept with weight 1.7 vs 0.55 by rejection sampling) or
  ``"covid"`` (only inside ``sim.COVID_WINDOW``, dates drawn around ``sim.COVID_WAVES``).
* ``risk``   {chronic key (catalogs.CHRONIC): incidence multiplier}.
* ``sex_w``  optional {sex code: incidence multiplier} (1 = male, 2 = female).
* ``mode``   ``"ed"`` (arrives through the emergency department; admission decided with ``admit``),
  ``"elective"`` (scheduled admission, always admitted, preceded by waiting list and pre-anaesthesia) or
  ``"direct"`` (deliveries: admitted without an ED episode; also creates the newborn). The mode also picks the
  admission's adm_disch start motive (``ADM_MOTIVES``): ed_admit, elective or birth respectively.

Read by ``inpatient.py`` (the stay):

* ``admit``  P(admission | ED visit); only read when mode is ``"ed"``.
* ``hah``    P(hospital-at-home instead of a ward), only for non-surgical admissions.
* ``spec``   catalogs.SPECIALTIES key of the responsible service (ward ou_med/ou_loc, outpatient follow-up).
* ``los``    (mean, sd) in days of the lognormal length of stay; process_acute then applies an age factor
  (1 + 0.012 * (age - 70)) to every mode except ``"direct"`` (deliveries keep the module's length: the factor would
  be 0.40-0.70 for mothers aged 20-45), a 0.5-day floor, x1.4 with a 3-day floor for HAH and x0.75 when the patient
  dies. A surgical stay then lasts at least 8 h (appendectomy) or 32 h (any other operation) after OR entry, and every
  stay is cut at a background death (no earlier than 6 h after admission) and at the end of the simulated window.
* ``icu``    P(ICU stay) (x1.3 over 80 years; never for HAH).
* ``mort``   base P(in-hospital death) at age 70: x exp(0.035 * (age - 70)), x1.7 with ICU or x0.5 without,
  x(1 + 0.1 * number of chronic conditions), capped at 0.6. after_stay also uses ``mort * 0.6`` as the
  probability of a death 3-30 days after discharge for patients over 75.
* ``shock``  P(noradrenaline perfusion) given an ICU stay.
* ``surgery`` optional catalogs.SURGERY key: makes the admission HOSP_IQ, with an OR movement and surgery rows.
* ``surg_p`` optional P(the surgery is actually performed); absent means always. Either way process_acute cancels an
  operation that could not end before the stay does (a background death or the end of the window earlier than OR
  entry + 40 min + twice the nominal duration, clinical.SURGERY_MINUTES): the admission is then a medical HOSP stay,
  without surgery rows, surgical-block procedures or pathology.
* ``dx_p``   (ICD-10 code, description) of the primary (class P) discharge diagnosis; also the reason of the
  elective decision visit, of the pre-anaesthesia visit and of the post-discharge follow-up.
* ``dx_s``   list of (code, description, probability, poa) secondary diagnoses; probability x1.3 with ICU;
  coded as class S (90%) or H (10%); poa is the Present-On-Admission flag (Y comorbidity / N complication).
* ``ed_dx``  (code, description) of the emergency diagnosis (class E); None means "draw from ``ed_dx_pool``".
  Absent in elective modules, which never have an ED episode.
* ``ed_dx_pool`` optional list of (code, description, weight) for the ED diagnosis of ``ed_minor``.
* ``proc``   list of (ICD-10-PCS code, description, place_ref, probability) coded procedures, drawn in list order by
  inpatient.hospital_extras; place_ref follows inpatient.PLACE_DESCR. "1" (surgical block) is coded only when the
  operation took place, at the incision (never for a patient managed without surgery, e.g. the cholecystitis
  ``surg_p`` draw); "6" (obstetric block) at the birth time of the delivery; a code listed in inpatient.PROC_REQUIRES
  (the coronary stent) only when its prerequisite (the catheterisation) was coded earlier in the stay, with
  probability p / p(prerequisite) so that its overall frequency stays p, 10-45 min after it; others 1 h .. min(48 h,
  half the stay) after admission. The first procedure actually coded in the stay is class P, the rest S.
* ``drugs``  catalogs.DRUGS keys prescribed during the stay (each with probability 0.9); of the antibiotics in
  inpatient.EXCLUSIVE_ABX only one is kept. inpatient.hospital_drugs then makes the plan (module drugs, then home
  medication) coherent: of inpatient.EXCLUSIVE_DRUGS only the first planned is given (apixaban or enoxaparin, never
  both); an inpatient.IV_TO_ORAL pair becomes a switch (the IV drug for 2-4 days, then the oral one, never both at
  once); inpatient.AFTER_INSULIN_DRIP insulins wait for the insulin perfusion (glargine from 2 h before it ends, aspart
  once it is off).
* ``perf``   optional catalogs.PERFUSIONS keys started at admission (insulin for DKA).
* ``labs_peak`` {catalogs.LABS key: value reached at severity 1}. clinical.emit_lab_set moves each lab from the
  patient's baseline by (peak - baseline) * U(0.85, 1.15) * severity, so the +-15 % jitter scales the distance to the
  peak and the shift always points from the baseline toward the peak (a pH peak of 7.12 never raises the pH; only the
  measurement noise added afterwards, 30 % of the catalogue sd, can land above the baseline). The keys are also added
  to the lab panels of the stay (ED panel, admission panel, ICU and early ward sets). clinical.SLOW_LABS (HbA1c) take
  the full peak whatever the severity and are measured once per stay (ED or admission panel), not in the repeated sets.
* ``vit_peak``  {catalogs.VITALS key: value at severity 1}; TAD follows 45% of the TAS shift when only TAS is given.
* ``panel``  catalogs.PANELS key of the ED laboratory panel; only read in the ED (unused by elective/direct modules).
* ``images`` list of (catalogs.PROVISIONS key, probability). Keys in inpatient.INPATIENT_IMAGES (endo, echo,
  colono, mri) are done during the stay; the others only in the ED. Elective modules only use ct/colono, done
  before admission in elective_prelude (colono is also eligible again during the stay).
* ``micro``  list of (catalogs.SAMPLES key, P(sample drawn), P(positive), organism keys) for the cultures drawn
  in the ED of admitted patients.
* ``labmicro`` list of (catalogs.MICRO_DETERMINATIONS key, probability) ED determinations (PCR, dipstick), also for
  patients sent home. The COVID-19 PCR is never requested before ``sim.COVID_WINDOW`` starts and, outside the covid
  module (``force_positive``), is positive only inside the window, 12 % of the time (inpatient.ed_episode /
  pcr_positive); after the window it is still requested and always negative.
* ``force_positive`` optional tuple of labmicro keys that are always positive (COVID-19 PCR in ``covid``).
* ``drg``    (drg_ref, base cost weight, mdc_ref) of the diagnostic_related_groups row, or None (no DRG row).
* ``tag``    TAGS key always attached to the admission, or None.
* ``path``   optional (location key for clinical.snomed_loc, location name, morphology name): pathology case
  on the surgical specimen.
* ``path_endo`` optional True: 30% of the inpatient gastroscopies produce a gastric biopsy pathology case.
* ``form_ira`` optional True: a TIPUS_IRA dynamic form ("Ingrés per altra causa amb IRA") at admission.

The chronic condition added after a survived stay is not a module key: it comes from ``sim.NEW_CHRONIC``.
"""

# Module name -> module dict (keys documented in the module docstring). The order of this dict fixes the order in
# which sim.sample_events draws events, and therefore the random stream: reordering entries changes the output.
MODULES = {
    # Community pneumonia (J18.9): winter-weighted ED module; blood (75% drawn, 10% positive) and respiratory cultures,
    # COVID-19 / influenza PCR in the ED (the COVID-19 PCR only from 2020-03-01, the start of sim.COVID_WINDOW, and
    # positive 12% of the time inside the window only).
    "pneumonia": dict(
        inc70=70, k=0.045, age=(16, 110), season="winter", mode="ed", admit=0.62, hah=0.05, spec="MIN",
        los=(6.0, 3.0), icu=0.07, mort=0.07, shock=0.25,
        risk={"COPD": 2.0, "HF": 1.5, "DM2": 1.3, "CANCER": 1.4},
        dx_p=("J18.9", "Neumonía, organismo no especificado"),
        dx_s=[("J96.00", "Insuficiencia respiratoria aguda", 0.25, "Y"), ("A41.9", "Sepsis, organismo no especificado", 0.10, "Y"),
              ("N17.9", "Fallo renal agudo no especificado", 0.10, "N"), ("J90", "Derrame pleural", 0.06, "Y")],
        ed_dx=("J18.9", "Neumonía, organismo no especificado"),
        proc=[("5A09357", "Asistencia ventilatoria respiratoria <24h presión positiva", "5", 0.08)],
        drugs=["ceftriaxona", "azitro", "paracetamol", "enoxaparina", "omeprazol"],
        labs_peak={"crp": 190, "wbc": 16.5, "pct": 1.5, "lact": 2.0, "urea": 55, "crea": 1.3, "po2": 58, "na": 134},
        vit_peak={"TEMP": 38.4, "FC": 105, "PULSIOX": 89, "FR": 27, "TAS": 112},
        panel="full", images=[("cxr", 0.98), ("ct", 0.15)],
        micro=[("blood", 0.75, 0.10, ["spneu", "ecoli", "saur"]), ("resp", 0.5, 0.22, ["spneu", "paer", "saur", "kpneu"])],
        labmicro=[("covid", 0.5), ("flu", 0.35)],
        drg=(139, 0.82, "4"), tag=None),
    # Decompensated heart failure (I50.9): strongly driven by chronic HF; oral and IV furosemide are both in the drug list
    # (and oral furosemide is also home medication of HF): when both are planned, hospital_drugs gives IV furosemide for
    # 2-4 days and then switches to the oral one (inpatient.IV_TO_ORAL; the oral one is dropped if less than 12 h of it
    # would remain), never both at once; always tagged CRON (the module tag, whatever the number of chronic conditions).
    "heart_failure": dict(
        inc70=30, k=0.065, age=(40, 110), season="winter", mode="ed", admit=0.78, hah=0.06, spec="CAR",
        los=(7.5, 3.5), icu=0.04, mort=0.07, shock=0.3,
        risk={"HF": 5.0, "CAD": 2.0, "HTN": 1.5, "AF": 1.8, "CKD": 1.6},
        dx_p=("I50.9", "Insuficiencia cardiaca no especificada"),
        dx_s=[("I48.91", "Fibrilación auricular no especificada", 0.35, "Y"), ("N17.9", "Fallo renal agudo no especificado", 0.18, "N"),
              ("I10", "Hipertensión esencial", 0.5, "Y"), ("J81.0", "Edema pulmonar agudo", 0.3, "Y")],
        ed_dx=("I50.9", "Insuficiencia cardiaca no especificada"),
        proc=[], drugs=["furosemida_iv", "furosemida", "enalapril", "bisoprolol", "enoxaparina"],
        labs_peak={"ntbnp": 6500, "crea": 1.6, "urea": 70, "na": 133, "tnt": 25, "k": 4.9},
        vit_peak={"FC": 98, "PULSIOX": 91, "FR": 24, "TAS": 150},
        panel="full", images=[("cxr", 0.98), ("ecg", 0.98), ("echo", 0.6)],
        micro=[], labmicro=[], drg=(194, 0.95, "5"), tag="CRON"),
    # NSTEMI (I21.4): 97% admitted, 28% ICU; catheterisation (0.9) and stent (0.7 overall): the stent requires the
    # catheterisation (inpatient.PROC_REQUIRES), so it is drawn with 0.7 / 0.9 only after a coded catheterisation and
    # dated 10-45 min after it; troponin peak 900 ng/L.
    "ami": dict(
        inc70=14, k=0.055, age=(30, 105), season=None, mode="ed", admit=0.97, hah=0.0, spec="CAR",
        los=(4.0, 1.8), icu=0.28, mort=0.05, shock=0.12,
        risk={"CAD": 3.0, "DM2": 1.8, "HTN": 1.5, "DLP": 1.5},
        dx_p=("I21.4", "Infarto agudo de miocardio sin elevación del ST (NSTEMI)"),
        dx_s=[("I25.10", "Enfermedad arterial coronaria", 0.6, "Y"), ("I10", "Hipertensión esencial", 0.5, "Y"),
              ("E78.5", "Hiperlipidemia no especificada", 0.4, "Y")],
        ed_dx=("I21.4", "Infarto agudo de miocardio sin elevación del ST (NSTEMI)"),
        proc=[("4A023N6", "Cateterismo cardiaco izquierdo percutáneo", "4", 0.9),
              ("027034Z", "Dilatación arteria coronaria, una arteria, stent farmacoactivo, percutáneo", "4", 0.7)],
        drugs=["aas", "ticagrelor", "atorvastatina", "bisoprolol", "enoxaparina", "omeprazol"],
        labs_peak={"tnt": 900, "crp": 25, "glu": 150, "ntbnp": 900},
        vit_peak={"FC": 92, "TAS": 140}, panel="full", images=[("ecg", 1.0), ("echo", 0.85), ("cxr", 0.8)],
        micro=[], labmicro=[], drg=(190, 1.12, "5"), tag=None),
    # Ischaemic stroke (I63.9): CT always, MRI 60% during the stay; the Glasgow scale is recorded (scales(neuro=True)).
    "stroke": dict(
        inc70=14, k=0.075, age=(30, 110), season=None, mode="ed", admit=0.92, hah=0.0, spec="NEU",
        los=(8.5, 4.5), icu=0.09, mort=0.11, shock=0.05,
        risk={"AF": 3.0, "HTN": 2.0, "DM2": 1.6, "CVA": 3.0},
        dx_p=("I63.9", "Infarto cerebral no especificado"),
        dx_s=[("I48.91", "Fibrilación auricular no especificada", 0.3, "Y"), ("R47.01", "Afasia", 0.25, "Y"),
              ("J69.0", "Neumonitis por aspiración", 0.08, "N"), ("I10", "Hipertensión esencial", 0.6, "Y")],
        ed_dx=("I63.9", "Infarto cerebral no especificado"),
        proc=[], drugs=["aas", "atorvastatina", "enoxaparina", "omeprazol", "paracetamol"],
        labs_peak={"glu": 160, "crp": 15}, vit_peak={"TAS": 165, "TAD": 92}, panel="full",
        images=[("ct", 1.0), ("mri", 0.6), ("ecg", 0.95), ("echo", 0.5)],
        micro=[], labmicro=[], drg=(45, 1.05, "1"), tag=None),
    # COPD exacerbation (J44.1): almost only in COPD patients (risk x8); blood-gas peaks (pH 7.32, pCO2 58); IV and oral
    # steroids are both in the drug list: when both are planned, IV methylprednisolone runs 2-4 days and then switches to
    # oral prednisone (inpatient.IV_TO_ORAL; prednisone is dropped if less than 12 h of it would remain).
    "copd_exac": dict(
        inc70=26, k=0.055, age=(40, 110), season="winter", mode="ed", admit=0.55, hah=0.12, spec="NML",
        los=(5.5, 2.5), icu=0.05, mort=0.04, shock=0.05,
        risk={"COPD": 8.0}, dx_p=("J44.1", "EPOC con exacerbación aguda"),
        dx_s=[("J96.01", "Insuficiencia respiratoria aguda con hipoxia", 0.3, "Y"), ("J96.02", "Insuficiencia respiratoria aguda con hipercapnia", 0.15, "Y")],
        ed_dx=("J44.1", "EPOC con exacerbación aguda"), proc=[],
        drugs=["metilpred", "prednisona", "salbutamol", "ipratropio", "amoxclav", "enoxaparina"],
        labs_peak={"crp": 60, "wbc": 12.5, "pco2": 58, "ph": 7.32, "po2": 56, "hco3": 31},
        vit_peak={"PULSIOX": 88, "FR": 26, "FC": 102}, panel="full", images=[("cxr", 0.95)],
        micro=[("resp", 0.3, 0.3, ["paer", "spneu", "saur"])], labmicro=[("flu", 0.3), ("covid", 0.3)],
        drg=(140, 0.72, "4"), tag=None),
    # Urinary sepsis (A41.9 + N39.0): blood and urine cultures always drawn (45% / 80% positive), urine dipstick always;
    # three empiric antibiotics of which hospital_drugs keeps one (EXCLUSIVE_ABX); a follow-up blood culture on day 2.
    "urosepsis": dict(
        inc70=28, k=0.06, age=(16, 110), season=None, mode="ed", admit=0.7, hah=0.08, spec="MIN",
        los=(7.0, 3.5), icu=0.12, mort=0.10, shock=0.4,
        risk={"DM2": 1.8, "CKD": 1.6, "CANCER": 1.3}, sex_w={2: 1.6},
        dx_p=("A41.9", "Sepsis, organismo no especificado"),
        dx_s=[("N39.0", "Infección del tracto urinario, sitio no especificado", 0.9, "Y"), ("N17.9", "Fallo renal agudo no especificado", 0.3, "N"),
              ("R65.21", "Sepsis grave con shock séptico", 0.15, "N")],
        ed_dx=("N39.0", "Infección del tracto urinario, sitio no especificado"), proc=[],
        drugs=["ceftriaxona", "pip_taz", "meropenem", "paracetamol", "enoxaparina"],
        labs_peak={"crp": 230, "wbc": 18.5, "pct": 12, "lact": 3.4, "crea": 1.9, "urea": 80, "plt": 110, "bili": 1.8},
        vit_peak={"TEMP": 38.9, "FC": 112, "TAS": 98, "FR": 24}, panel="full", images=[("us_abd", 0.5), ("ct", 0.25), ("cxr", 0.6)],
        micro=[("blood", 1.0, 0.45, ["ecoli", "kpneu", "pmirab", "efae"]), ("urine", 1.0, 0.8, ["ecoli", "kpneu", "pmirab", "efae", "paer"])],
        labmicro=[("urine_ery", 1.0), ("urine_nit", 1.0), ("urine_leu", 1.0)],
        drg=(720, 1.65, "18"), tag=None),
    # Acute appendicitis: incidence falls with age (k < 0); always operated (HOSP_IQ); ED diagnosis is the symptom (R10.31);
    # the appendix goes to pathology.
    "appendicitis": dict(
        inc70=2.5, k=-0.035, age=(5, 90), season=None, mode="ed", admit=1.0, hah=0.0, spec="CGD",
        los=(2.6, 1.4), icu=0.01, mort=0.002, shock=0.0, surgery="appendectomy",
        risk={}, dx_p=("K35.80", "Apendicitis aguda no especificada"),
        dx_s=[("K65.0", "Peritonitis generalizada aguda", 0.1, "Y")], ed_dx=("R10.31", "Dolor en fosa ilíaca derecha"),
        proc=[("0DTJ4ZZ", "Resección del apéndice, abordaje endoscópico percutáneo", "1", 1.0)],
        drugs=["cefazolina", "metamizol", "paracetamol", "ondansetron", "enoxaparina"],
        labs_peak={"crp": 85, "wbc": 15.2}, vit_peak={"TEMP": 37.9, "FC": 95}, panel="basic",
        images=[("us_abd", 0.7), ("ct", 0.4)], micro=[], labmicro=[], drg=(225, 0.9, "6"), tag=None,
        path=("appendix", "Apéndice", "Apendicitis aguda")),
    # Acute cholecystitis: operated with probability surg_p = 0.8. The cholecystectomy procedure in `proc` (probability 1.0,
    # place "1") is coded only for the operated patients, at the incision; the non-operated 20% have a medical HOSP
    # episode with no cholecystectomy code, no surgery rows and no pathology.
    "cholecystitis": dict(
        inc70=8, k=-0.01, age=(18, 100), season=None, mode="ed", admit=0.85, hah=0.0, spec="CGD",
        los=(3.4, 2.0), icu=0.02, mort=0.01, shock=0.0, surgery="cholecystectomy", surg_p=0.8,
        risk={"OBES": 1.5, "DM2": 1.3}, sex_w={2: 1.4},
        dx_p=("K80.00", "Cálculo de vesícula biliar con colecistitis aguda sin obstrucción"),
        dx_s=[("K81.0", "Colecistitis aguda", 0.4, "Y")], ed_dx=("R10.11", "Dolor en hipocondrio derecho"),
        proc=[("0FT44ZZ", "Resección de vesícula biliar, abordaje endoscópico percutáneo", "1", 1.0)],
        drugs=["pip_taz", "metamizol", "paracetamol", "ondansetron", "enoxaparina"],
        labs_peak={"crp": 110, "wbc": 14.0, "bili": 2.2, "alt": 95, "ast": 80}, vit_peak={"TEMP": 38.1, "FC": 92},
        panel="full", images=[("us_abd", 0.95), ("ct", 0.2)], micro=[], labmicro=[],
        drg=(263, 1.0, "6"), tag=None, path=("gallbladder", "Vesícula biliar", "Colecistitis crónica litiásica")),
    # Hip fracture in older adults (k = 0.115, women x2): always operated (hip_fixation); post-haemorrhagic anaemia (hb 9.4).
    "hip_fracture": dict(
        inc70=7, k=0.115, age=(55, 110), season=None, mode="ed", admit=1.0, hah=0.0, spec="TRA",
        los=(9.0, 4.0), icu=0.04, mort=0.07, shock=0.05, surgery="hip_fixation",
        risk={"DEPR": 1.5, "CVA": 1.6}, sex_w={2: 2.0},
        dx_p=("S72.001A", "Fractura de cuello de fémur, no especificada, cerrada"),
        dx_s=[("N39.0", "Infección del tracto urinario, sitio no especificado", 0.07, "N"), ("D62", "Anemia aguda posthemorrágica", 0.4, "N")],
        ed_dx=("S72.001A", "Fractura de cuello de fémur, no especificada, cerrada"),
        proc=[("0QS604Z", "Reposición de fémur proximal derecho con fijación interna, abordaje abierto", "1", 1.0)],
        drugs=["cefazolina", "paracetamol", "tramadol", "enoxaparina", "omeprazol"],
        labs_peak={"hb": 9.4, "crp": 70}, vit_peak={"FC": 90}, panel="full", images=[("cxr", 0.9), ("ecg", 0.9)],
        micro=[], labmicro=[], drg=(308, 1.45, "8"), tag=None),
    # Upper GI bleeding (K92.2): inpatient gastroscopy 90% (a provision), endoscopic haemostasis / transfusion coded as
    # procedures; 30% of the gastroscopies produce a gastric biopsy (path_endo).
    "ugi_bleed": dict(
        inc70=12, k=0.05, age=(25, 105), season=None, mode="ed", admit=0.85, hah=0.0, spec="DIG",
        los=(4.5, 2.5), icu=0.07, mort=0.04, shock=0.1,
        risk={"CKD": 1.4, "CAD": 1.3}, sex_w={1: 1.4},
        dx_p=("K92.2", "Hemorragia gastrointestinal no especificada"),
        dx_s=[("K25.4", "Úlcera gástrica crónica con hemorragia", 0.35, "Y"), ("D62", "Anemia aguda posthemorrágica", 0.7, "Y")],
        ed_dx=("K92.2", "Hemorragia gastrointestinal no especificada"),
        proc=[("0W3P8ZZ", "Control de hemorragia en tracto gastrointestinal, endoscópico", "2", 0.5),
              ("30233N1", "Transfusión de hematíes no autólogos, vena periférica", "5", 0.45)],
        drugs=["omeprazol", "paracetamol"], labs_peak={"hb": 7.4, "urea": 90, "plt": 190},
        vit_peak={"FC": 108, "TAS": 104}, panel="full", images=[("endo", 0.9)],
        micro=[], labmicro=[], drg=(254, 0.88, "6"), tag=None, path_endo=True),
    # Diabetic ketoacidosis (E10.10): ICU lab panel in the ED, insulin perfusion 0.5-2 h after admission. emit_lab_set
    # jitters the distance to the pH peak (7.12), so the pH only falls from the baseline; HbA1c is a clinical.SLOW_LABS
    # key: full peak whatever the severity, measured once (the ED panel) and not repeated in the ICU / ward sets.
    # Subcutaneous insulin follows the drip (inpatient.AFTER_INSULIN_DRIP): glargine from 2 h before it ends, aspart after.
    "dka": dict(
        inc70=2.2, k=-0.03, age=(14, 85), season=None, mode="ed", admit=1.0, hah=0.0, spec="END",
        los=(4.0, 1.6), icu=0.2, mort=0.01, shock=0.02, risk={},
        dx_p=("E10.10", "Diabetes tipo 1 con cetoacidosis sin coma"),
        dx_s=[("N17.9", "Fallo renal agudo no especificado", 0.15, "Y"), ("E87.2", "Acidosis", 0.9, "Y")],
        ed_dx=("E10.10", "Diabetes tipo 1 con cetoacidosis sin coma"), proc=[],
        drugs=["insulina_gl", "insulina_rap", "paracetamol", "enoxaparina"], perf=["insulina_perf"],
        labs_peak={"glu": 520, "ph": 7.12, "hco3": 9, "k": 5.6, "crea": 1.5, "na": 131, "hba1c": 107.6},
        vit_peak={"FR": 26, "FC": 112}, panel="icu", images=[("ecg", 0.9)], micro=[], labmicro=[],
        drg=(420, 0.9, "10"), tag=None),
    # Acute kidney injury (N17.9): strongly driven by CKD (x5); records the TIPUS_IRA alert form (form_ira).
    "aki": dict(
        inc70=10, k=0.06, age=(18, 110), season=None, mode="ed", admit=0.7, hah=0.0, spec="NEF",
        los=(6.5, 3.5), icu=0.05, mort=0.08, shock=0.1, risk={"CKD": 5.0, "DM2": 1.6, "HF": 1.6},
        dx_p=("N17.9", "Fallo renal agudo no especificado"),
        dx_s=[("N18.4", "Enfermedad renal crónica estadio 4", 0.3, "Y"), ("E87.5", "Hiperpotasemia", 0.35, "Y")],
        ed_dx=("N17.9", "Fallo renal agudo no especificado"), proc=[],
        drugs=["furosemida_iv", "paracetamol", "enoxaparina", "omeprazol"],
        labs_peak={"crea": 4.1, "urea": 170, "k": 5.9, "hco3": 17, "hb": 10.0}, vit_peak={"TAS": 150},
        panel="full", images=[("us_abd", 0.8)], micro=[], labmicro=[("urine_ery", 0.5)],
        drg=(460, 0.85, "11"), tag=None, form_ira=True),
    # Elective colectomy for colon cancer: waiting list + pre-anaesthesia (elective_prelude), always operated, tagged QX,
    # adenocarcinoma pathology. `panel` is unused (no ED); ct/colono are done before admission (colono may repeat inpatient).
    "colorectal_ca": dict(
        inc70=6, k=0.04, age=(40, 100), season=None, mode="elective", admit=1.0, hah=0.0, spec="CGD",
        los=(8.0, 3.5), icu=0.07, mort=0.015, shock=0.05, surgery="colectomy", risk={"CANCER": 3.0},
        dx_p=("C18.9", "Neoplasia maligna de colon, no especificada"),
        dx_s=[("D62", "Anemia aguda posthemorrágica", 0.2, "N"), ("K56.7", "Íleo no especificado", 0.1, "N")],
        proc=[("0DTE4ZZ", "Resección de colon, abordaje endoscópico percutáneo", "1", 1.0)],
        drugs=["cefazolina", "metamizol", "paracetamol", "ondansetron", "enoxaparina", "omeprazol"],
        labs_peak={"hb": 10.5, "crp": 120, "wbc": 12.0}, vit_peak={"TEMP": 37.5, "FC": 88}, panel="full",
        images=[("ct", 0.6), ("colono", 0.5)], micro=[], labmicro=[], drg=(221, 1.9, "6"), tag="QX",
        path=("colon", "Colon", "Adenocarcinoma")),
    # Elective total knee arthroplasty: k = 0 (same incidence at every age in 50-88). Its `images` (cxr, ecg) and `panel`
    # are not read: elective_prelude only uses ct/colono from `images` and always does its own ECG (and CXR over 60).
    "knee_arthroplasty": dict(
        inc70=14, k=0.0, age=(50, 88), season=None, mode="elective", admit=1.0, hah=0.0, spec="TRA",
        los=(4.0, 1.4), icu=0.005, mort=0.001, shock=0.0, surgery="tka", sex_w={2: 1.5}, risk={"OBES": 1.6},
        dx_p=("M17.11", "Artrosis primaria de rodilla derecha"),
        dx_s=[("D62", "Anemia aguda posthemorrágica", 0.25, "N"), ("E66.9", "Obesidad no especificada", 0.25, "Y")],
        proc=[("0SRC0J9", "Sustitución de rodilla derecha con prótesis sintética cementada, abordaje abierto", "1", 1.0)],
        drugs=["cefazolina", "paracetamol", "tramadol", "enoxaparina", "omeprazol"],
        labs_peak={"hb": 10.8, "crp": 70}, vit_peak={"FC": 84}, panel="basic", images=[("cxr", 0.3), ("ecg", 0.6)],
        micro=[], labmicro=[], drg=(302, 1.15, "8"), tag=None),
    # COVID-19 (U07.1): only inside sim.COVID_WINDOW (season "covid", waves in sim.COVID_WAVES); the ED COVID-19 PCR is
    # always drawn and always positive (force_positive); tagged COVID.
    "covid": dict(
        inc70=90, k=0.05, age=(0, 110), season="covid", mode="ed", admit=0.3, hah=0.05, spec="MIN",
        los=(8.0, 5.0), icu=0.1, mort=0.09, shock=0.15, risk={"OBES": 1.6, "DM2": 1.4, "HTN": 1.3},
        dx_p=("U07.1", "COVID-19"), dx_s=[("J12.82", "Neumonía por coronavirus asociado a COVID-19", 0.8, "Y"),
                                           ("J96.01", "Insuficiencia respiratoria aguda con hipoxia", 0.3, "Y")],
        ed_dx=("U07.1", "COVID-19"), proc=[("5A09357", "Asistencia ventilatoria respiratoria <24h presión positiva", "5", 0.1)],
        drugs=["dexametasona", "enoxaparina", "paracetamol", "omeprazol"],
        labs_peak={"crp": 120, "ddim": 1800, "wbc": 8.0, "po2": 55, "crea": 1.0}, vit_peak={"PULSIOX": 90, "FR": 25, "TEMP": 38.0},
        panel="full", images=[("cxr", 0.95), ("ct", 0.2)], micro=[], labmicro=[("covid", 1.0)],
        drg=(137, 0.9, "4"), tag="COVID", force_positive=("covid",)),
    # Atrial fibrillation (I48.91): mostly ED discharges (admit 0.3); apixaban and prophylactic enoxaparin are both in the
    # drug list, but they are inpatient.EXCLUSIVE_DRUGS: only the first planned is given, i.e. apixaban when its 0.9 draw
    # succeeds, otherwise enoxaparin if drawn (a home apixaban planned after it is then held); never both in one stay.
    "af": dict(
        inc70=16, k=0.06, age=(35, 105), season=None, mode="ed", admit=0.3, hah=0.0, spec="CAR",
        los=(3.0, 1.5), icu=0.01, mort=0.01, shock=0.0, risk={"AF": 5.0, "HTN": 1.4, "HF": 1.5},
        dx_p=("I48.91", "Fibrilación auricular no especificada"), dx_s=[("I10", "Hipertensión esencial", 0.5, "Y")],
        ed_dx=("I48.91", "Fibrilación auricular no especificada"), proc=[],
        drugs=["bisoprolol", "apixaban", "enoxaparina"], labs_peak={"ntbnp": 900}, vit_peak={"FC": 135},
        panel="basic", images=[("ecg", 1.0), ("echo", 0.4)], micro=[], labmicro=[],
        drg=(201, 0.62, "5"), tag=None),
    # Minor ED visit, never admitted (admit 0.0): the most frequent module; the ED diagnosis is drawn from ed_dx_pool with
    # the listed weights. dx_p, los, drugs, drg... are present only to satisfy the mandatory keys and are never used.
    "ed_minor": dict(
        inc70=150, k=-0.012, age=(0, 110), season=None, mode="ed", admit=0.0, hah=0.0, spec="URG",
        los=(0.2, 0.1), icu=0.0, mort=0.0, shock=0.0, risk={},
        dx_p=("J06.9", "Infección aguda de vías respiratorias altas"), dx_s=[],
        ed_dx_pool=[("J06.9", "Infección aguda de vías respiratorias altas", 3), ("R10.4", "Otro dolor abdominal y el no especificado", 3),
                    ("M54.5", "Lumbalgia", 2), ("S93.4", "Esguince de tobillo", 2), ("R51", "Cefalea", 1.5),
                    ("N39.0", "Infección del tracto urinario, sitio no especificado", 1.5), ("R07.9", "Dolor torácico no especificado", 2)],
        ed_dx=None, proc=[], drugs=[], labs_peak={}, vit_peak={}, panel="basic", images=[("cxr", 0.2), ("ecg", 0.2)],
        micro=[], labmicro=[], drg=None, tag=None),
}

# SOI / ROM level (1-4) -> label; hospital_coding writes it to severity_descr / mortality_risk_descr (the levels themselves
# go to severity_ref / mortality_risk_ref as strings).
DRG_NAMES = {1: "Minor", 2: "Moderate", 3: "Major", 4: "Extreme"}

# chronic condition -> home medication keys (catalogs.DRUGS). hospital_drugs continues each one during the admission with
# probability 0.75 (1-6 h after admission until discharge) unless the same key is already planned (dedup by key; the
# conditions are visited in sorted order). The plan is then made coherent across keys: inpatient.EXCLUSIVE_DRUGS keeps
# only the first planned of apixaban / enoxaparin (module drugs come first, so a module's enoxaparin holds home
# apixaban), and inpatient.IV_TO_ORAL turns home oral furosemide planned with a module's IV furosemide into an IV -> oral
# switch.
HOME_MEDS = {"HTN": ["enalapril"], "DM2": ["metformina"], "DLP": ["atorvastatina"], "AF": ["apixaban"],
             "HF": ["furosemida", "bisoprolol"], "CAD": ["aas", "atorvastatina"], "COPD": ["salbutamol"],
             "HYPOT": ["levotiroxina"], "DEPR": ["citalopram"], "CVA": ["aas"]}

# key -> (tag_ref, tag_group, tag_subgroup, tag_descr) of the `tags` table. hospital_coding attaches, at most once each:
# the module's `tag` (CRON heart failure, QX colorectal cancer, COVID covid), PAL (in-hospital death over 75, 30%) and
# UGO (stay that starts in ICU, 40%). There is no other CRON rule: heart failure gets CRON from its module tag alone.
# tag_ref 2 is not used (it belonged to an oncology-committee tag that no code path attached).
TAGS = {"UGO": (1, "UGO", "Urgencias", "Caso de alta complejidad en urgencias"),
        "COVID": (3, "INF", "Infecciosas", "Caso COVID-19 confirmado"),
        "QX": (4, "CIR", "Cirugía", "Cirugía programada oncológica"),
        "PAL": (5, "PAL", "Paliativos", "Paciente paliativo"),
        "CRON": (6, "CRO", "Crónicos", "Paciente crónico complejo")}

# Motives of the `adm_disch` table (InpatientMixin.adm_disch writes one ST row and one END row per EM/HOSP*/HAH episode).
# Start motives (ST): ed_walkin (every EM episode, inpatient.ed_episode), ed_admit (admission after an ED visit),
# elective (scheduled surgery), birth (13 "Nacimiento": the delivery admission, inpatient.process_acute mode "direct",
# and the newborn's HOSP_RN episode, inpatient.newborn).
# End motives (END): admitted (EM episode followed by an admission, including HAH), home, voluntary, transfer_out, exitus.
# Codes 1x are start motives and 2x end motives; 14 and 26 are not used (no code path wrote them).
ADM_MOTIVES = {  # key -> (mot_ref, descr)
    "ed_walkin": (10, "Acceso a urgencias por demanda propia"),
    "ed_admit": (11, "Ingreso desde urgencias"),
    "elective": (12, "Ingreso programado"),
    "birth": (13, "Nacimiento"),
    "home": (21, "Alta a domicilio"),
    "transfer_out": (22, "Traslado a otro centro"),
    "exitus": (23, "Exitus"),
    "voluntary": (24, "Alta voluntaria"),
    "admitted": (25, "Ingreso hospitalario"),
}
