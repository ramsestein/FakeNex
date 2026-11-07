"""Local-only handling of seed documents.

Seed text NEVER leaves this machine. Two uses, both local:
  1. `build_profile`: aggregate style statistics, disclosed to the LLM only above a k-document threshold.
  2. `SeedIndex`: fingerprints used by the leak audit to detect verbatim reuse of seed content.

Inputs: the ``--seeds`` folder (default ``docs_seed/``), read recursively; only ``.txt`` and ``.md`` files are used.
A folder that does not exist, or contains no such files, is treated as "no seeds" without any error or warning: the
profile is then empty (generic style sentence in the prompt) and the seed-based audit rules are skipped.

What leaves this module:
  * build_profile -> dict stored in run_manifest.json (local file, but versioned in data/text/) and read by
    prompts.build_messages.  Only its "words" (p10/p50), "avg_sentence_words" and "abbreviations" fields reach the
    prompt, and all three stay empty unless there are >= k (K_MIN) documents.  "abbreviations" holds tokens copied
    verbatim from the seed text, each present in >= k documents; "headings" (same rule) is stored in the profile but
    not used in any prompt.  "doc_ids" are 64-bit prefixes of SHA-256 digests of the raw seed files.
  * SeedIndex -> kept in memory by pipeline.run and queried by audit.audit_prompt / audit.audit_report.  It holds
    Python hash() values of 6-grams (not the words) and a set of rare tokens (plain strings taken from the seeds).
    Nothing in the package serialises it.

The k threshold limits how many documents a published value must be shared by; it does not filter what the value
is.  ABBR accepts any 2-6 letter upper-case word, so ordinary words from upper-case headings, document-conversion
artefacts and upper-case proper nouns (a centre name, a signing doctor's surname) that occur in >= k documents are
published as "abbreviations" too.  audit.audit_prompt scans the style sentence with case-sensitive patterns, so such
upper-case words are not blocked there.
"""
import hashlib
import json
import re
import statistics
from pathlib import Path

# Minimum number of documents: below it the profile publishes no statistics at all; an abbreviation or heading is
# published only if it occurs in at least this many documents; and in SeedIndex a token found in fewer documents can be
# classed as rare.
K_MIN = 5
# Seed file types (compared case-insensitively).  Other files (.docx, .pdf, .gitkeep, ...) are skipped silently.
SEED_EXT = {".txt", ".md"}
# Word token: starts with an ASCII letter, a character in U+00C0-U+00FF (accented Latin-1 letters; the range also holds
# the symbols × and ÷) or a digit, and continues with those plus "-" and "/".  So "c/8h" and "dd-mm" are single tokens,
# while "." "," ":" "%" "º" "°" "^" and spaces split: "I50.9" -> "I50", "9"; "10^9/L" -> "10", "9/L".
TOKEN = re.compile(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9\-/]*")
# Candidate abbreviation: a whole word of 2-6 upper-case letters (A-Z or U+00C0-U+00DA, which covers Á É Í Ó Ú Ñ Ç and
# also ×; Ü U+00DC is outside the range).  Case-sensitive; digits are not allowed, so "DM2" is not a candidate.  \b is
# Unicode-aware, so "CLÍNICO" (7 letters) does not match while "CLÍNIC" does.  There is no stop-list: "DE", "ALTA" or an
# upper-case surname qualify as much as "HTA".
ABBR = re.compile(r"\b[A-ZÀ-Ú]{2,6}\b")
# Heading line: optional leading whitespace, an upper-case letter, then 3-40 upper-case letters, spaces, "-" or "/", an
# optional trailing ":" and nothing else.  Lines with digits, lower-case letters or other punctuation are not headings.
# The captured text (group 1) can end in spaces; callers strip it.
HEAD = re.compile(r"^\s*([A-ZÀ-Ú][A-ZÀ-Ú \-/]{3,40}):?\s*$")


def read_seeds(seed_dir):
    """Return the seed documents under ``seed_dir`` as a list of {"id", "name", "text"} dicts.

    Walks the folder recursively in sorted path order (so the list order, and therefore doc_ids and the first-document
    attribution of n-grams, is stable).  "id" = first 16 hex characters of SHA-256 of the raw bytes (identical files
    get the same id and are counted twice); "name" = file name (not used by any caller); "text" = UTF-8 decoding with
    invalid bytes replaced.  A missing folder yields [] (Path.rglob does not raise).  Reads files only; no other side
    effects.  Called once by build_profile and once by SeedIndex, so every run reads the seeds twice.
    """
    docs = []
    for f in sorted(Path(seed_dir).rglob("*")):
        if f.is_file() and f.suffix.lower() in SEED_EXT:
            raw = f.read_bytes()
            docs.append({"id": hashlib.sha256(raw).hexdigest()[:16], "name": f.name, "text": raw.decode("utf-8", "replace")})
    return docs


def norm_words(text):
    """Return the TOKEN matches of ``text`` lower-cased.  Shared definition of "word" for the word counts of the profile
    and for the n-grams of SeedIndex, so seed text and LLM output are tokenised the same way."""
    return [w.lower() for w in TOKEN.findall(text)]


def build_profile(seed_dir, k=K_MIN):
    """Build the style profile of the seed documents (the only seed-derived object that feeds a prompt).

    Returns a dict with:
      n_docs, k_threshold, doc_ids  always filled (stored in run_manifest.json; never placed in a prompt);
      words               {"p10", "p50", "p90"} document lengths in norm_words tokens, only if n_docs >= k.  p10 and
                          p90 are order statistics (lengths[int(q * (n - 1))]) and p50 is the median, so each is the exact
                          length of one particular document (with exactly k = 5 documents p10 is the shortest one's
                          length) or, for an even n, the mean of the two middle ones truncated to int;
      avg_sentence_words  mean number of whitespace-separated words per sentence over all documents, sentences being
                          split at ".", "!" or "?" followed by whitespace (a different word definition from TOKEN);
                          only if n_docs >= k;
      headings            HEAD lines present in >= k documents (document frequency); not used in prompts;
      abbreviations       ABBR words present in >= k documents (document frequency), sorted; sent to the LLM;
      note                fixed text.
    With fewer than k documents only the first three fields are filled.  Reads the seed folder; no other side effects.
    """
    docs = read_seeds(seed_dir)
    profile = {"n_docs": len(docs), "k_threshold": k, "doc_ids": [d["id"] for d in docs], "words": None,
               "avg_sentence_words": None, "headings": [], "abbreviations": [],
               "note": "aggregate statistics only; no seed text is included"}
    if not docs:
        return profile
    # Word count of each document, ascending (used for the percentile picks below).
    lengths = sorted(len(norm_words(d["text"])) for d in docs)
    if len(docs) >= k:  # below k, even aggregates could single out a document
        profile["words"] = {"p10": lengths[int(0.1 * (len(lengths) - 1))], "p50": int(statistics.median(lengths)),
                            "p90": lengths[int(0.9 * (len(lengths) - 1))]}
        # Sentence lengths over all documents together (not per-document averages).
        sents = [len(s.split()) for d in docs for s in re.split(r"[.!?]\s", d["text"]) if s.strip()]
        profile["avg_sentence_words"] = round(sum(sents) / max(1, len(sents)), 1)
        # Document frequency: each heading / abbreviation counts once per document (set()), however often it repeats.
        head_df, abbr_df = {}, {}
        for d in docs:
            heads = {m.group(1).strip() for ln in d["text"].splitlines() if (m := HEAD.match(ln))}
            for h in heads:
                head_df[h] = head_df.get(h, 0) + 1
            for a in set(ABBR.findall(d["text"])):
                abbr_df[a] = abbr_df.get(a, 0) + 1
        # k-threshold on content: only strings shared by >= k documents are kept.
        profile["headings"] = sorted(h for h, n in head_df.items() if n >= k)
        profile["abbreviations"] = sorted(a for a, n in abbr_df.items() if n >= k)
    return profile


def profile_hash(profile):
    """Return a 16-hex-character identifier of ``profile``: SHA-256 of its JSON with sorted keys (ASCII-escaped).

    Covers every field, doc_ids and note included, so it changes whenever the seed set changes even below k.  Written as
    style_profile_hash to each audit record and to run_manifest.json.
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
        """Read the seeds under ``seed_dir`` and build the n-gram and rare-token indexes (memory only).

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
