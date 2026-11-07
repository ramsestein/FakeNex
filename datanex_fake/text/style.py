"""Local-only handling of seed documents.

Seed text NEVER leaves this machine. Two uses, both local:
  1. `build_profile`: aggregate style statistics, disclosed to the LLM only above a k-document threshold.
  2. `SeedIndex`: fingerprints used by the leak audit to detect verbatim reuse of seed content.

Inputs: the ``--seeds`` folder (default ``docs_seed/``), read recursively; only ``.txt`` and ``.md`` files are used.
``None`` stands for "no seeds" (pipeline's ``--no-seeds``).  This module does not check that the folder exists (a
missing folder reads as no documents); pipeline.run refuses a ``--seeds`` folder that does not exist, so a misspelt
path no longer disables the profile and the seed-based audit rules silently.

What leaves this module:
  * build_profile -> dict stored in run_manifest.json (local file, but versioned in data/text/) and read by
    prompts.build_messages.  Every value in it is either a count, a k-document aggregate, a single digest of the
    whole seed set, or a string of the public CLINICAL_ABBR allowlist; all of "words", "avg_sentence_words" and
    "abbreviations" reach the prompt, and all three stay empty unless there are >= k (K_MIN) documents.
  * SeedIndex -> kept in memory by pipeline.run and queried by audit.audit_prompt / audit.audit_report.  It holds
    Python hash() values of 6-grams (not the words) and a set of rare tokens (plain strings taken from the seeds).
    Nothing in the package serialises it.

The k threshold limits how many documents a published value must be shared by; it does not filter what the value is.
That is the job of CLINICAL_ABBR: an upper-case word found in >= k seeds is published as an abbreviation only if it
is in that curated list, so upper-case surnames (a signing doctor), ordinary words of upper-case headings ("DE",
"ALTA", "CURSO") and document-conversion artefacts ("PAGE", "BREAK") are never published, however many seeds
contain them.  audit.audit_prompt re-checks the abbreviation sentence of every prompt against the same list.
"""
import hashlib
import json
import re
import statistics
from pathlib import Path

# Minimum number of documents: below it the profile publishes no statistics at all; an abbreviation is published only
# if it occurs in at least this many documents; each published length is the mean of this many documents; and in
# SeedIndex a token found in fewer documents can be classed as rare.
K_MIN = 5
# Seed file types (compared case-insensitively).  Other files (.docx, .pdf, .gitkeep, ...) are skipped silently.
SEED_EXT = {".txt", ".md"}
# Word token: starts with an ASCII letter, a character in U+00C0-U+00FF (accented Latin-1 letters; the range also holds
# the symbols × and ÷) or a digit, and continues with those plus "-" and "/".  So "c/8h" and "dd-mm" are single tokens,
# while "." "," ":" "%" "º" "°" "^" and spaces split: "I50.9" -> "I50", "9"; "10^9/L" -> "10", "9/L".
TOKEN = re.compile(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9\-/]*")
# Candidate abbreviation: a whole word of 2-6 upper-case letters (A-Z or U+00C0-U+00DA, which covers Á É Í Ó Ú Ñ Ç and
# also ×; Ü U+00DC is outside the range).  Case-sensitive; digits are not allowed, so "DM2" is not a candidate.  \b is
# Unicode-aware, so "CLÍNICO" (7 letters) does not match while "CLÍNIC" does.  A candidate is published only if it is
# also in CLINICAL_ABBR.
ABBR = re.compile(r"\b[A-ZÀ-Ú]{2,6}\b")
# Curated allowlist of the abbreviations the style profile may publish (and audit.audit_prompt may let through).  Every
# entry is a Spanish/Catalan clinical abbreviation of 2-6 upper-case letters that ABBR can match; none is an ordinary
# word, a first name or a surname.  Left out on purpose because they double as names: ANA (antinuclear antibodies /
# Ana), EVA (visual analogue scale / Eva), MIR (resident / the surname Mir), BAS (core biopsy / Bas), MAS, ARA, SALA.
# "CLÍNIC" is the name of the real centre the data imitate: by decision of the project owner it is allowed to appear in
# the style profile and in the prompts (audit.PII["real_centre"] also lets the upper-case form pass).  Adding an entry
# here changes which seed words can reach the LLM: only add clinical abbreviations.
CLINICAL_ABBR = frozenset("""
    CLÍNIC
    AAS ACO ACOD ADO AINE ARM ATB BB BIPAP CPAP HBPM IBP IECA NPH
    AC ACR AF AP AR BEG EA EF MC MEG MMII MMSS EEII EESS MVC PC PPCC REG RCP RHA SVA SVB
    FC FR IMC PAD PAS PVC SAT TA TAD TAS
    ACV AIT AVC BAV DLP DM EAP EII EPOC ERC ERGE FA FRA FV HDA HDB HSA HTA HTP HVI IAM IC ICC IRA IRC ITU LES NAC
    RS SAHS SAOS SCA SDRA TCE TEP TVP VHB VHC VIH
    BNP CEA CK CPK CPRE EDA EEG ECG ECO EMG ETE ETT FEVI GGT GOT GPT HB HDL HTO INR LCR LDH LDL PAAF PCR PCT PET PL
    PSA PTH RM RMN RX TAC TACAR TC TP TSH TTPA VCM VSG
    ASA ECOG GCS NIHSS NYHA SOFA
    CVC IOT PICC SNG SV VMI VMNI VVC VVP EV IM IV SC VO
    CAP CCEE HAH SEM UCI UCO URG
    CAR CGD DIG END NEF NEU NML NRL OFT ONC ORL PSQ RHB TRA URO
""".split())


def read_seeds(seed_dir):
    """Return the seed documents under ``seed_dir`` as a list of {"id", "text"} dicts.

    Walks the folder recursively in sorted path order (so the list order, and therefore the first-document attribution
    of n-grams, is stable).  "id" = first 16 hex characters of SHA-256 of the raw bytes (identical files get the same id
    and are counted twice); it stays in memory (SeedIndex) and only enters the published profile through the single
    seed_set_id digest.  "text" = UTF-8 decoding with invalid bytes replaced.  ``None`` or a missing folder yields []
    (Path.rglob does not raise).  Reads files only; no other side effects.  Called once by build_profile and once by
    SeedIndex, so every run reads the seeds twice.
    """
    if seed_dir is None:
        return []
    docs = []
    for f in sorted(Path(seed_dir).rglob("*")):
        if f.is_file() and f.suffix.lower() in SEED_EXT:
            raw = f.read_bytes()
            docs.append({"id": hashlib.sha256(raw).hexdigest()[:16], "text": raw.decode("utf-8", "replace")})
    return docs


def norm_words(text):
    """Return the TOKEN matches of ``text`` lower-cased.  Shared definition of "word" for the word counts of the profile
    and for the n-grams of SeedIndex, so seed text and LLM output are tokenised the same way."""
    return [w.lower() for w in TOKEN.findall(text)]


def _k_quantile(sorted_values, q, k):
    """Length "at quantile q" published as an aggregate of k documents, never as the length of one document.

    ``sorted_values`` ascending, len >= k.  Takes the k consecutive values whose window is centred on the rank
    round(q * (n - 1)) (shifted inwards at both ends) and returns their mean rounded to the nearest 10.  With exactly k
    documents every quantile is the rounded mean of all of them.
    """
    n = len(sorted_values)
    start = min(max(round(q * (n - 1)) - k // 2, 0), n - k)
    return int(round(statistics.mean(sorted_values[start:start + k]), -1))


def build_profile(seed_dir, k=K_MIN):
    """Build the style profile of the seed documents (the only seed-derived object that feeds a prompt).

    Returns a dict with:
      n_docs, k_threshold  always filled (stored in run_manifest.json; never placed in a prompt);
      seed_set_id         16 hex characters of SHA-256 over the sorted document ids, or None without documents.  It
                          identifies the seed set as a whole (provenance) without publishing one digest per document,
                          which would let anyone holding a document test whether it was a seed;
      words               {"p10", "p50"} document lengths in norm_words tokens, only if n_docs >= k.  Each is the mean
                          of the k documents around that quantile, rounded to 10 words (_k_quantile), so no published
                          value is the length of a single document;
      avg_sentence_words  mean number of whitespace-separated words per sentence over all documents, sentences being
                          split at ".", "!" or "?" followed by whitespace (a different word definition from TOKEN);
                          only if n_docs >= k;
      abbreviations       ABBR words that are in CLINICAL_ABBR and present in >= k documents (document frequency),
                          sorted; sent to the LLM;
      note                fixed text.
    All three of words, avg_sentence_words and abbreviations go into the prompt (prompts.build_messages); nothing else
    is computed, so the manifest shows exactly what the prompts can use.  With fewer than k documents they stay empty.
    Reads the seed folder; no other side effects.
    """
    docs = read_seeds(seed_dir)
    ids = sorted(d["id"] for d in docs)
    profile = {"n_docs": len(docs), "k_threshold": k,
               "seed_set_id": hashlib.sha256("\n".join(ids).encode()).hexdigest()[:16] if ids else None,
               "words": None, "avg_sentence_words": None, "abbreviations": [],
               "note": "aggregate statistics and allowlisted abbreviations only; no seed text is included"}
    if len(docs) >= k:  # below k, even aggregates could single out a document
        # Word count of each document, ascending.
        lengths = sorted(len(norm_words(d["text"])) for d in docs)
        profile["words"] = {"p10": _k_quantile(lengths, 0.1, k), "p50": _k_quantile(lengths, 0.5, k)}
        # Sentence lengths over all documents together (not per-document averages).
        sents = [len(s.split()) for d in docs for s in re.split(r"[.!?]\s", d["text"]) if s.strip()]
        profile["avg_sentence_words"] = round(sum(sents) / max(1, len(sents)), 1)
        # Document frequency: each abbreviation counts once per document (set()), however often it repeats; only
        # allowlisted candidates are counted at all.
        abbr_df = {}
        for d in docs:
            for a in set(ABBR.findall(d["text"])) & CLINICAL_ABBR:
                abbr_df[a] = abbr_df.get(a, 0) + 1
        profile["abbreviations"] = sorted(a for a, n in abbr_df.items() if n >= k)
    return profile


def load_profile(path, k=K_MIN):
    """Read a precomputed style profile (pipeline's --style-profile) and return it in the shape of ``build_profile``.

    ``path`` is a JSON file holding either a profile or a whole run_manifest.json (its "style_profile" is used), so the
    aggregates of an earlier run can be reused when its seed documents are no longer on this machine.  The file is
    re-checked with today's rules, whatever produced it: words are kept only as {"p10", "p50"} rounded to 10 words and
    only with n_docs >= k; abbreviations are kept only if they are in CLINICAL_ABBR (so the conversion junk and the
    upper-case words of older profiles, e.g. PAGE, BREAK, DE, ALTA, CURSO, are dropped); every other field (headings,
    p90, per-document ids) is discarded.  seed_set_id is kept, or derived from an older profile's "doc_ids" the way
    build_profile derives it from document ids.  Raises SystemExit with a message for a missing or malformed file.
    """
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        src = obj.get("style_profile", obj)
        n = int(src["n_docs"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SystemExit("error: --style-profile %s is not a style profile or run manifest (%s)" % (path, exc))
    ids = sorted(src.get("doc_ids") or [])
    set_id = src.get("seed_set_id") or (hashlib.sha256("\n".join(ids).encode()).hexdigest()[:16] if ids else None)
    profile = {"n_docs": n, "k_threshold": k, "seed_set_id": set_id, "words": None, "avg_sentence_words": None,
               "abbreviations": [],
               "note": "aggregate statistics and allowlisted abbreviations only, loaded from a precomputed profile; "
                       "no seed text is included"}
    if n >= k:
        w = src.get("words") or {}
        if w.get("p10") and w.get("p50"):
            profile["words"] = {"p10": int(round(float(w["p10"]), -1)), "p50": int(round(float(w["p50"]), -1))}
        if src.get("avg_sentence_words"):
            profile["avg_sentence_words"] = round(float(src["avg_sentence_words"]), 1)
        profile["abbreviations"] = sorted(set(src.get("abbreviations") or []) & CLINICAL_ABBR)
    return profile


def profile_hash(profile):
    """Return a 16-hex-character identifier of ``profile``: SHA-256 of its JSON with sorted keys (ASCII-escaped).

    Covers every field, seed_set_id and note included, so it changes whenever the seed set changes even below k.
    Written as style_profile_hash to each audit record and to run_manifest.json.
    """
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()[:16]


class SeedIndex:
    """Fingerprints of seed content for the leak audit (never serialised, never sent anywhere).

    Attributes:
      n_docs  number of seed documents; the audit skips every seed rule when it is 0.
      ngrams  {hash(6-gram of norm_words tokens): id of the first document (in read_seeds order) that contains it}.
              Python's hash() of a tuple of str is salted per process (PYTHONHASHSEED), so the keys are meaningful
              only inside the process that built them.  64-bit hash collisions are possible but negligible.
      rare    set of lower-cased seed tokens that look like identifiers and occur in fewer than k documents.
    """
    # n-gram size, in norm_words tokens; also reported as seed_ngram_size in run_manifest.json.
    N = 6

    def __init__(self, seed_dir, k=K_MIN):
        """Read the seeds under ``seed_dir`` (None = no seeds) and build the n-gram and rare-token indexes (memory only).

        ``k`` is the document-frequency limit below which an identifier-looking token counts as rare.
        """
        docs = read_seeds(seed_dir)
        self.n_docs = len(docs)
        self.ngrams = {}
        df = {}
        for d in docs:
            w = norm_words(d["text"])
            # Every window of N consecutive tokens; a document shorter than N tokens contributes none.
            for i in range(len(w) - self.N + 1):
                self.ngrams.setdefault(hash(tuple(w[i:i + self.N])), d["id"])
            # Document frequency of the raw (case-preserved) tokens: "AB1234567" and "ab1234567" are counted apart,
            # then merged by .lower() below, so a token can be classed rare although it occurs in k or more documents.
            for t in set(TOKEN.findall(d["text"])):
                df[t] = df.get(t, 0) + 1
        # rare identifying-looking tokens: long digit runs (ids) or long letter+digit codes; dates, years and doses
        # are excluded on purpose (they collide by chance in any clinical text; verbatim reuse is caught by n-grams)
        # Concretely: df < k AND (a run of >= 7 digits anywhere in the token, OR length >= 7 with at least one digit,
        # at least one ASCII letter and no "/").  ISO dates ("2024-01-31") have no 7-digit run and no letter, and
        # doses written with "/" ("1g/8h") are skipped by the "/" rule.
        self.rare = {t.lower() for t, n in df.items() if n < k and (re.search(r"\d{7,}", t) or (
            len(t) >= 7 and re.search(r"\d", t) and re.search(r"[A-Za-z]", t) and "/" not in t))}

    def overlaps(self, text):
        """Return {seed doc id: number of 6-grams of ``text`` found in the index}.

        Each matching window counts once, so a shared phrase of m tokens gives m - 5 hits and a phrase repeated in
        ``text`` is counted every time.  A hit is attributed to the first document that contained the n-gram.  Empty
        dict when nothing matches or ``text`` has fewer than 6 tokens.
        """
        w = norm_words(text)
        hits = {}
        for i in range(len(w) - self.N + 1):
            did = self.ngrams.get(hash(tuple(w[i:i + self.N])))
            if did:
                hits[did] = hits.get(did, 0) + 1
        return hits

    def rare_hits(self, text):
        """Return the sorted distinct lower-cased tokens of ``text`` that belong to the rare set."""
        return sorted({t.lower() for t in TOKEN.findall(text)} & self.rare)
