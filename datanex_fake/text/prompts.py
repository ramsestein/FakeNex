"""Prompt templates. Version string goes into the audit trail so every report is reproducible.

Place in the pipeline: pipeline._work calls build_messages(kind, facts, profile) with the fact sheet from
facts.Facts.build and the style profile from style.build_profile, passes the result to audit.audit_prompt and, if it is
not blocked, to the backend's complete().  The returned ``keys`` are the section_ids the response must contain; they
also fix the order (section_index) of the sections in the output row.

Privacy role: build_messages decides what crosses to the LLM.  From the style profile it reads only ``words``
(p10 and p50, k-document aggregates), ``avg_sentence_words`` and ``abbreviations``; ``seed_set_id`` and ``n_docs`` are
never put in a prompt.  style.build_profile leaves all three empty with fewer than K_MIN seed documents, in which case a
fixed generic style sentence is used.  The abbreviation strings are seed words that are also in the curated
style.CLINICAL_ABBR allowlist (each present in >= K_MIN seeds); no other seed-derived text is placed in the prompt here.

Provenance: PROMPT_VERSION and template_hash() go into every audit record and into run_manifest.json.  template_hash
is computed from the messages that build_messages actually renders for a fixed probe fact sheet and probe profiles, so
any change to SYSTEM, SECTIONS, TYPE_DESCR, USER_TEMPLATE, the style sentences or the length rules changes it, while
comments and refactorings that do not change the rendered prompt do not.  The per-report prompt_sha256 computed in
pipeline (hash of the final messages) identifies each individual prompt.

The literal markers in the user message ("Hechos (JSON):", the "- KEY: description" lines and ABBR_MARKER) are relied
upon by audit.audit_prompt (it splits on "Hechos (JSON):" and re-checks the abbreviation list after ABBR_MARKER) and by
llm.Mock (it parses the first two).
"""
import hashlib
import json

# Template version recorded with every report.  v4: allowlisted abbreviations, k-aggregated lengths, IQ written at the
# end of the operation, template_hash over the rendered prompt.
PROMPT_VERSION = "2026-11-v4"

# DataNex section ids (from the context dictionary) used per documentary type
# Each entry is (section_id, description shown to the LLM).  All ids appear in the context's section_id dictionary.
# The list order is the order of the "- KEY: description" lines in the prompt, of ``keys`` returned by build_messages
# and of section_index (0-based) in the output row.  Types: IA_ALTA discharge, IQ surgical, IR_IMAGE imaging,
# IA_VAL_INI initial assessment, NOTA_CLIN clinical-course note, IA_INTR consultation/inter-consultation.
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
# Document-type description placed on the first line of the user message ("Tipo de documento: ...").  For IQ, IA_VAL_INI
# and NOTA_CLIN it also carries a temporal restriction (the author does not know the outcome), matching the fact sheets
# of those types, which facts.Facts.build cuts at the end of the operation, the admission and "now" respectively.  The
# restriction is an instruction only; the audit enforces part of it indirectly: those fact sheets have no
# episodio.exitus, so audit_report rejects any mention of death ("death_unexpected").  Covered by template_hash.
TYPE_DESCR = {"IA_ALTA": "informe de alta hospitalaria",
              "IQ": "informe quirúrgico escrito por el cirujano al terminar la intervención (no conoces la evolución "
                    "posterior: no menciones alta, estancia ni desenlace)",
              "IR_IMAGE": "informe de prueba de imagen", "IA_VAL_INI": "valoración inicial al ingreso (no conoces la evolución posterior: "
              "no menciones alta, estancia ni desenlace)", "NOTA_CLIN": "nota de curso clínico en planta (no conoces el desenlace final; "
              "no menciones alta ni exitus)", "IA_INTR": "informe de consulta/interconsulta de un servicio"}

# System message, identical for every report and every type (messages[0]).  It (1) states that the content is synthetic,
# (2) restricts the model to the facts in the JSON and forbids negative findings that the facts do not support (several
# of these are re-checked by audit.audit_report: allergies, afebrile vs measured temperature, numbers with units),
# (3) lists the identifiers the model must not produce (re-checked by the PII patterns of the audit), (4) fixes the date
# format to dd/mm/aaaa (an ISO date in the text only triggers the audit warning "iso_date_in_text") and (5) requires a JSON
# object whose keys are exactly the section ids.  audit.audit_prompt does not scan this message (it is a constant).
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

# User message: type description, "- KEY: description" lines, style sentence(s), facts JSON.  "Hechos (JSON):" must stay
# the last block: audit.audit_prompt splits on it and llm.Mock parses everything after it.
USER_TEMPLATE = "Tipo de documento: %s.\nSecciones (clave: contenido):\n%s\n\nEstilo: %s\n\nHechos (JSON):\n%s"
# Style sentences built from the profile.  ABBR_MARKER introduces the comma-separated abbreviation list, which runs to
# the next "." (abbreviations contain no "."); audit.audit_prompt re-checks that list against style.CLINICAL_ABBR.
STYLE_LENGTH = "Longitud total: entre %d y %d palabras; no escribas menos."
STYLE_SENTENCE = "Longitud media de frase: ~%s palabras."
ABBR_MARKER = "Abreviaturas habituales que puedes usar: "
STYLE_ABBR = ABBR_MARKER + "%s."
STYLE_GENERIC = "Extensión moderada: 120-350 palabras en total, frases telegráficas típicas de informe hospitalario."
# Word range of the length sentence: [int(lo * LEN_LO_FACTOR), hi + LEN_HI_SLACK], with (lo, hi) = (p10, p50) of the
# profile, or (p10 // 2, p10) for IR_IMAGE.
LEN_LO_FACTOR = 1.15
LEN_HI_SLACK = 60


def build_messages(kind, facts, profile):
    """Build the chat messages for one report and return ``(messages, keys)``.

    Parameters:
      kind     documentary type, a key of SECTIONS and TYPE_DESCR (KeyError otherwise).
      facts    JSON-serialisable fact sheet from facts.Facts.build (synthetic data only).
      profile  style profile from style.build_profile; only "words", "avg_sentence_words" and "abbreviations" are
               read (with .get, so a partial dict such as {} works and gives the generic style sentence).

    Returns ``messages`` = [system, user] (sent verbatim to the backend, so this is the content that crosses to the
    LLM) and ``keys`` = the section_ids of ``kind`` in template order.  No side effects.

    The user message (USER_TEMPLATE) has four blocks separated by blank lines: the type description, the
    "- KEY: description" list, the style sentence and, last, "Hechos (JSON):" followed by the facts as one-line JSON
    (ensure_ascii=False, insertion order of the dict).  Word range in the style sentence: [int(p10 * LEN_LO_FACTOR),
    p50 + LEN_HI_SLACK] for every type except IR_IMAGE, which uses [int((p10 // 2) * LEN_LO_FACTOR), p10 + LEN_HI_SLACK];
    the same range is given to all other types whatever their number of sections (two for NOTA_CLIN, eight for IA_ALTA).
    """
    secs = SECTIONS[kind]
    style = []
    # Length target from the seed-document word-count aggregates (only present with >= K_MIN seed documents).
    if profile.get("words"):
        lo, hi = profile["words"]["p10"], profile["words"]["p50"]
        # Imaging reports are shorter: half of p10 to p10.
        if kind == "IR_IMAGE":
            lo, hi = lo // 2, lo
        # The lower bound is raised by LEN_LO_FACTOR and the upper bound gets LEN_HI_SLACK words of slack.
        style.append(STYLE_LENGTH % (int(lo * LEN_LO_FACTOR), hi + LEN_HI_SLACK))
    if profile.get("avg_sentence_words"):
        style.append(STYLE_SENTENCE % profile["avg_sentence_words"])
    # Seed-derived tokens cross to the LLM here: allowlisted abbreviations present in >= K_MIN seed documents.
    if profile.get("abbreviations"):
        style.append(STYLE_ABBR % ", ".join(profile["abbreviations"]))
    # No usable profile (fewer than K_MIN seeds, or none): fixed generic style sentence.
    if not style:
        style.append(STYLE_GENERIC)
    user = USER_TEMPLATE % (TYPE_DESCR[kind], "\n".join("- %s: %s" % s for s in secs), " ".join(style),
                            json.dumps(facts, ensure_ascii=False))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}], [s[0] for s in secs]


# Inputs of template_hash: a fixed synthetic fact sheet and two profiles that exercise every branch of the style
# sentence (generic sentence; length, sentence-length and abbreviation sentences).  Changing them changes the hash.
_PROBE_FACTS = {"sonda": "hechos de prueba", "n": 1}
_PROBE_PROFILES = ({}, {"words": {"p10": 100, "p50": 200}, "avg_sentence_words": 10.5, "abbreviations": ["HTA", "ECG"]})


def template_hash():
    """Return a 16-hex-character (64-bit) identifier of the prompt template.

    SHA-256 of the UTF-8 bytes of the JSON of [PROMPT_VERSION, SECTIONS, rendered], where ``rendered`` holds the
    messages build_messages produces for every type with _PROBE_FACTS and each of _PROBE_PROFILES, truncated to 16 hex
    characters.  Because it hashes the rendered prompt, it covers SYSTEM, TYPE_DESCR, USER_TEMPLATE, the style
    sentences and the length arithmetic (LEN_LO_FACTOR, LEN_HI_SLACK, the IR_IMAGE rule) as well as SECTIONS, without
    listing them one by one.  Recorded as ``template_hash`` in every audit record and in run_manifest.json.
    """
    rendered = [build_messages(kind, _PROBE_FACTS, p)[0] for p in _PROBE_PROFILES for kind in sorted(SECTIONS)]
    blob = json.dumps([PROMPT_VERSION, SECTIONS, rendered], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]
