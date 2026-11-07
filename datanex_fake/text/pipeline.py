"""Orchestrates Phase 2: CLI, job planning, LLM calls, audit, and every output file of the text pipeline.

End-to-end flow of run(a), per invocation:

  1. --resume: read the previous reports_audit.jsonl / clinical_reports_gestor.jsonl in --out, keep what was accepted,
     move the other audit records to reports_audit_attempts.jsonl.
  2. Local inputs: style profile and SeedIndex from --seeds (style.py), Facts from --data (facts.py), backend (llm.py).
  3. Planning, seeded by --seed: make_jobs gives [(type, episode_ref, day)], then each job gets a report id drawn from
     the same generator; jobs whose id was already accepted (--resume) are dropped.
  4. Worker threads (--workers), one job each (_work):
       facts.build -> prompts.build_messages -> audit.audit_prompt
       ==> PRIVACY BOUNDARY: backend.complete(messages) is the only point where data leaves the machine <==
       -> JSON parse + normalise_sections (up to 3 calls) -> audit.audit_report -> output row or nothing.
  5. Main thread: writes, in job order, one audit record per job to reports_audit.jsonl and each accepted row to
     clinical_reports_gestor.jsonl (both rewritten from scratch, kept lines first), then run_manifest.json.

main() wraps run() with --passes: after the first run it starts further runs in --resume mode while the last manifest
shows any status other than "accepted".

Files written in --out:
  clinical_reports_gestor.jsonl  accepted reports; fields id, version, creation_date ("YYYY-MM-DD"), type, patient_ref,
                                 episode_ref, demographic_data {birth_date, sex, nation}, sections [{section_id,
                                 section_index, section_text}] (the context's schema for the table).
  reports_audit.jsonl            one record per job of this run plus, with --resume, the accepted records kept from
                                 before: status (accepted / rejected / blocked_before_send / error), failures,
                                 warnings, the user prompt (synthetic facts and style sentence), hashes and provenance.
  reports_audit_attempts.jsonl   appended by --resume with the non-accepted records it supersedes; never truncated.
  run_manifest.json              parameters, seed-document ids, style profile, status counts, coverage, audit rules.
  rejected_debug.jsonl           only with --debug-keep-rejected: texts that failed audit_report (appended).
Rejected and blocked reports are otherwise not written anywhere: their audit record keeps the response hash (rejected
only) and the failure codes, some of which quote short snippets (e.g. "number_not_in_facts:180 mg").

Determinism: with the same data, seeds, flags and --seed the job list, its order and the report ids are identical
between runs (this is what --resume relies on).  The texts are reproducible with the mock backend only; DeepSeek is
called with temperature 0.7 and no sampling seed.
"""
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

# Full hex SHA-256 of the UTF-8 bytes of a str (prompt_sha256, response_sha256).  Raises AttributeError for None.
sha = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()


def make_jobs(a, facts, rng):
    """Returns [(kind, episode_ref, day)] either per type (--limit) or per patient (--per-patient).

    --limit mode (``a.per_patient`` == 0): for each type of ``a.types`` in the order given, Facts.candidates is shuffled
    and the first ``a.limit`` episodes are taken (day None).  Only IA_ALTA, IQ and IR_IMAGE are supported there;
    another type raises ValueError from Facts.candidates.
    --per-patient mode: ``a.types`` is ignored.  Patients (sorted, then shuffled) are visited in turn; each gets a plan
    of up to ``a.per_patient`` documents (Facts.plan_patient, at most ``a.max_course`` NOTA_CLIN).  A patient whose plan
    is shorter than ``a.per_patient`` is skipped unless ``a.allow_short``; planning stops after ``a.patients``
    patients were included (or when patients run out).
    ``rng`` is consumed in a fixed order, so the same data, flags and seed give the same list.  No side effects.
    """
    if not a.per_patient:
        jobs = []
        for kind in a.types:
            ids = facts.candidates(kind)
            rng.shuffle(ids)
            jobs += [(kind, ep, None) for ep in ids[:a.limit]]
        return jobs
    pools = facts.pools()
    # Sorted first so that the shuffle does not depend on dict insertion order.
    pids = sorted(pools)
    rng.shuffle(pids)
    jobs, chosen = [], 0
    for pid in pids:
        # Planned (and rng consumed) even for patients that are then skipped.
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
    """Accepts harmless shape variations (wrapper key, key case, order, extra keys); returns None if keys are missing.

    ``obj`` is the parsed JSON reply, ``keys`` the expected section_ids.  A dict with a single dict value (e.g.
    {"informe": {...}}) is unwrapped once.  Keys are matched case-insensitively; extra keys are dropped silently.
    Returns {section_id: value} with exactly ``keys`` in their template order (values are not type-checked here;
    audit_report does that), or None when ``obj`` is not a dict or a key is missing.
    """
    if isinstance(obj, dict) and len(obj) == 1 and isinstance(next(iter(obj.values())), dict):
        obj = next(iter(obj.values()))
    if not isinstance(obj, dict):
        return None
    # If two keys differ only by case, the later one wins.
    low = {str(k).lower(): v for k, v in obj.items()}
    if not all(k.lower() in low for k in keys):
        return None
    return {k: low[k.lower()] for k in keys}


def run(a):
    """Run one pass of the text pipeline with the parsed arguments ``a``; return 0, or 2 if a prompt was blocked.

    Reads --data (CSV), --seeds (local only), --env (DeepSeek only) and, with --resume, the previous outputs in --out.
    Writes clinical_reports_gestor.jsonl, reports_audit.jsonl and run_manifest.json in --out, plus
    reports_audit_attempts.jsonl (--resume) and rejected_debug.jsonl (--debug-keep-rejected).  Network: one or more
    backend.complete calls per job that passes the prompt audit (DeepSeek backend only).  Prints progress every 25
    jobs and a final summary.  Errors raised inside a job become status "error"; errors outside the jobs (reading
    inputs, --resume without previous files, an unparsable line in them, a missing API key, an unsupported --types
    value) propagate.  The manifest is written only after all jobs finished: if the run dies earlier, the output files
    keep what was written so far and run_manifest.json still describes the previous run in the same folder (if any).
    """
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    kept_reports, kept_audit, old_attempts = [], [], []
    if a.resume:  # keep what was accepted; only retry the rest (same seed => same jobs and ids)
        # The match between old and new jobs is made on the report id alone.  Ids are drawn from the --seed generator
        # after planning, so they repeat only if the data, the planning flags (--types and their order, --limit,
        # --per-patient, --patients, --max-course, --allow-short) and --seed are unchanged; otherwise kept reports and
        # new jobs can cover the same episode twice, and a new job can be skipped because its id belonged to a
        # different, already accepted report.  Kept reports are not checked against the current job list.
        ap_ = out / "reports_audit.jsonl"
        acc = set()
        # Raises FileNotFoundError when --out has no previous run, and json.JSONDecodeError on a truncated last line.
        for ln in ap_.read_text(encoding="utf-8").splitlines():
            r = json.loads(ln)
            if r["status"] == "accepted":
                acc.add(r["report_id"])
                kept_audit.append(ln)
            else:
                old_attempts.append(ln)
        # Accepted rows, by id.  An "accepted" audit record without its row (possible after a hard kill, since the two
        # files are flushed separately) leaves its id in ``acc``: the job is not retried and the report is missing.
        kept_reports = [ln for ln in (out / "clinical_reports_gestor.jsonl").read_text(encoding="utf-8").splitlines()
                        if json.loads(ln)["id"] in acc]
        # Superseded records (rejected / blocked / error) are appended, so repeated passes accumulate the same jobs.
        # A run without --resume does not truncate this file.
        with open(out / "reports_audit_attempts.jsonl", "a", encoding="utf-8") as fh:
            fh.writelines(ln + "\n" for ln in old_attempts)
    else:
        acc = set()
    # Local seed processing (style.py).  Only profile["words"], ["avg_sentence_words"] and ["abbreviations"] are later
    # used in the prompt; ``index`` stays in memory for the audit.
    profile = build_profile(a.seeds)
    index = SeedIndex(a.seeds)
    ph = profile_hash(profile)
    facts = Facts(a.data)
    # DeepSeek loads the API key here, before any job is planned.
    backend = Mock() if a.backend == "mock" else DeepSeek(a.model, a.env)
    # Single generator for planning, NOTA_CLIN days and report ids; consumed only in this thread, in a fixed order.
    rng = random.Random(a.seed)
    used_ids, jobs = set(), []
    for kind, ep, day in make_jobs(a, facts, rng):
        # Report id = random integer in [10**9, 10**10] (inclusive; 10 or 11 digits), unique within the run.  It is the
        # bigint ``id`` of the output row and the ``report_id`` of the audit record.
        rid = rng.randint(10 ** 9, 10 ** 10)
        while rid in used_ids:
            rid = rng.randint(10 ** 9, 10 ** 10)
        used_ids.add(rid)
        # Ids accepted by the previous run (--resume) are not run again; every job still draws its id first, so the
        # id sequence is the same as in the first run.
        if rid not in acc:
            jobs.append((kind, ep, day, rid))

    def work(job):
        """Thread-pool entry: run _work and turn any exception into an "error" audit record (no report).

        The error record is rebuilt from scratch, so it has only report_id, type, episode_ref, status, failures (the
        exception class name) and warnings; the prompt, hashes, model and usage gathered by _work before the exception
        are not kept.  BaseException subclasses (KeyboardInterrupt, SystemExit) are not caught.
        """
        kind, ep, day, rid = job
        try:
            return _work(kind, ep, day, rid)
        except Exception as e:  # one failed call must not lose the run
            return {"report_id": rid, "type": kind, "episode_ref": int(ep), "status": "error", "failures": [type(e).__name__],
                    "warnings": []}, None

    def _work(kind, ep, day, rid):
        """Produce one report: facts -> prompt -> pre-send audit -> LLM -> parse -> response audit.

        Returns ``(audit_record, report_row_or_None)``.  Runs in a worker thread and only reads shared objects (facts,
        profile, index, backend); the only file it writes is rejected_debug.jsonl, with --debug-keep-rejected.
        Network: backend.complete, called only after audit_prompt returned no failures, at most 3 times.
        """
        f, refs, meta = facts.build(kind, ep, day)
        messages, keys = prompts.build_messages(kind, f, profile)
        # Provenance record (reports_audit.jsonl).  "prompt" is the user message only (synthetic facts + style
        # sentence); the system message is identified by template_hash.  prompt_sha256 = SHA-256 of the JSON of the
        # full messages list (system + user) as sent.  source_refs = Facts.build refs.  "seed_text_sent" is the
        # constant False (an assertion of the design, not the result of a check).  timestamp_utc = when this record
        # is created (after the facts and prompt are built, before any LLM call), to the second.
        rec = {"report_id": rid, "type": kind, "episode_ref": int(ep), "patient_ref": int(meta["patient_ref"]),
               "backend": backend.name, "model": backend.model, "prompt_version": prompts.PROMPT_VERSION,
               "template_hash": prompts.template_hash(), "style_profile_hash": ph, "prompt": messages[-1]["content"],
               "prompt_sha256": sha(json.dumps(messages, ensure_ascii=False)), "source_refs": refs,
               "seed_text_sent": False, "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        # Pre-send audit of exactly the messages that would be sent; a failure stops the job before any network call.
        pf = audit.audit_prompt(messages, index, meta["birth_date"])
        if pf:
            rec.update(status="blocked_before_send", failures=pf, warnings=[])
            return rec, None
        sections = None
        # Up to 3 LLM calls, repeated only when the reply is not a JSON object with the expected keys.  Each call
        # overwrites response_sha256 and usage, so the record keeps the hash and token usage of the last call only.
        for _attempt in range(3):
            # ==> PRIVACY BOUNDARY: ``messages`` leaves the machine here (DeepSeek backend). <==
            # Exceptions (HTTP errors after llm's own retries, content None -> sha(None)) end the job via work().
            raw, usage = backend.complete(messages)
            rec.update(response_sha256=sha(raw), usage=usage)
            try:
                # Strips a leading "```json" and a trailing "```" fence (a bare leading "```" is not removed and fails
                # to parse), then parses and normalises the section dict.
                sections = normalise_sections(json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip()), keys)
            # json.JSONDecodeError is a ValueError.
            except ValueError:
                sections = None
            if sections is not None:
                break
        if sections is None:
            rec.update(status="rejected", failures=["invalid_json_or_sections"], warnings=[])
            return rec, None
        # Pre-save audit of the parsed text against the facts that were sent and the local meta / seed index.
        fails, warns = audit.audit_report(sections, keys, f, meta, index)
        rec.update(status="rejected" if fails else "accepted", failures=fails, warnings=warns)
        if fails:
            # Off by default (store_true flag).  Appends from several worker threads, each with its own file handle,
            # and the file is never truncated between runs.  Replies that never parsed are not written here.
            if a.debug_keep_rejected:  # explicit opt-in; synthetic data only
                with open(out / "rejected_debug.jsonl", "a", encoding="utf-8") as dbg:
                    dbg.write(json.dumps({"report_id": rid, "failures": fails, "text": sections}, ensure_ascii=False) + "\n")
            return rec, None  # rejected text is not persisted: only its hash and the reasons
        # Output row in the context's clinical_reports_gestor shape: version is always 1; creation_date is the
        # "YYYY-MM-DD" string from Facts.build; demographic_data copies demographics (birth_date ISO, sex code as a
        # string, natio_ref); sections in template order with 0-based section_index.
        report = {"id": rid, "version": 1, "creation_date": meta["creation_date"], "type": kind, "patient_ref": int(meta["patient_ref"]),
                  "episode_ref": int(ep), "demographic_data": {"birth_date": meta["birth_date"], "sex": meta["sex"], "nation": meta["nation"]},
                  "sections": [{"section_id": k, "section_index": i, "section_text": sections[k]} for i, k in enumerate(keys)]}
        return rec, report

    # Counters for the manifest: status totals, documents per patient, per type and NOTA_CLIN per patient.  Kept
    # reports (--resume) are counted first.
    status, per_patient, per_type, course = collections.Counter(), collections.Counter(), collections.Counter(), collections.Counter()
    for ln in kept_reports:
        rep = json.loads(ln)
        per_patient[rep["patient_ref"]] += 1
        per_type[rep["type"]] += 1
        if rep["type"] == "NOTA_CLIN":
            course[rep["patient_ref"]] += 1
    status["accepted"] += len(kept_reports)
    # ``mode`` is computed but not used: both output files below are opened with "w" in every case.
    mode = "a" if a.resume else "w"
    # Both outputs are rewritten from scratch: kept lines first (--resume), then the new results.  ex.map submits every
    # job at once and yields results in job order, so the file order is deterministic whatever the thread timing.
    with ThreadPoolExecutor(a.workers) as ex, open(out / "clinical_reports_gestor.jsonl", "w", encoding="utf-8") as rf, \
            open(out / "reports_audit.jsonl", "w", encoding="utf-8") as af:
        rf.writelines(ln + "\n" for ln in kept_reports)
        af.writelines(ln + "\n" for ln in kept_audit)
        for n, (rec, rep) in enumerate(ex.map(work, jobs), 1):
            status[rec["status"]] += 1
            # Every job gets an audit record; only accepted ones get a row in the table file.
            af.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if rep:
                rf.write(json.dumps(rep, ensure_ascii=False) + "\n")
                per_patient[rep["patient_ref"]] += 1
                per_type[rep["type"]] += 1
                if rep["type"] == "NOTA_CLIN":
                    course[rep["patient_ref"]] += 1
            # Flush both files every 25 jobs so that an interrupted run keeps most of its results on disk.
            if n % 25 == 0:
                rf.flush()
                af.flush()
                print("  %d/%d  %s" % (n, len(jobs), dict(status)), flush=True)
    # Coverage over every accepted report in the table file (kept + new).
    coverage = {"patients_with_reports": len(per_patient), "docs_per_patient": dict(sorted(collections.Counter(per_patient.values()).items())),
                "docs_by_type": dict(per_type), "max_NOTA_CLIN_per_patient": max(course.values(), default=0)}
    # Run summary.  "params" omits --types, --workers, --resume and --passes.  "seed_docs" and "style_profile" carry the
    # seed-document ids and the whole profile (headings and abbreviations included); this file is local but the copy in
    # data/text/ is versioned.  "status_counts" covers this pass only (plus kept accepted reports); earlier non-accepted
    # attempts are in reports_audit_attempts.jsonl.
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
    # Rejections and errors do not change the exit code; only blocked prompts do.
    return 0 if not status.get("blocked_before_send") else 2


def main(argv=None):
    """Parse the command line (``argv``, default sys.argv[1:]), run the pipeline and return the exit code of the last run.

    Flags:
      --data DIR            Phase 1 CSV folder (default "out").
      --seeds DIR           local seed documents (default "docs_seed"); a missing folder means "no seeds", silently.
      --out DIR             output folder (default "out_text").
      --types T [T ...]     types for --limit mode (default IA_ALTA IQ IR_IMAGE; only these three are supported there);
                            ignored with --per-patient.
      --limit N             reports per type in --limit mode (default 5).
      --per-patient N       switch to per-patient mode with up to N documents per patient (0 = off).
      --patients N          number of patients to include in per-patient mode (default 100).
      --max-course N        maximum NOTA_CLIN per patient in per-patient mode (default 1).
      --allow-short         per-patient mode: also include patients with fewer than N possible documents.
      --backend B           deepseek (network; default) or mock (offline).
      --model M             DeepSeek model name (default "deepseek-flash"); not used by the mock.
      --env FILE            file searched for DEEPSEEK_API_KEY when the variable is not set (default ".env").
      --workers N           worker threads (default 8).
      --seed N              seed of planning, NOTA_CLIN days and report ids (default 1); not sent to the LLM.
      --resume              keep accepted reports in --out and run only the other jobs.
      --debug-keep-rejected also write the text of audit-rejected reports to rejected_debug.jsonl.
      --passes N            total number of runs (default 3): after the first, up to N - 1 further runs are made in
                            --resume mode as long as the last manifest shows a status other than "accepted".  With the
                            default, a plain invocation can therefore call the LLM again for rejected and errored jobs,
                            and blocked prompts (deterministic) are re-planned and blocked again on every pass.
    """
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
    # The help text says "extra" passes, but the value is the total number of runs (see the loop below).
    ap.add_argument("--passes", type=int, default=3, help="extra --resume passes retrying rejected/errored reports")
    ns = ap.parse_args(argv)
    code = run(ns)
    # Passes 2..N: re-read the manifest just written and stop as soon as everything is accepted.
    for _ in range(ns.passes - 1):
        last = json.loads((Path(ns.out) / "run_manifest.json").read_text(encoding="utf-8"))["status_counts"]
        if not any(k != "accepted" for k in last):
            break
        ns.resume = True
        code = run(ns)
    return code


if __name__ == "__main__":
    sys.exit(main())
