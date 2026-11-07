"""Leak and consistency audit, applied to every prompt (before sending) and every response (before storing).

Place in the pipeline (pipeline._work):

  facts -> prompts.build_messages -> audit_prompt ---(empty list)---> backend.complete -> JSON parse
        -> pipeline.normalise_sections -> audit_report ---(no fails)---> row written to clinical_reports_gestor.jsonl

  * audit_prompt runs on the messages immediately before they would cross to the LLM.  Any failure code blocks the
    send: the job gets status "blocked_before_send" and the run's exit code becomes 2.
  * audit_report runs on the parsed sections immediately before they would be saved.  Any failure code means status
    "rejected": the text is not written to the output table (pipeline keeps only the response hash and the failure
    codes, unless --debug-keep-rejected is given).  Warnings are recorded in the audit record and change nothing else.

Inputs: the messages / sections, the fact sheet and local metadata from facts.Facts.build (``meta`` carries the
patient's birth date and sex code, which are never in the prompt), and the style.SeedIndex.  Pure functions: no
files, no network, no state.

All rules are heuristics (regular expressions and substring tests).  Each pattern below documents what it matches and
what it does not; run_manifest.json lists the PII pattern names, the n-gram size and the overlap threshold.
"""
import json
import re

# A response sharing at least this many 6-grams (summed over all seed documents) with the seeds is rejected; 1-2 shared
# 6-grams only give a warning.  Three hits can come from a single run of 8 consecutive tokens copied from a seed.
MIN_HITS_FAIL = 3
# value+unit pairs that must come from the facts (days/hours are excluded: rounding and relative phrasing are legitimate)
# Applied to the lower-cased report text.  Group 1 is the number (integer or decimal with "." or ","); then optional
# whitespace and one unit of the list.  Longer units come first in the alternation (mg/dl before mg).  The trailing \b
# needs a word character after units that end in a non-word character; "%" is the only such unit, so "93 %", "93%."
# and "93 %)" are not matched and percentages are in practice never checked ("93%x" would be).  Units not listed
# (g, x10^9/l, mmol/mol, h, días, ...) are not checked.  In a range such as "0,77-0,81 mg/dl" only the number next to
# the unit (0,81) is checked.
NUM_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mg/dl|mg/l|g/dl|mmol/l|ng/ml|ng/l|pg/ml|mmhg|mcg|mg|ui|kg|lpm|rpm|ºc|°c|%|ml)\b")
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
    # Courtesy or professional title (Dr, Dra, Dña, Don, Doña, Sr, Sra), optional ".", whitespace, then a capitalised
    # word (one upper-case letter followed by lower-case letters).  Case-sensitive: "DR. GARCÍA", "dr. garcía" and bare
    # surnames without a title are not matched.
    "person_title": re.compile(r"\b(?:Dr|Dra|Dña|Don|Doña|Sr|Sra)\.?\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+"),
    # Signature block words as whole words, any case: "Fdo", "Firmado", "Colegiado", "Núm col" / "Núm. col" / "Núm.col".
    "signature": re.compile(r"\b(?:Fdo|Firmado|Colegiado|Núm\.? ?col)\b", re.I),
    # Real centre names.  Case-SENSITIVE (no re.I): matches "Clínic"/"Clinic" as a whole word, "Hospital " followed by a
    # capitalised word ("Hospital Clínic", also any "Hospital Universitario") and "Barnaclínic"/"Barnaclinic".  Not
    # matched: "clínic" in lower case, upper-case forms such as "CLÍNIC" or "HOSPITAL CLÍNIC", and "Clínica" (the \b
    # keeps the ordinary word "clínica" out, in every capitalisation).
    "real_centre": re.compile(r"\b(?:Cl[ií]nic|Hospital\s+[A-ZÁÉÍÓÚ]\w+|Barnacl[ií]nic)\b"),
    # Despite the name, no postal-code pattern: a street-type word ("C/", "Calle", "Carrer", "Avda"/"Avda.", "Passeig"),
    # any case, followed by whitespace and a word.  It also matches the dosing abbreviation "c/ 8 h" ("cada 8 horas")
    # when written with a space after the slash.
    "postcode_addr": re.compile(r"\b(?:C/|Calle|Carrer|Avda\.?|Passeig)\s+\w+", re.I),
}
# Date-like strings: ISO yyyy-mm-dd, or day and month of 1-2 digits and a year of 2-4 digits separated by "/", "." or
# "-" (mixed separators allowed).  It therefore also matches decimal ranges such as "12.5-10.3" (as "12.5-10"); the rule
# that uses it only produces warnings.  Textual dates ("4 de marzo") are not matched.
DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})\b")
# demographics.sex code -> words that CONTRADICT that sex (context: 1 = male, 2 = female; 3 = other and -1 = not reported
# are not checked).  Matched as substrings of the lower-cased text, so plurals ("mujeres") count as well; "la paciente" /
# "el paciente" are not in the lists.
SEX_WORDS = {"1": ("mujer", "paciente femenina"), "2": ("varón", "paciente masculino", "hombre")}


def iso_variants(iso):
    """Return the spellings of an ISO date "yyyy-mm-dd" that the audit recognises.

    {yyyy-mm-dd, dd/mm/yyyy, dd-mm-yyyy, dd.mm.yyyy, d/m/yyyy (no zero padding, "/" only)}.  Two-digit years, unpadded
    "-" / "." forms and textual dates are not produced.  Callers test the variants as substrings, so "4/3/1950" is also
    found inside "14/3/1950".
    """
    y, m, d = iso.split("-")
    return {iso, "%s/%s/%s" % (d, m, y), "%s-%s-%s" % (d, m, y), "%s.%s.%s" % (d, m, y), "%d/%d/%s" % (int(d), int(m), y)}


def scan_pii(text, birth_date=None):
    """Return the names of the PII patterns found in ``text`` (in PII order), plus "birth_date" when ``birth_date``
    (ISO) is given and one of its iso_variants occurs as a substring.  Empty list when nothing is found."""
    found = [k for k, rx in PII.items() if rx.search(text)]
    if birth_date and any(v in text for v in iso_variants(birth_date)):
        found.append("birth_date")
    return found


def audit_prompt(messages, seed_index, birth_date):
    """Pre-send check of the chat messages; a non-empty result blocks the LLM call.

    PRIVACY BOUNDARY: called by pipeline._work on exactly the ``messages`` that backend.complete would send.
    Checks, all prefixed "prompt:":
      * PII patterns, on the part of the user message before "Hechos (JSON):" only (type description, section list
        and the style sentence with the seed-derived abbreviations).  The synthetic facts JSON is not PII-scanned.
      * seed_overlap: any single 6-gram shared with any seed document, anywhere in the user message (facts included);
        stricter than the response threshold.  Skipped when there are no seeds.
      * birth_date: the patient's birth date in any iso_variants spelling anywhere in the user message.
    Not checked here: the system message (messages[0], a constant), seed rare tokens, and the consistency rules of
    audit_report.  The real_centre and person_title patterns are case-sensitive (see PII), so upper-case words in the
    style sentence pass.

    Parameters: messages from prompts.build_messages; seed_index a style.SeedIndex; birth_date ISO string from meta.
    Returns the list of failure codes (empty = may be sent).
    """
    # User message(s) only; with build_messages there is exactly one.
    text = "\n".join(m["content"] for m in messages[1:])
    fails = ["prompt:" + k for k in scan_pii(text.split("Hechos (JSON):")[0])]
    # overlaps() returns a dict; any non-empty dict (at least one shared 6-gram) blocks.
    if seed_index.n_docs and seed_index.overlaps(text):
        fails.append("prompt:seed_overlap")
    # Birth date over the whole user message, facts included (scan_pii above was called without it).
    if birth_date and any(v in text for v in iso_variants(birth_date)):
        fails.append("prompt:birth_date")
    return fails


def audit_report(sections, expected_keys, facts, meta, seed_index):
    """Pre-save check of one parsed LLM response; any failure means the report is rejected and not written.

    Parameters:
      sections       {section_id: text} as returned by pipeline.normalise_sections.
      expected_keys  section_ids from prompts.build_messages.
      facts          the fact sheet that was sent in the prompt (grounding reference).
      meta           local metadata from facts.Facts.build; "birth_date" (ISO) and "sex" (code) are used.
      seed_index     style.SeedIndex.
    Returns ``(fails, warns)``, two lists of short codes (some carry a count or a value after ":" or "_").

    Failure rules (in order of evaluation):
      sections_mismatch          key names/order differ from expected_keys.  normalise_sections always returns exactly
                                 expected_keys in order, so inside the pipeline this cannot fire (it can when the function
                                 is called directly, as in the tests).
      empty_or_non_text_section  a value is not a str or is blank.
      pii:<name>                 scan_pii over all sections joined with "\\n", patient birth date included.
      seed_overlap:<n>_ngrams    >= MIN_HITS_FAIL shared 6-grams in total (1-2 -> warning seed_overlap_minor).
      seed_rare_tokens:<n>       any rare seed token appears in the text.
      ungrounded_allergy         the substring "alerg" is in the text but not in the facts.  Accented forms
                                 ("alérgico", "alérgica") do not contain "alerg" and are not caught.
      number_not_in_facts:<..>   a NUM_UNIT number is not among the numbers of the facts JSON (first 3 matches quoted).
      afebrile_but_tmax_<t>      afebrile wording while some temperatura_max_C in the facts is >= 38.
      sex_contradiction          a SEX_WORDS word contradicting demographics.sex.
      death_not_mentioned / death_contradiction / death_unexpected
                                 mention of death vs episodio.exitus (True / False / absent).
    Warning rules: seed_overlap_minor, dates_not_in_facts, iso_date_in_text, fever_but_tmax_<t>,
    principal_dx_not_mentioned.  Without seeds (n_docs == 0) the three seed rules are skipped.
    """
    fails, warns = [], []
    if list(sections) != list(expected_keys):
        fails.append("sections_mismatch")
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
    if "alerg" in low and "alerg" not in facts_txt:
        fails.append("ungrounded_allergy")
    # Every number anywhere in the facts JSON (lab values, vitals, ages, stay length, and also code and date fragments
    # such as "18.9" from "J18.9" or "2025" from a date), canonicalised.  Permissive by design: a number is accepted if
    # it occurs anywhere in the facts, whatever field it belongs to.
    fact_nums = {_canon(x) for x in re.findall(r"\d+(?:[.,]\d+)?", facts_txt)}
    stray_nums = [m.group(0) for m in NUM_UNIT.finditer(low) if _canon(m.group(1)) not in fact_nums]
    if stray_nums:
        # The failure code quotes up to three matched snippets ("180 mg") of the rejected text.
        fails.append("number_not_in_facts:" + "|".join(stray_nums[:3]))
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
    # Remove negated death mentions before looking for death words: a negator ("sin", "no", "ni", "ningún",
    # "descarta...") followed by at most ONE other word and then exitus / falleci... / defunci....  Longer negations
    # ("no se produjo exitus", "sin riesgo de fallecimiento") are left in place and count as mentions.
    low_death = re.sub(r"\b(?:sin|no|ni|ning[uú]n|descarta\w*)\s+(?:\w+\s+)?(?:exitus|falleci\w*|defunci\w*)", "", low)
    sex = meta["sex"]
    if sex in SEX_WORDS and any(w in low for w in SEX_WORDS[sex]):
        fails.append("sex_contradiction")
    # episodio.exitus is True/False in the IA_ALTA and IQ fact sheets (from adm_disch END = "Exitus") and absent (None)
    # in the others (IR_IMAGE, IA_VAL_INI, NOTA_CLIN, IA_INTR), where any un-negated death mention is rejected.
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


def _canon(x):
    """Canonical text form of a number for the number_not_in_facts comparison.

    "," becomes "."; a value shaped like "d.ddd" .. "ddd.ddd" is read as a thousands separator and the point removed
    ("1.200" -> "1200"; this also turns "0,150" into "0150", which then matches no fact); otherwise trailing zeros and a
    trailing point of a decimal are removed ("38.40" -> "38.4", "237.0" -> "237").  Integers are returned unchanged.
    """
    x = x.replace(",", ".")
    if re.fullmatch(r"\d{1,3}\.\d{3}", x):
        x = x.replace(".", "")
    return x.rstrip("0").rstrip(".") if "." in x else x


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
