# FakeNex – a synthetic replica of the DataNex clinical data warehouse

FakeNex is a **100 % synthetic** generator and query service for the 31 tables of `datascope_gestor_prod`, the schema of
DataNex, the clinical data warehouse of Hospital Clínic de Barcelona (queried in production with AWS Athena). It contains **no
patient data**: every patient, episode, result and report is produced by a simulator.

It has three parts:

1. a **patient-trajectory simulator** (Python, standard library + pandas) that fills the 30 tabular tables with clinical and
   temporal consistency, reproducibly from a seed;
2. a **text phase** that writes Spanish free-text clinical reports (`clinical_reports_gestor`) with an LLM from the synthetic
   facts only, behind a privacy and consistency audit; the resulting text is versioned in `data/text/`;
3. a self-contained **read-only Trino image** with the Athena SQL dialect that serves the data over the Trino HTTP API and, by
   default, **completes cohorts**: when a filtered query matches fewer than 10 patients, it generates new patients that satisfy
   the filters with the same simulator.

Typical uses: practising Athena SQL on realistic clinical structures and data-quality traps, testing text-to-SQL assistants and
agents without access to real data, teaching, and developing tools that will later run against the real warehouse.

The context document `context_2026-09-09.txt` is the single specification: tables, columns and types are read from it on
every run, and its `Synthetic` column, `**Synthetic table:**` lines and example rows say how each value is synthesised. To
generate **another database**, rewrite the document's `## Tables` chapter and run the generator on it
(`--context my_hospital.md`); `python -m datanex_fake.describe` drafts the rules from CSV extracts of your database. With the
shipped DataNex document the output is that of the clinical simulator, unchanged. See
[docs/CONTEXT_SPEC.md](docs/CONTEXT_SPEC.md).

> Approach similar to Synthea, but in Python and emitting the DataNex model directly: patient timelines are simulated with
> disease modules (`datanex_fake/modules.py`) instead of producing FHIR/CSV in another model that would need transforming.

## Usage

Requirements: Python 3.11+ and the exact versions in `requirements.txt` (numpy, pandas, pyarrow, sqlglot).

```bash
pip install -r requirements.txt
python -m datanex_fake --patients 2000 --seed 42 --out out
python -m datanex_fake --help
python -m unittest discover -s tests            # FULL=1 also checks full reproducibility (slower)
```

Useful options: `--start/--end` (default 2018-01-01 → 2025-12-31; the simulator starts no events in the last 45 days of the
period, so episodes reach mid-November 2025), `--rate-scale` (multiplies the annual probability of the acute modules,
COVID-19, elective surgery and deliveries; it does not touch outpatient visits, chronic prevalence or background mortality,
and stops being proportional when the probability reaches its caps: see `--help`), `--no-mojibake`, `--no-quirks`,
`--skip-validate`, `--context` (another specification document) and `--engine auto|generic` (`generic` builds every table
from the document's rules, without the clinical simulator). Same seed ⇒ same files (verified across processes and
`PYTHONHASHSEED` values).

Output: one CSV per table (UTF-8, header = schema names, `NULL` = empty cell, timestamps `YYYY-MM-DD HH:MM:SS`, dates
`YYYY-MM-DD`) + `manifest.json` (seed, rows per table, cases per module).

## What is simulated

- **Patients**: ageing age pyramid, chronic conditions depending on age and sex (hypertension, type 2 diabetes, atrial
  fibrillation, heart failure, COPD, CKD, cancer…), anthropometry (with growth curves for children), background (Gompertz) and
  post-discharge mortality.
- **Acute modules** (ED → admission / hospital at home / discharge): pneumonia, heart failure, myocardial infarction, stroke,
  COPD exacerbation, urosepsis, appendicitis, cholecystitis, hip fracture, upper gastrointestinal bleeding, ketoacidosis, acute
  kidney injury, atrial fibrillation, COVID-19 (only 2020-03 → 2022-06), minor ED visits; **elective surgery** (colon, knee
  replacement, waiting list, pre-anaesthesia visit); **deliveries** (with the newborn, `HOSP_RN`, as a new patient). Winter
  seasonality and COVID waves.
- **Dynamic severity**: each admission has a severity trajectory that modulates laboratory results, vital signs, ICU,
  noradrenaline/insulin infusions and outcome.
- The 30 tabular tables are filled consistently with each other (see the validator).

## Documented quirks reproduced on purpose (can be switched off with `--no-quirks` / `--no-mojibake`)

`rc.episode_ref` and `rc.care_level_ref` always NULL; monitor artefacts (TAS=1, SpO2=4); `FIO2`/`PULSIOX` in %; occasional
`PES=0.0`; duplicated `provisions.accession_number` (~4 %), `prov_descr` with a trailing line break and `level_1_ref` with
`_inferido`; double-encoded text in `micro` and `lab_microbiologia`; noradrenaline as `'N.D.'` without ATC from 2022-11-23;
infusion bag filed under the ATC of its diluent; surgeries with NULL `start_date` and `mov_ref = 0`.
The real loading gaps of the production warehouse are **not** reproduced (administrations decaying in 2025, care_levels
incomplete in 2025-Q1, different cut-offs per table): they are artefacts of the hospital's data pipeline, not of clinical care.

## Validator (`datanex_fake/validate.py`, runs after generating)

Headers and types against the schema; unique primary keys; `patient_ref`/`episode_ref` foreign keys; episode ↔ patient;
temporal order; movements within their level and their episode; levels/movements only in EM/HAH/HOSP*; a single `P` diagnosis
per admission; `treatment_ref`, `surgery_ref`, `antibiogram_ref` and pathology links; no activity after death or before birth;
plausible laboratory and weight ranges; and a profile (length of stay, mortality, ICU). The default dataset
(`--patients 2000 --seed 42`) validates with 0 errors and 0 warnings.

## Vocabularies and terminologies

`dicc/` holds 42 code → description dictionaries exported from DataNex and published with the permission of Hospital Clínic
de Barcelona (laboratory, vital signs, drugs, routes, microbiology, antibiotics, care units, provisions, forms, surgery,
procedures, diagnoses, tags...). They contain no patient data. Dictionaries that are third-party terminologies under licence
are **not** distributed, nor is any list of record identifiers (see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).

- **Laboratory** (`dicc/dic_lab_loinc/`): the complete DataNex laboratory dictionary (5,114 rows: local SAP reference,
  description, canonical unit and LOINC code). `catalogs.py` resolves every laboratory code and description from it, so
  `labs` and the `dic_lab_loinc` table (the dictionary in full) cannot drift apart (`tests/test_dictionaries.py` checks it).
  LOINC codes are used under the LOINC licence.
- **Other dictionaries**: used by the cohort growth (`dic_lab_loinc` and `rc_sap` as the measure vocabulary) and available to
  users who need the real code space of DataNex, e.g. to build text-to-SQL questions; `diagnostics_code` keeps the ICD-9-CM,
  ICD-10 (CIE-10-ES) and MDC catalogues only.
- **SNOMED CT is simulated.** The production warehouse codes the problem list (`health_issues.snomed_ref`) and pathology
  diagnoses (`pathology_diagnostic.diag_code`) in SNOMED CT. FakeNex writes synthetic identifiers with the shape of an SCTID
  (long format of an extension concept: item + fictitious namespace `9999999` + partition `10` + Verhoeff check digit,
  `datanex_fake/terminology.py`), so code that parses or validates SCTIDs works, but they are **not SNOMED CT concepts**.
- **ICD-10 / ICD-10-PCS / ATC / DRG and local codes** (`ou_*`, `MIC*`, `Q*`, `prov_ref`): a small illustrative set written in
  the simulator's catalogues, plausible but **not validated** against the official catalogues; only the codes quoted in the
  context document are respected (e.g. `Q01972`).
- `DATANEX_DICC=<dir>` points the generator to another copy of the dictionaries (same layout:
  `<section>/<section>_<entity>.csv`).

## Decisions and limits (read before trusting a result)

- **Reported vs canonical unit**: `dic_lab_loinc.units` is the canonical unit of the parameter (what the context says) and
  `labs.units` the one the laboratory reports. They match except for CRP (`mg/L` in `labs`, `mg/dL` canonical) and lactate
  (`mmol/L` in `labs`, `mg/dL` canonical), as in the production dictionary; converting them would contradict the versioned
  text in `data/text/`.
- `adm_disch.mot_type`: the context says `ST`/`END` but its example rows show `START`; `ST`/`END` is used.
- `movements` has no `mov_ref`; `surgery.mov_ref` is filled with the (1-based) index of the operating-room movement within the
  episode.
- `labs.care_level_ref` is filled while the episode is active but, as in the context, it is not a reliable key of
  `care_levels`.
- The proportions **do not** imitate any hospital; they serve to test queries, not to estimate prevalences.
- Doses are not validated (clinical content, out of scope).
- `.env` is only used for the LLM key of the text phase and for the optional Jupyter settings; it is never committed.

## Structure

`schema.py` (parser) · `spec.py`, `rules.py`, `compose.py`, `sim_model.py` (the document as generation spec) · `describe.py`
(rule drafter) · `catalogs.py` (units, laboratory, drugs, microbiology…) · `dictionaries.py` (reader of `dicc/`) ·
`terminology.py` (simulated SNOMED CT identifiers) · `modules.py` (diseases) · `sim.py` (patients, events, outpatient) ·
`inpatient.py` (ED → admission → surgery → coding) · `clinical.py` (row emitters) · `writer.py` · `validate.py` · `cli.py` ·
`tests/`.

How each piece works and how they chain together (generator, validation, image, SQL proxy, database growth, text):
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Text reports (`clinical_reports_gestor`)

```bash
python -m datanex_fake.text --limit 20 --out out_text            # DeepSeek (deepseek-flash), key from .env
python -m datanex_fake.text --backend openai --base-url http://localhost:11434/v1 --model llama3.1 --limit 20 --out out_text
python -m datanex_fake.text --backend mock --limit 5 --out x     # no network
```

The versioned reports were written with DeepSeek, but any model behind an OpenAI-compatible chat-completions API can be used
with `--backend openai --base-url <api root> --model <name>`: OpenAI, a cloud gateway, or a local server (vLLM, Ollama,
llama.cpp, LM Studio), which keeps the prompts inside the institution. The key is read from `LLM_API_KEY` (or the variable
named by `--api-key-env`, in the environment or `.env`); local servers usually need none. `--no-json-mode` drops
`response_format` for servers that reject it. Any backend gets exactly the same audited prompts and the same audit of the
replies; only DeepSeek output has been reviewed for this release.

For a database described by another context document, free-text columns use the rule `llm` and are filled by
`python -m datanex_fake.text.generic` from the facts of each row's root entity in the generated tables (see
[docs/CONTEXT_SPEC.md](docs/CONTEXT_SPEC.md), section 8).

It generates reports of types `IA_ALTA` (discharge), `IQ` (surgical), `IR_IMAGE` (imaging), `IA_VAL_INI` (initial
assessment), `IA_INTR` (consultation) and `NOTA_CLIN` (clinical course) from the episodes in `out/`, with the `section_id`
values of the context dictionary. Output: `clinical_reports_gestor.jsonl` (schema fields, with nested `demographic_data` and
`sections`), `reports_audit.jsonl` and `run_manifest.json`. The reports are written in Spanish, the language of the production
reports.

**Seed-data policy (`docs_seed/`)**: seed text, if any, **never leaves the machine** and is not in the repository. Only two
things go to the LLM: (a) an aggregate style profile (lengths as means of groups of 5 documents rounded to 10 words, mean
sentence length, and the abbreviations of a **clinical allowlist** — `style.CLINICAL_ABBR` — present in ≥ 5 documents; with
fewer than 5 documents not even that is published) and (b) the synthetic facts of the episode. No other word of the seeds
(surnames, conversion leftovers) reaches the prompt, and the pre-send audit blocks any abbreviation outside the list. The seeds
are used locally only to audit leaks.

**Audit** (prompt before sending, response before saving): PII (email, phone, DNI/NIE, long numbers, URL, signatures,
"Dr./Dra. Name" also in capitals, the real centre's name written as "Clínic"/"Hospital X" — "CLÍNIC" in capitals passes on
purpose, because it appears in the hospital's report headers —, the patient's birth date), literal overlap with the seeds
(6-grams; ≥ 3 ⇒ rejection), rare tokens from the seeds, and consistency with the tables (sex, exitus, primary diagnosis; dates
foreign to the facts = warning). Rejected reports are **not saved** (only a hash and a reason code without values from the
text; `--debug-keep-rejected` is an explicit opt-in).

**Traceability**: each report has in `reports_audit.jsonl` its prompt (synthetic facts only), prompt and response hashes,
model, template version and hash, style-profile hash, seed ids (sha256), source tables and rows, tokens and audit result.
`run_manifest.json` summarises the run.

**Per-patient coverage** (`--per-patient 5 --patients N --max-course 1`): spreads up to 5 documents per patient **across
types** (at most 1 `NOTA_CLIN` per patient); if the patient does not have episodes of enough types, a type is repeated.
`--types` also restricts this mode. Only patients who reach 5 are included (`--allow-short` to include the rest). `--resume`
matches by (type, episode), keeps what was accepted, tolerates missing files or a truncated last line and retries only the
rejected ones. `--passes N` is the **total** number of passes (default 3): the extra passes only repeat rejected or failed jobs,
and with `--backend mock` there is a single one.

**Precomputed style profile** (`--style-profile FILE`): uses the aggregate profile of a previous run (a profile or a
`run_manifest.json`) instead of computing it from `--seeds`; it is filtered again with the current rules (allowlist, k
threshold, rounding). `data/style_profile.json` is the aggregate profile (statistics and allowlisted abbreviations only) of the
15 de-identified seed reports used for the October 2026 text; the versioned November 2026 text was regenerated with it:
`python -m datanex_fake.text --data out --no-seeds --style-profile data/style_profile.json --per-patient 5 --patients 5000
--max-course 1 --seed 1`. **Synthetic seeds** (`--seeds-synthetic`): if the seeds are FakeNex reports, the profile is computed
from them but the seed-based audit rules (`seed_overlap`, `seed_rare_tokens`) are skipped, since they only protect real text.

Limits: a `--seeds` folder that does not exist is an error (use `--no-seeds` to run without seeds); with an empty `docs_seed/`
or fewer than 5 documents there is no style profile nor seed-based audit (the other rules apply, with a warning); the leak
audit is heuristic and does not replace a privacy review.

## Athena-style Trino (self-contained image)

A single `Dockerfile` at the root builds everything: (1) it generates the tabular data with a fixed seed
(`--patients 2000 --seed 42`), (2) it creates the Trino Hive metastore over Parquet with the exact types of the context and
(3) it produces a final image on `python:3.11-slim-trixie` (Python is needed for the SQL proxy, the database growth and
Jupyter): a JRE trimmed with `jlink`, only Trino's Hive connector, Caddy and a non-root user (uid 65532). The text
(`clinical_reports_gestor`) is not regenerated during the build (it costs LLM calls): it is versioned in `data/text/`, and the
build **fails** if it does not match the generated data (`check_text_refs`). Catalog `awsdatacatalog`, schema
`datascope_gestor_prod`, 31 tables, Trino 483 (same family as Athena engine v3).

```bash
docker compose up -d --build                         # local: http://localhost:8080
python -m datanex_fake.trino_check                   # counts, types, Athena queries and read-only checks
```

Connection (no password): JDBC `jdbc:trino://localhost:8080/awsdatacatalog/datascope_gestor_prod`, or CLI:
`docker exec -it datanex-trino-lite /opt/jre/bin/java --enable-native-access=ALL-UNNAMED -jar /opt/trino-cli.jar --catalog awsdatacatalog --schema datascope_gestor_prod`.
Queries with the `datascope_gestor_prod.` prefix work as in Athena. How to connect pandas, SQLAlchemy, VSCode or an LLM agent:
[docs/CONNECT.md](docs/CONNECT.md).

**Security (designed to be exposed)**: every user is read-only (there is no `admin`: without authentication it could be
impersonated with a header), the web UI is disabled (it would show everyone's queries), each **user name** only sees its own
queries (anyone using the same `X-Trino-User` sees and cancels the queries of others with that name: that is why the client and
Jupyter use a random `user-xxxxxxxx` name by default), `system.runtime` is denied (`system.jdbc` and `system.metadata` stay
readable for JDBC/DBeaver and SQLAlchemy), `SET SESSION` and session properties are blocked (the proxy silently drops the
`query_max_run_time`/`query_max_execution_time` that JDBC sends with `setQueryTimeout`), and there are hard limits: 384 MB per
query, 10 min, 4 concurrent queries and 30 queued in total, and at most 2 running and 10 queued per user group (users are split
into groups by the last character of the name). An abusive query (a `CROSS JOIN` of `labs`) is cut after a few seconds. **There
is no authentication**: restrict access with your host's IP filtering or a proxy if you do not want anyone to query it.

### Deployment

Any container host that builds from the `Dockerfile` works. The reference deployment (`fakenex.sliplane.app`) runs on Sliplane:

1. Connect the repository and use the root `Dockerfile` (context `/`); Sliplane does not use `docker-compose.yml`, which is for
   local use only.
2. Expose port `8080` over HTTP (it is detected from the `EXPOSE`; if needed, `PORT=8080`). TLS is terminated by the host.
3. Health check: path `/v1/info` (returns 200 without authentication). Do not use the root `/`: it shows a landing page with
   Jupyter off and redirects (302) to `/jupyter/` with Jupyter on.
4. No volumes: the data are inside the image (redeploy = fresh data, no risk of corruption). No mandatory environment variables.
5. A server with **≥ 2 GB of RAM** without Jupyter (Trino uses ~1 GB; adjust with `TRINO_JAVA_OPTS`, default `-Xmx768m`) and
   **≥ 4 GB** with Jupyter.

#### Manual deployments

Each deployment rebuilds the image and discards the patients the database growth added since the previous one, so it is
convenient to deploy occasionally and by hand rather than on every commit: disable automatic deployment of new commits in the
host and trigger deployments manually. Never commit a deploy hook or paste it anywhere public; rotate it if it leaks. After
deploying, check that a new instance started (`curl -sS https://<host>/v1/info` returns `"starting":false`) and run a smoke
query with `tools/fakenex_query.py`, e.g. `SELECT count(*) FROM datascope_gestor_prod.episodes`, which returns 30268 on a
freshly deployed image.

Clients connect over HTTPS to the host. A Caddy proxy listens on port 8080 and forwards to Trino (internal port 8081) and, if
enabled, to Jupyter (`/jupyter`); Trino honours the `X-Forwarded-*` headers (`http-server.process-forwarded=true`). The build
downloads `trinodb/trino:483` (~1 GB, used only as the source of the jars) and takes several minutes.

### Jupyter in the same service (`DEBUG=true`)

It is not a separate service: it ships in the same image and on the same public port, at `https://<host>/jupyter`. **It only
starts if `DEBUG=true` and `JUPYTER_PASSWORD` is strong** (12+ characters, without `password` or `12345`); there is no default
password. Otherwise `/jupyter` returns 404, Trino keeps working and the reason is logged (`[launch] jupyter: OFF (...)`). It
includes the Trino client, pandas, matplotlib and jupysql, already connected to `awsdatacatalog.datascope_gestor_prod`, and the
notebook `00_getting_started.ipynb`. Inside any notebook: `q("SELECT ...")` returns a DataFrame and `%%sql` works if jupysql is
available.

- **Where to set them:** the container reads the environment variables and, if missing, a `.env` (if present). On a hosted
  service, set them as service variables (the password as a secret): the `.env` is neither committed nor copied into the
  image. Locally, `docker compose` takes them from the root `.env` (only those two reach the container).
- **Security:** Jupyter executes arbitrary code; anyone with the password can use the server (including outbound internet).
  It is a single shared password without attempt limits. Terminals are disabled and the process is not root. Do not leave
  `DEBUG=true` in production unless you need it.
- **Agent document** ([docs/SKILL.md](docs/SKILL.md)): explains how everything works for LLM agents and starts with **rule no.
  1: really execute against the API**. Agents often run in a sandbox without network, so the document makes them ask the user
  for access to the host instead of simulating or inventing results; the same rule is in the note of `/context` and in the
  error message of `/tool` when there is no network. A tool that only issues GET requests is not enough: Trino requires POST.
- **Public endpoints without authentication** (plain text, served by Caddy from the image): `/tool` (client
  `tools/fakenex_query.py`), `/context` (the context document, preceded by an environment note, `runtime/context_header.txt`)
  and `/guide` (`docs/CONNECT.md`). So an LLM only needs the service URL. To remove one, delete its entry in `PUBLIC_ROUTES` in
  `runtime/launch.py`.

## Automatic database growth (`runtime/cohort.py`, `runtime/grow.py`, `runtime/predicates.py`)

To practise and rehearse calls before running them for real, **a query with filters that selects fewer than 10 patients does
not return an empty set because of the limitations of the test database**: FakeNex **adds 10 new patients that satisfy those
filters** (in all tables, with the patient generator) and then runs the query **unchanged**. It runs in the same proxy as
`runtime/sqlshim.py` (only `POST /v1/statement`, after the `UNNEST` rewrite). The database grows while the service lives; on
redeployment it is rebuilt from the image. Users still cannot write: only the system itself writes.

With an image built from another context document, the same proxy completes cohorts of that database's root table with the
document's rules instead of the clinical simulator (`runtime/gengrow.py`; see
[docs/CONTEXT_SPEC.md](docs/CONTEXT_SPEC.md), section 7).

1. **Analysis** (with `sqlglot`, Trino dialect): the filters of `WHERE` and `JOIN ... ON` of each scope (query, CTEs,
   subqueries) are extracted and attached to the base tables: `=`, `<>`, `IN`, `NOT IN`, `LIKE`, `regexp_like`, `<`/`>`,
   `BETWEEN`, `IS [NOT] NULL`, with wrappers (`lower`, `upper`, `trim`, `coalesce`, `cast`, `year()`, `date()`,
   `substr(col,1,n)`) and constants (`current_date`, `date_add`, intervals). A top-level `OR` contributes one branch per
   patient. What cannot be built (non-invertible functions, comparisons between columns, content of the text sections) is
   ignored.
2. **Probe**: `SELECT count(DISTINCT patient_ref)` is run over the real `FROM/JOIN/WHERE` of the query (without `GROUP BY`,
   `ORDER BY` or `LIMIT`). With 10 or more, the query passes untouched.
3. **Generation** (`runtime/grow.py`, which uses `datanex_fake`): for each patient the timeline is anchored on the temporal
   filters and the clinical modules are tried (pneumonia, sepsis, hip fracture, delivery, outpatient visit...); the one that
   naturally satisfies most filters wins. What is still missing (a drug, a laboratory value, a code no module emits) is forced
   on rows of that same patient. If existing rows satisfy the categorical filters, their content (code, unit, description...)
   is copied so that the forced value is consistent. Text: up to five reports of other patients chosen at random **without
   repetition**, relabelled. A patient that cannot be made consistent (activity before birth or after death, care levels in an
   outpatient episode, an admission without exactly one primary diagnosis, a negation that forbids an essential row) is dropped
   and the reason is logged, so a batch can have fewer than 10 patients. No generated row has a date later than now.
4. **Writing**: each batch has its own block of identifiers (`patient_ref`/`episode_ref` = 1,000,000,000 + batch × 1,000,000 +
   n; `care_level_ref`, `treatment_ref` and `surgery_ref` = 100,000,001 + batch × 1,000,000 + n; report ids = 10¹⁰ + batch × 10⁶
   + n; text keys get the suffix `~g<batch>`), so they never clash between batches or with the original database. Each table
   receives an extra Parquet file `grow_NNNN.parquet`; the batch is **all or nothing**. Trino reads it on the next query.

- **Markers:** the added patients are recognised by `patient_ref ≥ 1000000000`; the response of the query that triggered them
  carries the `X-FakeNex-Generated-Cases` header with the number of patients written.
- **Limits:** at most 30 growths per hour and 500 in total per deployment; beyond that, the query runs on the existing data and
  the response carries `X-FakeNex-Notice` with the reason. Growth never breaks a query: any internal failure (150 s budget,
  Trino busy, unparsable SQL) leaves the database as it was and runs the original query.
- **Negations** (`NOT EXISTS`, `NOT IN (subquery)`, anti-joins `LEFT JOIN ... WHERE b.col IS NULL`, `NOT LIKE`) are forbidden
  groups: after generating each patient, the rows that satisfy all the filters of a group are deleted, cascading to the rows
  that depend on them. Contradictory filters are rejected without generating.
- **Absurd values and clinically impossible combinations** (age over 120, dates in the future or in the year 3000,
  non-clinical magnitudes, a delivery in a man, Alzheimer's disease in a child, a negative creatinine...) generate nothing.
- **Zero is kept when it is the documented real behaviour:** an accented filter on the double-encoded columns of `micro` and
  `lab_microbiologia` is not completed. Nor is a query filtering by `patient_ref`/`episode_ref`, without filters, with
  `HAVING`/`QUALIFY`, or filtering on the report text.
- **Switching it off:** environment variable `FAKENEX_COMPLETE=false`. **For a reproducible benchmark** (for example a
  text-to-SQL evaluation whose ground truth must not depend on the order in which queries were run), switch growth off or add
  `AND <alias>.patient_ref < 1000000000` to see only the original database.

The complete behaviour (instances, durations, `UNION`/`INTERSECT`/`EXCEPT`, partial negations, plausibility rules) is described
in [docs/SKILL.md](docs/SKILL.md) (section 3) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (sections 6.3–6.5).

Differences from real Athena: no workgroups, no bytes-scanned limit, no Glue (file metastore), no `OPTIMIZE`/`MSCK`, and the
exact Trino version of Athena is not public.

## Alignment with the context document (SQL compatibility layer)

The context document is the source of truth: its SQL patterns must work as written. Trino 483 alone rejects
`UNNEST(cr.sections) AS u(sec)` and `WITH ORDINALITY AS u(sec, section_pos)` (an `UNNEST` of `array(row)` returns one column per
field), so `runtime/sqlshim.py` rewrites **only those forms** before they reach Trino:
`UNNEST(X) AS u(sec)` → `UNNEST(transform(X, e -> ROW(e, e.section_id, e.section_index, e.section_text))) AS u(sec, section_id, section_index, section_text)`.
So `sec.section_id`, `sec.section_text` and also plain `section_id`/`section_text` work. The other forms (`AS sec`, the list
with the three fields) pass untouched, and nothing inside literals, quoted identifiers or comments is touched. Caddy sends only
`POST /v1/statement` to that layer (everything else goes straight to Trino).

FakeNex deliberately accepts a syntax plain Trino does not; if real Athena rejected it, the error would be in the context
document. Checked: the rewrite and proxy tests (`tests/test_sqlshim.py`) and the document's patterns run against a deployed
Trino after the rewrite; `trino_check` includes them as mandatory checks.

## What is in the repository

- **Included**: code, the DataNex dictionaries (`dicc/`, without third-party terminologies), `context_2026-09-09.txt` (the schema documentation of
  DataNex, already public in the hospital's documentation wiki; the production volumes it quoted have been removed from this
  copy; it now also carries the generation rules and synthetic example rows taken from FakeNex output), `data/text/` (synthetic text + audit: prompts with synthetic facts, hashes and sha256 ids of the seeds, never their
  text), `data/style_profile.json` (aggregate statistics only) and `data/expected_row_counts.json`.
- **Excluded** (`.gitignore`/`.dockerignore`): `.env` (API keys), `docs_seed/` (seed documents of the text phase), `out*/`.
- **Not distributed**: SNOMED CT descriptions, the ATC index, the SNOMED and ACR catalogues of `diagnostics_code`, the list of
  pathology sample identifiers and any other terminology release (see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
- CI (`.github/workflows/ci.yml`): tests + data reproducibility + image build + Athena checks against the container.
- If you change the generator or the seed, regenerate `data/text/` (`python -m datanex_fake.text ...`) and
  `data/expected_row_counts.json`.

## Licence

MIT, copyright Hospital Clínic de Barcelona (see [LICENSE](LICENSE)). Third-party terminologies and software: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Contact

Ramses Marrero García — AI Laboratory, Hospital Clínic de Barcelona — rmarrero@clinic.cat
