"""Clinical catalogues for the synthetic warehouse.

Laboratory parameters are **not** invented: their SAP reference, description and LOINC code are read from the DataNex
dictionary ``dic_lab_loinc`` (``dicc/``, see ``dictionaries.py``), so the synthetic ``labs`` rows and the ``dic_lab_loinc``
table speak the same vocabulary. SNOMED CT identifiers are SIMULATED (``terminology.py``): SCTID-shaped synthetic codes,
not SNOMED CT concepts. The remaining codes (ICD-10, ICD-10-PCS, ATC, DRG and the local ou_*/MIC*/Q*/prov_ref values) are
a small illustrative set, plausible but NOT validated against the official catalogues, which are not distributed here
(see THIRD_PARTY_NOTICES.md).

Role in the pipeline: pure data, no logic beyond building ``LABS`` / ``CATEGORICAL_LABS`` at import. Read by
``sim.py`` (patients, outpatient visits), ``clinical.py`` and ``inpatient.py`` (row emitters), ``validate.py`` (the lab
lo/hi clips and vital lo/hi as plausibility ranges), ``runtime/grow.py`` (LABS / VITALS as the modelled measure vocabulary)
and ``text/facts.py`` (SPECIALTIES, LABS descriptions for the report prompts).

Invariants:
* The tuples are unpacked by position in those modules, so the field order documented above each catalogue is part of
  the interface.
* Dict insertion order is relied on: ``sim.make_patient`` draws CHRONIC in this order (the conditions boosted by
  ``sim.CHRONIC_BOOST``, CKD and HF, after all the others) and the order of draws is part of the seeded output.
* Importing this module reads ``dicc/dic_lab_loinc/dic_lab_loinc_descr.csv`` (``dictionaries.lab``) and raises
  ``KeyError`` if a laboratory code below is not in it, or ``RuntimeError`` if the dictionaries are missing.
"""
from . import dictionaries as D
from .terminology import sctid

# ---------------------------------------------------------------- organisational units
# key -> (ou_med_ref, ou_med_descr, ward ou_loc_ref, ward ou_loc_descr)
# The key is the generator's specialty code (modules' "spec", CHRONIC's spec, outpatient visits). inpatient.emit_levels
# writes all four values on every movement of that specialty; health_issues and outpatient encounters use ou_med_ref.
# Special keys: "UCI" -> the ICU care level (ou_med ANE, ou_loc ICU), "CIR" -> the operating-theatre movement inserted
# during surgery, "URG" -> the ED, "HAH" -> hospital at home, "NEO" -> the newborn ward. ICU, HAH, ELE1, ANE, CAR and NEU
# with these descriptions are the context file's movements code samples; the other codes are plausible, not validated.
SPECIALTIES = {
    "MIN": ("MIN", "MEDICINA INTERNA", "G031", "SE MEDICINA INTERNA PL.3"),
    "CAR": ("CAR", "CARDIOLOGIA", "G052", "SE CARDIOLOGIA PL.5"),
    "NML": ("NML", "NEUMOLOGIA", "G041", "SE NEUMOLOGIA PL.4"),
    "NEU": ("NEU", "NEUROLOGIA", "G062", "SE NEUROLOGIA PL.6"),
    "DIG": ("DIG", "APARELL DIGESTIU", "G072", "SE DIGESTIU PL.7"),
    "CGD": ("CGD", "CIRURGIA GENERAL I DIGESTIVA", "G093", "SE CIRURGIA GENERAL PL.9"),
    "TRA": ("TRA", "TRAUMATOLOGIA", "G101", "SE TRAUMATOLOGIA PL.10"),
    "NEF": ("NEF", "NEFROLOGIA", "G082", "SE NEFROLOGIA PL.8"),
    "END": ("END", "ENDOCRINOLOGIA", "G084", "SE ENDOCRINOLOGIA PL.8"),
    "ONC": ("ONC", "ONCOLOGIA MEDICA", "G111", "SE ONCOLOGIA PL.11"),
    "OBS": ("OBS", "OBSTETRICIA", "G121", "SE MATERNITAT PL.12"),
    "NEO": ("NEO", "NEONATOLOGIA", "ELE1", "SE NEONAT.MAT.UCI ELE1"),
    "URG": ("URG", "URGENCIAS", "URG1", "URGENCIAS ADULTOS"),
    "UCI": ("ANE", "ANESTESIOLOGIA I REANIMACIO", "ICU", "CUIDADOS INTENSIVOS"),
    "HAH": ("HAH", "HOSPITALIZACION A DOMICILIO", "HAH", "HAH SALA HOSP. DOMICILIARIA"),
    "CIR": ("CIR", "BLOC QUIRURGIC", "BQUIR", "BLOQUE QUIRURGICO"),
}
FACILITY = "Hospital Principal"  # movements.facility, the same value on every row
OPERATING_ROOMS = ["QUI1", "QUI2", "QUI3", "QUI4", "QUI5"]  # surgery.operating_room, drawn uniformly per operation
# specialty -> outpatient clinic ou_loc_ref, used for the encounters and provisions of AM episodes (sim.process_am).
# inpatient.after_stay only schedules a post-discharge follow-up for specialties listed here. "ONCAC" is the ou_loc_ref
# of the context file's oncology day-hospital encounter example.
OUTPATIENT_LOC = {"MIN": "MINCE", "CAR": "CARCE", "NML": "NMLCE", "NEU": "NEUCE", "DIG": "DIGCE",
                  "CGD": "CGDCE", "TRA": "TRACE", "NEF": "NEFCE", "END": "ENDCE", "ONC": "ONCAC",
                  "OBS": "OBSCE"}

# ---------------------------------------------------------------- chronic conditions
# key: (snomed, snomed_descr, icd10, icd_descr, base_age, prevalence at 80y, sex_bias_male, spec)
#   snomed / snomed_descr: health_issues.snomed_ref / snomed_descr of the open problem-list row. The code is a SIMULATED
#             SNOMED CT identifier (terminology.sctid, items 101-113), not a SNOMED CT concept.
#   icd10 / icd_descr: the diagnostics code used when the condition is coded (class A outpatient, S secondary inpatient).
#   base_age: minimum age (years at cfg.start) for the condition to be drawn; also the earliest onset age of its
#             health_issues start date (sim.emit_patient).
#   prevalence at 80y: probability at age 80 before modifiers; sim.make_patient scales it as
#             ((age - base_age) / (80 - base_age))^1.2, capped at 1.4x, and caps the final probability at 0.9.
#   sex_bias_male: > 1 more frequent in men; men get x sqrt(bias), everyone else / sqrt(bias).
#   spec: SPECIALTIES key that follows the condition (health_issues.ou_med_ref, outpatient clinic, coding).
# The order matters (see module docstring). make_patient draws CKD and HF after every other condition, so their boosts
# (sim.CHRONIC_BOOST: CKD x1.6 with DM2 or HTN, HF x1.8 with HTN or CAD) see all of their triggers. OBES is also added
# outside this draw when the adult BMI is >= 30, and a drawn OBES gets a BMI >= 30 (sim.set_body). CANCER's prevalence is
# further multiplied by 0.6 in make_patient. The SNOMED codes are distinct from those of sim.ACUTE_SNOMED (items 201-207): CVA
# ("Ictus previo", ICD-10 Z86.73 personal history) is item 111, while the acute stroke problem uses item 207.
CHRONIC = {
    "HTN": (sctid(101), "Hipertensión arterial", "I10", "Hipertensión esencial", 35, 0.65, 1.0, "MIN"),
    "DM2": (sctid(102), "Diabetes mellitus tipo 2", "E11.9", "Diabetes mellitus tipo 2 sin complicaciones", 40, 0.28, 1.1, "END"),
    "DLP": (sctid(103), "Hiperlipidemia", "E78.5", "Hiperlipidemia no especificada", 35, 0.45, 1.0, "MIN"),
    "AF": (sctid(104), "Fibrilación auricular", "I48.91", "Fibrilación auricular no especificada", 55, 0.14, 1.2, "CAR"),
    "HF": (sctid(105), "Insuficiencia cardiaca", "I50.9", "Insuficiencia cardiaca no especificada", 55, 0.12, 1.0, "CAR"),
    "CAD": (sctid(106), "Cardiopatía isquémica", "I25.10", "Enfermedad arterial coronaria", 50, 0.15, 1.8, "CAR"),
    "COPD": (sctid(107), "EPOC", "J44.9", "EPOC no especificada", 50, 0.18, 1.6, "NML"),
    "CKD": (sctid(108), "Enfermedad renal crónica", "N18.3", "Enfermedad renal crónica estadio 3", 50, 0.18, 1.0, "NEF"),
    "HYPOT": (sctid(109), "Hipotiroidismo", "E03.9", "Hipotiroidismo no especificado", 30, 0.10, 0.4, "END"),
    "DEPR": (sctid(110), "Trastorno depresivo", "F32.9", "Trastorno depresivo mayor", 25, 0.12, 0.5, "MIN"),
    "CVA": (sctid(111), "Ictus previo", "Z86.73", "Antecedente personal de ictus", 55, 0.08, 1.1, "NEU"),
    "OBES": (sctid(112), "Obesidad", "E66.9", "Obesidad no especificada", 30, 0.25, 0.9, "END"),
    "CANCER": (sctid(113), "Neoplasia maligna", "C80.1", "Neoplasia maligna no especificada", 45, 0.14, 1.2, "ONC"),
}

# ---------------------------------------------------------------- laboratory
# key: (lab_sap_ref, reported units, mean, sd, lo_clip, hi_clip, decimals, group)
# `reported units` is what the LIS prints (and what `labs.units` carries); the canonical unit and
# the LOINC code always come from the DataNex dictionary, so they cannot drift from dic_lab_loinc.
#   mean, sd: a healthy adult's baseline, drawn once per patient as N(mean, sd) clipped to [lo_clip, hi_clip]
#             (sim.set_baselines, which then shifts some of them by condition and sex). clinical.emit_lab_set adds
#             N(0, 0.3 x sd) to every result.
#   lo_clip, hi_clip: every emitted result is clipped to this range; validate.py uses it as the plausible range.
#   decimals: rounding of labs.result_num. group: labs.lab_group_ref.
# The reported unit differs from the dictionary's canonical unit only for crp (mg/L vs mg/dL) and lact (mmol/L vs mg/dL);
# README "Reported vs canonical unit" explains why, and tests/test_dictionaries.py pins exactly those two.
_LAB_MODEL = {
    "urea": ("LAB110", "mg/dL", 34, 9, 10, 400, 0, "G_BIOQ"),
    "crea": ("LAB2467", "mg/dL", 0.85, 0.2, 0.3, 15, 2, "G_BIOQ"),
    "na": ("LABNASV", "mmol/L", 140, 2.2, 110, 170, 0, "G_BIOQ"),
    "k": ("LABRPAK", "mmol/L", 4.2, 0.35, 2.2, 8, 1, "G_BIOQ"),
    "glu": ("LAB2422", "mg/dL", 98, 14, 30, 900, 0, "G_BIOQ"),
    "alt": ("LAB2405", "U/L", 24, 9, 5, 3000, 0, "G_HEP"),
    "ast": ("LAB2404", "U/L", 23, 7, 5, 3000, 0, "G_HEP"),
    "bili": ("LAB2407", "mg/dL", 0.7, 0.25, 0.1, 30, 1, "G_HEP"),
    "alb": ("LAB1782", "g/L", 42, 3.5, 15, 55, 0, "G_HEP"),
    "crp": ("LAB2575", "mg/L", 3, 2, 0.3, 500, 1, "G_INF"),
    "pct": ("LAB3040", "ng/mL", 0.05, 0.03, 0.02, 100, 2, "G_INF"),
    "lact": ("LABRPALAC", "mmol/L", 1.1, 0.3, 0.4, 20, 1, "G_GAS"),
    "hb": ("LABHBST", "g/dL", 13.8, 1.3, 4, 20, 1, "G_HEM"),
    "wbc": ("LAB1300", "10^9/L", 7.0, 1.8, 0.3, 80, 1, "G_HEM"),
    "plt": ("LAB1301", "10^9/L", 250, 50, 5, 900, 0, "G_HEM"),
    "pt": ("LAB1100", "seg", 12.0, 0.8, 9, 60, 1, "G_COAG"),
    "ttpa": ("LAB1101", "seg", 30, 3, 20, 150, 1, "G_COAG"),
    "fib": ("LAB1102", "g/L", 3.2, 0.6, 0.6, 9, 1, "G_COAG"),
    "inr": ("LAB1173", "N.D.", 1.0, 0.07, 0.8, 8, 2, "G_COAG"),
    "ddim": ("LABDDCC", "ng/mL", 250, 120, 50, 20000, 0, "G_COAG"),
    "tnt": ("LABTROPSU", "ng/L", 6, 3, 3, 20000, 0, "G_CARD"),
    "ntbnp": ("LABNTBNPU", "pg/mL", 90, 60, 10, 35000, 0, "G_CARD"),
    "hba1c": ("LABHG3", "mmol/mol", 34, 3.3, 20, 140, 0, "G_ENDO"),
    "ph": ("LAB3070", "N.D.", 7.40, 0.025, 6.8, 7.7, 2, "G_GAS"),
    "pco2": ("LAB3071", "mmHg", 40, 3, 15, 120, 0, "G_GAS"),
    "po2": ("LAB3072", "mmHg", 90, 8, 30, 500, 0, "G_GAS"),
    "hco3": ("LAB3073", "mmol/L", 24, 1.8, 5, 45, 1, "G_GAS"),
}
# key: (lab_sap_ref, descr, units, loinc, mean, sd, lo_clip, hi_clip, decimals, group)
# Built at import: descr (lab_descr) and loinc come from dic_lab_loinc via dictionaries.lab (index 0 and 2); `units` is
# the reported unit of _LAB_MODEL (the dictionary's canonical unit, index 1, is not stored here).
LABS = {key: (ref, D.lab(ref)[0], units, D.lab(ref)[2]) + tuple(rest)
        for key, (ref, units, *rest) in _LAB_MODEL.items()}
# Blood group results, emitted by clinical.emit_lab_set (cat=True) as result_txt with units "N.D." and group "G_IMH".
# sim.make_patient draws the patient's p.abo from `values` with `weights` (group first, then Rh); emit_lab_set then
# reports p.abo, so the result is constant per patient.
CATEGORICAL_LABS = [  # sap_ref, descr, loinc, values, weights
    ("LAB1111", D.lab("LAB1111")[0], D.lab("LAB1111")[2], ["A", "B", "AB", "0"], [0.40, 0.10, 0.04, 0.46]),
    ("LAB1112", D.lab("LAB1112")[0], D.lab("LAB1112")[2], ["Positiu", "Negatiu"], [0.85, 0.15]),
]
# panel name -> LABS keys requested together. "basic", "full", "icu" are the modules' `panel` values and are also named
# directly in inpatient.py ("preop" for the pre-anaesthesia visit). Outpatient visits use their own list (sim.process_am).
PANELS = {
    "basic": ["urea", "crea", "na", "k", "glu", "crp", "hb", "wbc", "plt"],
    "full": ["urea", "crea", "na", "k", "glu", "alt", "ast", "bili", "alb", "crp", "hb", "wbc", "plt",
             "pt", "inr", "ttpa", "fib"],
    "icu": ["urea", "crea", "na", "k", "glu", "lact", "crp", "pct", "hb", "wbc", "plt", "inr", "ph", "pco2",
            "po2", "hco3"],
    "preop": ["crea", "glu", "hb", "wbc", "plt", "inr", "ttpa"],
}

# ---------------------------------------------------------------- vitals / rc
# key: (rc_sap_ref, descr, units, mean, sd, lo, hi, decimals) -- 8 fields; there is no meas_type field (rc.meas_type_ref
# is decided in clinical.vitals_set).
#   mean: population mean of the per-patient baseline (sim.set_baselines draws it with its own between-patient sd and
#   condition shifts; FIO2's 21 is not drawn).
#   sd: measurement noise added to each reading (clinical.vitals_set). lo, hi: clip of each reading, also the range
#   outside which validate.py reports a monitor artefact (the TAS=1 / SpO2=4 quirk). decimals: rounding of result_num.
#   FIO2 is not drawn: vitals_set derives it from PULSIOX (ICU or SpO2 < 92 %), hence sd 0. FIO2 and PULSIOX are in %
#   (README quirk). runtime/grow.py uses rc_sap_ref / descr / units as the modelled rc vocabulary.
VITALS = {
    "TAS": ("TAS", "Tensión arterial sistólica", "mmHg", 125, 12, 40, 260, 0),
    "TAD": ("TAD", "Tensión arterial diastólica", "mmHg", 76, 8, 20, 160, 0),
    "FC": ("FC", "Frecuencia cardíaca", "lpm", 76, 9, 25, 220, 0),
    "TEMP": ("TEMP", "Temperatura", "ºC", 36.5, 0.3, 33, 42, 1),
    "PULSIOX": ("PULSIOX", "Saturación de oxígeno (pulsioximetría)", "%", 97, 1.3, 50, 100, 0),
    "FR": ("FR", "Frecuencia respiratoria", "rpm", 16, 2, 6, 60, 0),
    "FIO2": ("FIO2", "Fracción inspirada de oxígeno", "%", 21, 0, 21, 100, 0),
}

# ---------------------------------------------------------------- drugs
# route key -> (route_ref / adm_route_ref integer, route_descr). 350 "PERFUSION INTRAVENOSA" is the context file's
# administrations example; the others are plausible values.
ROUTES = {"ORAL": (100, "ORAL"), "SC": (200, "SUBCUTANEA"), "IV": (300, "INTRAVENOSA"),
          "PERF": (350, "PERFUSION INTRAVENOSA"), "INH": (400, "INHALATORIA")}
# pharmaceutical form key -> (phform_ref, phform_descr) of prescriptions
PHFORMS = {"CAPS": (110, "CAPSULA"), "COMP": (120, "COMPRIMIDO"), "INY": (130, "SOLUCION INYECTABLE"),
           "PERF": (140, "SOLUCION PARA PERFUSION"), "AER": (150, "AEROSOL")}
# freq_ref -> administration hours
# Clock hours of the scheduled doses on each calendar day; clinical.prescribe adds -10..+25 minutes per dose and
# skips slots outside [start, end] of the prescription. Hour 0 is 00:00 at the start of that day (so the night dose of
# C/8H and C/6H on the first day falls before the start and is skipped). Perfusions use freq_ref "PERF", not listed here.
FREQ = {"DE-0-0": [9], "C/24H": [9], "C/12H": [9, 21], "C/8H": [8, 16, 0], "C/6H": [6, 12, 18, 0],
        "DE-CE-CE": [9, 14, 21], "C/24H-N": [22]}
# key: (drug_ref, descr, atc, atc_descr, route, phform, unit, dose, freq, prn)
#   route: ROUTES key; phform: PHFORMS key; unit: dose unit (prescriptions.unit / administrations.quantity_unit);
#   dose: amount per administration in `unit` (it can be a multiple or fraction of the strength in descr, e.g.
#   furosemida_iv 40 MG from a 20 MG ampoule, salbutamol 400 MCG from a 100 MCG aerosol); freq: FREQ key;
#   prn: as-needed -> prescriptions.prn "X" and, in clinical.prescribe, a single dose at 07-22 h on about half the days
#   instead of the FREQ schedule.
# Keys are referenced by the modules' `drugs` lists, modules.HOME_MEDS and the coherence tables of inpatient.py
# (EXCLUSIVE_ABX, EXCLUSIVE_DRUGS, IV_TO_ORAL, AFTER_INSULIN_DRIP), which hospital_drugs applies to the planned drugs.
DRUGS = {
    "ceftriaxona": ("MED000101", "CEFTRIAXONA 2 G VIAL", "J01DD04", "Ceftriaxona", "IV", "INY", "G", 2, "C/24H", False),
    "azitro": ("MED000102", "AZITROMICINA 500 MG COMP", "J01FA10", "Azitromicina", "ORAL", "COMP", "MG", 500, "C/24H", False),
    "amoxclav": ("MED000103", "AMOXICILINA/CLAVULANICO 875/125 MG COMP", "J01CR02", "Amoxicilina e inhibidor de betalactamasa", "ORAL", "COMP", "UND", 1, "C/8H", False),
    "pip_taz": ("MED000104", "PIPERACILINA/TAZOBACTAM 4/0.5 G VIAL", "J01CR05", "Piperacilina e inhibidor de betalactamasa", "IV", "INY", "G", 4, "C/8H", False),
    "meropenem": ("MED000105", "MEROPENEM 1 G VIAL", "J01DH02", "Meropenem", "IV", "INY", "G", 1, "C/8H", False),
    "paracetamol": ("MED000110", "PARACETAMOL 1 G COMP", "N02BE01", "Paracetamol", "ORAL", "COMP", "G", 1, "C/8H", True),
    "enoxaparina": ("MED000111", "ENOXAPARINA 40 MG JERINGA", "B01AB05", "Enoxaparina", "SC", "INY", "MG", 40, "C/24H", False),
    "omeprazol": ("MED000112", "OMEPRAZOL 20 MG CAPSULA", "A02BC01", "Omeprazol", "ORAL", "CAPS", "UND", 1, "DE-0-0", False),
    "furosemida": ("MED000120", "FUROSEMIDA 40 MG COMP", "C03CA01", "Furosemida", "ORAL", "COMP", "MG", 40, "C/12H", False),
    "furosemida_iv": ("MED000121", "FUROSEMIDA 20 MG/2 ML AMPOLLA", "C03CA01", "Furosemida", "IV", "INY", "MG", 40, "C/12H", False),
    "enalapril": ("MED000122", "ENALAPRIL 10 MG COMP", "C09AA02", "Enalapril", "ORAL", "COMP", "MG", 10, "C/12H", False),
    "bisoprolol": ("MED000123", "BISOPROLOL 2.5 MG COMP", "C07AB07", "Bisoprolol", "ORAL", "COMP", "MG", 2.5, "C/24H", False),
    "aas": ("MED000124", "ACIDO ACETILSALICILICO 100 MG COMP", "B01AC06", "Acido acetilsalicilico", "ORAL", "COMP", "MG", 100, "C/24H", False),
    "ticagrelor": ("MED000125", "TICAGRELOR 90 MG COMP", "B01AC24", "Ticagrelor", "ORAL", "COMP", "MG", 90, "C/12H", False),
    "atorvastatina": ("MED000126", "ATORVASTATINA 40 MG COMP", "C10AA05", "Atorvastatina", "ORAL", "COMP", "MG", 40, "C/24H-N", False),
    "metilpred": ("MED000130", "METILPREDNISOLONA 40 MG VIAL", "H02AB04", "Metilprednisolona", "IV", "INY", "MG", 40, "C/24H", False),
    "prednisona": ("MED000131", "PREDNISONA 30 MG COMP", "H02AB07", "Prednisona", "ORAL", "COMP", "MG", 30, "DE-0-0", False),
    "dexametasona": ("MED000132", "DEXAMETASONA 6 MG VIAL", "H02AB02", "Dexametasona", "IV", "INY", "MG", 6, "C/24H", False),
    "salbutamol": ("MED000133", "SALBUTAMOL 100 MCG AEROSOL", "R03AC02", "Salbutamol", "INH", "AER", "MCG", 400, "C/6H", False),
    "ipratropio": ("MED000134", "IPRATROPIO 20 MCG AEROSOL", "R03BB01", "Ipratropio bromuro", "INH", "AER", "MCG", 80, "C/6H", False),
    "metformina": ("MED000140", "METFORMINA 850 MG COMP", "A10BA02", "Metformina", "ORAL", "COMP", "MG", 850, "C/12H", False),
    "insulina_gl": ("MED000141", "INSULINA GLARGINA 100 U/ML", "A10AE04", "Insulina glargina", "SC", "INY", "UI", 20, "C/24H-N", False),
    "insulina_rap": ("MED000142", "INSULINA ASPART 100 U/ML", "A10AB05", "Insulina aspart", "SC", "INY", "UI", 6, "DE-CE-CE", False),
    "tramadol": ("MED000150", "TRAMADOL 50 MG CAPSULA", "N02AX02", "Tramadol", "ORAL", "CAPS", "MG", 50, "C/8H", True),
    "metamizol": ("MED000151", "METAMIZOL 575 MG CAPSULA", "N02BB02", "Metamizol", "ORAL", "CAPS", "UND", 1, "C/8H", True),
    "cefazolina": ("MED000152", "CEFAZOLINA 2 G VIAL", "J01DB04", "Cefazolina", "IV", "INY", "G", 2, "C/8H", False),
    "ondansetron": ("MED000153", "ONDANSETRON 4 MG AMPOLLA", "A04AA01", "Ondansetron", "IV", "INY", "MG", 4, "C/8H", True),
    "apixaban": ("MED000161", "APIXABAN 5 MG COMP", "B01AF02", "Apixaban", "ORAL", "COMP", "MG", 5, "C/12H", False),
    "citalopram": ("MED000162", "CITALOPRAM 20 MG COMP", "N06AB04", "Citalopram", "ORAL", "COMP", "MG", 20, "DE-0-0", False),
    "levotiroxina": ("MED000163", "LEVOTIROXINA 75 MCG COMP", "H03AA01", "Levotiroxina", "ORAL", "COMP", "MCG", 75, "DE-0-0", False),
    "oxitocina": ("MED000170", "OXITOCINA 10 UI AMPOLLA", "H01BB02", "Oxitocina", "IV", "INY", "UI", 10, "C/24H", False),
}
# Pharmacy bags: key -> (drug_ref, bag description, atc of DILUENT, atc_descr, ampoule descr, ampoule atc,
#                        mg in bag, volume mL, unit, dose range ug/kg/min or U/h, rate-unit)
# The tuples actually hold 9 fields, unpacked in this order by clinical.perfuse:
#   (drug_ref, bag description, ATC of the DILUENT, its atc_descr, ampoule description, ampoule ATC,
#    amount of active drug in the bag (mg for noradrenaline, UI for insulin), bag volume in mL,
#    noradrenaline dose range in ug/kg/min, or None for insulin, whose rate is derived from 0.1 U/kg/h)
# There is no separate unit or rate-unit field: perfuse uses "MG" or "UI" depending on whether a dose range is present.
# Each perfusion gets two prescriptions rows: enum "0" the bag, filed under the diluent's ATC (README quirk), and enum "1"
# the ampoule (drug_ref + "A") under its own ATC; the bag administrations repeat the bag's description and ATC. With
# quirks on, a noradrenaline perfusion started on or after 2022-11-23 (clinical.NORAD_QUIRK_DATE) has drug_descr 'N.D.'
# and NULL atc_ref / atc_descr on all of those rows (bag prescription, ampoule prescription and bag administrations), so
# neither ATC C01CA03 nor a text search finds it; only drug_ref and the perfusions rows identify it (clinical.perfuse).
# The diluent ATC matches the bag text: the noradrenaline bag in SG5% (5 % glucose, the context file's example
# description) is B05BA91 "Suero glucosado", the insulin bag in SF (saline) B05BB91 "Sodio cloruro, solucion parenteral"
# (national ATC extension codes as they appear in the warehouse).
PERFUSIONS = {
    "noradrenalina": ("MED000201", "NORADRENALINA 20 MG + SG5% / 250 ML", "B05BA91", "Suero glucosado",
                      "NORADRENALINA 10 MG/10 ML AMPOLLA", "C01CA03", 20.0, 250.0, (0.05, 0.6)),
    "insulina_perf": ("MED000202", "INSULINA REGULAR 50 UI + SF / 50 ML", "B05BB91", "Sodio cloruro, solucion parenteral",
                      "INSULINA REGULAR 100 UI/ML VIAL", "A10AB01", 50.0, 50.0, None),
}

# ---------------------------------------------------------------- microbiology
# sample key -> (mue_ref, mue_descr, method_descr). micro rows use all three (method_descr through SimBase.enc, i.e.
# double-encoded when mojibake is on; mue_descr is written clean, as the context says). lab_microbiologia takes
# mue_ref / mue_descr from here and replaces the method per determination (clinical.lab_micro). Only the samples that
# some module, clinical.py or inpatient.py requests are listed (blood, urine, respiratory, stool).
SAMPLES = {
    "blood": ("MICMHEM", "Hemocultiu", "Hemocultiu aerobi/anaerobi"),
    "urine": ("MICMORI", "Orina", "Orina de micció espontània"),
    "resp": ("MICMMRE", "Mostra respiratòria", "Esput"),
    "stool": ("MICMFEM", "Femta", "Femta"),
}
# organism key -> (micro_ref, micro_descr, ANTIBIOTIC_PANELS key). Keys are referenced by the modules' `micro` lists and by
# clinical.py (coagulase-negative staphylococcus contaminants, ICU screening, mixed urine cultures).
ORGANISMS = {
    "ecoli": ("MICECOL", "Escherichia coli", "gn"),
    "kpneu": ("MICKPNE", "Klebsiella pneumoniae", "gn"),
    "pmirab": ("MICPMIR", "Proteus mirabilis", "gn"),
    "paer": ("MICPAER", "Pseudomonas aeruginosa", "pa"),
    "saur": ("MICSAUR", "Staphylococcus aureus", "sa"),
    "scn": ("MICECNE", "Estafilococ coagulasa Negative", "sa"),
    "efae": ("MICEFAE", "Enterococcus faecalis", "ef"),
    "spneu": ("MICSPNE", "Streptococcus pneumoniae", "sp"),
}
# panel -> list of (antibiotic_ref, descr, resistance probability, mic S, mic R)
# Panels: gn = Enterobacterales, pa = Pseudomonas, sa = staphylococci, ef = enterococci, sp = pneumococcus.
# resistance probability: base chance of "R" in clinical.antibiogram, which uses it as min(0.85, p + 0.08 if MDR or ICU);
# for gn, cefotaxime / ceftazidime are resistant only when the isolate is ESBL (7 %, 15 % if MDR or ICU) and ampicillin /
# amoxicillin-clavulanate when ESBL or by their own probability. mic S / mic R: the MIC string written to
# antibiograms.result for a sensitive / resistant result (decimal comma, as in the context file's examples).
ANTIBIOTIC_PANELS = {
    "gn": [("MICAMP", "Ampicil·lina", 0.45, "4", ">=32"), ("MICAMC", "Amoxicil·lina/Àcid clavulànic", 0.2, "4", ">=32"),
           ("MICCTX", "Cefotaxima", 0.1, "<=1", ">=64"), ("MICCAZ", "Ceftazidima", 0.08, "<=1", ">=16"),
           ("MICTZP", "Piperacil·lina/Tazobactam", 0.07, "<=4", ">=128"), ("MICMER", "Meropenem", 0.01, "<=0,25", ">=16"),
           ("MICCIP", "Ciprofloxacina", 0.25, "<=0,25", ">=4"), ("MICGEN", "Gentamicina", 0.08, "<=1", ">=16"),
           ("MICSXT", "Cotrimoxazol", 0.25, "<=20", ">=320")],
    "pa": [("MICTZP", "Piperacil·lina/Tazobactam", 0.12, "<=8", ">=128"), ("MICCAZ", "Ceftazidima", 0.1, "2", ">=64"),
           ("MICMER", "Meropenem", 0.1, "<=0,5", ">=16"), ("MICCIP", "Ciprofloxacina", 0.15, "<=0,25", ">=4"),
           ("MICGEN", "Gentamicina", 0.08, "<=1", ">=16")],
    "sa": [("MICOXA", "Oxacil·lina", 0.2, "<=0,25", ">=4"), ("MICFUS", "Acid Fusidic", 0.1, "<=0,5", ">=4"),
           ("MICCIP", "Ciprofloxacina", 0.15, "<=0,5", ">=4"), ("MICSXT", "Cotrimoxazol", 0.03, "<=10", ">=80"),
           ("MICVAN", "Vancomicina", 0.0, "1", ">=16")],
    "ef": [("MICAMP", "Ampicil·lina", 0.03, "1", ">=16"), ("MICVAN", "Vancomicina", 0.01, "1", ">=32"),
           ("MICGEN", "Gentamicina (sinergia)", 0.2, "<=500", ">500")],
    "sp": [("MICPEN", "Penicil·lina", 0.12, "<=0,06", ">=2"), ("MICCTX", "Cefotaxima", 0.04, "<=0,5", ">=2"),
           ("MICLVX", "Levofloxacina", 0.03, "1", ">=8")],
}
# determination key -> (SAMPLES key, micro_ref of the determination, micro_descr, result kind) for lab_microbiologia.
# Result kind (clinical.lab_micro): "count_uL" -> "<n> eri/µL" / "<n> cel/µl", or Negatiu / "10 <unit>" when negative;
# "negpos" -> Positiu / POSITIVO or Negatiu / NEGATIVO; "pcr" -> Detectat or Indetectable / No detectat (plus a few NULL
# and "No procedeix" results). Keys are referenced by the modules' `labmicro` lists and by inpatient.hospital_extras
# ("cdiff").
MICRO_DETERMINATIONS = {
    "urine_ery": ("urine", "MICERIO", "Eritròcits orina", "count_uL"),
    "urine_nit": ("urine", "MICNITO", "Nitrits orina", "negpos"),
    "urine_leu": ("urine", "MICLEUO", "Leucòcits orina", "count_uL"),
    "covid": ("resp", "MICNCOVA", "Detecció virus Covid-19, mostra genèrica", "pcr"),
    "flu": ("resp", "MICNFLUA", "Detecció virus Influenza A/B", "pcr"),
    "cdiff": ("stool", "MICFCD", "Toxina C. difficile", "negpos"),
}

# ---------------------------------------------------------------- provisions
# key: (prov_ref, descr, l1, l1d, l2, l2d, l3, l3d, category, exec unit)
#   l1..l3 / l1d..l3d: provisions.level_1_ref .. level_3_ref and their descriptions (the provision hierarchy).
#   category: provisions.category; clinical.provision treats 6 (imaging) specially: it lasts 15-40 min (others 10-30)
#             and also writes a "PR" encounter. exec unit: default ou_med_ref_exec when the caller passes none; None
#             means the ordering unit.
# With quirks on, clinical.provision appends "\n" to prov_descr (50 %), "_inferido" to level_1_ref (3 %) and duplicates
# the row with the same accession_number (4 %) (README quirks).
PROVISIONS = {
    "visit_first": ("103", "Primera visita", "VIS", "visita", "160", "primera visita", "159", "visita medica", 2, None),
    "visit_next": ("102", "Visita sucesiva", "VIS", "visita", "171", "visita sucesiva", "159", "visita medica", 2, None),
    "visit_nurse": ("102FNP", "Visita sucesiva enfermeria", "VIS", "visita", "171", "visita sucesiva", "176", "visita enfermeria", 2, None),
    "ct": ("9618A", "Tomografia computarizada", "DIM", "diagnostico imagen", "039", "escaner", "154", "tomografia computarizada", 6, "SCA"),
    "cxr": ("RXTOR", "Radiografia de torax", "DIM", "diagnostico imagen", "031", "radiologia convencional", "140", "radiografia de torax", 6, "RAD"),
    "us_abd": ("ECOAB", "Ecografia abdominal", "DIM", "diagnostico imagen", "041", "ecografia", "160", "ecografia abdominal", 6, "RAD"),
    "mri": ("RMCER", "Resonancia magnetica cerebral", "DIM", "diagnostico imagen", "045", "resonancia magnetica", "170", "resonancia cerebral", 6, "RM"),
    "ecg": ("ECG01", "Electrocardiograma", "PRU", "pruebas funcionales", "210", "cardiologia", "211", "electrocardiograma", 2, "CAR"),
    "echo": ("ECOCAR", "Ecocardiograma transtoracico", "DIM", "diagnostico imagen", "041", "ecografia", "165", "ecocardiografia", 6, "CAR"),
    "endo": ("ENDGAS", "Gastroscopia | Fibrogastroscopia", "END", "endoscopia", "310", "endoscopia digestiva", "311", "gastroscopia", 2, "DIG"),
    "colono": ("ENDCOL", "Colonoscopia", "END", "endoscopia", "310", "endoscopia digestiva", "312", "colonoscopia", 2, "DIG"),
    "spiro": ("PFR01", "Espirometria", "PRU", "pruebas funcionales", "220", "neumologia", "221", "espirometria", 2, "NML"),
}

# ---------------------------------------------------------------- surgery
# key: (Q-code, descr) -- 2 fields
#   Q-code: surgery.surgery_code (clinical.surgery) and surgery_waiting_list.proc_ref (inpatient.elective_prelude), the
#           hospital's local "Q codes" (context: e.g. Q01972 "injeccio intravitria"; the codes below are not from the
#           context); descr: surgery_code_descr. Keys are the modules' `surgery` values and clinical.SURGERY_MINUTES keys.
#   There is no specialty field: the module's `spec` decides the ward and the waiting list, and surgery.ou_med_ref is
#   always the operating theatre (CIR / BQUIR).
SURGERY = {
    "appendectomy": ("Q01801", "apendicectomia laparoscopica"),
    "cholecystectomy": ("Q01822", "colecistectomia laparoscopica"),
    "hip_fixation": ("Q02310", "osteosintesis fractura de cadera (clavo intramedular)"),
    "colectomy": ("Q01950", "colectomia | hemicolectomia"),
    "tka": ("Q02344", "artroplastia total de rodilla"),
    "cesarean": ("Q03105", "cesarea"),
}
# (task_ref, task_descr) of the surgery_team rows written for every operation; clinical.surgery adds ("AY2", "Ayudante 2")
# for colectomy, hip fixation, knee arthroplasty and caesarean. Each employee is drawn from the SimBase.staff pool of the
# task's role (surgeon for CI / AY1 / AY2, anest for AN, nurse for EC, tech for TCDI) among the employees not yet on
# that team (clinical.staff_id exclude), so nobody fills two roles of one operation.
SURGERY_TASKS = [("CI", "Cirujano principal"), ("AY1", "Ayudante 1"), ("AN", "Anestesista"),
                 ("EC", "Enfermera circulante"), ("TCDI", "Tecnico cuidados de enfermeria")]
