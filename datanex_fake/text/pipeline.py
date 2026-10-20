import argparse
import collections
import datetime as dt
import hashlib
import json
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import audit, prompts
from .facts import Facts
from .llm import DeepSeek, Mock
from .style import SeedIndex, build_profile, profile_hash

sha = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()


def make_jobs(a, facts, rng):
    """Returns [(kind, episode_ref, day)] either per type (--limit) or per patient (--per-patient)."""
    if not a.per_patient:
        jobs = []
        for kind in a.types:
            ids = facts.candidates(kind)
            rng.shuffle(ids)
            jobs += [(kind, ep, None) for ep in ids[:a.limit]]
        return jobs
    pools = facts.pools()
    pids = sorted(pools)
    rng.shuffle(pids)
    jobs, chosen = [], 0
    for pid in pids:
        plan = facts.plan_patient(pools[pid], a.per_patient, rng, a.max_course)
        if len(plan) < a.per_patient and not a.allow_short:
            continue
        if plan:
            jobs += plan
            chosen += 1
        if chosen >= a.patients:
            break
    return jobs


def normalise_sections(obj, keys):
    """Accepts harmless shape variations (wrapper key, key case, order, extra keys); returns None if keys are missing."""
    if isinstance(obj, dict) and len(obj) == 1 and isinstance(next(iter(obj.values())), dict):
        obj = next(iter(obj.values()))
    if not isinstance(obj, dict):
        return None
    low = {str(k).lower(): v for k, v in obj.items()}
    if not all(k.lower() in low for k in keys):
        return None
    return {k: low[k.lower()] for k in keys}


def run(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    kept_reports, kept_audit, old_attempts = [], [], []
    if a.resume:  # keep what was accepted; only retry the rest (same seed => same jobs and ids)
        ap_ = out / "reports_audit.jsonl"
        acc = set()
        for ln in ap_.read_text(encoding="utf-8").splitlines():
            r = json.loads(ln)
            if r["status"] == "accepted":
                acc.add(r["report_id"])
                kept_audit.append(ln)
            else:
                old_attempts.append(ln)
        kept_reports = [ln for ln in (out / "clinical_reports_gestor.jsonl").read_text(encoding="utf-8").splitlines()
                        if json.loads(ln)["id"] in acc]
        with open(out / "reports_audit_attempts.jsonl", "a", encoding="utf-8") as fh:
            fh.writelines(ln + "\n" for ln in old_attempts)
    else:
        acc = set()
    profile = build_profile(a.seeds)
    index = SeedIndex(a.seeds)
    ph = profile_hash(profile)
    facts = Facts(a.data)
    backend = Mock() if a.backend == "mock" else DeepSeek(a.model, a.env)
    rng = random.Random(a.seed)
    used_ids, jobs = set(), []
    for kind, ep, day in make_jobs(a, facts, rng):
        rid = rng.randint(10 ** 9, 10 ** 10)
        while rid in used_ids:
            rid = rng.randint(10 ** 9, 10 ** 10)
        used_ids.add(rid)
        if rid not in acc:
            jobs.append((kind, ep, day, rid))

    def work(job):
        kind, ep, day, rid = job
        try:
            return _work(kind, ep, day, rid)
        except Exception as e:  # one failed call must not lose the run
            return {"report_id": rid, "type": kind, "episode_ref": int(ep), "status": "error", "failures": [type(e).__name__],
                    "warnings": []}, None

    def _work(kind, ep, day, rid):
        f, refs, meta = facts.build(kind, ep, day)
        messages, keys = prompts.build_messages(kind, f, profile)
        rec = {"report_id": rid, "type": kind, "episode_ref": int(ep), "patient_ref": int(meta["patient_ref"]),
               "backend": backend.name, "model": backend.model, "prompt_version": prompts.PROMPT_VERSION,
               "template_hash": prompts.template_hash(), "style_profile_hash": ph, "prompt": messages[-1]["content"],
               "prompt_sha256": sha(json.dumps(messages, ensure_ascii=False)), "source_refs": refs,
               "seed_text_sent": False, "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        pf = audit.audit_prompt(messages, index, meta["birth_date"])
        if pf:
            rec.update(status="blocked_before_send", failures=pf, warnings=[])
            return rec, None
        sections = None
        for _attempt in range(3):
            raw, usage = backend.complete(messages)
            rec.update(response_sha256=sha(raw), usage=usage)
            try:
                sections = normalise_sections(json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip()), keys)
            except ValueError:
                sections = None
            if sections is not None:
                break
        if sections is None:
            rec.update(status="rejected", failures=["invalid_json_or_sections"], warnings=[])
            return rec, None
        fails, warns = audit.audit_report(sections, keys, f, meta, index)
        rec.update(status="rejected" if fails else "accepted", failures=fails, warnings=warns)
        if fails:
            if a.debug_keep_rejected:  # explicit opt-in; synthetic data only
                with open(out / "rejected_debug.jsonl", "a", encoding="utf-8") as dbg:
                    dbg.write(json.dumps({"report_id": rid, "failures": fails, "text": sections}, ensure_ascii=False) + "\n")
            return rec, None  # rejected text is not persisted: only its hash and the reasons
        report = {"id": rid, "version": 1, "creation_date": meta["creation_date"], "type": kind, "patient_ref": int(meta["patient_ref"]),
                  "episode_ref": int(ep), "demographic_data": {"birth_date": meta["birth_date"], "sex": meta["sex"], "nation": meta["nation"]},
                  "sections": [{"section_id": k, "section_index": i, "section_text": sections[k]} for i, k in enumerate(keys)]}
        return rec, report

    status, per_patient, per_type, course = collections.Counter(), collections.Counter(), collections.Counter(), collections.Counter()
    for ln in kept_reports:
        rep = json.loads(ln)
        per_patient[rep["patient_ref"]] += 1
        per_type[rep["type"]] += 1
        if rep["type"] == "NOTA_CLIN":
            course[rep["patient_ref"]] += 1
    status["accepted"] += len(kept_reports)
    mode = "a" if a.resume else "w"
    with ThreadPoolExecutor(a.workers) as ex, open(out / "clinical_reports_gestor.jsonl", "w", encoding="utf-8") as rf, \
            open(out / "reports_audit.jsonl", "w", encoding="utf-8") as af:
        rf.writelines(ln + "\n" for ln in kept_reports)
        af.writelines(ln + "\n" for ln in kept_audit)
        for n, (rec, rep) in enumerate(ex.map(work, jobs), 1):
            status[rec["status"]] += 1
            af.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if rep:
                rf.write(json.dumps(rep, ensure_ascii=False) + "\n")
                per_patient[rep["patient_ref"]] += 1
                per_type[rep["type"]] += 1
                if rep["type"] == "NOTA_CLIN":
                    course[rep["patient_ref"]] += 1
            if n % 25 == 0:
                rf.flush()
                af.flush()
                print("  %d/%d  %s" % (n, len(jobs), dict(status)), flush=True)
    coverage = {"patients_with_reports": len(per_patient), "docs_per_patient": dict(sorted(collections.Counter(per_patient.values()).items())),
                "docs_by_type": dict(per_type), "max_NOTA_CLIN_per_patient": max(course.values(), default=0)}
    manifest = {"run_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "backend": backend.name, "model": backend.model,
                "prompt_version": prompts.PROMPT_VERSION, "template_hash": prompts.template_hash(), "data_dir": a.data,
                "params": {"per_patient": a.per_patient, "patients": a.patients, "max_course": a.max_course, "allow_short": a.allow_short,
                           "limit": a.limit, "seed": a.seed},
                "seed_docs": {"n": profile["n_docs"], "ids": profile["doc_ids"], "k_threshold": profile["k_threshold"],
                              "usage": "style statistics (k-thresholded) sent to LLM; text itself used only locally for leak audit; never transmitted"},
                "style_profile_hash": ph, "style_profile": profile, "status_counts": dict(status), "coverage": coverage,
                "audit_rules": {"pii_patterns": sorted(audit.PII), "seed_ngram_size": SeedIndex.N, "seed_overlap_fail_at": audit.MIN_HITS_FAIL}}
    (out / "run_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print("reports: %s -> %s" % (dict(status), out.resolve()))
    print("coverage: %s" % coverage)
    return 0 if not status.get("blocked_before_send") else 2


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datanex_fake.text")
    ap.add_argument("--data", default="out")
    ap.add_argument("--seeds", default="docs_seed")
    ap.add_argument("--out", default="out_text")
    ap.add_argument("--types", nargs="+", default=["IA_ALTA", "IQ", "IR_IMAGE"])
    ap.add_argument("--limit", type=int, default=5, help="reports per type (when --per-patient is not used)")
    ap.add_argument("--per-patient", type=int, default=0, help="documents per patient (spread across types)")
    ap.add_argument("--patients", type=int, default=100, help="patients to cover with --per-patient")
    ap.add_argument("--max-course", type=int, default=1, help="max NOTA_CLIN (clinical course) per patient")
    ap.add_argument("--allow-short", action="store_true", help="include patients with fewer than --per-patient possible docs")
    ap.add_argument("--backend", choices=["deepseek", "mock"], default="deepseek")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--resume", action="store_true", help="keep accepted reports in --out and retry only the rest")
    ap.add_argument("--debug-keep-rejected", action="store_true", help="also write rejected texts to rejected_debug.jsonl")
    ap.add_argument("--passes", type=int, default=3, help="extra --resume passes retrying rejected/errored reports")
    ns = ap.parse_args(argv)
    code = run(ns)
    for _ in range(ns.passes - 1):
        last = json.loads((Path(ns.out) / "run_manifest.json").read_text(encoding="utf-8"))["status_counts"]
        if not any(k != "accepted" for k in last):
            break
        ns.resume = True
        code = run(ns)
    return code


if __name__ == "__main__":
    sys.exit(main())
