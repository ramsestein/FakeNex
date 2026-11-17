"""Catalogues of the HIS 2.0 mockup extension (LES and EPID cohorts, census units).

Pure data, like ``datanex_fake.catalogs``.  Laboratory codes are real ``dic_lab_loinc`` references (resolved through
``dictionaries.lab`` by build.py, so an invented code fails); every other code here (ICD-10, SNOMED, ATC, drug_ref,
provision refs, form refs) is illustrative and NOT validated against official catalogues, as in the rest of FakeNex.
"""
import datetime as dt

# Default demo instant: the moment the census is cut at (rows after it are removed, intervals crossing it stay open).
DEMO_NOW = dt.datetime(2026, 11, 17, 10, 30)

# prescr_env_ref used for outpatient (chronic) prescriptions.  The context file does not document the codes; FakeNex
# uses 4 for inpatient prescriptions, so 1 is reserved here for ambulatory ones (his2 convention).
ENV_AMB = 1

# Cohort programmes: agenda (encounters.agen_ref), units and the diagnosis written on each visit.
PROGRAMS = {
    "LES": {"med": "REU", "loc": "REUCE", "agenda": "REULES", "descr": "Reumatologia - Lupus (LES)"},
    "NMOINT": {"med": "NML", "loc": "NMLCE", "agenda": "NMOINT", "descr": "Pneumologia - EPID (NMOINT)"},
    "NMOCE": {"med": "NML", "loc": "NMLCE", "agenda": "NMOCE", "descr": "Pneumologia - EPID (NMOCE)"},
    "NMOSAR": {"med": "NML", "loc": "NMLCE", "agenda": "NMOSAR", "descr": "Pneumologia - Sarcoidosi (NMOSAR)"},
}

# Diagnoses: key -> (ICD-10, ICD description, SNOMED, SNOMED description, health_issues ou_med_ref)
DX = {
    "LES": ("M32.9", "Lupus eritematoso sistémico, no especificado", "55464009", "Lupus eritematoso sistémico", "REU"),
    "FPI": ("J84.112", "Fibrosis pulmonar idiopática", "28168000", "Fibrosis pulmonar idiopática", "NML"),
    "NINE": ("J84.89", "Otras enfermedades pulmonares intersticiales especificadas", "129452008",
             "Neumonía intersticial no específica", "NML"),
    "EPID_MAS": ("J84.10", "Enfermedad pulmonar intersticial, no especificada", "233703007",
                 "Enfermedad pulmonar intersticial asociada a enfermedad autoinmune sistémica", "NML"),
    "SARC": ("D86.0", "Sarcoidosis pulmonar", "31541009", "Sarcoidosis pulmonar", "NML"),
}

# Extra laboratory parameters: key -> (lab_sap_ref, reported units, decimals, lab_group_ref).  Descriptions come from
# the real dictionary (build.py calls dictionaries.lab, which raises KeyError for a code that does not exist).
LABS = {
    "antidna": ("LAB1672", "UI/mL", 0, "G_INMU"),
    "c3": ("LAB1759", "g/L", 2, "G_INMU"),
    "c4": ("LAB1760", "g/L", 2, "G_INMU"),
    "upcr": ("LABPTORI", "mg/g", 0, "G_BIOQ"),
}

# Outpatient drugs, same 10-field shape as catalogs.DRUGS:
# (drug_ref, drug_descr, atc_ref, atc_descr, route key, phform key, unit, dose, freq_ref, prn)
DRUGS = {
    "hcq": ("MED200101", "HIDROXICLOROQUINA 200 MG COMP", "P01BA02", "Hidroxicloroquina", "ORAL", "COMP", "MG", 200, "C/24H", False),
    "mmf": ("MED200201", "MICOFENOLATO DE MOFETILO 500 MG COMP", "L04AA06", "Ácido micofenólico", "ORAL", "COMP", "MG", 1000, "C/12H", False),
    "aza": ("MED200301", "AZATIOPRINA 50 MG COMP", "L04AX01", "Azatioprina", "ORAL", "COMP", "MG", 100, "C/24H", False),
    "mtx": ("MED200401", "METOTREXATO 2,5 MG COMP", "L04AX03", "Metotrexato", "ORAL", "COMP", "MG", 15, "SEMANAL", False),
    "belimumab": ("MED200501", "BELIMUMAB 200 MG PLUMA PRECARGADA", "L04AG04", "Belimumab", "SC", "INY", "MG", 200, "SEMANAL", False),
    "prednisona": ("MED200601", "PREDNISONA 5 MG COMP", "H02AB07", "Prednisona", "ORAL", "COMP", "MG", 5, "DE-0-0", False),
    "nintedanib": ("MED200701", "NINTEDANIB 150 MG CAPS", "L01EX09", "Nintedanib", "ORAL", "CAPS", "MG", 150, "C/12H", False),
    "pirfenidona": ("MED200801", "PIRFENIDONA 801 MG COMP", "L04AX05", "Pirfenidona", "ORAL", "COMP", "MG", 801, "C/8H", False),
    "cyc": ("MED200901", "CICLOFOSFAMIDA 1 G VIAL", "L01AA01", "Ciclofosfamida", "IV", "INY", "MG", 500, "MENSUAL", False),
    "rituximab": ("MED201001", "RITUXIMAB 500 MG VIAL", "L01FA01", "Rituximab", "IV", "INY", "MG", 1000, "C/6 MESOS", False),
}
IMMUNOSUPPRESSANTS = ("mmf", "aza", "mtx", "belimumab", "cyc", "rituximab")

# Serologies (F2 §2.1).  Syphilis with real dictionary codes (text results in labs.result_txt); the IGRA test
# (QuantiFERON) goes to lab_microbiologia, as interferon-gamma release assays are reported by microbiology.
SEROLOGY_LABS = {"vdrl": ("LAB3348", "N.D.", "G_SERO"), "fta": ("LAB3298", "N.D.", "G_SERO")}
IGRA = ("MICSANG", "Sang", "Alliberament d'interferó gamma (IGRA)", "MICQFT", "QuantiFERON-TB Gold Plus")

# Adverse drug reactions recorded by the team (dynamic_forms)
FORM_RAM = ("SEG", "Seguiment", "RAM", "Reaccions adverses a medicaments", "RAM", "Reaccions adverses")

# Extra provisions, appended to catalogs.PROVISIONS at build time (after the base simulation has run, so the default
# generation is untouched).  Same 10-field shape: ref, descr, l1, l1d, l2, l2d, l3, l3d, category, exec unit.
PROVISIONS = {
    "tacar": ("9618T", "TC tòrax alta resolució (TACAR)", "DIM", "diagnostico imagen", "039", "escaner", "154",
              "tomografia computarizada", 6, "SCA"),
    "dlco": ("PFR02", "Difusió pulmonar (DLCO)", "PRU", "pruebas funcionales", "220", "neumologia", "222", "difusion", 2, "NML"),
    "oft_hcq": ("OFT10", "Revisió oftalmològica (cribratge antipalúdics)", "CON", "consulta", "310", "oftalmologia", "311",
                "exploracio fons d'ull", 2, "OFT"),
    "citol": ("GIN20", "Citologia cervicovaginal (PAP/HPV)", "PRU", "pruebas", "410", "ginecologia", "411", "citologia", 2, "GIN"),
    "dmo": ("DMO01", "Densitometria òssia", "DIM", "diagnostico imagen", "045", "densitometria", "160", "densitometria ossia",
            6, "MNU"),
}

# dynamic_forms used by the cohorts: (class_ref, class_descr, form_ref, form_descr, tab_ref, tab_descr)
FORM_PFR = ("PRU", "Proves funcionals", "PFR_EPID", "Proves funcionals respiratòries", "RES", "Resultats")
PFR_QUESTIONS = [("ESPIRO", "Espirometria", "FVC_L", "FVC (L)"), ("ESPIRO", "Espirometria", "FVC_PCT", "FVC (% teòric)"),
                 ("ESPIRO", "Espirometria", "FEV1_L", "FEV1 (L)"), ("ESPIRO", "Espirometria", "FEV1_FVC", "FEV1/FVC (%)"),
                 ("DIFUS", "Difusió", "DLCO_PCT", "DLCO (% teòric)")]
FORM_VAC = ("SEG", "Seguiment", "VAC_IMM", "Estat vacunal del pacient immunodeprimit", "VAC", "Vacunes")
VACCINES = [("GRIP", "Grip (campanya anual)"), ("COVID", "COVID-19"), ("PNEUMO", "Pneumococ"), ("HEPB", "Hepatitis B"),
            ("HEPA", "Hepatitis A"), ("XRP", "Triple vírica"), ("ZOSTER", "Herpes zòster")]
FORM_RCV = ("ESC", "Escales", "RCV", "Risc cardiovascular", "RCV", "Risc cardiovascular")

# Census units of the bed map: SPECIALTIES key -> (number of beds, modules used for the admissions).  Modules are
# copied with their specialty forced to the unit's specialty, so the patient lies in that unit's ward.
CENSUS_UNITS = {
    "MIN": {"beds": 18, "modules": ["pneumonia", "urosepsis", "heart_failure"]},
    "NML": {"beds": 16, "modules": ["copd_exac", "pneumonia"]},
}

# Cohort composition (his2 manifest).  Each entry is a scenario label; build.py implements every label.
LES_SCENARIOS = (["R-LES-01-taronja", "R-LES-01-groc", "R-LES-02", "R-LES-03", "R-LES-04", "R-LES-05", "R-LES-06",
                  "R-LES-07", "R-LES-08", "R-LES-09", "R-DAT-01", "ingressat", "ingressat", "estable-cyc", "estable-rtx"]
                 + ["estable"] * 5)
EPID_SCENARIOS = {
    "NMOINT": ["R-EPID-01", "R-EPID-08", "ingressat", "estable", "estable", "estable", "estable", "estable"],
    "NMOCE": ["R-EPID-07", "R-EPID-04", "ingressat", "estable", "estable", "estable"],
    "NMOSAR": ["R-EPID-02", "ingressat", "consulta", "estable", "estable", "estable"],
}
N_GENERAL_INPATIENTS = {"MIN": 14, "NML": 11}   # + 2 LES (MIN) and 3 EPID (NML) = 16 + 14
N_OTHER_OUTPATIENTS = 35
