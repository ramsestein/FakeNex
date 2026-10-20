"""Leak and consistency audit, applied to every prompt (before sending) and every response (before storing)."""
import json
import re

MIN_HITS_FAIL = 3
# value+unit pairs that must come from the facts (days/hours are excluded: rounding and relative phrasing are legitimate)
NUM_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:mg/dl|mg/l|g/dl|mmol/l|ng/ml|ng/l|pg/ml|mmhg|mcg|mg|ui|kg|lpm|rpm|ºc|°c|%|ml)\b")
PII = {
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "url": re.compile(r"https?://|www\.", re.I),
    "phone": re.compile(r"(?<!\d)(?:\+?34[ -]?)?[6-9]\d{2}[ -]?\d{3}[ -]?\d{3}(?!\d)"),
    "dni_nie": re.compile(r"\b(?:\d{8}|[XYZ]\d{7})[- ]?[A-Z]\b"),
    "long_number": re.compile(r"(?<![\d.,])\d{7,}(?![\d.,])"),
    "person_title": re.compile(r"\b(?:Dr|Dra|Dña|Don|Doña|Sr|Sra)\.?\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+"),
    "signature": re.compile(r"\b(?:Fdo|Firmado|Colegiado|Núm\.? ?col)\b", re.I),
    "real_centre": re.compile(r"\b(?:Cl[ií]nic|Hospital\s+[A-ZÁÉÍÓÚ]\w+|Barnacl[ií]nic)\b"),
    "postcode_addr": re.compile(r"\b(?:C/|Calle|Carrer|Avda\.?|Passeig)\s+\w+", re.I),
}
DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})\b")
SEX_WORDS = {"1": ("mujer", "paciente femenina"), "2": ("varón", "paciente masculino", "hombre")}


def iso_variants(iso):
    y, m, d = iso.split("-")
    return {iso, "%s/%s/%s" % (d, m, y), "%s-%s-%s" % (d, m, y), "%s.%s.%s" % (d, m, y), "%d/%d/%s" % (int(d), int(m), y)}


def scan_pii(text, birth_date=None):
    found = [k for k, rx in PII.items() if rx.search(text)]
    if birth_date and any(v in text for v in iso_variants(birth_date)):
        found.append("birth_date")
    return found


def audit_prompt(messages, seed_index, birth_date):
    text = "\n".join(m["content"] for m in messages[1:])
    fails = ["prompt:" + k for k in scan_pii(text.split("Hechos (JSON):")[0])]
    if seed_index.n_docs and seed_index.overlaps(text):
        fails.append("prompt:seed_overlap")
    if birth_date and any(v in text for v in iso_variants(birth_date)):
        fails.append("prompt:birth_date")
    return fails


def audit_report(sections, expected_keys, facts, meta, seed_index):
    fails, warns = [], []
    if list(sections) != list(expected_keys):
        fails.append("sections_mismatch")
    full = "\n".join(str(v) for v in sections.values())
    if not all(isinstance(v, str) and v.strip() for v in sections.values()):
        fails.append("empty_or_non_text_section")
    fails += ["pii:" + k for k in scan_pii(full, meta["birth_date"])]
    # seed reuse (local fingerprints)
    hits = seed_index.overlaps(full) if seed_index.n_docs else {}
    if sum(hits.values()) >= MIN_HITS_FAIL:
        fails.append("seed_overlap:%d_ngrams" % sum(hits.values()))
    elif hits:
        warns.append("seed_overlap_minor:%d_ngrams" % sum(hits.values()))
    rare = seed_index.rare_hits(full) if seed_index.n_docs else []
    if rare:
        fails.append("seed_rare_tokens:%d" % len(rare))
    # dates must come from the facts
    allowed = set()
    for v in _walk(facts):
        if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            allowed |= iso_variants(v)
    stray = [d for d in DATE.findall(full) if d not in allowed]
    if stray:
        warns.append("dates_not_in_facts:%d" % len(stray))
    # consistency with the tables
    low = full.lower()
    facts_txt = json.dumps(facts, ensure_ascii=False).lower()
    if re.search(r"\d{4}-\d{2}-\d{2}", full):
        warns.append("iso_date_in_text")
    if "alerg" in low and "alerg" not in facts_txt:
        fails.append("ungrounded_allergy")
    fact_nums = {_canon(x) for x in re.findall(r"\d+(?:[.,]\d+)?", facts_txt)}
    stray_nums = [m.group(0) for m in NUM_UNIT.finditer(low) if _canon(m.group(1)) not in fact_nums]
    if stray_nums:
        fails.append("number_not_in_facts:" + "|".join(stray_nums[:3]))
    tmax = None
    for v in _walk_items(facts):
        if v[0] == "temperatura_max_C":
            tmax = v[1] if tmax is None else max(tmax, v[1])
    if tmax is not None:
        if re.search(r"afebril|apir[eé]tic|sin fiebre", low) and tmax >= 38:
            fails.append("afebrile_but_tmax_%s" % tmax)
        if re.search(r"(?<!a)(?<!sin )(?<!ausencia de )(?<!no )(?<!sin episodios de )fiebre|(?<!a)febril", low) and tmax < 37.8:
            warns.append("fever_but_tmax_%s" % tmax)
    low_death = re.sub(r"\b(?:sin|no|ni|ning[uú]n|descarta\w*)\s+(?:\w+\s+)?(?:exitus|falleci\w*|defunci\w*)", "", low)
    sex = meta["sex"]
    if sex in SEX_WORDS and any(w in low for w in SEX_WORDS[sex]):
        fails.append("sex_contradiction")
    ep = facts.get("episodio", {})
    died = ep.get("exitus")
    mentions_death = bool(re.search(r"exitus|falleci|defunci", low_death))
    if died is True and not mentions_death:
        fails.append("death_not_mentioned")
    if died is False and mentions_death:
        fails.append("death_contradiction")
    if died is None and mentions_death:
        fails.append("death_unexpected")
    dx = facts.get("diagnostico_principal") or facts.get("diagnostico_clinico") or facts.get("diagnostico_orientacion")
    if dx:
        words = [w for w in re.findall(r"[a-záéíóúñ]{5,}", dx["descripcion"].lower())][:3]
        if dx["codigo"].lower() not in low and words and not any(w[:6] in low for w in words):
            warns.append("principal_dx_not_mentioned")
    return fails, warns


def _canon(x):
    x = x.replace(",", ".")
    if re.fullmatch(r"\d{1,3}\.\d{3}", x):
        x = x.replace(".", "")
    return x.rstrip("0").rstrip(".") if "." in x else x


def _walk_items(o):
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
    if isinstance(o, dict):
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)
    else:
        yield o
