"""Free-text columns for databases described by another context document (the ``llm`` rule).

    python -m datanex_fake.text.generic --context my_hospital.md --data out_mine --out out_mine_text \\
        [--backend deepseek|openai|mock] [--model M] [--base-url URL] [--limit N] [--seeds DIR] [--seed N]

A column whose Synthetic rule is ``llm`` is left empty by the generator. This command fills it, in place, in
``<data>/<table>.csv``: for every row of such a table, a language model writes the text that the column's Description
asks for (the Description is the instruction, in the language you want the text in), from a fact sheet built from the
generated tables of that row's root entity.

Fact sheet
----------
The root table is the one with ``rows=patients`` (else the first table without a parent that has a one-column primary
key); its key must be a column of the text table (copy it with ``parent(...)``). The facts are the root row and every
row of the tables under the root that carries the same root key and is dated on or before the text row's date (the first
date / timestamp column of each table; rows of undated tables are all included), the MAX_ROWS most recent per table.
Columns are labelled with their Description from the document; identifiers (one-column primary keys, the root key),
other llm columns and empty values are left out. The rows of the text row's parent (for example its visit) are marked
"current". The text row's own non-text columns (for example a note type) are given as document fields.

Privacy and audit
-----------------
Everything sent is synthetic output of the generator. Before sending, the instruction and document fields are scanned
for personal-data patterns (audit.scan_pii) and, with ``--seeds``, the whole message for any 6-gram shared with a seed
document; before saving, the reply is scanned the same way (3 or more shared 6-grams reject it). A rejected or
unparsable reply is retried up to MAX_CALLS times per row. ``<out>/text_audit.jsonl`` records one line per row (status,
failure codes, hashes of prompt and reply, backend and model; never the text of the seeds), and ``<out>/text_manifest.json``
the run. The clinical consistency checks of the DataNex text phase (sex, death, temperature...) do not apply here.
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import random
import sys
from collections import OrderedDict
from pathlib import Path

from .. import rules as R
from ..compose import is_tabular, parent_of, root_table
from ..schema import base_type
from ..spec import parse_spec
from . import audit
from .llm import DeepSeek, OpenAICompatible

MAX_ROWS = 15  # rows per table in a fact sheet (the most recent first)
MAX_CALLS = 3  # LLM calls per text row (first call + retries after a rejected or unparsable reply)
FACTS_MARKER = "Facts (JSON):"
SYSTEM = ("You write synthetic clinical documentation for a test database. Use only the facts given; do not invent "
          "people's names, identifiers, addresses, phone numbers or dates of birth. Write in the language of the "
          "instruction. Answer with a JSON object {\"text\": \"...\"} and nothing else.")
sha = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest() if isinstance(s, str) else None


class TextSpecError(ValueError):
    """The document cannot be used for the generic text phase (no llm column, no root key in the text table...)."""


class Mock:
    """Offline, deterministic backend: the instruction and a few facts, as a JSON reply (tests and dry runs)."""
    name = "mock"
    model = "mock"
    deterministic = True

    def complete(self, messages):
        user = messages[-1]["content"]
        head, _, facts = user.partition(FACTS_MARKER)
        instruction = head.split("\n", 1)[0].replace("Instruction:", "").strip()
        try:
            data = json.loads(facts)
        except ValueError:
            data = {}
        parts = []
        for table, rows in data.items():
            if rows:
                first = rows[0]
                parts.append("%s: %s" % (table, ", ".join("%s %s" % kv for kv in list(first.items())[:3])))
        return json.dumps({"text": "%s. %s." % (instruction, "; ".join(parts[:4]))}, ensure_ascii=False), {}


def _date_column(tspec):
    for c in tspec.columns:
        if base_type(c.type) in ("date", "timestamp"):
            return c.name
    return None


def _parse_when(v):
    if not v:
        return None
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(v, f)
        except ValueError:
            pass
    return None


class Plan:
    """What the document says about its text columns and the facts that feed them."""

    def __init__(self, spec):
        self.spec = OrderedDict((n, t) for n, t in spec.items() if is_tabular(t))
        self.root = root_table(self.spec)
        if self.root is None:
            raise TextSpecError("the document has no root table (rows=patients)")
        self.root_key = self.spec[self.root].primary_keys[0]
        self.parent = parent_of(self.spec)
        self.llm = OrderedDict()  # table -> [llm columns]
        for t in self.spec.values():
            cols = []
            for c in t.columns:
                try:
                    r = R.parse_rule(c.rule)
                except R.RuleError:
                    continue
                if r is not None and r.term == "sim":
                    r = r.fallback
                if r is not None and r.term == "llm":
                    cols.append(c.name)
            if cols:
                if self.root_key not in t.names:
                    raise TextSpecError("%s has llm columns but no %s column to find its facts" % (t.name, self.root_key))
                self.llm[t.name] = cols
        if not self.llm:
            raise TextSpecError("no column of the document has the llm rule")
        self.ids = {t.primary_keys[0] for t in self.spec.values() if len(t.primary_keys) == 1} | {self.root_key}
        self.subtree = [t for t in self.spec if self._under_root(t)]

    def _under_root(self, table):
        cur, seen = table, set()
        while cur is not None and cur not in seen:
            if cur == self.root:
                return True
            seen.add(cur)
            cur = self.parent.get(cur)
        return False

    def label(self, table, col):
        c = self.spec[table].column(col)
        d = (c.description or "").strip()
        return d if d and len(d) <= 80 else col


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as fh:
        r = csv.reader(fh)
        header = next(r)
        return header, [dict(zip(header, row)) for row in r]


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for r in rows:
            w.writerow([r.get(h, "") for h in header])


class Facts:
    """Fact sheets from the generated CSVs (see the module docstring)."""

    def __init__(self, plan, data_dir):
        self.plan = plan
        self.by_root = {}  # table -> {root key value: [row]}
        for t in plan.subtree:
            p = Path(data_dir) / (t + ".csv")
            if not p.is_file() or plan.root_key not in plan.spec[t].names:
                continue
            _, rows = read_csv(p)
            idx = {}
            for r in rows:
                idx.setdefault(r.get(plan.root_key, ""), []).append(r)
            self.by_root[t] = idx

    def build(self, table, row):
        plan = self.plan
        key = row.get(plan.root_key, "")
        when = _parse_when(row.get(_date_column(plan.spec[table]) or "", ""))
        parent = plan.parent.get(table)
        pk = plan.spec[parent].primary_keys[0] if parent and len(plan.spec[parent].primary_keys) == 1 else None
        facts = OrderedDict()
        for t in plan.subtree:
            if t == table:
                continue
            rows = self.by_root.get(t, {}).get(key, [])
            dcol = _date_column(plan.spec[t])
            if dcol and when is not None:
                rows = [r for r in rows if (_parse_when(r.get(dcol)) or dt.datetime.min) <= when]
                rows = sorted(rows, key=lambda r: r.get(dcol) or "", reverse=True)
            rows = rows[:MAX_ROWS]
            skip = set(plan.ids) | set(plan.llm.get(t, []))
            out = []
            for r in rows:
                item = OrderedDict((plan.label(t, c), r[c]) for c in plan.spec[t].names if c not in skip and r.get(c))
                if pk and t == parent and r.get(pk) == row.get(pk):
                    item["current"] = "yes"
                if item:
                    out.append(item)
            if out:
                facts[t] = out
        fields = OrderedDict((plan.label(table, c), row[c]) for c in plan.spec[table].names
                             if c not in plan.ids and c not in plan.llm[table] and row.get(c))
        return facts, fields


def build_messages(instruction, fields, facts):
    user = "Instruction: %s\nDocument fields: %s\n%s\n%s" % (
        instruction, json.dumps(fields, ensure_ascii=False), FACTS_MARKER, json.dumps(facts, ensure_ascii=False))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def audit_prompt(messages, seeds):
    user = messages[-1]["content"]
    fails = ["prompt:pii:%s" % k for k in audit.scan_pii(user.split(FACTS_MARKER, 1)[0])]
    if seeds is not None and seeds.overlaps(user):
        fails.append("prompt:seed_overlap")
    return fails


def audit_text(text, seeds):
    if not isinstance(text, str) or not text.strip():
        return ["empty"]
    fails = ["pii:%s" % k for k in audit.scan_pii(text)]
    if seeds is not None:
        hits = seeds.overlaps(text)
        if sum(hits.values()) >= audit.MIN_HITS_FAIL:
            fails.append("seed_overlap:%d_ngrams" % sum(hits.values()))
    return fails


def parse_reply(raw):
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[s.find("{"):] if "{" in s else s
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    text = obj.get("text") if isinstance(obj, dict) else None
    return text if isinstance(text, str) else None


def make_backend(a):
    if a.backend == "mock":
        return Mock()
    if a.backend == "openai":
        return OpenAICompatible(a.model, a.base_url, a.env, key_env=a.api_key_env or "LLM_API_KEY",
                                json_mode=not a.no_json_mode)
    return DeepSeek(a.model or "deepseek-flash", a.env)


def run(context, data_dir, out_dir, backend, limit=0, seed_dir=None, seed=1, log=print):
    """Fill every llm column of ``data_dir`` in place; returns the manifest dict."""
    plan = Plan(parse_spec(context))
    seeds = None
    if seed_dir:
        from .style import SeedIndex
        seeds = SeedIndex(seed_dir)
    facts = Facts(plan, data_dir)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    counts = {}
    with open(out / "text_audit.jsonl", "w", encoding="utf-8") as audit_fh:
        for table, cols in plan.llm.items():
            path = Path(data_dir) / (table + ".csv")
            header, rows = read_csv(path)
            todo = list(range(len(rows)))
            if limit and len(todo) > limit:
                todo = sorted(rng.sample(todo, limit))
            done = {"accepted": 0, "rejected": 0, "blocked": 0}
            for i in todo:
                row = rows[i]
                fact_sheet, fields = facts.build(table, row)
                for col in cols:
                    instruction = plan.spec[table].column(col).description or ("text for %s.%s" % (table, col))
                    messages = build_messages(instruction, fields, fact_sheet)
                    rec = {"table": table, "column": col, "row": i, "root": row.get(plan.root_key),
                           "backend": backend.name, "model": backend.model,
                           "prompt_sha256": sha(messages[-1]["content"])}
                    blocked = audit_prompt(messages, seeds)
                    if blocked:
                        rec.update(status="blocked", fails=blocked)
                        done["blocked"] += 1
                    else:
                        status, fails, text, raw = "rejected", ["unparsable"], None, None
                        for _ in range(1 if getattr(backend, "deterministic", False) else MAX_CALLS):
                            raw, _usage = backend.complete(messages)
                            text = parse_reply(raw)
                            fails = ["unparsable"] if text is None else audit_text(text, seeds)
                            if not fails:
                                status = "accepted"
                                break
                        rec.update(status=status, fails=fails, response_sha256=sha(raw))
                        if status == "accepted":
                            row[col] = text
                        done[status] += 1
                    audit_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            write_csv(path, header, rows)
            counts[table] = done
            log("  %-28s %s" % (table, ", ".join("%s %d" % kv for kv in done.items())))
    manifest = {"run_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "backend": backend.name,
                "model": backend.model, "context": str(context), "root": plan.root, "columns": plan.llm,
                "limit": limit, "seed": seed, "seeds_used": seed_dir is not None, "counts": counts}
    (out / "text_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datanex_fake.text.generic", description=__doc__.split("\n\n")[0])
    ap.add_argument("--context", required=True)
    ap.add_argument("--data", required=True, help="the generator's output folder; llm columns are filled in place")
    ap.add_argument("--out", default="out_text", help="folder for text_audit.jsonl and text_manifest.json")
    ap.add_argument("--backend", choices=["deepseek", "openai", "mock"], default="deepseek")
    ap.add_argument("--model", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--api-key-env", default="LLM_API_KEY")
    ap.add_argument("--no-json-mode", action="store_true")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--limit", type=int, default=0, help="rows per text table (0 = all; the others stay empty)")
    ap.add_argument("--seeds", default=None, help="folder of seed documents for the overlap audit (optional)")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    try:
        backend = make_backend(a)
        m = run(a.context, a.data, a.out, backend, a.limit, a.seeds, a.seed)
    except TextSpecError as exc:
        ap.error(str(exc))
    print("text written with %s/%s; audit in %s" % (m["backend"], m["model"], Path(a.out).resolve()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
