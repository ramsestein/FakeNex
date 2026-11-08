"""Phase 2: LLM-generated clinical reports (clinical_reports_gestor) with leak audit and provenance.

Run with ``python -m datanex_fake.text`` (see __main__.py / pipeline.main for the flags).  The package turns the
synthetic Phase 1 tables (CSV files written by ``python -m datanex_fake``) into free-text clinical reports shaped like
the ``clinical_reports_gestor`` table of the context file (id, version, creation_date, type, patient_ref, episode_ref,
nested demographic_data and an array of sections).

Modules, in data-flow order:

  pipeline.py  CLI, job planning (--limit / --per-patient, any of the six types), report ids, --resume / --passes,
               worker threads, and the writing of every output file.  The only module that writes files.
  facts.py     Reads the Phase 1 CSVs (``--data``) and builds, per job, the fact sheet that goes into the prompt
               (synthetic data only, limited to what is known at the moment the document is written), the source
               references for the audit trail and the local metadata (birth date, sex, nation, creation date) used
               for the output row and for the audit.
  style.py     Reads the local seed documents (``--seeds``, real anonymised reports).  Produces (a) a style profile
               whose published fields are only filled with >= K_MIN (5) documents (k-document length aggregates,
               mean sentence length, and abbreviations of the curated CLINICAL_ABBR allowlist) and (b) an in-memory
               SeedIndex (hashed 6-grams + a set of rare tokens) used by the leak audit.  Seed text is not returned
               to any other module.
  prompts.py   Builds the [system, user] chat messages from (type, facts, style profile); PROMPT_VERSION and
               template_hash() (a hash of the rendered template) identify the template in the audit trail.
  llm.py       Backends: DeepSeek (HTTPS; the only network access in the package) and Mock (offline, deterministic).
  audit.py     Rule-based checks on the prompt before it is sent (audit_prompt) and on the parsed response before it
               is saved (audit_report): PII patterns, verbatim reuse of seed text, rare seed tokens, consistency with
               the facts.

Outputs (all in ``--out``): clinical_reports_gestor.jsonl (accepted reports only), reports_audit.jsonl (one
provenance/audit record per job of the run, accepted or not), run_manifest.json (run summary),
reports_audit_attempts.jsonl (records superseded by --resume passes since the last fresh run) and, only with
--debug-keep-rejected, rejected_debug.jsonl (texts of reports that failed the audit).

Privacy boundary: the only data that leaves the machine is the ``messages`` list built by prompts.build_messages and
posted by llm.DeepSeek.complete, i.e. the fixed system prompt, the type/section instructions, the style sentence
(derived from the profile fields ``words``, ``avg_sentence_words`` and ``abbreviations``) and the synthetic fact sheet.
The only seed-derived words in it are allowlisted clinical abbreviations (style.CLINICAL_ABBR), among them the
upper-case centre name "CLÍNIC", which the project owner decided may appear.
"""
