"""Orchestrates Phase 2: CLI, job planning, LLM calls, audit, and every output file of the text pipeline.

End-to-end flow of one pass (_run), per invocation:

  1. Outputs: run_manifest.json of the previous run is deleted (it would describe files this pass rewrites).  A fresh
     run also deletes reports_audit_attempts.jsonl and rejected_debug.jsonl; with --resume the previous
     reports_audit.jsonl / clinical_reports_gestor.jsonl are read (missing files mean "nothing to resume"; unreadable
     lines, such as a line truncated by a kill, are skipped), the accepted reports are kept and the other audit records
     are moved to reports_audit_attempts.jsonl.
  2. Local inputs: style profile and SeedIndex from --seeds (style.py; a --seeds folder that does not exist is an
     error, --no-seeds runs without seeds), Facts from --data (facts.py), backend (llm.py).
  3. Planning, seeded by --seed: make_jobs gives [(type, episode_ref, day)], then each job gets a report id drawn from
     the same generator.  A job is identified by (type, episode_ref), which is unique within a plan; with --resume a
     job whose (type, episode_ref) already has an accepted report is not run again, and a new job never reuses the id
     of a kept report.
  4. Worker threads (--workers), one job each (_work):
       facts.build -> prompts.build_messages -> audit.audit_prompt
       ==> PRIVACY BOUNDARY: backend.complete(messages) is the only point where data leaves the machine <==
       -> JSON parse + normalise_sections (up to 3 calls) -> audit.audit_report -> output row or nothing.
  5. Main thread: writes, in job order, one audit record per job to reports_audit.jsonl and each accepted row to
     clinical_reports_gestor.jsonl (both rewritten from scratch, kept lines first), the texts of rejected reports to
     rejected_debug.jsonl (--debug-keep-rejected only), then run_manifest.json.

main() wraps _run with --passes, the TOTAL number of passes: after the first, it starts further passes in --resume
mode while the last pass left a job "rejected" or "error" and the backend is not deterministic (llm.Mock is, so mock
runs make a single pass).  Blocked prompts never trigger another pass, and inside the automatic passes their records
are carried over as they are instead of being re-planned (the prompt, and so the block, would be the same).

Files written in --out:
  clinical_reports_gestor.jsonl  accepted reports; fields id, version, creation_date ("YYYY-MM-DD"), type, patient_ref,
                                 episode_ref, demographic_data {birth_date, sex, nation}, sections [{section_id,
                                 section_index, section_text}] (the context's schema for the table).  birth_date is
                                 ISO here; trino_export.reports_to_parquet converts it to dd.MM.yyyy for Trino.
  reports_audit.jsonl            one record per job of this pass plus, with --resume, the records kept from before:
                                 status (accepted / rejected / blocked_before_send / error), failures, warnings, the
                                 user prompt (synthetic facts and style sentence), hashes, token usage and provenance.
  reports_audit_attempts.jsonl   the non-accepted records superseded by --resume passes, appended; reset by a fresh run.
  run_manifest.json              parameters, seed-set id, style profile, status counts, coverage, audit rules.
  rejected_debug.jsonl           only with --debug-keep-rejected: texts that failed audit_report (appended by the main
                                 thread; reset by a fresh run).
Rejected and blocked reports are otherwise not written anywhere: their audit record keeps the response hashes
(rejected only) and the failure codes, which never quote the rejected text (see audit's module docstring).

Determinism: with the same data, seeds, flags and --seed the job list, its order and the report ids are identical
between runs.  The texts are reproducible with the mock backend only; DeepSeek is called with temperature 0.7 and no
sampling seed.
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
from .llm import DeepSeek, Mock, OpenAICompatible
from .style import K_MIN, SeedIndex, build_profile, load_profile, profile_hash

# Full hex SHA-256 of the UTF-8 bytes of a str (prompt_sha256, response_sha256); None for anything else (a null reply).
DEEPSEEK_MODEL = "deepseek-flash"  # default --model of the DeepSeek backend (the one used for the versioned reports)

sha = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest() if isinstance(s, str) else None

# Every documentary type (prompts.SECTIONS order), valid for --types in both planning modes.
ALL_TYPES = list(prompts.SECTIONS)
# Default --types of --limit mode; --per-patient defaults to ALL_TYPES.
LIMIT_TYPES = ["IA_ALTA", "IQ", "IR_IMAGE"]
# Statuses that another LLM call might change (only with a backend that is not deterministic).
RETRYABLE = ("rejected", "error")


def effective_types(a):
    """The types to plan: --types in the order given with repeats dropped, or the default of the planning mode."""
    if getattr(a, "types", None):
        return list(dict.fromkeys(a.types))
    return list(ALL_TYPES) if a.per_patient else list(LIMIT_TYPES)


def make_jobs(a, facts, rng):
    """Returns [(kind, episode_ref, day)] either per type (--limit) or per patient (--per-patient).

    --limit mode (``a.per_patient`` == 0): for each type of effective_types(a), Facts.candidates is shuffled and the
    first ``a.limit`` items are taken; a NOTA_CLIN then gets a day drawn uniformly in [1, floor(length of stay)]
    (day None for the other types).  All six types are supported.
    --per-patient mode: the pools are restricted to effective_types(a) (all six by default).  Patients (sorted, then
    shuffled) are visited in turn; each gets a plan of up to ``a.per_patient`` documents (Facts.plan_patient, at most
    ``a.max_course`` NOTA_CLIN).  A patient whose plan is shorter than ``a.per_patient`` is skipped unless
    ``a.allow_short``; planning stops after ``a.patients`` patients were included (or when patients run out).
    In both modes a (kind, episode_ref) pair appears at most once.  ``rng`` is consumed in a fixed order, so the same
    data, flags and seed give the same list.  No side effects.
    """
    types = effective_types(a)
    if not a.per_patient:
        jobs = []
        for kind in types:
            items = facts.candidates(kind)
            rng.shuffle(items)
            for it in items[:a.limit]:
                if kind == "NOTA_CLIN":
                    ep, los = it
                    jobs.append((kind, ep, rng.randint(1, max(1, los))))
                else:
                    jobs.append((kind, it, None))
        return jobs
    pools = facts.pools(types)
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


def make_backend(a):
    """The backend of ``a.backend``; network backends load their API key here, before any job is planned."""
    if a.backend == "mock":
        return Mock()
    if a.backend == "openai":
        return OpenAICompatible(a.model, getattr(a, "base_url", None), a.env,
                                key_env=getattr(a, "api_key_env", None) or "LLM_API_KEY",
                                json_mode=not getattr(a, "no_json_mode", False))
    return DeepSeek(a.model or DEEPSEEK_MODEL, a.env)


def _add_usage(total, usage):
    """Add the numeric fields of one call's ``usage`` dict into ``total`` (nested dicts recursively); returns total."""
    for k, v in (usage or {}).items():
        if isinstance(v, dict) and isinstance(total.get(k, {}), dict):
            _add_usage(total.setdefault(k, {}), v)
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and not isinstance(total.get(k, 0), dict):
            total[k] = total.get(k, 0) + v
    return total


def _read_jsonl(path):
    """([(line, parsed object)], number of skipped lines) of a JSONL file.

    A missing file gives ([], 0).  Blank lines are ignored; lines that are not valid JSON (a line truncated by a hard
    kill) are skipped and counted.
    """
    if not path.exists():
        return [], 0
    out, bad = [], 0
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            out.append((ln, json.loads(ln)))
        except ValueError:
            bad += 1
    return out, bad


def _previous(out, carry_blocked):
    """Read the previous outputs in ``out`` for --resume; returns (kept, superseded, unreadable).

    kept         {(type, str(episode_ref)): (audit line, report line or None, report id)}, in the order of the old
                 audit file: the first accepted record of each job whose report row is present, plus (only when
                 ``carry_blocked``) the blocked_before_send records.
    superseded   the other audit lines (rejected, error, blocked, an "accepted" record whose row is missing after a
                 kill, a second accepted record of the same job); their jobs are run again.
    unreadable   number of lines of either file that are not valid JSON (skipped).
    Report rows that belong to no kept record are dropped.
    """
    recs, bad_a = _read_jsonl(out / "reports_audit.jsonl")
    rows, bad_r = _read_jsonl(out / "clinical_reports_gestor.jsonl")
    row_by_id = {}
    for ln, r in rows:
        row_by_id.setdefault(r.get("id"), ln)
    kept, superseded = {}, []
    for ln, r in recs:
        key = (r.get("type"), str(r.get("episode_ref")))
        st = r.get("status")
        if key not in kept and st == "accepted" and r.get("report_id") in row_by_id:
            kept[key] = (ln, row_by_id[r["report_id"]], r["report_id"])
        elif key not in kept and st == "blocked_before_send" and carry_blocked:
            kept[key] = (ln, None, r.get("report_id"))
        else:
            superseded.append(ln)
    return kept, superseded, bad_a + bad_r


def run(a):
    """Run one pass of the text pipeline with the parsed arguments ``a``; return 0, or 2 if a prompt was blocked."""
    return _run(a)[0]


def _run(a):
    """One pass of the text pipeline; returns ``(exit code, retryable)``.

    exit code: 0, or 2 if any job of the pass (carried records included) is blocked_before_send.  retryable: number of
    jobs of this pass whose status another LLM call could change ("rejected" / "error"), 0 with a deterministic
    backend; main() makes another pass only when it is > 0.
    Reads --data (CSV), --seeds (local only), --env (DeepSeek only) and, with --resume, the previous outputs in --out.
    Writes the files listed in the module docstring.  Network: one or more backend.complete calls per job that passes
    the prompt audit (DeepSeek backend only).  Prints progress every 25 jobs, warnings about the seeds and the resume,
    and a final summary.  Errors raised inside a job become status "error"; errors outside the jobs (reading inputs, a
    missing --seeds folder, a missing API key) propagate.  The manifest is written only after all jobs finished: if
    the pass dies earlier, the output files keep what was written so far and there is no run_manifest.json.
    """
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    seeds = None if getattr(a, "no_seeds", False) else a.seeds
    if seeds is not None and not Path(seeds).is_dir():
        raise SystemExit("error: --seeds folder not found: %s (pass --no-seeds to run without seed documents)" % seeds)
    # The previous manifest describes outputs that this pass is about to rewrite.
    (out / "run_manifest.json").unlink(missing_ok=True)
    attempts, debug_path = out / "reports_audit_attempts.jsonl", out / "rejected_debug.jsonl"
    kept, unreadable = {}, 0
    if a.resume:  # keep what was accepted; only run the rest
        kept, superseded, unreadable = _previous(out, getattr(a, "carry_blocked", False))
        if not (out / "reports_audit.jsonl").exists():
            print("resume: no previous run in %s; starting from scratch" % out, flush=True)
        if unreadable:
            print("resume: skipped %d unreadable line(s) (interrupted run?); those jobs run again" % unreadable, flush=True)
        if superseded:
            with open(attempts, "a", encoding="utf-8") as fh:
                fh.writelines(ln + "\n" for ln in superseded)
    else:
        # A fresh run starts a new history.
        attempts.unlink(missing_ok=True)
        debug_path.unlink(missing_ok=True)
    # Local seed processing (style.py).  profile["words"], ["avg_sentence_words"] and ["abbreviations"] are later used
    # in the prompt; ``index`` stays in memory for the audit.
    profile = build_profile(seeds)
    # --style-profile: reuse the aggregates of an earlier run (style.load_profile re-checks them against today's rules)
    # instead of building them from --seeds; the seed-based audit below still uses --seeds, if it holds documents.
    profile_source = getattr(a, "style_profile", None)
    if profile_source:
        profile = load_profile(profile_source)
    # --seeds-synthetic: the seed documents are themselves synthetic (e.g. reports of an earlier FakeNex run), so there is
    # no real text to protect and the two seed-based audit rules (seed_overlap, seed_rare_tokens) would only reject
    # reports for sharing the stock phrases of the same LLM.  The profile is still built from them; the index is empty.
    synthetic = bool(getattr(a, "seeds_synthetic", False)) and seeds is not None
    index = SeedIndex(None if synthetic else seeds)
    if profile_source:
        print("style profile loaded from %s (%d seed documents of the run that computed it)" % (profile_source, profile["n_docs"]),
              flush=True)
    elif seeds is not None and not profile["n_docs"]:
        print("warning: no .txt/.md seed documents in %s: no style profile, seed-based audit rules skipped" % seeds, flush=True)
    elif 0 < profile["n_docs"] < K_MIN:
        print("warning: %d seed documents (< %d): style profile not used; seed-based audit rules apply"
              % (profile["n_docs"], K_MIN), flush=True)
    ph = profile_hash(profile)
    th = prompts.template_hash()
    facts = Facts(a.data)
    backend = make_backend(a)
    types = effective_types(a)
    debug_keep = getattr(a, "debug_keep_rejected", False)
    # Single generator for planning, NOTA_CLIN days and report ids; consumed only in this thread, in a fixed order.
    rng = random.Random(a.seed)
    draw = lambda: rng.randint(10 ** 9, 10 ** 10)
    kept_ids = {v[2] for v in kept.values()}
    used_ids, jobs, planned = set(), [], set()
    for kind, ep, day in make_jobs(a, facts, rng):
        # Report id = random integer in [10**9, 10**10] (inclusive; 10 or 11 digits), unique within the run.  It is the
        # bigint ``id`` of the output row and the ``report_id`` of the audit record.  Every job draws its id, kept or
        # not, so the id sequence does not depend on what is kept.
        rid = draw()
        while rid in used_ids:
            rid = draw()
        used_ids.add(rid)
        planned.add((kind, str(ep)))
        if (kind, str(ep)) in kept:
            continue  # its accepted report (or carried block) stays, with its own id
        if rid in kept_ids:
            # The id belongs to a kept report of another job: take a fresh one so that ids stay unique.
            while rid in used_ids or rid in kept_ids:
                rid = draw()
            used_ids.add(rid)
        jobs.append((kind, ep, day, rid))
    outside = [k for k in kept if k not in planned]
    if outside:
        print("resume: %d kept report(s) are not in the current plan (planning flags, seed or data changed?); kept as they are"
              % len(outside), flush=True)

    def work(job):
        """Thread-pool entry: run _work and turn any exception into an "error" audit record (no report).

        The error record is the record _work had filled when the exception was raised (prompt, hashes, model, token
        usage of the calls made so far), plus status "error", failures [exception class name] and warnings [].  The
        exception message is not stored.  BaseException subclasses (KeyboardInterrupt, SystemExit) are not caught.
        """
        kind, ep, day, rid = job
        rec = {"report_id": rid, "type": kind, "episode_ref": int(ep), "day": day}
        try:
            return _work(kind, ep, day, rid, rec)
        except Exception as e:  # one failed call must not lose the run
            rec.update(status="error", failures=[type(e).__name__], warnings=[])
            return rec, None, None

    def _work(kind, ep, day, rid, rec):
        """Produce one report: facts -> prompt -> pre-send audit -> LLM -> parse -> response audit.

        Fills ``rec`` in place and returns ``(audit_record, report_row_or_None, debug_entry_or_None)``.  Runs in a
        worker thread, only reads shared objects (facts, profile, index, backend) and writes no file.  Network:
        backend.complete, called only after audit_prompt returned no failures, at most 3 times.
        """
        f, refs, meta = facts.build(kind, ep, day)
        messages, keys = prompts.build_messages(kind, f, profile)
        # Provenance record (reports_audit.jsonl).  "day" = the NOTA_CLIN day (None otherwise).  "prompt" is the user
        # message only (synthetic facts + style sentence); the system message is identified by template_hash.
        # prompt_sha256 = SHA-256 of the JSON of the full messages list (system + user) as sent.  source_refs =
        # Facts.build refs.  "seed_text_sent" is the constant False: the prompt carries no seed text by construction
        # (only allowlisted abbreviations and aggregates), and audit_prompt blocks a prompt sharing any 6-gram with the
        # seeds.  timestamp_utc = when this record is created (after the facts and prompt are built, before any LLM
        # call), to the second.
        rec.update({"patient_ref": int(meta["patient_ref"]), "backend": backend.name, "model": backend.model,
                    "prompt_version": prompts.PROMPT_VERSION, "template_hash": th, "style_profile_hash": ph,
                    "prompt": messages[-1]["content"], "prompt_sha256": sha(json.dumps(messages, ensure_ascii=False)),
                    "source_refs": refs, "seed_text_sent": False,
                    "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
        # Pre-send audit of exactly the messages that would be sent; a failure stops the job before any network call.
        pf = audit.audit_prompt(messages, index, meta["birth_date"])
        if pf:
            rec.update(status="blocked_before_send", failures=pf, warnings=[])
            return rec, None, None
        # Up to 3 LLM calls, repeated only when the reply is not a JSON object with the expected keys (a null reply
        # included).  llm_calls counts the calls that returned; usage is the sum over them; response_sha256_all holds
        # the hash of every reply in order (None for a null one) and response_sha256 the last one, the one audited.
        sections, hashes = None, []
        rec.update(llm_calls=0, usage={}, response_sha256=None, response_sha256_all=hashes)
        for _attempt in range(3):
            # ==> PRIVACY BOUNDARY: ``messages`` leaves the machine here (DeepSeek backend). <==
            # Exceptions (HTTP errors after llm's own retries) end the job via work(), keeping ``rec``.
            raw, usage = backend.complete(messages)
            rec["llm_calls"] += 1
            _add_usage(rec["usage"], usage)
            hashes.append(sha(raw))
            rec["response_sha256"] = hashes[-1]
            if isinstance(raw, str):
                try:
                    # Strips a leading "```json" and a trailing "```" fence (a bare leading "```" is not removed and
                    # fails to parse), then parses and normalises the section dict.
                    sections = normalise_sections(json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip()), keys)
                # json.JSONDecodeError is a ValueError.
                except ValueError:
                    sections = None
            if sections is not None:
                break
        if sections is None:
            rec.update(status="rejected", failures=["invalid_json_or_sections"], warnings=[])
            return rec, None, None
        # Pre-save audit of the parsed text against the facts that were sent and the local meta / seed index.
        fails, warns = audit.audit_report(sections, f, meta, index)
        rec.update(status="rejected" if fails else "accepted", failures=fails, warnings=warns)
        if fails:
            # The text goes to rejected_debug.jsonl only with --debug-keep-rejected (explicit opt-in; synthetic data
            # only); the main thread writes it.  Replies that never parsed are not kept.
            dbg = {"report_id": rid, "failures": fails, "text": sections} if debug_keep else None
            return rec, None, dbg  # otherwise the rejected text is not persisted: only its hashes and the reasons
        # Output row in the context's clinical_reports_gestor shape: version is always 1; creation_date is the
        # "YYYY-MM-DD" string from Facts.build; demographic_data copies demographics (birth_date ISO "YYYY-MM-DD" as in
        # demographics.csv -- trino_export.reports_to_parquet rewrites it to the context's dd.MM.yyyy in the Parquet
        # table, so only this JSONL holds the ISO form --, sex code as a string, natio_ref); sections in template order
        # with 0-based section_index.
        report = {"id": rid, "version": 1, "creation_date": meta["creation_date"], "type": kind, "patient_ref": int(meta["patient_ref"]),
                  "episode_ref": int(ep), "demographic_data": {"birth_date": meta["birth_date"], "sex": meta["sex"], "nation": meta["nation"]},
                  "sections": [{"section_id": k, "section_index": i, "section_text": sections[k]} for i, k in enumerate(keys)]}
        return rec, report, None

    # Counters for the manifest: status totals, documents per patient, per type and NOTA_CLIN per patient.  Kept
    # records (--resume) are counted first; ``new`` counts this pass's jobs only.
    status, new = collections.Counter(), collections.Counter()
    per_patient, per_type, course = collections.Counter(), collections.Counter(), collections.Counter()

    def count(rep):
        per_patient[rep["patient_ref"]] += 1
        per_type[rep["type"]] += 1
        if rep["type"] == "NOTA_CLIN":
            course[rep["patient_ref"]] += 1

    # Both outputs are rewritten from scratch: kept lines first (--resume), then the new results.  ex.map submits every
    # job at once and yields results in job order, so the file order is deterministic whatever the thread timing.
    with ThreadPoolExecutor(a.workers) as ex, open(out / "clinical_reports_gestor.jsonl", "w", encoding="utf-8") as rf, \
            open(out / "reports_audit.jsonl", "w", encoding="utf-8") as af:
        for ln_a, ln_r, _rid in kept.values():
            af.write(ln_a + "\n")
            status[json.loads(ln_a)["status"]] += 1
            if ln_r is not None:
                rf.write(ln_r + "\n")
                count(json.loads(ln_r))
        dbg_fh = open(debug_path, "a", encoding="utf-8") if debug_keep else None
        try:
            for n, (rec, rep, dbg) in enumerate(ex.map(work, jobs), 1):
                status[rec["status"]] += 1
                new[rec["status"]] += 1
                # Every job gets an audit record; only accepted ones get a row in the table file.
                af.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if rep:
                    rf.write(json.dumps(rep, ensure_ascii=False) + "\n")
                    count(rep)
                if dbg is not None:
                    dbg_fh.write(json.dumps(dbg, ensure_ascii=False) + "\n")
                # Flush both files every 25 jobs so that an interrupted run keeps most of its results on disk.
                if n % 25 == 0:
                    rf.flush()
                    af.flush()
                    print("  %d/%d  %s" % (n, len(jobs), dict(status)), flush=True)
        finally:
            if dbg_fh is not None:
                dbg_fh.close()
    # Coverage over every accepted report in the table file (kept + new).
    coverage = {"patients_with_reports": len(per_patient), "docs_per_patient": dict(sorted(collections.Counter(per_patient.values()).items())),
                "docs_by_type": dict(per_type), "max_NOTA_CLIN_per_patient": max(course.values(), default=0)}
    # Run summary.  "params" holds the planning flags (types = the effective list) and the pass settings; --workers is
    # omitted.  "seed_docs" and "style_profile" carry the number of seed documents, one digest of the whole seed set
    # and the profile (every field of which can reach a prompt); this file is local but the copy in data/text/ is
    # versioned.  "status_counts" covers this pass plus the kept records; earlier superseded attempts are in
    # reports_audit_attempts.jsonl.
    manifest = {"run_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "backend": backend.name, "model": backend.model,
                "prompt_version": prompts.PROMPT_VERSION, "template_hash": th, "data_dir": a.data,
                "params": {"types": types, "per_patient": a.per_patient, "patients": a.patients, "max_course": a.max_course,
                           "allow_short": a.allow_short, "limit": a.limit, "seed": a.seed, "resume": bool(a.resume),
                           "passes": getattr(a, "passes", None)},
                "seed_docs": {"n": index.n_docs if profile_source else profile["n_docs"], "set_id": profile["seed_set_id"], "k_threshold": profile["k_threshold"],
                              "synthetic": synthetic,
                              "usage": ("k-document style aggregates and allowlisted abbreviations sent to LLM; the seeds are "
                                        "synthetic (earlier FakeNex reports), so no seed-based leak audit; never transmitted")
                              if synthetic else
                              ("precomputed k-document style aggregates (style_profile_source) and allowlisted abbreviations "
                               "sent to LLM; no seed documents were read in this run, so no seed-based leak audit")
                              if profile_source and not index.n_docs else
                              ("k-document style aggregates and allowlisted abbreviations sent to LLM; text itself used only "
                               "locally for leak audit; never transmitted")},
                "style_profile_source": str(profile_source) if profile_source else "seeds",
                "style_profile_hash": ph, "style_profile": profile, "status_counts": dict(status), "coverage": coverage,
                "audit_rules": {"pii_patterns": sorted(audit.PII), "seed_ngram_size": SeedIndex.N, "seed_overlap_fail_at": audit.MIN_HITS_FAIL}}
    if a.resume:
        manifest["resume"] = {"kept": len(kept), "kept_outside_plan": len(outside), "unreadable_lines": unreadable}
    (out / "run_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print("reports: %s -> %s" % (dict(status), out.resolve()))
    print("coverage: %s" % coverage)
    # Rejections and errors do not change the exit code; only blocked prompts do.
    retryable = 0 if getattr(backend, "deterministic", False) else sum(new[s] for s in RETRYABLE)
    return (0 if not status.get("blocked_before_send") else 2), retryable


def main(argv=None):
    """Parse the command line (``argv``, default sys.argv[1:]), run the pipeline and return the exit code of the last pass.

    Flags:
      --data DIR            Phase 1 CSV folder (default "out").
      --seeds DIR           local seed documents (default "docs_seed"); a folder that does not exist is an error.
      --no-seeds            run without seed documents (generic style sentence, no seed-based audit rules).
      --out DIR             output folder (default "out_text").
      --types T [T ...]     documentary types to plan, any of the six (IA_ALTA IQ IR_IMAGE IA_VAL_INI NOTA_CLIN
                            IA_INTR); honoured in both modes.  Default: IA_ALTA IQ IR_IMAGE with --limit, all six with
                            --per-patient.  Unknown values are an argparse error (exit 2).
      --limit N             reports per type in --limit mode (default 5).
      --per-patient N       switch to per-patient mode with up to N documents per patient (0 = off).
      --patients N          number of patients to include in per-patient mode (default 100).
      --max-course N        maximum NOTA_CLIN per patient in per-patient mode (default 1).
      --allow-short         per-patient mode: also include patients with fewer than N possible documents.
      --backend B           deepseek (network; default), openai (any OpenAI-compatible chat-completions server, cloud
                            or local) or mock (offline).
      --model M             model name; DeepSeek default "deepseek-flash", required with openai; not used by the mock.
      --base-url URL        openai backend: API root (".../v1"); "/chat/completions" is appended.
      --api-key-env NAME    openai backend: variable holding the key (default LLM_API_KEY), looked up in the
                            environment and then in --env; without it the request carries no Authorization header.
      --no-json-mode        openai backend: do not send response_format.
      --style-profile FILE  use the aggregate style profile in FILE (a profile, or a run_manifest.json whose
                            "style_profile" is used) instead of building one from --seeds; style.load_profile re-checks
                            it against today's rules (allowlist, k threshold, rounding).  The seed-based audit still
                            uses --seeds.  Recorded in the manifest as style_profile_source.
      --seeds-synthetic     the --seeds documents are synthetic (e.g. reports of an earlier FakeNex run): the style
                            profile is built from them as usual, but the seed-based audit rules (seed_overlap,
                            seed_rare_tokens) are skipped, since there is no real seed text to protect and they would
                            only reject reports for sharing stock phrases with the seeds.  Recorded in the manifest
                            as seed_docs.synthetic.
      --env FILE            file searched for DEEPSEEK_API_KEY when the variable is not set (default ".env").
      --workers N           worker threads (default 8).
      --seed N              seed of planning, NOTA_CLIN days and report ids (default 1); not sent to the LLM.
      --resume              keep the accepted reports in --out and run only the other jobs of the plan.
      --debug-keep-rejected also write the text of audit-rejected reports to rejected_debug.jsonl.
      --passes N            TOTAL number of passes (default 3; 1 = no retry): after the first, up to N - 1 further
                            passes are made in --resume mode while the last one left rejected or errored jobs and the
                            backend is not deterministic.  Blocked prompts are not retried.
    """
    ap = argparse.ArgumentParser(prog="datanex_fake.text")
    ap.add_argument("--data", default="out")
    ap.add_argument("--seeds", default="docs_seed")
    ap.add_argument("--no-seeds", action="store_true", help="run without seed documents (no style profile, no seed audit)")
    ap.add_argument("--style-profile", default=None,
                    help="JSON style profile (or a run_manifest.json) to use instead of building one from --seeds")
    ap.add_argument("--seeds-synthetic", action="store_true",
                    help="the --seeds documents are synthetic (earlier FakeNex reports): build the style profile from them "
                         "but skip the seed-based audit rules (seed_overlap, seed_rare_tokens)")
    ap.add_argument("--out", default="out_text")
    ap.add_argument("--types", nargs="+", choices=ALL_TYPES, default=None,
                    help="types to plan (default: %s with --limit, all with --per-patient)" % " ".join(LIMIT_TYPES))
    ap.add_argument("--limit", type=int, default=5, help="reports per type (when --per-patient is not used)")
    ap.add_argument("--per-patient", type=int, default=0, help="documents per patient (spread across types)")
    ap.add_argument("--patients", type=int, default=100, help="patients to cover with --per-patient")
    ap.add_argument("--max-course", type=int, default=1, help="max NOTA_CLIN (clinical course) per patient")
    ap.add_argument("--allow-short", action="store_true", help="include patients with fewer than --per-patient possible docs")
    ap.add_argument("--backend", choices=["deepseek", "openai", "mock"], default="deepseek",
                    help="deepseek (default), openai (any OpenAI-compatible server: OpenAI, a gateway, or a local "
                         "vLLM / Ollama / llama.cpp / LM Studio) or mock (offline)")
    ap.add_argument("--model", default=None, help="model name (deepseek default: %s; required with openai)" % DEEPSEEK_MODEL)
    ap.add_argument("--base-url", default=None,
                    help="openai backend: API root, e.g. https://api.openai.com/v1 or http://localhost:11434/v1")
    ap.add_argument("--api-key-env", default="LLM_API_KEY",
                    help="openai backend: variable with the API key, read from the environment or --env (optional for "
                         "local servers)")
    ap.add_argument("--no-json-mode", action="store_true",
                    help="openai backend: do not send response_format (for servers that reject it)")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--resume", action="store_true", help="keep accepted reports in --out and run only the rest of the plan")
    ap.add_argument("--debug-keep-rejected", action="store_true", help="also write rejected texts to rejected_debug.jsonl")
    ap.add_argument("--passes", type=int, default=3,
                    help="total number of passes (1 = no retry); passes after the first resume and retry rejected/errored "
                         "reports, never with the deterministic mock backend")
    ns = ap.parse_args(argv)
    code, retry = _run(ns)
    for _ in range(ns.passes - 1):
        if not retry:
            break
        # Automatic passes: resume, and carry blocked records over instead of re-planning them.
        ns.resume = True
        ns.carry_blocked = True
        code, retry = _run(ns)
    return code


if __name__ == "__main__":
    sys.exit(main())
