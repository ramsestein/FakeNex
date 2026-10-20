"""Illustrative clinical catalogues. Codes are plausible but NOT validated against
official catalogues (ICD-10, ICD-10-PCS, ATC, LOINC, SNOMED, DRG). Local codes
(ou_*, LAB*, MIC*, Q*, prov_ref) are invented, except those quoted in the context file.
"""

# ---------------------------------------------------------------- organisational units
# key -> (ou_med_ref, ou_med_descr, ward ou_loc_ref, ward ou_loc_descr)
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
FACILITY = "Hospital Principal"
OPERATING_ROOMS = ["QUI1", "QUI2", "QUI3", "QUI4", "QUI5"]
OUTPATIENT_LOC = {"MIN": "MINCE", "CAR": "CARCE", "NML": "NMLCE", "NEU": "NEUCE", "DIG": "DIGCE",
                  "CGD": "CGDCE", "TRA": "TRACE", "NEF": "NEFCE", "END": "ENDCE", "ONC": "ONCAC",
                  "OBS": "OBSCE"}

# ---------------------------------------------------------------- chronic conditions
# key: (snomed, snomed_descr, icd10, icd_descr, base_age, prevalence at 80y, sex_bias_male, spec)
CHRONIC = {
    "HTN": (38341003, "Hipertensión arterial", "I10", "Hipertensión esencial", 35, 0.65, 1.0, "MIN"),
    "DM2": (44054006, "Diabetes mellitus tipo 2", "E11.9", "Diabetes mellitus tipo 2 sin complicaciones", 40, 0.28, 1.1, "END"),
    "DLP": (55822004, "Hiperlipidemia", "E78.5", "Hiperlipidemia no especificada", 35, 0.45, 1.0, "MIN"),
    "AF": (49436004, "Fibrilación auricular", "I48.91", "Fibrilación auricular no especificada", 55, 0.14, 1.2, "CAR"),
    "HF": (84114007, "Insuficiencia cardiaca", "I50.9", "Insuficiencia cardiaca no especificada", 55, 0.12, 1.0, "CAR"),
    "CAD": (53741008, "Cardiopatía isquémica", "I25.10", "Enfermedad arterial coronaria", 50, 0.15, 1.8, "CAR"),
    "COPD": (13645005, "EPOC", "J44.9", "EPOC no especificada", 50, 0.18, 1.6, "NML"),
    "CKD": (709044004, "Enfermedad renal crónica", "N18.3", "Enfermedad renal crónica estadio 3", 50, 0.18, 1.0, "NEF"),
    "HYPOT": (40930008, "Hipotiroidismo", "E03.9", "Hipotiroidismo no especificado", 30, 0.10, 0.4, "END"),
    "DEPR": (35489007, "Trastorno depresivo", "F32.9", "Trastorno depresivo mayor", 25, 0.12, 0.5, "MIN"),
    "CVA": (230690007, "Ictus previo", "Z86.73", "Antecedente personal de ictus", 55, 0.08, 1.1, "NEU"),
    "OBES": (414916001, "Obesidad", "E66.9", "Obesidad no especificada", 30, 0.25, 0.9, "END"),
    "CANCER": (363346000, "Neoplasia maligna", "C80.1", "Neoplasia maligna no especificada", 45, 0.14, 1.2, "ONC"),
}

# ---------------------------------------------------------------- laboratory
# key: (lab_sap_ref, descr, units, loinc, mean, sd, lo_clip, hi_clip, decimals, group)
LABS = {
    "urea": ("LAB110", "Urea", "mg/dL", "3094-0", 34, 9, 10, 400, 0, "G_BIOQ"),
    "crea": ("LAB120", "Creatinina", "mg/dL", "2160-0", 0.85, 0.2, 0.3, 15, 2, "G_BIOQ"),
    "na": ("LAB130", "Sodio", "mmol/L", "2951-2", 140, 2.2, 110, 170, 0, "G_BIOQ"),
    "k": ("LAB131", "Potasio", "mmol/L", "2823-3", 4.2, 0.35, 2.2, 8, 1, "G_BIOQ"),
    "glu": ("LAB140", "Glucosa", "mg/dL", "2345-7", 98, 14, 30, 900, 0, "G_BIOQ"),
    "alt": ("LAB150", "Alanina aminotransferasa (ALT)", "U/L", "1742-6", 24, 9, 5, 3000, 0, "G_HEP"),
    "ast": ("LAB151", "Aspartato aminotransferasa (AST)", "U/L", "1920-8", 23, 7, 5, 3000, 0, "G_HEP"),
    "bili": ("LAB152", "Bilirrubina total", "mg/dL", "1975-2", 0.7, 0.25, 0.1, 30, 1, "G_HEP"),
    "alb": ("LAB153", "Albúmina", "g/dL", "1751-7", 4.2, 0.35, 1.5, 5.5, 1, "G_HEP"),
    "crp": ("LAB160", "Proteína C reactiva", "mg/L", "1988-5", 3, 2, 0.3, 500, 1, "G_INF"),
    "pct": ("LAB161", "Procalcitonina", "ng/mL", "33959-8", 0.05, 0.03, 0.02, 100, 2, "G_INF"),
    "lact": ("LAB162", "Lactato", "mmol/L", "2524-7", 1.1, 0.3, 0.4, 20, 1, "G_GAS"),
    "hb": ("LAB1200", "Hemoglobina", "g/dL", "718-7", 13.8, 1.3, 4, 20, 1, "G_HEM"),
    "wbc": ("LAB1300", "Leucocitos recuento", "10^9/L", "6690-2", 7.0, 1.8, 0.3, 80, 1, "G_HEM"),
    "plt": ("LAB1301", "Plaquetas recuento", "10^9/L", "777-3", 250, 50, 5, 900, 0, "G_HEM"),
    "pt": ("LAB1100", "Tiempo de protrombina segundos", "seg", "5902-2", 12.0, 0.8, 9, 60, 1, "G_COAG"),
    "ttpa": ("LAB1101", "Tiempo de tromboplastina parcial", "seg", "3173-2", 30, 3, 20, 150, 1, "G_COAG"),
    "fib": ("LAB1102", "Fibrinogeno", "mg/dL", "3255-7", 320, 60, 60, 900, 0, "G_COAG"),
    "inr": ("LAB1173", "INR", "N.D.", "6301-6", 1.0, 0.07, 0.8, 8, 2, "G_COAG"),
    "ddim": ("LAB1180", "Dímero D", "ng/mL", "48065-7", 250, 120, 50, 20000, 0, "G_COAG"),
    "tnt": ("LAB170", "Troponina T ultrasensible", "ng/L", "67151-1", 6, 3, 3, 20000, 0, "G_CARD"),
    "ntbnp": ("LAB171", "NT-proBNP", "pg/mL", "33762-6", 90, 60, 10, 35000, 0, "G_CARD"),
    "hba1c": ("LAB180", "Hemoglobina glicosilada (HbA1c)", "%", "4548-4", 5.3, 0.3, 4, 15, 1, "G_ENDO"),
    "ph": ("LAB190", "pH arterial", "N.D.", "2744-1", 7.40, 0.025, 6.8, 7.7, 2, "G_GAS"),
    "pco2": ("LAB191", "pCO2 arterial", "mmHg", "2019-8", 40, 3, 15, 120, 0, "G_GAS"),
    "po2": ("LAB192", "pO2 arterial", "mmHg", "2703-7", 90, 8, 30, 500, 0, "G_GAS"),
    "hco3": ("LAB193", "Bicarbonato", "mmol/L", "1960-4", 24, 1.8, 5, 45, 1, "G_GAS"),
}
CATEGORICAL_LABS = [  # sap_ref, descr, loinc, values
    ("LAB1111", "Grup ABO", "882-1", ["A", "B", "AB", "0"], [0.40, 0.10, 0.04, 0.46]),
    ("LAB1112", "Rh (D)", "10331-7", ["Positiu", "Negatiu"], [0.85, 0.15]),
]
PANELS = {
    "basic": ["urea", "crea", "na", "k", "glu", "crp", "hb", "wbc", "plt"],
    "full": ["urea", "crea", "na", "k", "glu", "alt", "ast", "bili", "alb", "crp", "hb", "wbc", "plt",
             "pt", "inr", "ttpa", "fib"],
    "icu": ["urea", "crea", "na", "k", "glu", "lact", "crp", "pct", "hb", "wbc", "plt", "inr", "ph", "pco2",
            "po2", "hco3"],
    "infection": ["pct", "lact"],
    "cardiac": ["tnt", "ntbnp"],
    "coag": ["pt", "inr", "ttpa", "fib"],
    "preop": ["crea", "glu", "hb", "wbc", "plt", "inr", "ttpa"],
}

# ---------------------------------------------------------------- vitals / rc
# key: (rc_sap_ref, descr, units, mean, sd, lo, hi, decimals, meas_type)
VITALS = {
    "TAS": ("TAS", "Tensión arterial sistólica", "mmHg", 125, 12, 40, 260, 0),
    "TAD": ("TAD", "Tensión arterial diastólica", "mmHg", 75, 8, 20, 160, 0),
    "FC": ("FC", "Frecuencia cardíaca", "lpm", 76, 9, 25, 220, 0),
    "TEMP": ("TEMP", "Temperatura", "ºC", 36.5, 0.3, 33, 42, 1),
    "PULSIOX": ("PULSIOX", "Saturación de oxígeno (pulsioximetría)", "%", 97, 1.3, 50, 100, 0),
    "FR": ("FR", "Frecuencia respiratoria", "rpm", 16, 2, 6, 60, 0),
    "FIO2": ("FIO2", "Fracción inspirada de oxígeno", "%", 21, 0, 21, 100, 0),
}

# ---------------------------------------------------------------- drugs
ROUTES = {"ORAL": (100, "ORAL"), "SC": (200, "SUBCUTANEA"), "IV": (300, "INTRAVENOSA"),
          "PERF": (350, "PERFUSION INTRAVENOSA"), "INH": (400, "INHALATORIA")}
PHFORMS = {"CAPS": (110, "CAPSULA"), "COMP": (120, "COMPRIMIDO"), "INY": (130, "SOLUCION INYECTABLE"),
           "PERF": (140, "SOLUCION PARA PERFUSION"), "AER": (150, "AEROSOL")}
# freq_ref -> administration hours
FREQ = {"DE-0-0": [9], "C/24H": [9], "C/12H": [9, 21], "C/8H": [8, 16, 0], "C/6H": [6, 12, 18, 0],
        "DE-CE-CE": [9, 14, 21], "C/24H-N": [22]}
# key: (drug_ref, descr, atc, atc_descr, route, phform, unit, dose, freq, prn)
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
    "acenocumarol": ("MED000160", "ACENOCUMAROL 4 MG COMP", "B01AA07", "Acenocumarol", "ORAL", "COMP", "MG", 2, "C/24H-N", False),
    "apixaban": ("MED000161", "APIXABAN 5 MG COMP", "B01AF02", "Apixaban", "ORAL", "COMP", "MG", 5, "C/12H", False),
    "citalopram": ("MED000162", "CITALOPRAM 20 MG COMP", "N06AB04", "Citalopram", "ORAL", "COMP", "MG", 20, "DE-0-0", False),
    "levotiroxina": ("MED000163", "LEVOTIROXINA 75 MCG COMP", "H03AA01", "Levotiroxina", "ORAL", "COMP", "MCG", 75, "DE-0-0", False),
    "oxitocina": ("MED000170", "OXITOCINA 10 UI AMPOLLA", "H01BB02", "Oxitocina", "IV", "INY", "UI", 10, "C/24H", False),
}
# Pharmacy bags: key -> (drug_ref, bag description, atc of DILUENT, atc_descr, ampoule descr, ampoule atc,
#                        mg in bag, volume mL, unit, dose range ug/kg/min or U/h, rate-unit)
PERFUSIONS = {
    "noradrenalina": ("MED000201", "NORADRENALINA 20 MG + SG5% / 250 ML", "B05BB91", "Sodio cloruro, solucion parenteral",
                      "NORADRENALINA 10 MG/10 ML AMPOLLA", "C01CA03", 20.0, 250.0, (0.05, 0.6)),
    "insulina_perf": ("MED000202", "INSULINA REGULAR 50 UI + SF / 50 ML", "B05BB91", "Sodio cloruro, solucion parenteral",
                      "INSULINA REGULAR 100 UI/ML VIAL", "A10AB01", 50.0, 50.0, None),
}

# ---------------------------------------------------------------- microbiology
SAMPLES = {
    "blood": ("MICMHEM", "Hemocultiu", "Hemocultiu aerobi/anaerobi"),
    "urine": ("MICMORI", "Orina", "Orina de micció espontània"),
    "resp": ("MICMMRE", "Mostra respiratòria", "Esput"),
    "stool": ("MICMFEM", "Femta", "Femta"),
    "wound": ("MICMAEX", "Aspirats, Exudats, Biòpsies, Drenatges", "Abscés/pus/exudat"),
    "serum": ("MICMPSA", "Sang, serum", "Sèrum"),
    "skin": ("MICMPFA", "Teixit epitelial, dermis", "Biòpsia"),
    "bone": ("MICMMOS", "Material osteoarticular", "Material osteoarticular"),
}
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
MICRO_DETERMINATIONS = {
    "urine_ery": ("urine", "MICERIO", "Eritròcits orina", "count_uL"),
    "urine_nit": ("urine", "MICNITO", "Nitrits orina", "negpos"),
    "urine_leu": ("urine", "MICLEUO", "Leucòcits orina", "count_uL"),
    "covid": ("resp", "MICNCOVA", "Detecció virus Covid-19, mostra genèrica", "pcr"),
    "flu": ("resp", "MICNFLUA", "Detecció virus Influenza A/B", "pcr"),
    "cdiff": ("stool", "MICFCD", "Toxina C. difficile", "negpos"),
    "hcv": ("serum", "MICVHCAC", "Anticossos anti-Virus Hepatitis C", "negpos"),
}

# ---------------------------------------------------------------- provisions
# key: (prov_ref, descr, l1, l1d, l2, l2d, l3, l3d, category, exec unit)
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
# key: (Q-code, descr, specialty)
SURGERY = {
    "appendectomy": ("Q01801", "apendicectomia laparoscopica", "CGD"),
    "cholecystectomy": ("Q01822", "colecistectomia laparoscopica", "CGD"),
    "hip_fixation": ("Q02310", "osteosintesis fractura de cadera (clavo intramedular)", "TRA"),
    "colectomy": ("Q01950", "colectomia | hemicolectomia", "CGD"),
    "tka": ("Q02344", "artroplastia total de rodilla", "TRA"),
    "cesarean": ("Q03105", "cesarea", "OBS"),
}
SURGERY_TASKS = [("CI", "Cirujano principal"), ("AY1", "Ayudante 1"), ("AN", "Anestesista"),
                 ("EC", "Enfermera circulante"), ("TCDI", "Tecnico cuidados de enfermeria")]
