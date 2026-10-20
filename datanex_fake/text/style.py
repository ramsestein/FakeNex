"""Local-only handling of seed documents.

Seed text NEVER leaves this machine. Two uses, both local:
  1. `build_profile`: aggregate style statistics, disclosed to the LLM only above a k-document threshold.
  2. `SeedIndex`: fingerprints used by the leak audit to detect verbatim reuse of seed content.
"""
import hashlib
import json
import re
import statistics
from pathlib import Path

K_MIN = 5
SEED_EXT = {".txt", ".md"}
TOKEN = re.compile(r"[A-Za-zÀ-ÿ0-9][A-Za-zÀ-ÿ0-9\-/]*")
ABBR = re.compile(r"\b[A-ZÀ-Ú]{2,6}\b")
HEAD = re.compile(r"^\s*([A-ZÀ-Ú][A-ZÀ-Ú \-/]{3,40}):?\s*$")


def read_seeds(seed_dir):
    docs = []
    for f in sorted(Path(seed_dir).rglob("*")):
        if f.is_file() and f.suffix.lower() in SEED_EXT:
            raw = f.read_bytes()
            docs.append({"id": hashlib.sha256(raw).hexdigest()[:16], "name": f.name, "text": raw.decode("utf-8", "replace")})
    return docs


def norm_words(text):
    return [w.lower() for w in TOKEN.findall(text)]


def build_profile(seed_dir, k=K_MIN):
    docs = read_seeds(seed_dir)
    profile = {"n_docs": len(docs), "k_threshold": k, "doc_ids": [d["id"] for d in docs], "words": None,
               "avg_sentence_words": None, "headings": [], "abbreviations": [],
               "note": "aggregate statistics only; no seed text is included"}
    if not docs:
        return profile
    lengths = sorted(len(norm_words(d["text"])) for d in docs)
    if len(docs) >= k:  # below k, even aggregates could single out a document
        profile["words"] = {"p10": lengths[int(0.1 * (len(lengths) - 1))], "p50": int(statistics.median(lengths)),
                            "p90": lengths[int(0.9 * (len(lengths) - 1))]}
        sents = [len(s.split()) for d in docs for s in re.split(r"[.!?]\s", d["text"]) if s.strip()]
        profile["avg_sentence_words"] = round(sum(sents) / max(1, len(sents)), 1)
        head_df, abbr_df = {}, {}
        for d in docs:
            heads = {m.group(1).strip() for ln in d["text"].splitlines() if (m := HEAD.match(ln))}
            for h in heads:
                head_df[h] = head_df.get(h, 0) + 1
            for a in set(ABBR.findall(d["text"])):
                abbr_df[a] = abbr_df.get(a, 0) + 1
        profile["headings"] = sorted(h for h, n in head_df.items() if n >= k)
        profile["abbreviations"] = sorted(a for a, n in abbr_df.items() if n >= k)
    return profile


def profile_hash(profile):
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()[:16]


class SeedIndex:
    """Fingerprints of seed content for the leak audit (never serialised, never sent anywhere)."""
    N = 6

    def __init__(self, seed_dir, k=K_MIN):
        docs = read_seeds(seed_dir)
        self.n_docs = len(docs)
        self.ngrams = {}
        df = {}
        for d in docs:
            w = norm_words(d["text"])
            for i in range(len(w) - self.N + 1):
                self.ngrams.setdefault(hash(tuple(w[i:i + self.N])), d["id"])
            for t in set(TOKEN.findall(d["text"])):
                df[t] = df.get(t, 0) + 1
        # rare identifying-looking tokens: long digit runs (ids) or long letter+digit codes; dates, years and doses
        # are excluded on purpose (they collide by chance in any clinical text; verbatim reuse is caught by n-grams)
        self.rare = {t.lower() for t, n in df.items() if n < k and (re.search(r"\d{7,}", t) or (
            len(t) >= 7 and re.search(r"\d", t) and re.search(r"[A-Za-z]", t) and "/" not in t))}

    def overlaps(self, text):
        w = norm_words(text)
        hits = {}
        for i in range(len(w) - self.N + 1):
            did = self.ngrams.get(hash(tuple(w[i:i + self.N])))
            if did:
                hits[did] = hits.get(did, 0) + 1
        return hits

    def rare_hits(self, text):
        return sorted({t.lower() for t in TOKEN.findall(text)} & self.rare)
