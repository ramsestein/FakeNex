# FakeNex — PhysioNet software project description

## Discovery

| Field | Value |
| --- | --- |
| Title | FakeNex: a simulator of the Hospital Clínic de Barcelona clinical data warehouse with query-driven cohort completion |
| Version | 1.0.0 |
| Short description | Software that generates and serves 100 % synthetic databases with the 31-table structure of DataNex, the clinical data warehouse of Hospital Clínic de Barcelona, which cannot be shared; it is used to prepare queries and pipelines before collaborating with the hospital and to practise with text-to-SQL and speech-to-SQL agents. |
| Keywords | synthetic data; electronic health records; clinical data warehouse; text-to-SQL; Trino; Amazon Athena; patient simulation; benchmarking |
| Licence | MIT |
| Access policy | Open access |
| Authors | Ramses Marrero García (Hospital Clínic de Barcelona; Universitat de Barcelona) |
| Corresponding author | Ramses Marrero García, rmarrero@clinic.cat |
| Code repository | github.com/ramsestein/FakeNex (branch `main`) |

### Code metadata

Metadata table C1–C9 of the Elsevier template (SoftwareX and Software Impacts), in case the software is also submitted as an article. SoftwareX only accepts GitHub repositories in this table.

| No. | Code metadata description | Value |
| --- | --- | --- |
| C1 | Current code version | 1.0.0 (to be tagged on `main`) |
| C2 | Permanent link to code/repository used for this code version | https://github.com/ramsestein/FakeNex |
| C3 | Permanent link to Reproducible Capsule | This repository on PhysioNet |
| C4 | Legal Code License | MIT |
| C5 | Code versioning system used | git |
| C6 | Software code languages, tools, and services used | Python 3.11; Trino 483; Caddy 2; Docker; Apache Parquet (pyarrow); sqlglot; JupyterLab (optional); the DeepSeek API or another OpenAI-compatible API, cloud or local (text phase only) |
| C7 | Compilation requirements, operating environments and dependencies | Python ≥ 3.11 with numpy, pandas, pyarrow and sqlglot at the exact versions of requirements.txt; Docker for the service (at least 2 GB of RAM, 4 GB with JupyterLab); cross-platform generator |
| C8 | Developer documentation | README.md, docs/ARCHITECTURE.md, docs/CONTEXT\_SPEC.md, docs/CONNECT.md and docs/SKILL.md in the repository |
| C9 | Support email for questions | rmarrero@clinic.cat |

## Abstract

DataNex is the institutional clinical data warehouse of Hospital Clínic de Barcelona: 31 tables of care activity queried with Amazon Athena. Data protection regulations prevent sharing it outside the hospital, which is open to collaborating case by case.

FakeNex is not a dataset but software that simulates DataNex: it generates synthetic databases with the same structure on demand, serves them with the same SQL dialect and enlarges them according to the queries it receives. Collaborators can develop and test queries and pipelines against the real schema and, within an agreed collaboration, later run them on DataNex without the data leaving the hospital. It is also a practice environment for agents and text-to-SQL systems, and a tool for teaching clinical data. A seeded patient-trajectory simulator, built from clinical knowledge rather than from the hospital's cohort, fills the 30 tabular tables with coherent data and reproduces the warehouse's documented anomalies. The schema and the rules of every column are read from a single context document, which another centre can rewrite to generate its own database.

A separate phase writes clinical reports in Spanish with a language model from synthetic facts only. A read-only Trino service serves the 31 tables and, when a filtered query returns fewer than 10 patients, generates new patients that satisfy the filters. The default configuration (seed 42, 2,133 patients) is rebuilt byte for byte. FakeNex contains no patient data and is not suitable for clinical inference.

## Background

DataNex is the institutional clinical data warehouse of Hospital Clínic de Barcelona. It gathers in a single schema (`datascope_gestor_prod`, 31 tables), as of November 2026, the care activity recorded in the hospital's systems: episodes and movements, diagnoses and procedures, laboratory, vital signs, drug prescription and administration, microbiology, surgery, pathology, nursing forms and free-text clinical reports. It is queried with Amazon Athena, whose engine incorporates functionality from Trino [\[1\]](https://docs.aws.amazon.com/athena/latest/ug/engine-versions-reference-0003.html), [\[2\]](https://trino.io/docs/current/), and it combines local SAP codes, ICD-9-CM and ICD-10 coding, SNOMED CT problem lists, laboratory parameters mapped to LOINC and text in Catalan and Spanish.

Because these are patients' health data, data protection regulations prevent sharing DataNex outside the hospital. We believe this should not close the door to joint research: Hospital Clínic de Barcelona is open to collaborating case by case, in agreed projects in which the analysis runs inside the hospital. FakeNex exists so that such a collaboration can start before touching any data: an external group can write and debug its queries, pipelines and models against the real structure of DataNex and arrive at the collaboration with tested code.

FakeNex is not a synthetic dataset but software that simulates the warehouse. What is distributed is the generator, the validator and the query service; the data are their output. Each user can generate a database of the size, period and seed they need, regenerate it identically whenever they want and serve it with the same engine and SQL dialect as DataNex. The software also includes a default set of simulated patients (2,133 patients, seed 42) for tests and first trials; it is limited and does not represent any reality of the hospital. How the patients are generated, with all its logic, is explained in Technical Implementation.

The same environment also serves to practise with agents and systems that translate written or spoken natural-language questions into SQL (text-to-SQL and speech-to-SQL). Within the hospital, FakeNex is also used for internal teaching and as a practice tool so that our own physicians and researchers can learn to work with DataNex without accessing patient data, with the aim of preserving their privacy and minimising the use of private data whenever possible.

Finally, FakeNex is offered as a reusable framework for other institutions in the same situation: centres whose clinical data cannot leave their premises but that want to collaborate with others. Because the schema and the generation rules live in a single context document, each centre can rewrite it for its own warehouse and publish a synthetic replica with its structure, without changing the code. Several centres can thus share the shape of their data, prepare common queries and pipelines and take tested code to each hospital, which makes cooperation between centres easier without any patient data leaving them.

Open clinical databases such as MIMIC-IV, distributed through PhysioNet, have made reproducible research on electronic health records possible outside the hospitals that produced them [\[3\]](https://doi.org/10.1038/s41597-022-01899-x), [\[4\]](https://doi.org/10.1038/s44360-026-00096-z). They have also become the reference environment for natural-language access to health records: MIMICSQL [\[5\]](https://doi.org/10.1145/3366423.3380120), EHRSQL [\[6\]](https://proceedings.neurips.cc/paper_files/paper/2022/hash/643e347250cf9289e5a2a6c1ed5ee42e-Abstract.html) and the EHRSQL 2024 shared task [\[7\]](https://doi.org/10.18653/v1/2024.clinicalnlp-1.62) evaluate text-to-SQL models on MIMIC and eICU, and M3 connects language models to MIMIC-IV through the Model Context Protocol [\[8\]](https://doi.org/10.48550/arXiv.2507.01053).

FakeNex is also inspired by the synthetic versions of SUPREME, the clinical big-data research search platform of Seoul National University Hospital (SNUH) [\[9\]](https://simtri.snuh.org/static/site/download/SIMTRI.pdf), which bring the same idea to another hospital: offering the structure of institutional data without exposing patient records.

Synthetic health record generators avoid disclosure risk by simulating patients instead of transforming real records. Synthea simulates patients' lives with disease modules and exports FHIR and CSV in its own data model [\[10\]](https://doi.org/10.1093/jamia/ocx079). Using it for DataNex would still require translating its model, codes and timing into the DataNex tables, and it would not reproduce the warehouse's documented defects (for example double-encoded text, vital signs without an episode key or catalogue changes), which are precisely what a query tool has to learn to handle.

## Software Description

FakeNex has three components that run in sequence (a tabular simulator, a text phase and a query service) and a system to adapt it to other databases. That system rests on the context document and a rule engine: anyone with a warehouse whose structure resembles DataNex can describe it in their own document and reuse FakeNex without changing the code.

The software was developed in the second half of 2026 in Python 3.11 from the DataNex documentation, which is the single source of truth for the schema and the generation: column names, types, keys and synthetic rules are read from it on every run, and its SQL patterns must work unchanged on the service.

It is deployed as a single Docker container. In production, the query service, the SQL proxy with cohort completion and the public files are running; the simulator, the validator and the rule engine run when the image is built, and the text phase does not run in the deployment.

![How FakeNex works · image build and running service](figures/fig1_how_it_works_en.png)

The build is deterministic: the context document and the seed rebuild the same tables, and the validator stops the image on any error. At run time, every query goes through the SQL proxy before reaching Trino.

![Case generation from a query · cohort completion](figures/fig2_case_generation_en.png)

Only a query with fewer than 10 patients and plausible filters generates cases; otherwise the query runs as it is. Completion is off with FAKENEX\_COMPLETE=false.

![FakeNex in production · container deployed at fakenex.sliplane.app](figures/fig3_production_en.png)

Every request enters through Caddy: SQL queries go through the proxy before reaching Trino, and only the proxy writes to the warehouse, when it completes a cohort.

| Component | Status in production | Where |
| --- | --- | --- |
| Read-only Trino service | In production | fakenex.sliplane.app, port 443 |
| SQL proxy and cohort completion | In production, enabled | Inside the container, in front of Trino |
| Public files | In production | /context, /tool, /guide |
| JupyterLab | Optional; enabled in the current deployment, password-protected | /jupyter |
| Tabular simulator, rule engine and validator | Run when the image is built, on every deployment | First stage of the Dockerfile |
| Text phase (LLM) | Does not run in production; the text is versioned and checked at build time | data/text/ |
| Query client | Distributed; runs on the user's machine | /tool, tools/fakenex\_query.py |

### Repository contents

The project is a single folder (about 44 MB) with the source code, the DataNex dictionaries, the schema documentation and the versioned synthetic text; the tabular data are regenerated from it.

| Path | Contents |
| --- | --- |
| `README.md` | Overview, usage, decisions and limits |
| `LICENSE`, `THIRD_PARTY_NOTICES.md` | MIT licence (Hospital Clínic de Barcelona); third-party terminologies and software |
| `requirements.txt` | Exact versions of numpy, pandas, pyarrow and sqlglot |
| `context_2026-11.txt` | DataNex schema documentation (31 tables) and generation specification (per-column rules, per-table directives and synthetic example rows), read on every run; no production volumes |
| `datanex_fake/` | Tabular simulator, context-document rule engine, rule drafter, validator, Parquet export, service check and simulated SNOMED CT identifiers |
| `datanex_fake/text/` | Report generation pipeline (fact sheets, prompts, LLM connectors, audit) |
| `dicc/` | 42 DataNex code → description dictionaries (laboratory with LOINC, vital signs, drugs, routes, microbiology, antibiotics, units, services, forms, surgery, procedures, ICD diagnoses, tags) |
| `data/text/` | 7,830 synthetic reports, their audit records and the run manifest |
| `data/style_profile.json`, `data/expected_row_counts.json` | Aggregate style statistics; expected row counts of the default set |
| `runtime/` | Container launcher, SQL compatibility layer and cohort completion (`cohort.py`, `grow.py`, `predicates.py`) |
| `trino/` | Trino configuration (read-only rules, resource groups) and metastore build script |
| `tools/fakenex_query.py` | Single-file query client using only the standard library; maintenance script that refreshes the document's example rows |
| `jupyter/` | Start-up script and example notebook of the optional JupyterLab |
| `docs/` | `ARCHITECTURE.md` (internals), `CONNECT.md` (clients), `SKILL.md` (guide for LLM agents), `CONTEXT_SPEC.md` (how to write the context document for another database) |
| `tests/` | 367 unit tests |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | Image, local run, continuous integration |

## Technical Implementation

### Tabular simulator

All randomness comes from a single seeded generator, so the same seed and options produce identical files across processes. The parameters (prevalences, incidences, lengths of stay, laboratory and vital-sign ranges) come from general clinical knowledge: they aim for every trajectory to be clinically coherent, but they have not been fitted to the Hospital Clínic cohort or to any other patient data. Patients are drawn from an ageing population pyramid. Chronic conditions (hypertension, type 2 diabetes, dyslipidaemia, atrial fibrillation, heart failure, ischaemic heart disease, COPD, chronic kidney disease, hypothyroidism, depression, previous stroke, obesity and cancer) are assigned with age- and sex-dependent prevalences, with interactions (for example, kidney disease is more likely with diabetes or hypertension). Children follow growth curves, and background mortality follows a Gompertz hazard [\[11\]](https://doi.org/10.1098/rstl.1825.0026) scaled by comorbidity.

Events are sampled per calendar year from 17 disease modules, each defined by its incidence at age 70, an age slope, risk factors, sex weights and seasonality (winter peaks; COVID-19 only between March 2020 and June 2022). The entry routes are the emergency department, elective surgery and delivery; outpatient blocks and follow-up visits complete the trajectory. Each admission follows an itinerary (emergency department, ward, ICU, hospital at home, operating room) with log-normal lengths of stay, and a severity trajectory modulates laboratory results, vital signs, ICU admission, vasoactive and insulin infusions and death. Medication plans are made consistent (no overlapping anticoagulants, intravenous-to-oral switch), and discharge coding assigns exactly one principal diagnosis per admission.

The simulator deliberately reproduces the documented anomalies of the real warehouse (vital signs without an episode key, monitor artefacts, duplicated accession numbers, double-encoded text, a catalogue change after which noradrenaline loses its ATC code, surgeries without timestamps); each can be switched off. It does not reproduce the loading gaps of the production pipeline.

### Text simulator (clinical reports)

The `clinical_reports_gestor` table holds reports in Spanish of six types (discharge, surgical, imaging, initial assessment, consultation and progress notes). For each report a fact sheet is built from the synthetic tables, limited to what was known on the report's date (for example, a surgical report sees nothing after the end of the operation). A prompt with the fact sheet, the section template of the report type and an aggregate style profile (both derived from synthetic example reports, and modifiable to fit the target system) is sent to a language model (the versioned reports were generated with deepseek-flash through the DeepSeek API), and the reply is normalised to the expected sections.

The model connector is interchangeable: any model behind an OpenAI-compatible API works, in the cloud or on a local server (vLLM, Ollama, llama.cpp or LM Studio), which keeps the prompts inside the institution. All connectors receive the same audited prompts and go through the same audit of the reply. Two audits block leaks: one before the prompt is sent and another before the reply is saved (personal identifiers, names after a title, addresses, dates of birth, n-gram overlap with the example reports, unsupported figures, sex and death contradictions).

The section templates and the style profile were derived from 15 synthetic example reports: only their form was used (the sections of each report type and, as statistics over at least 5 documents, rounded length quantiles, mean sentence length and clinical abbreviations from an allowlist), not their content. No real patient report was used at any stage. Each report is traceable to its prompt, its hashes, the model, the template version and the source rows. The text versioned in this published release (7,830 reports from 1,566 patients) was checked at build time against the current tables.

### Validation

After generation, a validator checks every file against the schema (headers, types, date validity, integer ranges), primary and foreign keys, patient–episode consistency, the temporal order of 12 start/end pairs, that movements stay within their care level and episode, a single principal diagnosis per admission, the links of treatments, surgeries, antibiograms and pathology, the absence of activity before birth or after death, and the plausibility of laboratory, weight and age ranges. Any error fails the image build. The default set validates with 0 errors and 0 warnings.

When the context document describes another database, a structural check is applied instead: types, uniqueness of single-column primary keys and existence of the values linked with `ref` and `parent`.

### Vocabularies and simulated terminology

Laboratory parameters take their local code, description and LOINC code [\[12\]](https://doi.org/10.1373/49.4.624) from the hospital's laboratory dictionary, which is also published in full as the `dic_lab_loinc` table (5,114 rows). SNOMED CT content is not redistributed: the problem list and the pathology diagnoses carry synthetic identifiers built with the structure of an SCTID (item identifier, a fictitious namespace 9999999, partition 10 and a Verhoeff check digit) [\[13\]](https://docs.snomed.org/snomed-ct-specifications/snomed-ct-release-file-specification/snomed-ct-identifiers/6.2-sctid-representation), [\[14\]](https://ir.cwi.nl/pub/13045). They validate as SCTIDs but are not SNOMED CT concepts. The ICD-10, ATC and DRG codes used by the simulator are a reduced illustrative set.

### The context document as specification

The context document is both the documentation read by a person or an SQL agent and the generator's complete specification. Each table of its `## Tables` chapter carries three elements the generator reads: the column table with a fifth column, `Synthetic` (the rule of each column), a `**Synthetic table:**` line (how many rows the table has and which parent table they hang from) and some example rows. In the DataNex document, the example rows were taken from FakeNex's synthetic output.

| Element | Examples |
| --- | --- |
| Column rules | `seq`, `enum(URG:59\|MIN:7\|…)`, `int(a..b)`, `float(a..b, d)`, `normal(mean, sd)`, `date(a..b)`, `timestamp(a..b)`, `after(extrac_date, 0..6 h)`, `pattern(LAB####)`, `examples`, `parent(column)`, `ref(table.column)`, `null`, `sim`, `llm` |
| Modifiers | `null=p`, `min=x`, `max=x`, `unique` |
| Table directives | `rows=N`, `rows=patients`, `rows=per(care_levels, 9..64, p=0.786)`, `sim(table)` |

FakeNex can fill the tables in two ways:

- **`auto` engine (default).** The clinical simulator fills the DataNex tables and columns; the document's rules only fill new or renamed tables or columns.
- **`generic` engine.** The whole database is generated from the rules, without the simulator.

In the DataNex document every rule is written as `sim or <rule>`: with `auto` the simulator wins and with `generic` the rule applies. The document alone is therefore enough to generate a complete database with the desired structure. The rules use their own random generator, derived from the seed, so they do not alter the simulator's output: with the DataNex document, the default output is byte-identical to that of the version without rules.

To describe another database it is enough to rewrite that chapter and generate again, without changing the code. The `python -m datanex_fake.describe` tool drafts the directives and rules from CSV extracts of the database to be described. It applies disclosure control: ranges are percentiles (p1–p99), never the minimum and maximum, an `enum` only lists values observed at least 10 times, and no free text or rows are copied. The draft must be reviewed before the document is published. The full guide is in `docs/CONTEXT_SPEC.md`.

### Query service and cohort completion

The previous sections describe the simulation system, which builds the initial database before it is deployed. This one describes the online completion system: while the service is running, when a query selects fewer than 10 patients, the same generators create new patients that satisfy it and add them to the database before answering. The second diagram in Software Description summarises this flow.

A fixed synthetic database does not contain many of the cohorts that realistic queries select, and those queries return empty results that say nothing about them. FakeNex solves this with query-driven data generation, a principle from database research: QAGen builds a test database for each query so that it produces the desired intermediate results [\[15\]](https://doi.org/10.1145/1247480.1247520), and XData generates data that tell a query apart from its likely mutations, applied to grading students' SQL queries [\[16\]](https://doi.org/10.1007/s00778-015-0395-0). FakeNex applies it to a clinical simulator: the patients it generates for a query are clinically coherent trajectories, not tuples built only to satisfy some predicates.

Cohort completion runs in that same layer. The query is parsed with sqlglot and the filters of the `WHERE` and `JOIN ... ON` clauses are extracted per table instance, including ages, durations, `OR` branches, `UNION`/`INTERSECT` and negations (`NOT EXISTS`, `NOT IN`, anti-joins, `NOT LIKE`). A probe counts the matching patients; if there are fewer than 10, up to 10 are generated with the same simulator: the module that already satisfies most filters is chosen, missing values are forced in that patient's rows, forbidden rows are removed with their dependants and patients left inconsistent are discarded. Impossible or implausible filters (future dates, ages above 120 years, physiologically impossible values, diagnoses incompatible with sex or age) generate nothing. Each batch is written atomically as additional Parquet files with identifiers of 1,000,000,000 or more, and then the user's query runs unchanged. Completion can be switched off, and the original database can always be recovered by excluding those identifiers.

If the image is built with a context document other than the DataNex one, completion stays on but uses the document's rules instead of the clinical simulator. The document's root table plays the part of the "patient": the one with `rows=patients` or, if there is none, the first table without a parent that has a one-column primary key. With fewer than 10 entities of that table, the rule engine generates a small batch in which every table on the path to the filtered tables has at least one row per parent, and the same filter solver sets the filtered values of one row per table, always within the same parent chain so that joins on the shared keys keep working.

Identifiers are moved from 1,000,000,000 upwards, references to dictionaries are taken from values already in the warehouse and the batch is written atomically. No cases are generated for negations (`NOT EXISTS`, `NOT IN` with a subquery, `EXCEPT`), durations between dates, filters on identifiers or filters on tables that do not hang from the root.

The text simulator also adapts to another centre. In its document, each free-text column carries the `llm` rule and its description is the instruction, written in the language the text should be in. The generator leaves those columns empty and `python -m datanex_fake.text.generic` fills them with any of the model connectors. The fact sheet of each row comes from the tables generated for that centre: the root entity's row and every row that hangs from it up to the row's date, labelled with the document's column descriptions and without identifiers. The leak audit applies in the same way (personal-data patterns and, with the centre's own example reports, n-gram overlap); the clinical checks of sex and death are specific to the original database and do not apply.

## Installation And Requirements

Install the exact dependencies (`pip install -r requirements.txt`, Python 3.11 or later) and generate with `python -m datanex_fake --patients 2000 --seed 42 --out out`; or build the service with `docker compose up -d --build` and connect any Trino client to catalog `awsdatacatalog`, schema `datascope_gestor_prod`. `docs/CONNECT.md` includes examples for pandas, SQLAlchemy, JDBC, the REST API and LLM agents.

**Inputs:** the schema document, the dictionaries and the generator options (number of patients, seed, period, rate factor, anomalies). The text phase also needs a language model: an API key for DeepSeek or another OpenAI-compatible provider, or a local server, which needs no key; or else the `mock` connector. **Outputs:** one UTF-8 CSV per table plus a manifest (about 169 MB for the default 2,133 patients), Parquet files and DDL, and the JSONL report files.

**Hardware.** Generating and validating the default set takes about 30 s with 2 cores and 7 GB of RAM; the full test suite takes about 80 s. The service needs at least 2 GB of RAM (about 1 GB for Trino), or 4 GB with JupyterLab, and building the image downloads about 1 GB.

## Usage Notes

**Entry points**

| Command | Purpose |
| --- | --- |
| `python -m datanex_fake --patients 2000 --seed 42 --out out` | Generate and validate the tabular data |
| `python -m datanex_fake --context my_hospital.md --engine generic --out out_mine` | Generate another database from a rewritten context document (without the clinical simulator, with generic) |
| `python -m datanex_fake.describe --context my_hospital.md --data extracts/ --write` | Draft the rules from CSV extracts (review before publishing) |
| `python -m datanex_fake.text --data out --out out_text ...` | Generate the text reports (DeepSeek by default, any OpenAI-compatible server with --backend openai, or the offline `mock` connector) |
| `python -m datanex_fake.trino_export --data out --out exp` | Convert to Parquet and DDL, checking the versioned text |
| `docker compose up -d --build` | Build and start the read-only Trino service on port 8080 |
| `python -m datanex_fake.trino_check` | Check counts, types, Athena patterns and access control of a running service |
| `python tools/fakenex_query.py "SELECT ..."` | Query the service from any machine |
| `python -m unittest discover -s tests` | Run the tests (`FULL=1` adds full reproducibility) |

### Deployed service: endpoints, Jupyter and guides for agents

The container publishes a single HTTPS port (fakenex.sliplane.app in the reference deployment, or http://localhost:8080 locally). SQL access is anonymous: each user identifies with a free name in the X-Trino-User header, without a password.

| Path | Method | Returns |
| --- | --- | --- |
| `/v1/statement` | POST | Runs an SQL query (Athena dialect) in catalog `awsdatacatalog`, schema `datascope_gestor_prod`; it goes through the SQL proxy (`UNNEST` rewrite and cohort completion). Returns the first page of results and a `nextUri` |
| `nextUri` (under `/v1/statement/...`) | GET / DELETE | Next pages of results / cancel the query |
| `/v1/info` | GET | Server state (`ACTIVE` or starting), to check that it is up |
| `/context` | GET | Data dictionary as text: a note on the environment plus the full context document (schema, rules and SQL patterns), ready to give to an LLM |
| `/tool` | GET | Single-file Python query client (`fakenex_query.py`, standard library only), designed for agents |
| `/guide` | GET | Connection guide (`docs/CONNECT.md`): pandas, SQLAlchemy, `%%sql`, REST API, VSCode, LLM agents and common problems |
| `/` | GET | Landing page with these links, or a redirect to JupyterLab when it is enabled |
| `/jupyter` | GET | Password-protected JupyterLab (only when enabled) |

The response headers `X-FakeNex-Generated-Cases` and `X-FakeNex-Notice` report how many patients cohort completion added and whether a limit prevented it. Everything is read-only: `CREATE`, `INSERT`, `DELETE` or `SET SESSION` return "Access Denied". Each query is limited to 384 MB and 10 minutes, with 4 concurrent queries in total.

**JupyterLab.** The same container can serve a JupyterLab at `/jupyter`, already connected to Trino: it comes with the `q("SELECT ...")` function, which returns a pandas DataFrame, the `%%sql` magic and an example notebook (`00_getting_started.ipynb`). It only starts when whoever deploys it sets `DEBUG=true` and a `JUPYTER_PASSWORD` of at least 12 characters; the password is not published. It is enabled in the current deployment.

**Guides for agents.** An LLM agent (Claude Code, Codex or others) needs three things, all public: the data dictionary (`/context`), the client (`/tool`) and the connection guide (`/guide`). The repository also includes `docs/SKILL.md`, a guide in skill format for agents. It explains how to connect and the essential SQL rules, includes tests with expected results and requires the agent to really run the queries against the API, or to ask for network permission if it cannot, instead of inventing results.

### Reuse potential

- **Preparing collaborations with Hospital Clínic.** An external group writes and debugs its queries, pipelines or models on FakeNex with the exact structure of DataNex; within an agreed collaboration, that code is then run on the real data in the hospital, without the data leaving it.
- **Internal development.** Testing SQL queries, dashboards and extraction processes written for DataNex before running them on production data.
- **Agents and natural language to SQL.** Training, practice and evaluation of text-to-SQL and speech-to-SQL systems and agents on a hospital schema other than MIMIC, with clinical vocabulary in Spanish and Catalan and real data-quality traps; FakeNex is already the basis of an internal comparison between human-written and automatically generated text-to-SQL benchmarks for DataNex.
- **Teaching** SQL and clinical data management with a database that behaves like the production warehouse; in the hospital it is already used to train physicians and researchers on DataNex without exposing patient data.
- **Multicentre methods.** Testing methods that deploy models as SQL inside the warehouse, or that query several hospitals with the same schema.
- **Template for other hospitals.** The schema and the generation rules live in a single context document: another hospital can rewrite it for its warehouse (with `describe` as a starting point) and generate a synthetic database with its structure without changing the code.

### Known limitations

- Proportions, incidences and outcomes are plausible but do not imitate any hospital; FakeNex must not be used to estimate prevalences, effects or performance on real patients.
- The codes the simulator uses outside the laboratory dictionary (ICD-10, ICD-10-PCS, ATC, DRG and local codes) are an illustrative subset; the SNOMED CT codes are simulated and cannot be mapped to SNOMED CT, for intellectual property reasons.
- Doses are not validated, and the quality of the clinical text is only checked with an automatic audit of format, leaks and consistency with the tables.
- The base system does not reproduce the loading gaps of DataNex in production.
- With the generic engine, the rules describe each column separately plus three links (`parent`, `ref`, `after`): there is no clinical coherence between columns (a code and its description are drawn separately, and frequencies do not depend on age or sex). Only the simulator provides that coherence.
- The rule drafter applies disclosure control but does not guarantee anonymity when run on real extracts; the rules must be reviewed before the document is published.
- Like any fixed synthetic database, the default set does not contain many of the cohorts that realistic queries select, which would return empty results. Cohort completion mitigates this (see Technical Implementation), but only when the query returns fewer than 10 patients and its filters are plausible.
- Cohort completion modifies the database while the service is running: counts grow with use. For reproducible benchmarks it must be switched off (`FAKENEX_COMPLETE=false`) or `patient_ref ≥ 1000000000` excluded, so that the reference answer does not depend on the order in which queries were sent.
- The service has no authentication; whoever deploys it must restrict network access if needed.
- The versioned text was generated by an external LLM (DeepSeek), and only that output has been reviewed. Regenerating it, with DeepSeek, with another OpenAI-compatible model or with a local one, produces different text, and its quality depends on the model chosen.

### Ethics

FakeNex contains no patient data, and its publication was authorised by the Clinical Informatics department of Hospital Clínic de Barcelona.

- **Tabular data:** produced by a rule-based simulator. No model, distribution or record was fitted to or copied from patient data; the parameters are clinical approximations chosen by the authors.
- **Dictionaries** (`dicc/`): these are DataNex's local code tables (codes and descriptions), not records. Before publication, licensed third-party terminologies (SNOMED CT descriptions, the ATC index and the SNOMED and ACR catalogues of the diagnosis dictionary) and a list of pathology sample identifiers were removed.
- **Schema documentation:** already public in the hospital's documentation; the aggregate production volumes it quoted (counts of patients, rows and reports) were removed from the published copy.
- **Text reports:** written by an external LLM from synthetic facts only. The document structure (section templates) and an aggregate style profile were derived from 15 synthetic example reports; only their form was used, not their content. No real patient report was used at any stage, and the example reports are not included.

**Benefits.** Researchers and developers outside the hospital can build and test tools for the real DataNex schema without requesting data access, and thus prepare collaborations in which code, not data, is what travels; and hospital staff can rehearse queries before running them on production data.

**Risks and mitigation.** Synthetic results could be mistaken for real evidence: all documentation states that the data are synthetic and unsuitable for clinical inference, and generated identifiers are marked. Simulated codes could be mistaken for real terminology: the SNOMED CT identifiers use a fictitious namespace, as documented. The public service could be used to generate load: it is read-only and has per-query and per-user limits.

## Release Notes

Not required for the first release (1.0.0).

## Acknowledgements

We thank the Digital Transformation and Artificial Intelligence Programme of Hospital Clínic de Barcelona for access to the DataNex documentation and dictionaries and for authorising their publication.

## Conflicts Of Interest

The authors declare no conflicts of interest.

## References

In APA format, numbered by order of first appearance in the text.

1. Amazon Web Services. (n.d.). *Athena engine version 3*. Amazon Athena User Guide. Retrieved November 20, 2026, from <https://docs.aws.amazon.com/athena/latest/ug/engine-versions-reference-0003.html>
2. Trino Software Foundation. (n.d.). *Trino documentation*. Retrieved November 20, 2026, from <https://trino.io/docs/current/>
3. Johnson, A. E. W., Bulgarelli, L., Shen, L., Gayles, A., Shammout, A., Horng, S., Pollard, T. J., Hao, S., Moody, B., Gow, B., Lehman, L. H., Celi, L. A., & Mark, R. G. (2023). MIMIC-IV, a freely accessible electronic health record dataset. *Scientific Data, 10*, Article 1. <https://doi.org/10.1038/s41597-022-01899-x>
4. Pollard, T., Moody, B. E., Lehman, L.-W. H., Gow, B. J., Fernandes, C., Xie, C., Johnson, A., Mark, R. G., & Heldt, T. (2026). PhysioNet as a global platform for biomedical research. *Nature Health, 1*(8), 792–795. <https://doi.org/10.1038/s44360-026-00096-z>
5. Wang, P., Shi, T., & Reddy, C. K. (2020). Text-to-SQL generation for question answering on electronic medical records. In *Proceedings of The Web Conference 2020* (pp. 350–361). ACM. <https://doi.org/10.1145/3366423.3380120>
6. Lee, G., Hwang, H., Bae, S., Kwon, Y., Shin, W., Yang, S., Seo, M., Kim, J.-Y., & Choi, E. (2022). EHRSQL: A practical text-to-SQL benchmark for electronic health records. In *Advances in Neural Information Processing Systems 35 (NeurIPS 2022), Datasets and Benchmarks Track* (pp. 15589–15601). <https://proceedings.neurips.cc/paper_files/paper/2022/hash/643e347250cf9289e5a2a6c1ed5ee42e-Abstract.html>
7. Lee, G., Kweon, S., Bae, S., & Choi, E. (2024). Overview of the EHRSQL 2024 shared task on reliable text-to-SQL modeling on electronic health records. In *Proceedings of the 6th Clinical Natural Language Processing Workshop* (pp. 644–654). Association for Computational Linguistics. <https://doi.org/10.18653/v1/2024.clinicalnlp-1.62>
8. Al Attrach, R., Moreira, P., Fani, R., Umeton, R., Fiske, A., & Celi, L. A. (2025). *M3: Conversational LLMs simplify secure clinical data access, understanding, and analysis* (arXiv:2507.01053). arXiv. <https://doi.org/10.48550/arXiv.2507.01053>
9. Seoul National University Hospital Innovative Medical Technology Research Institute. (n.d.). *서울대학교병원 혁신의료기술연구소* \[SNUH Innovative Medical Technology Research Institute\] \[Brochure\]. Retrieved November 20, 2026, from <https://simtri.snuh.org/static/site/download/SIMTRI.pdf>
10. Walonoski, J., Kramer, M., Nichols, J., Quina, A., Moesel, C., Hall, D., Duffett, C., Dube, K., Gallagher, T., & McLachlan, S. (2018). Synthea: An approach, method, and software mechanism for generating synthetic patients and the synthetic electronic health care record. *Journal of the American Medical Informatics Association, 25*(3), 230–238. <https://doi.org/10.1093/jamia/ocx079>
11. Gompertz, B. (1825). On the nature of the function expressive of the law of human mortality, and on a new mode of determining the value of life contingencies. *Philosophical Transactions of the Royal Society of London, 115*, 513–583. <https://doi.org/10.1098/rstl.1825.0026>
12. McDonald, C. J., Huff, S. M., Suico, J. G., Hill, G., Leavelle, D., Aller, R., Forrey, A., Mercer, K., DeMoor, G., Hook, J., Williams, W., Case, J., & Maloney, P. (2003). LOINC, a universal standard for identifying laboratory observations: A 5-year update. *Clinical Chemistry, 49*(4), 624–633. <https://doi.org/10.1373/49.4.624>
13. SNOMED International. (n.d.). *SCTID representation*. SNOMED CT Release File Specification. Retrieved November 20, 2026, from <https://docs.snomed.org/snomed-ct-specifications/snomed-ct-release-file-specification/snomed-ct-identifiers/6.2-sctid-representation>
14. Verhoeff, J. (1969). *Error detecting decimal codes* (Mathematical Centre Tracts, No. 29). Mathematisch Centrum. <https://ir.cwi.nl/pub/13045>
15. Binnig, C., Kossmann, D., Lo, E., & Özsu, M. T. (2007). QAGen: Generating query-aware test databases. In *Proceedings of the 2007 ACM SIGMOD International Conference on Management of Data* (pp. 341–352). ACM. <https://doi.org/10.1145/1247480.1247520>
16. Chandra, B., Chawda, B., Kar, B., Reddy, K. V. M., Shah, S., & Sudarshan, S. (2015). Data generation for testing and grading SQL queries. *The VLDB Journal, 24*(6), 731–755. <https://doi.org/10.1007/s00778-015-0395-0>
