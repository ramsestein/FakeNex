"""Prompt templates. Version string goes into the audit trail so every report is reproducible."""
import hashlib
import json

PROMPT_VERSION = "2026-10-v3"

# DataNex section ids (from the context dictionary) used per documentary type
SECTIONS = {
    "IA_ALTA": [("MOTIV_CONS", "motivo de ingreso"), ("ANTEC", "antecedentes personales"), ("PROC_ACTL", "enfermedad actual y evolución"),
                ("EXP_COMPL", "exploraciones y pruebas complementarias relevantes"), ("TXT_DIAGN", "diagnósticos al alta"),
                ("PLAN_TER", "tratamiento durante el ingreso y al alta"), ("IND_ALTA", "indicaciones al alta"),
                ("SEGUIMN", "seguimiento previsto")],
    "IQ": [("ANTEC", "antecedentes relevantes"), ("MOTIV_CONS", "indicación quirúrgica"), ("OBSR", "descripción de la técnica quirúrgica"),
           ("IN_FDRENAT", "drenajes y material"), ("CONCL", "hallazgos y conclusiones"), ("PLAN_TER", "plan postoperatorio")],
    "IR_IMAGE": [("CLIN", "información clínica"), ("RESL", "hallazgos"), ("CONCL", "conclusión")],
    "IA_VAL_INI": [("MOTIV_CONS", "motivo de consulta/ingreso"), ("ANTEC", "antecedentes personales"),
                   ("PROC_ACTL", "enfermedad actual"), ("ZEXPFIS", "exploración física"), ("ORI_DIAG", "orientación diagnóstica"),
                   ("PLAN_TERA", "plan terapéutico inicial")],
    "NOTA_CLIN": [("NOTA_CLN", "nota de curso clínico del día 'dia_actual_del_ingreso' (día 1 = día del ingreso): estado actual y "
                   "evolución según constantes y analítica"), ("PLAN_TER", "plan para las próximas 24 h")],
    "IA_INTR": [("MOTIV_CON2", "motivo de la consulta"), ("PROC_ACTL2", "situación actual"), ("CONCL", "juicio clínico"),
                ("PLAN_TERA", "recomendaciones")],
}
TYPE_DESCR = {"IA_ALTA": "informe de alta hospitalaria", "IQ": "informe quirúrgico escrito por el cirujano",
              "IR_IMAGE": "informe de prueba de imagen", "IA_VAL_INI": "valoración inicial al ingreso (no conoces la evolución posterior: "
              "no menciones alta, estancia ni desenlace)", "NOTA_CLIN": "nota de curso clínico en planta (no conoces el desenlace final; "
              "no menciones alta ni exitus)", "IA_INTR": "informe de consulta/interconsulta de un servicio"}

SYSTEM = (
    "Eres un redactor de documentación clínica SINTÉTICA para pruebas de software. Todo es ficticio. "
    "Usa EXCLUSIVAMENTE los hechos del JSON que se te da; no añadas diagnósticos, fármacos, dosis, cifras, antecedentes, "
    "síntomas, signos, exploraciones ni alergias que no figuren en él. Si algo no consta, no lo menciones ni lo niegues "
    "(nada de 'sin alergias conocidas', 'afebril', 'sin dolor' ni equivalentes salvo que los hechos lo respalden: la fiebre, "
    "saturación, tensión y frecuencias solo pueden salir de las 'constantes' dadas). Redacta con las frases y datos que sí hay, "
    "sin rellenar. "
    "Prohibido: nombres de personas, firmas, nombres de centros u hospitales, teléfonos, direcciones, correos, números de historia, "
    "DNI, fechas de nacimiento. Refiérete al paciente como 'el paciente'/'la paciente'. Escribe las fechas como dd/mm/aaaa "
    "(nunca aaaa-mm-dd) y solo si están en los hechos; si no, usa referencias relativas. "
    "Redacta en español clínico, registro hospitalario, con abreviaturas habituales. "
    "Responde SOLO con un objeto JSON cuyas claves son exactamente los identificadores de sección indicados y cuyos valores son texto plano."
)


def build_messages(kind, facts, profile):
    secs = SECTIONS[kind]
    style = []
    if profile.get("words"):
        lo, hi = profile["words"]["p10"], profile["words"]["p50"]
        if kind == "IR_IMAGE":
            lo, hi = lo // 2, lo
        style.append("Longitud total: entre %d y %d palabras; no escribas menos." % (int(lo * 1.15), hi + 60))
    if profile.get("avg_sentence_words"):
        style.append("Longitud media de frase: ~%s palabras." % profile["avg_sentence_words"])
    if profile.get("abbreviations"):
        style.append("Abreviaturas habituales que puedes usar: %s." % ", ".join(profile["abbreviations"]))
    if not style:
        style.append("Extensión moderada: 120-350 palabras en total, frases telegráficas típicas de informe hospitalario.")
    user = ("Tipo de documento: %s.\nSecciones (clave: contenido):\n%s\n\nEstilo: %s\n\nHechos (JSON):\n%s" % (
        TYPE_DESCR[kind], "\n".join("- %s: %s" % s for s in secs), " ".join(style), json.dumps(facts, ensure_ascii=False)))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}], [s[0] for s in secs]


def template_hash():
    blob = json.dumps([PROMPT_VERSION, SYSTEM, SECTIONS], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]
