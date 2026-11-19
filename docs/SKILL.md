---
name: fakenex
description: Query and test FakeNex, a 100 % synthetic clinical warehouse (Trino with the AWS Athena SQL dialect, read-only) that replicates the DataNex schema. Use it to write, run or evaluate Athena-style SQL against clinical tables (episodes, diagnoses, laboratory, microbiology, surgery...) or clinical text (clinical_reports_gestor), or to test a DataNex text-to-SQL assistant without real data. Queries MUST really be executed against the API (https://fakenex.sliplane.app or the user's own deployment); if the sandbox blocks the network, ask the user for permission instead of simulating or inventing results.
---

# FakeNex: how it works and how to test it

FakeNex is a **synthetic** replica of DataNex (the clinical data warehouse of Hospital Clínic de Barcelona) for practising and
testing SQL queries without real data. Patients, episodes and texts are invented: **there are no data about real people**. It
is a Trino 483 with the same SQL dialect as Athena, the `datascope_gestor_prod` schema and 31 tables (30 tabular and 1 of
text). It is **read-only**.

Reference service: `https://fakenex.sliplane.app` (replace it with the user's deployment if they give you another host; a
local `docker compose up` listens on `http://localhost:8080`).

## 0. Rule no. 1: really run the queries against the API (and ask for network permission if needed)

FakeNex exists to **check queries by running them**, not to reason about them. Every result you report ("it returns 12", "it
works", "it gives 0 rows") must come from running it **in this session** against the service.

1. **Run, do not assume.** Inventing, estimating or "simulating" results, answering from memory or replacing FakeNex with
   SQLite, DuckDB, pandas or other local data is forbidden: it proves nothing and misleads the user. Do not write "it would
   return approximately..." either.
2. **Check the connection first:** `curl -sS -m 30 https://fakenex.sliplane.app/v1/info` must return JSON with
   `"state":"ACTIVE"`. If it says `"starting":true`, the service has just started: wait a minute or two and repeat.
3. **Most agents run in a sandbox with a blocked or filtered network. If you cannot reach the service, do NOT give up and do
   NOT improvise: ask the user for access.** Typical symptoms: `Could not resolve host`, `Network is unreachable`,
   `Connection refused`, a timeout, a `403` or `407` from a proxy, `CERTIFICATE_VERIFY_FAILED`, `Operation not permitted`, or
   the agent itself refusing the command by policy. Stop and tell the user, in these or similar words:

   > I need outbound HTTPS (port 443) to **fakenex.sliplane.app** to run the queries; the sandbox is blocking it right now.
   > Please allow that host (or approve the `curl` and `python fakenex_query.py` commands, or run them outside the sandbox in
   > this session). Without it I cannot check anything, and I will not invent results.

   Ask for _what_ you need (host and port, or approval of the command), not for a specific setting: the name of the option
   changes between tools and versions (per-command approval, allowed-domain list, enabling network access in the sandbox,
   running without sandbox...). If the tool asks for confirmation per command, **ask for it**: allowing `curl` and
   `python fakenex_query.py` for that host avoids repeating it.

4. **You need a shell with network access; a "fetch URL" tool is not enough.** Trino only accepts queries by `POST` on
   `/v1/statement`; a browser, a search engine or a fetch tool that only issues `GET` can download `/tool`, `/context` and
   `/guide`, but **cannot run SQL**. Use `curl`, `python fakenex_query.py` or any of the clients in section 2.
5. **If the user cannot give access:** let them run the queries (in their Jupyter or VSCode, guide at `/guide`) and paste the
   output; you still invent nothing. If there is no way at all, deliver the SQL marked **"NOT EXECUTED: no access to
   FakeNex"** and give no figures.
6. **Ask only for the network.** Read access is anonymous: you do not need, and must not ask for, passwords, API keys or the
   service's deploy hook.
7. **Report what you ran:** the exact query and its output or count. If the query triggered database growth (patients with
   `patient_ref ≥ 1000000000`, see section 3), say so, because it changes what anyone repeating the query will see.

## 1. Start in three steps

You need Python 3 and outbound HTTPS to the service (if the sandbox blocks it, read **section 0** first: ask the user for
permission, do not skip the execution). Nothing else needs installing.

```bash
curl -s https://fakenex.sliplane.app/tool    -o fakenex_query.py      # single-file client, standard library only
curl -s https://fakenex.sliplane.app/context -o fakenex_context.txt   # data dictionary (about 105 KB; starts with an "ENVIRONMENT NOTE")
python fakenex_query.py "SELECT count(*) FROM datascope_gestor_prod.episodes"
```

If your model has a small context, **do not paste the whole dictionary**: save it to a file and search it with `grep` (for
example `grep -n "### labs" fakenex_context.txt`) or read it in parts. There is also `https://fakenex.sliplane.app/guide`, the
connection guide for humans.

## 2. Connection details

| Item                      | Value                                                                     |
| ------------------------- | ------------------------------------------------------------------------- |
| Host / port / protocol    | `fakenex.sliplane.app` / `443` / **https**                                |
| Catalog / schema          | `awsdatacatalog` / `datascope_gestor_prod`                                |
| User                      | any name (`X-Trino-User` header), but your own (e.g. `user-yourname`): anyone using the same name sees and cancels your queries; **no password** |
| Permissions               | read-only: `DROP`, `INSERT`, `CREATE`... → `Access Denied`                |
| Limits                    | 384 MB per query, 10 min, 4 concurrent queries (2 per user group); `SET SESSION` blocked |
| Trino web UI              | disabled                                                                  |

**Always use the prefix** `datascope_gestor_prod.<table>`.

### The `fakenex_query.py` client

```bash
python fakenex_query.py "SHOW TABLES"
python fakenex_query.py "DESCRIBE datascope_gestor_prod.labs"
python fakenex_query.py -f query.sql --format csv          # formats: table (default), csv, json
echo "SELECT 1" | python fakenex_query.py -                # SQL from stdin
```

It prints 50 rows and 120 characters per cell (adjustable with `--max-rows` and `--width`) and warns when it truncates. An SQL
error goes to stderr with exit code 1. Optional variables: `FAKENEX_URL`, `FAKENEX_USER`. After a deployment the server answers
"still initializing" for a minute or two; the client retries by itself.

### Without downloading the client: REST API

The SQL goes in the body of `POST /v1/statement`, and the `nextUri` links are followed until there are no more:

```python
import json, time, urllib.request
H = {"X-Trino-User": "user-yourname", "X-Trino-Catalog": "awsdatacatalog", "X-Trino-Schema": "datascope_gestor_prod"}
def call(req): return json.load(urllib.request.urlopen(req, timeout=120))
r = call(urllib.request.Request("https://fakenex.sliplane.app/v1/statement", b"SELECT 1 AS one", H))
rows = []
while True:
    rows += r.get("data", [])
    if "error" in r: raise RuntimeError(r["error"]["message"])
    if "nextUri" not in r: break
    time.sleep(0.2); r = call(urllib.request.Request(r["nextUri"], headers=H))
print(rows)
```

`trino-python-client` (`trino.dbapi.connect(host="fakenex.sliplane.app", port=443, http_scheme="https", user="user-yourname", catalog="awsdatacatalog", schema="datascope_gestor_prod")`),
SQLAlchemy (`trino://user-yourname@fakenex.sliplane.app:443/awsdatacatalog/datascope_gestor_prod` with
`connect_args={"http_scheme": "https"}`), JDBC and `trino-cli` also work. With any of them, https and port 443 must be set.

## 3. What is inside

Synthetic data produced by a patient-trajectory simulator (fixed seed 42), clinically plausible but **not imitating the
proportions of any hospital**. The **laboratory speaks the real DataNex vocabulary**: the SAP codes, their descriptions and
their LOINC codes come from the real `dic_lab_loinc` dictionary, so `labs` and `dic_lab_loinc` match each other. SNOMED CT codes are **simulated** (synthetic
SCTID-shaped identifiers, not SNOMED CT concepts). The other codes (ICD-10, ATC, DRG) are plausible but **not validated**
against the official catalogues.

- **Cohort:** 2,133 patients; episodes from 2018-01 to 2025-11; 481 deceased.
- **Episodes (`episodes.episode_type_ref`):** AM 19,310 (outpatient), EM 7,429 (emergency), HOSP 2,664, HOSP_IQ 598 (surgical
  admission), HOSP_RN 133 (newborn), HAH 134 (hospital at home). Only EM, HAH and HOSP\* have `care_levels` and `movements`.
- **Simulated conditions:** heart failure, pneumonia, (urinary) sepsis, stroke, myocardial infarction, COPD, hip fracture,
  cholecystitis, appendicitis, gastrointestinal bleeding, ketoacidosis, kidney failure, AF, COVID-19, colorectal cancer, knee
  replacement, deliveries... Most frequent primary diagnoses: I50.9 (540), J18.9 (517), A41.9 (336), I63.9 (326), I21.4 (242).
- **Text (`clinical_reports_gestor`):** 7,830 reports for **1,566 patients** (5 per patient, at most 1 clinical-course note),
  all with `version = 1`, written in Spanish by an LLM from the episode's own synthetic data and passed through a leak and
  consistency audit. 35,902 sections. `creation_date` runs from 2018-01 to 2025-11.
  - Types (`cr.type`): `IA_INTR` 2,532, `IR_IMAGE` 1,348, `IA_VAL_INI` 1,224, `IA_ALTA` 1,215, `NOTA_CLIN` 1,100, `IQ` 411.
  - Sections (`section_id`) by type: `IA_ALTA` → MOTIV_CONS, ANTEC, PROC_ACTL, EXP_COMPL, TXT_DIAGN, PLAN_TER, IND_ALTA, SEGUIMN ·
    `IQ` → ANTEC, MOTIV_CONS, OBSR, IN_FDRENAT, CONCL, PLAN_TER · `IR_IMAGE` → CLIN, RESL, CONCL · `IA_VAL_INI` → MOTIV_CONS, ANTEC,
    PROC_ACTL, ZEXPFIS, ORI_DIAG, PLAN_TERA · `NOTA_CLIN` → NOTA_CLN, PLAN_TER · `IA_INTR` → MOTIV_CON2, PROC_ACTL2, CONCL, PLAN_TERA.
    Always check with `SELECT DISTINCT` before filtering: do not take other codes for granted.

Rows per table: `labs` 396,248 · `rc` 657,611 · `administrations` 161,841 · `diagnostics` 43,420 · `provisions` 40,618 ·
`encounters` 39,011 · `episodes` 30,268 · `dynamic_forms` 26,036 · `adm_disch` 21,916 · `prescriptions` 19,581 · `movements` 12,541 ·
`care_levels` 11,364 · `special_records` 8,482 · `health_issues` 5,616 · `antibiograms` 4,373 · `diagnostic_related_groups` 3,529 ·
`surgery_team` 3,394 · `lab_microbiologia` 2,673 · `micro` 2,254 · `demographics` 2,133 · `surgery_timestamps` 1,794 ·
`perfusions` 1,108 · `procedures` 1,209 · `tags` 840 · `surgery` 598 · `pathology_diagnostic` 520 · `exitus` 481 · `pathology_sample` 260 ·
`surgery_waiting_list` 195 · `dic_lab_loinc` 5,114 (the complete DataNex dictionary) · and `clinical_reports_gestor` 7,830.

These are the figures of a freshly started deployment; they change if the generator changes (the server always rebuilds the
same data from the same seed) and **grow as soon as a filter triggers the automatic database growth** (see below): to compare
with them, exclude `patient_ref ≥ 1000000000`.

### Automatic database growth (cohort completion)

When a query **selects a cohort with filters** (conditions in `WHERE` or `JOIN ... ON` on table columns) and **fewer than 10
patients satisfy it**, FakeNex **calls the patient generator with those filters, creates 10 new patients across all tables and
adds them to the database**; then it runs your query unchanged. This way a realistic query about a relationship this database
does not have (or has little of) returns results instead of a misleading empty set. It is meant for practising and rehearsing
calls before running them for real, not for evaluating an assistant.

- **Filters it understands:** equality, `IN`, `LIKE`, `regexp_like`, numeric and date ranges (`BETWEEN`, `>=`,
  `year(col) = 2030`, `date(col)`, `substr(col, 1, 7) = '2030-05'`, `current_date`/`date_add(...)`), `IS [NOT] NULL`, ages
  (`date_diff('year', birth_date, current_date) > 100`), durations between two columns of the same table
  (`date_diff('day', start_date, end_date) > 30`, e.g. long ICU stays) and `OR` (each patient satisfies one of the branches,
  alternating them). It works with `JOIN`, CTEs, subqueries, `INTERSECT`/`UNION` of selects and self-joins (the same table
  twice, e.g. patients with pyelonephritis **and** pneumonia: each instance gets its own row); the link by
  `patient_ref`/`episode_ref` is kept across tables. A forced duration also lengthens the episode that contains it.
- **Negations:** `NOT EXISTS (...)`, `x NOT IN (SELECT ...)`, `LEFT JOIN ... WHERE b.col IS NULL` (anti-join) and
  `NOT LIKE` / `NOT regexp_like` are honoured: what the subquery or the `ON` filters is what the generated patient must **not**
  have. Example: "pneumonia without antibiotics" (`NOT EXISTS (... atc_ref LIKE 'J01%')`) generates patients with pneumonia and
  their other treatments, but without any antibiotic; "living patients" (`NOT IN (SELECT patient_ref FROM exitus)`) generates
  patients without an exitus row. The rows that would break the negation are removed from the generated patient (never
  episodes or demographics: if that were needed, the patient is dropped). Negation is also honoured through parentheses
  (`NOT (EXISTS ...)`), CTEs (`NOT IN (SELECT ... FROM my_cte)`), subqueries in `FROM`, `UNION` and `EXCEPT`. When a negation
  depends on the outer query (incident cases: `NOT EXISTS (... d2.diag_date < d.diag_date)`) or spans several tables, it is
  applied partially: the forbidden rows are removed without touching the rows the positive filters require. If the filters
  contradict each other (`code = 'A' AND code NOT LIKE 'A%'`, an empty date range, "has X and does not have X") nothing is
  generated: the query returns its real result.
- **How they are generated:** with the same simulator that built the database (episodes, care levels, laboratory, vital signs,
  administrations, microbiology, surgery, diagnoses...). For each patient the clinical modules are tried (pneumonia, sepsis,
  hip fracture, delivery...) and the one that already satisfies most filters is chosen; whatever is still missing (a drug, a
  laboratory value, a code no module emits) is forced on rows of that same patient. Example: "diagnosis of pneumonia and
  treatment with piperacillin/tazobactam" generates pneumonia admissions with that treatment. If existing rows satisfy the
  categorical filters, their content is copied so that the forced value is consistent; if the value does not exist in the
  database (an invented code), it is forced as is. A forced **laboratory name or code** (or a vital sign, `rc`) is always
  completed from the DataNex dictionaries (`dic_lab_loinc`, `rc_sap`): if the name exists, the row takes its code, unit and
  group; if it does not, the row keeps the requested name but has **no code**; and an invented code is labelled
  `Parámetro <code> (sintético)` / `Constante <code> (sintético)`. So no row mixes two parameters (the name of one with the
  code of another).
- **Text:** each new patient receives **up to five reports chosen at random, without repetition,** from other patients (one
  clinical course and four more; if you filter on `cr.type`, five of the requested type, and if that type does not exist,
  nothing is generated), relabelled with the new keys. If the query filters on the **content** of the text
  (`regexp_like`/`LIKE` on `section_text`), **nothing is generated** and it returns its real result (a 0 there is legitimate:
  that expression does not appear in the reports).
- **How to recognise them:** the generated patients and episodes have `patient_ref` and `episode_ref` **≥ 1,000,000,000**
  (the original database uses values below 9,000,000) and the response of the `POST /v1/statement` that triggered them carries
  the `X-FakeNex-Generated-Cases` header with the number of patients added (normally 10; fewer if some patient could not be
  built). To see only the original database add `AND <alias>.patient_ref < 1000000000`.
- **The database grows and is ephemeral:** the patients stay in the database (every user and every later query sees them)
  until the service is redeployed: then it is rebuilt from the image and they disappear. Users still cannot write; only the
  system itself adds patients. The same filters (with negations too) always generate the same kind of patients, but they are
  not repeated: once there are 10 or more, the query generates no more, and if the filters cannot reach 10 patients even by
  generating, this is remembered and not attempted again. **Limits:** at most 30 growths per hour and 500 per deployment;
  beyond that the query returns its real result and the response carries the `X-FakeNex-Notice` header with the reason (the
  client prints it as `NOTICE from FakeNex: ...` on stderr). A patient that cannot be made consistent is dropped, so a growth
  can add fewer than 10. No generated row has a date later than now.
- **When it does NOT act (the query runs as is):** without filters (`SELECT count(*) FROM episodes`); filters on specific
  `patient_ref`/`episode_ref` values; when the cohort already has 10 or more patients; **accented filters on the
  double-encoded columns** (`micro.method_descr`, `micro.result_text`, `lab_microbiologia.method_descr/micro_descr/result`:
  there zero is the documented real behaviour and is kept); and conditions that cannot be built (non-invertible functions,
  comparisons between columns, an `OR` without usable branches).
- **Absurd values, rejected:** if the filters ask for something that cannot exist — age over 120 or a future birth date
  (`date_diff('year', birth_date, current_date) > 30000`), **patients from the future** (dates later than today in a `>=`, `>`
  or `=`; generated rows never have dates later than today), dates no real date satisfies (`= DATE '3000-01-01'`; a far bound
  every date satisfies, such as `< DATE '9999-12-31'`, is ignored) or non-clinical magnitudes in numeric values
  (`result_num > 1e12`) — nothing is generated and the query returns its real result (normally empty). **Clinically
  impossible combinations** are also rejected: pregnancy/delivery or female genital diagnoses in men, prostate or male genital
  diagnoses in women, Alzheimer's disease before age 30, deliveries outside ages 9–60; **physiologically impossible values** of
  laboratory and vital signs when the query names the exact parameter (negative creatinine, potassium > 15, temperature
  > 47 ºC, negative systolic pressure, arterial pH > 9; a negative result without a specific parameter) and **negative
  durations** (`date_diff('day', start_date, end_date) < 0`). Rare but real extremes (potassium 9, sodium 105, breast cancer in
  men) are generated. An impossible branch of an `OR` is dropped and the others are generated. Age filters with
  `date_diff('year', ...)` or `year(current_date) - year(birth_date)` are understood (translated to `birth_date`), also the
  age at the time of the event (`date_diff('year', p.birth_date, d.diag_date) > 80`). Conditions on aggregates
  (`HAVING count(*) > 40`) are not generated.
- **Effects to keep in mind:** an empty result almost never appears (any reasonable filter with fewer than 10 patients gets 10
  more, even if the value does not exist in the real warehouse); later counts and aggregates include the generated patients
  (`patient_ref ≥ 1000000000`); and the query that generates takes longer (several seconds) than the following ones.

## 4. SQL rules you cannot skip

The full dictionary is at `/context`; this is the essential part (taken from that document, which is the source of truth):

- **Athena dialect (Trino/Presto):** `regexp_like`, `date_trunc`, `date_add`, `approx_percentile`, `count_if`,
  `row_number() OVER (...)`, `TRY(...)`. The `class` column of `diagnostics` is a reserved word: quote it (`"class"`).
- **Clinical text:** `UNNEST` `sections` **once** and filter afterwards. As the document asks:

  ```sql
  FROM datascope_gestor_prod.clinical_reports_gestor cr
  CROSS JOIN UNNEST(cr.sections) AS u(sec)
  WHERE sec.section_id IN ('MOTIV_CONS', 'MOTIV_CON2')
    AND regexp_like(lower(coalesce(sec.section_text, '')), 'neumon|insuficiencia')
  ```

  That pattern (and `WITH ORDINALITY AS u(sec, section_pos)`) works as is in FakeNex, with `sec.section_id`/`sec.section_text`
  or plain `section_id`/`section_text`. **Technical note:** plain Trino rejects that single-alias list, so the server rewrites
  only those two forms before running them; it does not touch `AS sec`, the list with the three fields or anything inside
  literals or comments. Whether real Athena accepts the pattern as is has not been checked: if it ever fails there, the error
  is in the context document.

- **Dates:** `clinical_reports_gestor.creation_date` is a `varchar` `YYYY-MM-DD` (use `date(cr.creation_date)` or
  `substr(creation_date, 1, 7)`); `demographic_data.birth_date` is `dd.MM.yyyy`
  (`TRY(CAST(date_parse(..., '%d.%m.%Y') AS date))`). Reports have no time of day.
- **Versions:** deduplicate with `row_number() OVER (PARTITION BY cr.id ORDER BY TRY_CAST(cr.version AS integer) DESC) = 1`
  (here everything is version 1).
- **Counts:** `COUNT(DISTINCT cr.id)` reports, `cr.patient_ref` patients, `cr.episode_ref` episodes. A text mentioning
  something is not a confirmed diagnosis (it can be a suspicion, a negation or a history); use `regexp_like` with Catalan and
  Spanish variants.
- **Keys:** `patient_ref` and `episode_ref` join almost everything. `care_level_ref` is **not** a key shared between tables
  (`labs.care_level_ref` does not join `care_levels`): join by `episode_ref` plus a date window. `movements` has no key of its
  own; `surgery.mov_ref` is only an index within the episode.
- **`rc` (vital signs):** `episode_ref` and `care_level_ref` are **always NULL**; join by `patient_ref` and the date window of
  the episode. `FIO2` and `PULSIOX` are percentages. There are monitor artefacts (TAS = 1, SpO2 = 4): filter for plausibility
  before minima and maxima.
- **`lab_microbiologia` and `micro`:** the accents in the text are **double-encoded** (`ò` → `Ã²`). A search with an accent
  returns 0 rows: use wildcards (`LIKE '%Eritr%cits%'`). `lab_microbiologia` has no key in common with `micro`.
- **`provisions`:** `accession_number` repeats (~4 %): deduplicate before counting; `prov_descr` can end with a line break
  (`trim(replace(prov_descr, chr(10), ' '))`).
- **`diagnostics`:** a single `P` diagnosis per admission; `E` emergency, `A` outpatient, `S`/`H` secondary. `catalog` 12 =
  ICD-10.
- **`administrations`:** `given = 'X'` means it was **not** administered. **`perfusions`:** a row without `end_date` lasts
  until the next change.
- **Bound dates** at both ends and check the real range with `min`/`max` before trusting a series.

### Differences between FakeNex and the real DataNex (do not use the document's figures)

- The real loading gaps are **not** replicated (`administrations` volume decaying in 2025, `care_levels` incomplete in
  2025-Q1, absurd dates in the 2200s): here the data are complete.
- They **are** replicated on purpose: `rc` without `episode_ref`, monitor artefacts, duplicated accessions, double-encoded
  accents in `micro`/`lab_microbiologia`, occasional `PES = 0`, noradrenaline as `N.D.` without ATC from 2022-11-23, surgeries
  with `start_date` NULL and `mov_ref = 0`.
- There are no workgroups, no bytes-scanned limit (`Bytes scanned limit was exceeded`), no Glue and no `OPTIMIZE`/`MSCK`.

## 5. Smoke tests (with expected results)

Use them to check that the connection and the service work. The values correspond to the image built with seed 42 and the
versioned text.

```sql
-- T1 expected: 30268
SELECT count(*) FROM datascope_gestor_prod.episodes;
-- T2 expected: 2133
SELECT count(*) FROM datascope_gestor_prod.demographics;
-- T3 expected: AM 19310, EM 7429, HOSP 2664, HOSP_IQ 598, HAH 134, HOSP_RN 133
SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC;
-- T4 expected: I50.9 540
SELECT code, count(*) AS n FROM datascope_gestor_prod.diagnostics WHERE "class" = 'P' GROUP BY 1 ORDER BY n DESC LIMIT 1;
-- T5 expected: 7830
SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor;
-- T6 expected: 1566
SELECT count(DISTINCT patient_ref) FROM datascope_gestor_prod.clinical_reports_gestor;
-- T7 expected: 35902 (document pattern: UNNEST ... AS u(sec))
SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec);
-- T8 expected: 2439 (the document's WITH ORDINALITY)
SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(sec, section_pos) WHERE sec.section_id = 'MOTIV_CONS' AND section_pos = 1;
-- T9 expected: 657611 0 0 (rc without episode_ref or care_level_ref)
SELECT count(*), count(episode_ref), count(care_level_ref) FROM datascope_gestor_prod.rc;
-- T10 expected: a number greater than 0 (wildcard) and 0 (exact accent: the documented trap)
SELECT count_if(micro_descr LIKE '%Eritr%cits%'), count_if(micro_descr LIKE '%Eritròcits%') FROM datascope_gestor_prod.lab_microbiologia;
-- T11 expected: Access Denied (read-only)
DROP TABLE datascope_gestor_prod.tags;
-- T12 expected: 10 and true (cohort completion: invented code + recent date -> up to 10 patients are added; the query generates and runs)
SELECT count(DISTINCT patient_ref), min(patient_ref) >= 1000000000 FROM datascope_gestor_prod.diagnostics WHERE code = 'ZZZ99.9' AND diag_date >= timestamp '2026-02-01 00:00:00';
-- T13 expected: 0 (the original database does not have that diagnosis; the 10 added patients have patient_ref >= 1000000000)
SELECT count(DISTINCT patient_ref) FROM datascope_gestor_prod.diagnostics WHERE code = 'ZZZ99.9' AND diag_date >= timestamp '2026-02-01 00:00:00' AND patient_ref < 1000000000;
```

If T1 to T10 return the expected values, the connection, the data and the document's `UNNEST` pattern are fine. If T11 does
**not** return `Access Denied`, report it: writing should be impossible. T12 and T13 check cohort completion.

## 6. What you can do with FakeNex

- **Practise Athena SQL** on clinical data with the real traps (keys that do not join, `rc` without episode, broken accents,
  duplicates).
- **Test a DataNex text-to-SQL assistant:** ask it natural-language questions, run the SQL it produces here and compare it
  with a reference query. Examples of questions with a checkable answer: "how many admissions with an ICU stay are there per
  year?" (`episodes` + `care_levels` with `care_level_type_ref = 'ICU'`; note: in the real DataNex `care_levels` is incomplete
  and the context document warns not to build admission cohorts from it, while FakeNex has it complete, so here that query
  works although there it would not), "median creatinine in patients with heart failure", "discharge reports that mention
  pneumonia and their other diagnoses" (text + `diagnostics`), "admissions ending in death" (`adm_disch`,
  `mot_descr = 'Exitus'`).
- **Test free-text search:** negations ("sin diabetes"), Catalan and Spanish variants, synonyms, specific sections.
- **Test the document's traps:** not inventing columns, using the schema prefix, bounding dates, deduplicating `provisions`,
  not filtering on `procedures.catalog` nor using `labs.care_level_ref` as a key.

When comparing results remember that **the numbers differ from the real hospital**; always compare against queries executed on
FakeNex. For a reproducible evaluation, disable cohort completion (`FAKENEX_COMPLETE=false`) or exclude
`patient_ref ≥ 1000000000`, so that the ground truth does not change with the order in which queries were run.

## 7. What not to do

- Do not treat the data as real or draw clinical conclusions from them: they are invented.
- **Do not report any result you have not executed** against FakeNex, and do not replace it with another database (section 0).
- **Do not stop at "the sandbox won't let me":** ask the user for access to the host on port 443 (section 0).
- Do not try to write or create objects (it is blocked, and there is no administrator user).
- Do not run queries without `LIMIT` or aggregation on `labs` or `rc` (396,248 and 657,611 rows), nor a `CROSS JOIN` without a
  condition: the server cuts at 384 MB.
- Do not use or ask for API keys, passwords or the service's deploy hook: they are not needed to query and must not circulate.
- Do not invent columns, `cr.type` codes or `section_id` values: discover them with `SHOW TABLES`, `DESCRIBE` and
  `SELECT DISTINCT`.

## 8. Common problems

| Symptom                                                                                              | Cause and fix                                                                                                                                                          |
| ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Trino server is still initializing`                                                                 | The service has just been deployed; wait a minute or two and retry.                                                                                                     |
| Connection or SSL error                                                                              | `https` and port `443` are missing (with `trino-python-client`: `http_scheme="https"`).                                                                                 |
| `Could not resolve host`, `Network is unreachable`, timeout, proxy `403`/`407`, command refused      | Sandbox without network: **do not invent results**; ask the user to allow the host on port 443 or to approve the command (section 0).                                  |
| `Access Denied`                                                                                      | It is read-only, on purpose.                                                                                                                                            |
| `Query exceeded per-node memory limit of 384MB`                                                      | The query is too large: filter earlier, aggregate and use `LIMIT`.                                                                                                      |
| `Table ... does not exist`                                                                           | The `datascope_gestor_prod.` prefix is missing or the name is wrong: `SHOW TABLES`.                                                                                     |
| `Column alias list has N entries but 'u' has 3 columns`                                              | `UNNEST` alias outside the document's patterns: name the three fields (`AS u(section_id, section_index, section_text)`) or use `AS sec`.                              |
| 0 rows when searching accented text in `micro`/`lab_microbiologia`                                   | Double-encoded accents: use a wildcard (`'%Eritr%cits%'`). With the accent, zero is the real behaviour and is not completed.                                            |
| Patients with `patient_ref` ≥ 1000000000 appear                                                      | They are patients FakeNex added because fewer than 10 satisfied a filter (they disappear on redeployment). Add `AND patient_ref < 1000000000` to exclude them.          |
| The site root redirects to `/jupyter/` or shows a landing page                                       | Built-in Jupyter enabled or not; it does not affect the API.                                                                                                            |

## 9. Jupyter (optional)

The same service can host JupyterLab at `/jupyter`, already connected to Trino, **only if the operator enables it** with
`DEBUG=true` and a strong password; if it is not enabled, `/jupyter` returns 404. It is not needed to work from your own
Jupyter or VSCode: install `trino[sqlalchemy]` and `pandas` and use the connection details of section 2. The guide with
examples is at `/guide`.

## 10. What has been checked and what has not

- **Checked against the service:** counts and types of the 31 tables identical to the context document (original database
  only; generated patients excluded with `patient_ref < 1000000000`); the document's SQL patterns (lines 150, 265, 272, 392-402
  and 404) with results; read-only access; memory limits; the `fakenex_query.py` client; tests T1 to T13. **Database growth**
  executed on the deployed service: rare filters on diagnosis, drug, laboratory, vital signs, age, dates and durations (ICU
  stay longer than 30 days); self-joins (pyelonephritis **and** pneumonia); `INTERSECT`; negations (`NOT EXISTS`, `NOT IN`,
  anti-join with `LEFT JOIN ... IS NULL`, `NOT LIKE`) checking that the generated patient does not have what is forbidden;
  rejection of the impossible (30,000 years, year 9999, future dates, negative creatinine, delivery in men, Alzheimer's
  disease in children); four identical simultaneous queries generate only once; and consistency of the forced vocabulary: a
  laboratory/vital-sign name or code outside the dictionaries leaves the row without a code and a known one brings its
  description, unit and group (`tests/test_grow.py`).
- **Covered by unit tests and CI, not yet re-checked against a deployed service:** the fixes of the internal code review of
  November 2026 (negations and database growth, simulator consistency, text, service limits, default user name) and the
  changes of the PhysioNet release (third-party terminologies removed from the dictionaries, simulated SNOMED CT codes).
- **Deliberately not validated:** **doses** (e.g. "paracetamol 100 g in one dose" is generated): it is clinical content and
  out of scope.
- **Not checked:** how the `UNNEST ... AS u(sec)` pattern behaves on a real Athena; use from Claude Code, Codex or the VSCode
  Jupyter extension specifically; the clinical quality of the texts beyond an automatic audit of format, leaks and
  consistency with the tables; whether an agent in a sandbox manages to get network permission (it depends on each tool:
  hence section 0).
