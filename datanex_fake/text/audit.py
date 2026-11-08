"""Leak and consistency audit, applied to every prompt (before sending) and every response (before storing).

Place in the pipeline (pipeline._work):

  facts -> prompts.build_messages -> audit_prompt ---(empty list)---> backend.complete -> JSON parse
        -> pipeline.normalise_sections -> audit_report ---(no fails)---> row written to clinical_reports_gestor.jsonl

  * audit_prompt runs on the messages immediately before they would cross to the LLM.  Any failure code blocks the
    send: the job gets status "blocked_before_send" and the run's exit code becomes 2.
  * audit_report runs on the parsed sections immediately before they would be saved.  Any failure code means status
    "rejected": the text is not written to the output table (pipeline keeps only the response hash and the failure
    codes, unless --debug-keep-rejected is given).  Warnings are recorded in the audit record and change nothing else.

Failure and warning codes are rule names, optionally followed by a count or by a value taken from the facts (e.g.
"seed_overlap:4_ngrams", "number_not_in_facts:2", "afebrile_but_tmax_38.4"); they never quote text of the report, so
the audit record of a rejected report holds no part of its text.

Inputs: the messages / sections, the fact sheet and local metadata from facts.Facts.build (``meta`` carries the
patient's birth date and sex code, which are never in the prompt), and the style.SeedIndex.  Pure functions: no
files, no network, no state.

All rules are heuristics (regular expressions and substring tests).  Each pattern below documents what it matches and
what it does not; run_manifest.json lists the PII pattern names, the n-gram size and the overlap threshold.
"""
import json
import re

from .prompts import ABBR_MARKER
from .style import CLINICAL_ABBR

# A response sharing at least this many 6-grams (summed over all seed documents) with the seeds is rejected; 1-2 shared
# 6-grams only give a warning.  Three hits can come from a single run of 8 consecutive tokens copied from a seed.
MIN_HITS_FAIL = 3
# value+unit pairs that must come from the facts (days/hours are excluded: rounding and relative phrasing are legitimate)
# Applied to the lower-cased report text.  Group 1 is the number (integer or decimal with "." or ","); then optional
# whitespace and one unit of the list.  Longer units come first in the alternation (mg/dl before mg).  The unit must not
# be followed by a word character ((?!\w), not \b, so that "%" -- the only unit that ends in a non-word character -- is
# matched in "93 %", "93%." and "93 %)" as well).  Units not listed (g, x10^9/l, mmol/mol, h, días, ...) are not
# checked.  In a range such as "0,77-0,81 mg/dl" only the number next to the unit (0,81) is checked.
NUM_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mg/dl|mg/l|g/dl|mmol/l|ng/ml|ng/l|pg/ml|mmhg|mcg|mg|ui|kg|lpm|rpm|ºc|°c|%|ml)(?!\w)")
# Pieces of person_title.  _NAME: a capitalised word (upper-case letter + lower-case letters) or an all-capitals word
# of >= 2 letters.  _CAPNAME: the capitalised form only.
_NAME = r"(?:[A-ZÁÉÍÓÚÑÜ][a-záéíóúñü]+|[A-ZÁÉÍÓÚÑÜ]{2,}\b)"
_CAPNAME = r"[A-ZÁÉÍÓÚÑÜ][a-záéíóúñü]+"
# PII patterns.  Each one is searched anywhere in the text; one match adds the pattern's name to the failure list.
PII = {
    # local part of word characters / "." / "+" / "-", "@", a domain label, "." and the rest.  No TLD validation.
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    # "http://", "https://" or "www." anywhere, any case.  Bare domains ("example.com") are not matched.
    "url": re.compile(r"https?://|www\.", re.I),
    # Spanish 9-digit number starting with 6-9 (mobile 6/7, landline 8/9), optional "+34"/"34" prefix, optional single
    # space or "-" between 3-3-3 groups, not glued to other digits.  Not matched: "." separators ("612.345.678") and
    # 2-3-2-2 groupings ("93 123 45 67").
    "phone": re.compile(r"(?<!\d)(?:\+?34[ -]?)?[6-9]\d{2}[ -]?\d{3}[ -]?\d{3}(?!\d)"),
    # DNI (8 digits) or NIE (X/Y/Z + 7 digits), optional "-" or space, one upper-case letter, as a whole word.
    # Case-sensitive (a lower-case control letter is not matched); the control letter is not validated.
    "dni_nie": re.compile(r"\b(?:\d{8}|[XYZ]\d{7})[- ]?[A-Z]\b"),
    # Any run of 7 or more digits not adjacent to a digit, "." or "," (history numbers, CIP, phone numbers without
    # spaces).  The neighbour exclusion keeps decimals and dot/comma-grouped thousands from matching.
    "long_number": re.compile(r"(?<![\d.,])\d{7,}(?![\d.,])"),
    # A courtesy or professional title (Dr, Dra, Dña, Doña, Don, Sr, Sra) as a whole word followed by a name, in three
    # spellings: title case ("Dr", "Dra.") + "." and/or spaces + _NAME ("Dr. García", "Dr.García", "Dra GARCÍA");
    # all capitals ("DR", "DRA.") + "." + optional spaces + _NAME, or + spaces + _CAPNAME ("DR. GARCIA", "DRA. PÉREZ",
    # "SR Martínez"); lower case "dr." / "dra." with the full stop + _NAME ("dr. García").  Case-sensitive on purpose,
    # so that a title has to be written as a title: "Dr de guardia", "SRA renal", "bloqueo del SRA CON IECA" (no full
    # stop before an all-capitals word), "drenaje por la DRA" and words that only start with the letters ("DRENAJE",
    # "DONEPEZILO") are not matched.  Bare surnames without a title are not matched either.
    "person_title": re.compile(r"\b(?:(?:Dra|Dr|Doña|Dña|Don|Sra|Sr)(?:\.\s*|\s+)" + _NAME
                               + r"|(?:DRA|DR|DOÑA|DÑA|DON|SRA|SR)(?:\.\s*" + _NAME + r"|\s+" + _CAPNAME + r")"
                               + r"|(?:dra|dr)\.\s*" + _NAME + r")"),
    # Signature block words as whole words, any case: "Fdo", "Firmado", "Colegiado", "Núm col" / "Núm. col" / "Núm.col".
    "signature": re.compile(r"\b(?:Fdo|Firmado|Colegiado|Núm\.? ?col)\b", re.I),
    # Real centre names.  Case-SENSITIVE (no re.I): matches "Clínic"/"Clinic" as a whole word, "Hospital " followed by a
    # capitalised word ("Hospital Clínic", also any "Hospital Universitario") and "Barnaclínic"/"Barnaclinic".  The
    # upper-case forms ("CLÍNIC", "HOSPITAL CLÍNIC") pass ON PURPOSE, by decision of the project owner: the centre the
    # data imitate may be named in capitals, as it is in the style profile (style.CLINICAL_ABBR) and in the prompts.
    # Also not matched: "clínic" in lower case, and "Clínica" (the \b keeps the ordinary word "clínica" out, in every
    # capitalisation).
    "real_centre": re.compile(r"\b(?:Cl[ií]nic|Hospital\s+[A-ZÁÉÍÓÚ]\w+|Barnacl[ií]nic)\b"),
    # Street addresses and postal codes (the name is historical; the code is kept for continuity of the audit
    # records).  Any case: "Calle", "Carrer", "Avda"/"Avda.", "Passeig" + whitespace + a word; "C/" + optional spaces +
    # a word that starts with an upper-case letter ("C/ Villarroel", "c/Mallorca"), so that the dosing abbreviation
    # "c/" = "cada" ("c/ 8 h", "c/8h", "c/día") is not taken for a street; and "CP" / "C.P." + optional ":" and spaces
    # + 5 digits.
    "postcode_addr": re.compile(r"\b(?:(?:Calle|Carrer|Avda\.?|Passeig)\s+\w+|C/\s*(?-i:[A-ZÁÉÍÓÚÑ])\w*|C\.?P\.?:?\s*\d{5}\b)",
                                re.I),
}
# Date-like strings: ISO yyyy-mm-dd, or day and month of 1-2 digits and a year of 2-4 digits separated by "/", "." or
# "-" (mixed separators allowed).  It therefore also matches decimal ranges such as "12.5-10.3" (as "12.5-10"); the rule
# that uses it only produces warnings.  Textual dates ("4 de marzo") are not matched.
DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})\b")
# demographics.sex code -> words that CONTRADICT that sex (context: 1 = male, 2 = female; 3 = other and -1 = not reported
# are not checked).  Matched as substrings of the lower-cased text, so plurals ("mujeres") count as well; "la paciente" /
# "el paciente" are not in the lists.
SEX_WORDS = {"1": ("mujer", "paciente femenina"), "2": ("varón", "paciente masculino", "hombre")}
# Negated death mentions, removed before looking for death words: a negator ("sin", "no", "ni", "ningún",
# "descarta...") followed by up to four words of _NEG_FILLER and then exitus / falleci... / defunci....  The filler
# words are auxiliaries and nouns that keep the negation on the death word ("no se produjo exitus", "no se ha
# producido el exitus", "sin riesgo de fallecimiento", "no consta exitus").  Any other word in between breaks the
# negation, so causal phrases that state the death ("no procede seguimiento por exitus", "no procede tratamiento dado
# el exitus") still count as mentions.
_NEG_FILLER = (r"(?:se|ha|han|hubo|hay|haya|produjo|produce|producido|registra|registran|registró|registraron|registrado|"
               r"consta|constan|objetiva|objetivó|presenta|presentó|evidencia|evidenció|ocurre|ocurrió|signos|datos|"
               r"riesgo|peligro|de|del|el|la|un)")
NEG_DEATH = re.compile(r"\b(?:sin|no|ni|ning[uú]n|descarta\w*)\s+(?:%s\s+){0,4}(?:exitus|falleci\w*|defunci\w*)" % _NEG_FILLER)


def iso_variants(iso):
    """Return the spellings of an ISO date "yyyy-mm-dd" that the audit recognises.

    {yyyy-mm-dd, dd/mm/yyyy, dd-mm-yyyy, dd.mm.yyyy, d/m/yyyy (no zero padding, "/" only)}.  Two-digit years, unpadded
    "-" / "." forms and textual dates are not produced.  has_date tests them with digit boundaries.
    """
    y, m, d = iso.split("-")
    return {iso, "%s/%s/%s" % (d, m, y), "%s-%s-%s" % (d, m, y), "%s.%s.%s" % (d, m, y), "%d/%d/%s" % (int(d), int(m), y)}


def has_date(text, iso):
    """True if one of the iso_variants of ``iso`` occurs in ``text`` not glued to other digits.

    The digit look-arounds keep "4/3/1950" from being found inside "14/3/1950" (or "1950-03-04" inside "11950-03-045").
    """
    return any(re.search(r"(?<!\d)%s(?!\d)" % re.escape(v), text) for v in iso_variants(iso))


def scan_pii(text, birth_date=None):
    """Return the names of the PII patterns found in ``text`` (in PII order), plus "birth_date" when ``birth_date``
    (ISO) is given and has_date finds it.  Empty list when nothing is found."""
    found = [k for k, rx in PII.items() if rx.search(text)]
    if birth_date and has_date(text, birth_date):
        found.append("birth_date")
    return found


def audit_prompt(messages, seed_index, birth_date):
    """Pre-send check of the chat messages; a non-empty result blocks the LLM call.

    PRIVACY BOUNDARY: called by pipeline._work on exactly the ``messages`` that backend.complete would send.
    Checks, all prefixed "prompt:":
      * PII patterns, on the part of the user message before "Hechos (JSON):" only (type description, section list
        and the style sentence with the seed-derived abbreviations).  The synthetic facts JSON is not PII-scanned.
      * abbreviation_not_allowlisted: an entry of the abbreviation list (after prompts.ABBR_MARKER) that is not in
        style.CLINICAL_ABBR.  style.build_profile only produces allowlisted entries, so this is a second line of
        defence against an upper-case surname reaching the LLM through a profile built some other way.
      * seed_overlap: any single 6-gram shared with any seed document, anywhere in the user message (facts included);
        stricter than the response threshold.  Skipped when there are no seeds.
      * birth_date: the patient's birth date in any iso_variants spelling anywhere in the user message (has_date).
    Not checked here: the system message (messages[0], a constant), seed rare tokens, and the consistency rules of
    audit_report.  Upper-case "CLÍNIC" passes on purpose (see PII["real_centre"]).

    Parameters: messages from prompts.build_messages; seed_index a style.SeedIndex; birth_date ISO string from meta.
    Returns the list of failure codes (empty = may be sent).
    """
    # User message(s) only; with build_messages there is exactly one.
    text = "\n".join(m["content"] for m in messages[1:])
    head = text.split("Hechos (JSON):")[0]
    fails = ["prompt:" + k for k in scan_pii(head)]
    if ABBR_MARKER in head:
        listed = head.split(ABBR_MARKER, 1)[1].split(".", 1)[0]
        if any(a.strip() not in CLINICAL_ABBR for a in listed.split(",")):
            fails.append("prompt:abbreviation_not_allowlisted")
    # overlaps() returns a dict; any non-empty dict (at least one shared 6-gram) blocks.
    if seed_index.n_docs and seed_index.overlaps(text):
        fails.append("prompt:seed_overlap")
    # Birth date over the whole user message, facts included (scan_pii above was called without it).
    if birth_date and has_date(text, birth_date):
        fails.append("prompt:birth_date")
    return fails


def audit_report(sections, facts, meta, seed_index):
    """Pre-save check of one parsed LLM response; any failure means the report is rejected and not written.

    Parameters:
      sections       {section_id: text} as returned by pipeline.normalise_sections (which already guarantees exactly
                     the expected section ids, in template order).
      facts          the fact sheet that was sent in the prompt (grounding reference).
      meta           local metadata from facts.Facts.build; "birth_date" (ISO) and "sex" (code) are used.
      seed_index     style.SeedIndex.
    Returns ``(fails, warns)``, two lists of short codes.  A code is a rule name, optionally followed by a count or by
    a value from the facts; no code quotes text of the report.

    Failure rules (in order of evaluation):
      empty_or_non_text_section  a value is not a str or is blank.
      pii:<name>                 scan_pii over all sections joined with "\\n", patient birth date included.
      seed_overlap:<n>_ngrams    >= MIN_HITS_FAIL shared 6-grams in total (1-2 -> warning seed_overlap_minor).
      seed_rare_tokens:<n>       any rare seed token appears in the text.
      ungrounded_allergy         "alerg" / "alérg" (alergia, alérgico, alérgica, ...) is in the text but not in the facts.
      number_not_in_facts:<n>    n NUM_UNIT numbers (percentages included) are not among the numbers of the facts JSON.
      afebrile_but_tmax_<t>      afebrile wording while some temperatura_max_C in the facts is >= 38.
      sex_contradiction          a SEX_WORDS word contradicting demographics.sex.
      death_not_mentioned / death_contradiction / death_unexpected
                                 mention of death (outside NEG_DEATH negations) vs episodio.exitus (True / False /
                                 absent).
    Warning rules: seed_overlap_minor, dates_not_in_facts, iso_date_in_text, fever_but_tmax_<t>,
    principal_dx_not_mentioned.  Without seeds (n_docs == 0) the three seed rules are skipped.
    """
    fails, warns = [], []
    # Whole report as one string; str() so that a non-text value does not crash the remaining rules.
    full = "\n".join(str(v) for v in sections.values())
    if not all(isinstance(v, str) and v.strip() for v in sections.values()):
        fails.append("empty_or_non_text_section")
    fails += ["pii:" + k for k in scan_pii(full, meta["birth_date"])]
    # seed reuse (local fingerprints)
    # Total over all seed documents: hits spread over several documents add up.
    hits = seed_index.overlaps(full) if seed_index.n_docs else {}
    if sum(hits.values()) >= MIN_HITS_FAIL:
        fails.append("seed_overlap:%d_ngrams" % sum(hits.values()))
    elif hits:
        warns.append("seed_overlap_minor:%d_ngrams" % sum(hits.values()))
    # One rare token is enough to reject.
    rare = seed_index.rare_hits(full) if seed_index.n_docs else []
    if rare:
        fails.append("seed_rare_tokens:%d" % len(rare))
    # dates must come from the facts
    # Allowed = every spelling (iso_variants) of every ISO-date string anywhere in the facts; strings with a time part
    # are not full matches and contribute nothing.  Each DATE match outside that set counts; warning only.
    allowed = set()
    for v in _walk(facts):
        if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            allowed |= iso_variants(v)
    stray = [d for d in DATE.findall(full) if d not in allowed]
    if stray:
        warns.append("dates_not_in_facts:%d" % len(stray))
    # consistency with the tables
    low = full.lower()
    # The facts as lower-cased JSON text: the reference for the substring and number rules below.
    facts_txt = json.dumps(facts, ensure_ascii=False).lower()
    # The system prompt asks for dd/mm/aaaa; an ISO date in the text is only a warning.
    if re.search(r"\d{4}-\d{2}-\d{2}", full):
        warns.append("iso_date_in_text")
    # "alerg" with or without the accent: alergia, alergias, alérgico, alérgica, alergeno...
    if re.search(r"al[eé]rg", low) and not re.search(r"al[eé]rg", facts_txt):
        fails.append("ungrounded_allergy")
    # Every number anywhere in the facts JSON (lab values, vitals, ages, stay length, and also code and date fragments
    # such as "18.9" from "J18.9" or "2025" from a date), in every _readings form.  Permissive by design: a number is
    # accepted if one of its readings occurs anywhere in the facts, whatever field it belongs to.
    fact_nums = set().union(*(_readings(x) for x in re.findall(r"\d+(?:[.,]\d+)?", facts_txt)))
    stray_nums = [m for m in NUM_UNIT.finditer(low) if not _readings(m.group(1)) & fact_nums]
    if stray_nums:
        # Only the count: the offending values are text of the rejected report (see the module docstring).
        fails.append("number_not_in_facts:%d" % len(stray_nums))
    # Highest temperatura_max_C anywhere in the facts (IA_ALTA has two vitals blocks; other types at most one).
    tmax = None
    for v in _walk_items(facts):
        if v[0] == "temperatura_max_C":
            tmax = v[1] if tmax is None else max(tmax, v[1])
    # Both temperature rules need a measured temperature: without one, "afebril" or "fiebre" is not checked at all.
    if tmax is not None:
        # "afebril", "apirético/a", "sin fiebre" while the maximum is >= 38 ºC.
        if re.search(r"afebril|apir[eé]tic|sin fiebre", low) and tmax >= 38:
            fails.append("afebrile_but_tmax_%s" % tmax)
        # "fiebre" not directly preceded by a negation ("sin ", "no ", "ausencia de ", "sin episodios de ") or by "a",
        # or "febril" not preceded by "a" (which excludes "afebril"; "subfebril" still counts), while the maximum is
        # below 37.8 ºC.  Fixed-width look-behinds: negations further away ("no ha presentado fiebre") still count.
        if re.search(r"(?<!a)(?<!sin )(?<!ausencia de )(?<!no )(?<!sin episodios de )fiebre|(?<!a)febril", low) and tmax < 37.8:
            warns.append("fever_but_tmax_%s" % tmax)
    low_death = NEG_DEATH.sub("", low)
    sex = meta["sex"]
    if sex in SEX_WORDS and any(w in low for w in SEX_WORDS[sex]):
        fails.append("sex_contradiction")
    # episodio.exitus is True/False in the IA_ALTA fact sheet (from adm_disch END = "Exitus") and absent (None) in the
    # others (IQ, IR_IMAGE, IA_VAL_INI, NOTA_CLIN, IA_INTR), which describe a moment before the outcome; there any
    # un-negated death mention is rejected.
    ep = facts.get("episodio", {})
    died = ep.get("exitus")
    mentions_death = bool(re.search(r"exitus|falleci|defunci", low_death))
    if died is True and not mentions_death:
        fails.append("death_not_mentioned")
    if died is False and mentions_death:
        fails.append("death_contradiction")
    if died is None and mentions_death:
        fails.append("death_unexpected")
    # Principal / clinical / orientation diagnosis, whichever the type's fact sheet has.  Mentioned = the code appears,
    # or the first 6 letters of one of the first three words of >= 5 letters of its description appear.  Warning only.
    dx = facts.get("diagnostico_principal") or facts.get("diagnostico_clinico") or facts.get("diagnostico_orientacion")
    if dx:
        words = [w for w in re.findall(r"[a-záéíóúñ]{5,}", dx["descripcion"].lower())][:3]
        if dx["codigo"].lower() not in low and words and not any(w[:6] in low for w in words):
            warns.append("principal_dx_not_mentioned")
    return fails, warns


def _readings(x):
    """Canonical text forms of a number for the number_not_in_facts comparison (a set of one or two strings).

    "," becomes "."; then trailing zeros and a trailing point of a decimal are removed ("38.40" -> "38.4", "237.0" ->
    "237", "0,150" -> "0.15"); integers are kept unchanged.  A value shaped like "d.ddd" .. "ddd.ddd" whose integer part
    does not start with 0 is ambiguous (Spanish thousands separator or a decimal written with trailing zeros), so both
    readings are returned: "1.200" -> {"1.2", "1200"}.
    """
    x = x.replace(",", ".")
    out = {x.rstrip("0").rstrip(".") if "." in x else x}
    if re.fullmatch(r"[1-9]\d{0,2}\.\d{3}", x):
        out.add(x.replace(".", ""))
    return out


def _walk_items(o):
    """Yield (key, value) for every non-container value inside nested dicts/lists (keys of the innermost dict).
    Scalars directly inside a list have no key and are skipped."""
    if isinstance(o, dict):
        for k, v in o.items():
            if isinstance(v, (dict, list)):
                yield from _walk_items(v)
            else:
                yield (k, v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_items(v)


def _walk(o):
    """Yield every leaf value (including None) of nested dicts/lists; a non-container argument is yielded itself."""
    if isinstance(o, dict):
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)
    else:
        yield o
