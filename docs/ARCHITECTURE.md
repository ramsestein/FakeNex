# FakeNex inside: architecture and operation

Technical reference document: what each piece does, how they chain together and which invariants must be respected when
changing them. The [README](../README.md) explains the *why* of the decisions and how to use the system; [SKILL.md](SKILL.md)
and [CONNECT.md](CONNECT.md) are for those who query the service. Every code file also carries a module docstring and detailed
comments; this document is the map to find your way between them. It describes the code after the internal code review of
November 2026 and the changes made for the PhysioNet release (third-party terminologies removed from `dicc/`, simulated SNOMED CT
codes).

## Contents

1. [What it is and repository map](#1-what-it-is-and-repository-map)
2. [End-to-end walkthrough](#2-end-to-end-walkthrough)
3. [The tabular generator](#3-the-tabular-generator-datanex_fake)
4. [Validation](#4-validation-validatepy)
5. [Export to Trino and image build](#5-export-to-trino-and-image-build)
6. [The running service](#6-the-running-service)
7. [Phase 2: text reports](#7-phase-2-text-reports-datanex_faketext)
8. [Client and Jupyter](#8-client-and-jupyter)
9. [Tests and CI](#9-tests-and-ci)
10. [How to change the code without breaking anything](#10-how-to-change-the-code-without-breaking-anything)
11. [Code glossary](#11-code-glossary)

## 1. What it is and repository map

FakeNex is a **100 % synthetic** replica of DataNex, the clinical data warehouse of Hospital Clínic de Barcelona, queried with
AWS Athena (schema `datascope_gestor_prod`). It has three parts:

- a **patient simulator** that fills the 30 tabular tables with clinical and temporal consistency;
- a **text report generator** (table `clinical_reports_gestor`) that uses an LLM with a privacy audit;
- a read-only **Trino service** with the Athena dialect that also **grows** (generates new patients) when a filtered query
  returns fewer than 10 patients.

| Path | Contents |
|---|---|
| `context_2026-09-09.txt` | The DataNex context document: **source of truth of the schema** (columns and types are read from it on every run) and of the SQL patterns that must work. Production volumes have been removed from this copy |
| `datanex_fake/` | The tabular simulator (phase 1), the validator, the Parquet export and the service check |
| `dicc/` | 42 dictionaries exported from DataNex (laboratory, vital signs, drugs, microbiology, units, provisions, forms...), without third-party terminologies |
| `datanex_fake/terminology.py` | Simulated SNOMED CT identifiers (SCTID-shaped, fictitious namespace) |
| `datanex_fake/text/` | The text report generator (phase 2) |
| `runtime/` | What runs inside the container: launcher, SQL proxy, database growth |
| `trino/` | Trino configuration and the script that creates the metastore during the build |
| `tools/fakenex_query.py` | Single-file client (standard library only) published at `/tool` |
| `jupyter/` | IPython startup and example notebook of the built-in Jupyter |
| `data/text/` | Versioned synthetic text (reports, audit, manifest) |
| `data/style_profile.json` | Aggregate style profile used to write the versioned text (statistics only, no seed text) |
| `data/expected_row_counts.json` | Expected counts with `--patients 2000 --seed 42` (2,133 patients, 30,268 episodes, 481 exitus) |
| `docs/` | Usage guides (CONNECT, SKILL) and this architecture document |
| `tests/` | Unit tests (`python -m unittest discover -s tests`; `FULL=1` adds full reproducibility) |
| `requirements.txt` | Exact versions of numpy, pandas, pyarrow and sqlglot (the same in CI, in the build and in the growth) |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | Image, local run and CI |
| `LICENSE`, `THIRD_PARTY_NOTICES.md` | MIT licence; terminologies and third-party software |

Outside the repository (`.gitignore`): `.env` (keys), `docs_seed/` (seed documents for the text phase, which never leave the
machine) and `out*/` (local outputs).

## 2. End-to-end walkthrough

```
                         ┌──────────────────── image build (Dockerfile) ──────────────────────┐
context_2026-09-09.txt ─►│ gen stage:     python -m datanex_fake --patients 2000 --seed 42     │
dicc/ ──────────────────►│                → CSV → validate.py (the build fails on errors)     │
data/text/ ─────────────►│                trino_export → Parquet + ddl.sql (+ check_text_refs) │
                         │ build stage:   jlink JRE, trimmed Trino, build-metastore.sh         │
                         │                → /data/warehouse + /data/metastore                  │
                         │ runtime stage: Python + Caddy + JRE + Trino + data + runtime/       │
                         └────────────────────────────────────────────────────────────────────┘

client request ── HTTPS 443 ──► hosting proxy (terminates TLS) ── HTTP ──► Caddy :8080
   POST /v1/statement[/] ──────► sqlshim :8082 ─┬─ rewrites UNNEST ... AS u(sec)
                                                ├─ cohort.Augmenter: probe; if < 10 patients,
                                                │  grow generates up to 10 and writes grow_NNNN.parquet
                                                │  (at most 30 growths per hour and 500 in total)
                                                └─► Trino :8081 (rules.json, resource groups)
   GET/DELETE nextUri, /v1/info, everything else ───► Trino :8081
   /tool  /context  /guide ─────────────────────────► files in /opt/public
   /jupyter* (only with DEBUG=true and a strong password) ► JupyterLab :8888
```

The response to the `POST` carries `X-FakeNex-Generated-Cases` when patients were generated and `X-FakeNex-Notice` when growth
was needed but a limit prevented it. The text phase is not run during the build (it costs LLM calls): it is run locally and its
output is versioned in `data/text/`; the build only checks that it still matches the regenerated tables (and fails if not).

## 3. The tabular generator (`datanex_fake/`)

### 3.1 Overall flow

```
cli.main(argv)
  ├─ argument checks                                   # ISO dates, start ≤ end, non-negative, --context (exit code 2)
  ├─ spec.parse_spec(context) + compose.spec_is_native # is the document exactly the simulator's DataNex model?
  │     no  → generate (if any table needs it) → compose.compose (Synthetic rules) → write_all → compose.check_generic
  │     yes ↓ (release 1.0.0 path, byte-identical output)
  ├─ schema.tabular_schema(context_2026-09-09.txt)     # 30 tabular tables, columns and types
  ├─ generator.generate(Config)                        # Sim(InpatientMixin, ClinicalMixin, SimBase).run()
  │     ├─ make_patient / emit_patient                 # demographics, health_issues
  │     ├─ sample_events                               # events per calendar year (acute, deliveries, outpatient)
  │     ├─ run(): event heap per patient               # update_body before each event of a child
  │     │     ├─ process_am      → AM episodes, encounters, labs, provisions... (the block ends before the next acute event)
  │     │     └─ process_acute   → ED → admission/HAH/surgery → coding (inpatient.py)
  │     └─ finish()                                    # exitus and the dic_lab_loinc table
  ├─ writer.write_all(sim, schema, out)                # one CSV per table + manifest.json (all checked before writing)
  └─ validate.validate_dir(out, schema, cfg)           # unless --skip-validate
```

All state lives in **a single instance** of `Sim`: the mixins access `self.r` (the only random generator), `self.t` (the rows,
`{table: [dict, ...]}`) and `self.cfg`, and call each other through `self`. No method name is repeated between the three
classes, so the MRO order does not affect the result. `runtime/grow.py` subclasses `Sim` (`GrowSim`) only so that `patient_ref`
and `episode_ref` come from the block reserved for each batch (`ID_BASE + batch × ID_BLOCK`, always ≥ 1,000,000,000).

**Determinism.** With the same `Config` the output is identical byte for byte, also across processes with different
`PYTHONHASHSEED` values (checked during the review, 31 files with the same md5, and again after the fixes with 1, 2, 3, 777,
999, 4242 and random). To keep it: a single RNG, `set`s are only iterated sorted, `dict`s in insertion order, and the order of
the entries of `catalogs.py` is part of the generation (reordering a catalogue changes the data).

### 3.2 Modules

**`cli.py`** — command line. It checks the arguments before generating anything (`ap.error`, exit code 2): `--start/--end` in
ISO format and inclusive, `--start` not after `--end`, `--patients` and `--rate-scale` non-negative and a `--context` that
exists (a relative path is looked up in the current directory and then in the repository root, `REPO_ROOT`, so the default
works from any directory). A period of 46 days or fewer is accepted with a warning: no event starts in the last 45 days
(`EVENT_MARGIN_DAYS`). Then it parses the schema, builds `Config` (`--patients`, `--seed`, `--start/--end`, `--rate-scale`,
`--no-mojibake`, `--no-quirks`), generates, writes to `--out`, prints the counts and validates passing the `Config`. The CSVs
are written **before** validating. `--rate-scale` multiplies the annual probability of each sampled module (ED, COVID-19, the
two elective surgeries) and of deliveries; it does not scale outpatient blocks, follow-ups, chronic prevalence or background
mortality, and it stops being linear when it saturates (at most 3 events per patient, module and year, with probability
`min(λ, 0.6)`, and one delivery per year with 365 days between them). It is documented that way; it was not made linear.

**`__main__.py`** — `python -m datanex_fake` → `cli.main()`, guarded with `if __name__ == "__main__"` (importing it generates
nothing). Exit code 0 if it generates and validates without errors, 1 if there are validation errors or an exception, 2 if the
arguments are invalid. The Dockerfile calls it with `--patients 2000 --seed 42`.

**`generator.py`** — defines `Sim` (the runnable class) and `generate(cfg)`, which creates it, runs `run()` and returns it.

**`schema.py`** — reads the schema from the context document; nothing is hand-written per table.
- `parse_schema(path)`: from `## Tables` to the next level-2 heading (`## `), each `### table` section contributes its first
  markdown table with a `| Column` header (the "Example rows" tables are ignored). Returns an `OrderedDict` table →
  `[(column, type, key), ...]`; 31 tables today.
- `TEXT_TABLES = {clinical_reports_gestor}`; `tabular_schema` excludes them (leaving the 30 that are written as CSV).
- `base_type(type)`: `timestamp(3)` → `timestamp`, `integer`/`bigint` → `int`, `double`/`real` → `float`; `date`, `varchar`,
  `row(...)` and `array(...)` → their name. Any other type (e.g. `boolean`) raises `ValueError` (families in `FAMILIES`), so a
  new type in the context stops the writer and the validator instead of being written with an unchecked `str`.

**`writer.py`** — one CSV per schema table and `manifest.json`.
- `fmt(value, family)`: `None` → empty cell (NULL; not distinguished from the empty string), timestamp →
  `YYYY-MM-DD HH:MM:SS` (truncates microseconds), date → ISO, int → `str(int(v))`, float → `.10g`, varchar/row/array → `str`;
  an unknown family raises `ValueError`.
- `write_all`: column names and order from the schema; strips the trailing `_` of keys that are reserved words
  (`class_` → `class`); missing column → NULL; empty table → CSV with only the header. **All** rows are checked against the
  schema (one plan per distinct key tuple) and, before writing anything, it raises `ValueError` on a column outside the schema,
  a column given twice (`class` and `class_`) or rows of a table the schema does not list. Default CSV dialect (comma, minimal
  quoting, `\r\n`).
- The manifest carries no timestamps (it is reproducible): seed, initial patients, period, `rate_scale`, `mojibake`,
  `quirks`, rows per table and cases per module.

**`dictionaries.py`** — reads the 42 DataNex dictionaries in `dicc/<section>/<section>_<entity>.csv` (key = file name without
extension; another folder with `DATANEX_DICC`).
- `_read(key)` (cached) normalises each cell with `_clean`: collapses all whitespace (line breaks and NBSP included) and drops a
  trailing backslash. That is why `dic_lab_loinc` has the same rows in the same order as the export, but is not a byte-for-byte
  copy (57 cells change); the docstring says so.
- `rows(key)` returns **a new list of new dicts** on every call (the cache stays internal).
- `lab(ref)` → (description, canonical unit, LOINC); if a `lab_sap_ref` is repeated (as in a full export) it keeps the
  **first** row; a missing code raises `KeyError` and makes the import of `catalogs` fail.
- Used by `catalogs` (at import), `sim.finish` (table `dic_lab_loinc`), `runtime/grow` (laboratory and vital-sign vocabulary)
  and the tests.

**`terminology.py`** — simulated SNOMED CT identifiers. `sctid(item)` builds the long-format SCTID of an extension concept
(item identifier + fictitious namespace `9999999` + partition `10` + Verhoeff check digit); `is_valid_sctid` checks the shape
and `is_fakenex_sctid` also checks namespace and partition. The catalogues use items 101–113 (chronic conditions), 201–207
(acute problems), 301–305 (pathology locations) and 401–405 (pathology morphologies). They are not SNOMED CT concepts.

**`catalogs.py`** — clinical catalogues, data only. The tuples are unpacked by position: **the field order is part of the
interface**, and the insertion order of the dicts affects seeded generation.
- `SPECIALTIES` (specialty → `ou_med_ref`, descr, ward `ou_loc_ref`, descr), `OUTPATIENT_LOC` (no default: every outpatient
  specialty has its clinic), `FACILITY`, `OPERATING_ROOMS`.
- `CHRONIC` (simulated SNOMED, descr, ICD-10, descr, base age, prevalence at age 80, male bias, specialty). Its SNOMED codes are
  distinct from those of `sim.ACUTE_SNOMED`: "Ictus previo" (history of stroke) is item 111, the acute stroke item 207.
- `_LAB_MODEL`/`LABS` (SAP code, reported unit, mean and SD of the baseline, clipping limits and plausible range of the
  validator, decimals, group); description and LOINC are resolved from the DataNex dictionary at import.
- `CATEGORICAL_LABS` (ABO/Rh: their values and weights are those `make_patient` uses for the patient's group), `PANELS`
  (`basic`, `full`, `icu`, `preop`), `VITALS` (8 fields; the mean is that of the baseline `set_baselines` draws), `ROUTES`,
  `PHFORMS`, `FREQ` (dose hours of the day), `DRUGS` (10 fields), `PERFUSIONS` (9 fields; the bag is recorded with the ATC of its
  diluent: B05BA91 "Suero glucosado" for noradrenaline in 5 % glucose, B05BB91 saline for insulin), `SAMPLES` (`blood`,
  `urine`, `resp`, `stool`), `ORGANISMS`, `ANTIBIOTIC_PANELS` (resistance probability, MIC S/R), `MICRO_DETERMINATIONS`,
  `PROVISIONS` (category 6, imaging, also generates a `PR` encounter), `SURGERY` (local `Q` code and description: 2 fields),
  `SURGERY_TASKS`.

**`sim.py`** — core of the simulator.
- `Config`: `n_patients`, `start`/`end` (inclusive; the end is at 23:59), `seed`, `rate_scale`, `mojibake`, `quirks`.
  `SimBase.__init__` raises `ValueError` if `start > end` or if `n_patients` or `rate_scale` are negative.
- `Patient` (with `__slots__`): `pid`, birth, sex (1/2/3/−1), chronic conditions, current height and weight, `growth` (None in
  adults; under 18, the height z-score and BMI offset used to recompute their size), `death`, `busy` (until when they are
  busy: an earlier event is discarded), laboratory and vital-sign baselines, nation, specialties seen, `mdr`, ABO group.
- `SimBase`: the RNG `self.r`; `uid` (random ids without repetition per kind) and `new_cl`; `lognorm` (arithmetic mean and SD)
  and `norm` (clipped); `load()` (`load_date` = event + 0.3–14 h, capped at end + 2 days); `enc()` (UTF-8 → cp1252 mojibake);
  `diag_ref`, `when` and `weekday_day`.
- `make_patient`: age at `cfg.start` drawn from the `AGE_BANDS` pyramid (contiguous bands 0–18, 18–40, 40–65, 65–80 and 80–96,
  so any age is possible); a given sex is respected as is and only drawn when it is `None` (1.2 % "other"/"not recorded",
  3/−1); chronic conditions with prevalence by age and sex in **two passes**: first those without a boost and then those of
  `CHRONIC_BOOST` (CKD ×1.6 with DM2 or HTN, heart failure ×1.8 with HTN or coronary disease), so that each boost sees all its
  triggers; anthropometry (`set_body`), baselines and background death. `emit_patient` writes `demographics` and
  `health_issues`.
- `set_body`: adults with a fixed height and BMI N(27.5; 4.6) (`ADULT_BMI`); if OBES was drawn, the BMI is truncated to
  [30.1; 52] and a BMI ≥ 30 adds OBES, so in adults OBES and BMI ≥ 30 always go together. Children: two draws per patient kept in
  `p.growth`; `child_body` and `update_body` (no draws) recompute height and weight with the `GROWTH_*` curves before each event.
- `set_baselines`: creatinine applies the sex factor before CKD, which is drawn in [1.1; 3.2·f] (a woman with CKD never goes
  below 1.1 mg/dL); urea comes from the final creatinine.
- `sample_death`: Gompertz hazard from age 40 and 0.0002/year below, always multiplied by (1 + 0.18 · number of chronic
  conditions) and ×2 with cancer; for those born during the period the walk starts at birth.
- `sample_events`: per calendar year, up to 3 events per module with probability `min(λ, 0.6)`, deliveries (women aged 17–45;
  one is discarded if it falls less than `MIN_BIRTH_GAP` = 365 days after the previous one) and outpatient blocks; **nothing is
  sampled in the last 45 days** of the period (hence the data end around 2025-11-16 with the default end 2025-12-31).
  `sample_time` applies winter seasonality and the COVID waves.
- `run()`: per patient, an event heap; events are discarded when the patient is busy, after end − 45 days or when the patient
  is dead (an acute event also if death comes within 36 h); before each event, `update_body`. Each event goes to `process_am`
  (AM episodes) or to `process_acute` (`inpatient.py`). `finish()` emits `exitus` and `dic_lab_loinc`.
- `process_am` versus acute events: an outpatient block keeps `p.busy` until its last visit, but `next_acute` looks at the
  patient's queue and the block ends before the next acute event `run` will process (if the first readjusted visit already
  falls on it or later, the block is not written). The checks (busy, dead, next acute) are done on the readjusted visit time
  (08:00–16:59 on a working day), and the outpatient laboratory falls between `max(p.busy + 1 h, cfg.start)` and the first
  visit. So a block can only hide other outpatient events, never an acute one.
- `schedule_followup` pushes a follow-up visit onto the patient's queue; `run` turns it into an AM episode.
- On import, it **injects into `modules.MODULES`** the delivery modules (`birth_vaginal`, `birth_cesarean`).
- Newborns are not in `self.patients`: they have no timeline of their own.
- Constants: `NEW_CHRONIC` (new chronic condition after discharge; the only source of that relation), `ACUTE_SNOMED`,
  `NATIONS`, `ED_HOUR_W` (ED hourly profile), `COVID_WAVES`, `COVID_WINDOW` (from 2020-03-01 to the last instant of 2022-06-30,
  both days included), `CHRONIC_BOOST`, `AGE_BANDS`, `GROWTH_AGES`/`GROWTH_HEIGHT`/`GROWTH_BMI`, `ADULT_BMI`, `MIN_BIRTH_GAP`.

**`spec.py`, `rules.py`, `compose.py`, `sim_model.py`, `describe.py`** — the context document as generation spec
(user guide: [CONTEXT_SPEC.md](CONTEXT_SPEC.md)).
- `spec.parse_spec(path)` reads, per table, the same columns as `parse_schema` plus the `Synthetic` cell of each column
  (a `|` inside parentheses or escaped as `\|` does not split the cell), the `**Synthetic table:**` directive and the
  *Example rows*. `schema.parse_schema` only reads the first three cells, so the fifth column changes nothing for it.
- `rules.py` parses rules (`parse_rule`) and directives (`parse_directive`); errors are `RuleError` naming the rule.
- `sim_model.SIM_COLUMNS` freezes the 30 tables and their columns as the simulator writes them (a test checks it
  against the shipped document). `compose.spec_is_native(spec)` is true when the document's tabular tables are exactly
  these, with no rename and no rule other than `sim` / `sim or <rule>`; only then do the validator, the versioned text
  (`trino_export`) and the clinical cohort completion run; another document gets the rule-based completion
  (`runtime/gengrow.py`, chosen by `launch.py` from `/data/spec.json`).
- `compose.compose(spec, sim.t, seed, n_patients, engine)`: simulator tables first (unchanged rows when nothing is
  renamed or added, else a column mapping plus rules for the new columns), then rule tables, parents before children.
  The rules draw from their own generator `Random(f"{seed}:rules")`, so they never alter the simulator's stream.
  `check_generic` checks types, single-column primary keys and `ref` / `parent` values.
- `describe.propose` drafts directives and rules from CSV extracts (percentile ranges, `enum` only with values seen
  `--min-count` times, no free text copied); `write_rules` writes them into the document.
  `tools/refresh_examples.py` replaces the *Example rows* with rows of FakeNex output (maintainers only).

### 3.3 Disease modules (`modules.py`)

Pure data file: it has no logic and writes no rows. `MODULES` (name → dict) is used by `sim.sample_events`/`sample_time` to
decide **when** an event happens, by `inpatient.process_acute` to decide **what happens** in it and by `runtime/grow.py` to run
a module on demand. On import, `sim.py` adds `birth_vaginal` and `birth_cesarean` (`inc70=0`, `mode="direct"`), which have
their own delivery sampler. Today there are 17 modules with `inc70 > 0` plus those two.

**Sampling** keys:

| Key | Meaning |
|---|---|
| `inc70`, `k` | incidence at age 70 (cases / 1000 patient-years) and age slope: rate = inc70/1000 · e^(k·(age−70)) |
| `risk` | chronic condition → multiplicative factor of the rate |
| `sex_w` | weight by sex |
| `age` | age window in which the module can occur |
| `season` | `None`, `"winter"` (Dec–Mar with weight 1.7 versus 0.55) or `"covid"` (only inside `COVID_WINDOW`) |
| `mode` | `"ed"` (arrives through the ED), `"elective"` (scheduled) or `"direct"` (delivery); it also sets the admission start motive in `adm_disch` (`ed_admit`, `elective` or `birth`) |

**Stay** keys: `admit` (probability of admission from the ED), `hah` (hospital at home), `spec` (specialty), `los` (mean and
SD of the length of stay in days, lognormal; `process_acute` applies the age factor to every mode except `"direct"`), `icu`,
`mort`, `shock` (probability of noradrenaline if there is ICU), `surgery`/`surg_p`, `dx_p` (primary diagnosis), `dx_s`
(secondary: code, description, probability, POA), `ed_dx`/`ed_dx_pool`, `proc` (PCS code, description, `place_ref`,
probability: place "1" is only coded if there was an operation, "6" at the time of birth, a code of `inpatient.PROC_REQUIRES`
only after its requirement, and the first procedure actually coded is the class-P one), `drugs` (the plan is made consistent in
`hospital_drugs`), `perf`, `labs_peak`/`vit_peak` (value a parameter reaches at severity = 1), `panel` (ED only), `images`,
`micro` (sample, probability of extraction, of positivity and organisms), `labmicro` (the COVID-19 PCR never before
`COVID_WINDOW` and positive only inside it), `force_positive`, `drg` (code, weight, MDC), `tag`, `path`/`path_endo` (pathology),
`form_ira`. The new chronic condition after discharge is not a module key: it comes from `sim.NEW_CHRONIC`.

Other tables: `DRG_NAMES` (level 1–4 → Minor/Moderate/Major/Extreme), `HOME_MEDS` (chronic condition → home medication; 75 % is
continued in the admission, deduplicated by key and then made consistent with `EXCLUSIVE_DRUGS` and `IV_TO_ORAL`), `TAGS`
(key → tag_ref, group, subgroup, description: UGO, COVID, QX, PAL, CRON; CRON only through the tag of the heart-failure module,
with no other rule; tag_ref 2 is not used), `ADM_MOTIVES` (key → `mot_ref`, description; 1x = start motives, 2x = end motives;
13 "Nacimiento" is used by the delivery admission and the newborn's episode; 14 and 26 are not used).

**The order of `MODULES` fixes the order of the random draws**: reordering it changes the output with the same seed.

### 3.4 The hospital itinerary (`inpatient.py`)

`InpatientMixin.process_acute(p, name, m, t0)` (called by `SimBase.run` and `grow.py`):

1. **Entry.**
   - ED (`mode="ed"`): `ed_episode` creates an `EM` episode with its `URG` level and movement, `adm_disch` (start
     `ed_walkin`), a `UR` encounter, an `E` diagnosis, laboratory, vital signs, imaging, cultures and PCR. The offsets of the
     tests are multiplied by k = min(1, (minutes in the ED − 40)/200): in a short visit the work-up is compressed and every test
     starts at least 40 min before discharge (results can arrive later). No COVID-19 PCR is ordered before `COVID_WINDOW`. If
     the patient is not admitted: `p.busy` = end of the ED visit and it ends.
   - Elective: `elective_prelude` (waiting list 30–150 days before, decision visit, `AM` pre-anaesthesia visit 6–15 days before
     with pre-operative laboratory 1–4 h before the visit but never before `p.busy` + 1 h nor before the start of the period,
     ECG, X-ray, anthropometry; the staging CT or colonoscopy at the decision visit, or at the pre-anaesthesia visit if there
     was none).
   - Delivery: direct, with start motive 13 "Nacimiento".
2. **Decisions**: setting (`HOSP`, `HOSP_IQ` if there is surgery, `HAH`), length of stay, ICU and death.
   - Length of stay = lognormal(`los`) × (1 + 0.012·(age − 70)), without that factor for deliveries, minimum 0.5 days; HAH × 1.4
     (minimum 3 days); × 0.75 if the patient dies.
   - Probability of death = `mort` · e^(0.035·(age − 70)) · (1.7 with ICU / 0.5 without) · (1 + 0.1 · number of chronic
     conditions), maximum 0.6; 40 % of the deaths outside the ICU are switched to having ICU.
   - Operating room at 2–14 h (from the ED) or 2.5–4.5 h after admission (elective and caesarean); the stay lasts at least 8 h
     (appendectomy) or 32 h after entering the operating room. A background death within the stay ends it (not before 6 h) and
     the stay never goes beyond the end of the period. If the longest possible operation (entry + 40 min + 2 × nominal
     duration) does not fit before the end of the stay, it is cancelled and the admission is medical (`HOSP`).
3. **Levels and movements**: the episode and the surgery rows are written first; then `build_levels` creates the levels
   (`WARD`, `SHORT` < 24 h, `ICU`, `HAH`): post-operative ICU starts on leaving the operating room, survivors spend 12–48 h on the
   ward after the ICU (at most half of the remaining time) and ward segments of 20 min or less are absorbed, so the levels are
   contiguous and cover the stay; `insert_or` adds the operating-room movement (`CIR`/`BQUIR`); `emit_levels` writes
   `care_levels` and `movements` and returns the (1-based) index of the operating-room movement within the episode, which is
   what `surgery.mov_ref` stores.
4. **Clinical content** (all within its level or the stay, so nothing remains after discharge or death):
   - `hospital_monitoring`: weight at admission; ICU: laboratory every 8 h from 1 h after entry, monitor every hour for the first
     48 readings and every 2 h afterwards, manual vital signs with the ICU units (ANE/ICU); HAH: basic laboratory at 09:xx on
     alternate days and admission vital signs 2 h after the start (or the next morning) and then daily at 10:00–10:40, always
     between start and end; ward/`SHORT`: morning laboratory (0.9 the first 7 days, 0.6 afterwards) and vital signs every 8 h
     (6 h in `SHORT`) with ±25 min. HbA1c (`SLOW_LABS`) is measured once per stay.
   - `hospital_drugs`: plan (module drugs with 0.9 and home medication with 0.75) → consistency (`EXCLUSIVE_DRUGS`: never
     apixaban and enoxaparin at the same time; `IV_TO_ORAL`: IV furosemide and methylprednisolone switch to oral after 2–4 days;
     `AFTER_INSULIN_DRIP`: glargine from 2 h before stopping the insulin infusion, aspart only afterwards) → prescriptions, ICU
     noradrenaline and the module's infusions.
   - `hospital_extras`: forms, scales, ICU screening (before half of the ICU stay), fluid balance in every ICU stay, treatment
     limitation (LET) within the ICU, ulcers, admission imaging (2 h – min(36 h, 80 % of the stay)), procedures (rules of `proc`
     above), pathology, control blood culture and *C. difficile* (only stays longer than 2 days, between day 2 and discharge).
   - `hospital_coding`: P/S/H diagnoses and DRG with the real stay (`h_end − h_start`), and tags.
5. **Afterwards**: survivors → `after_stay` (new chronic condition, death at 3–30 days, follow-up at 14–60 days); for everyone,
   `acute_problem` (the acute problem in `health_issues`, see below); deliveries → `newborn` (new patient, `HOSP_RN` episode from
   birth to the mother's discharge or birth + 36 h, whichever is later, in neonatology, start motive 13 "Nacimiento", Z38.0x,
   DRG 626, birth weight). The time of birth (`t_birth`: 10–35 min after the caesarean incision, or 3–9 h after admission for a
   vaginal delivery) is drawn once and shared by the delivery procedure and the newborn.

**Acute problem** (`acute_problem`, `close_acute_problems`): it starts at midnight of the admission day and is closed (motive
"03") 20–60 days after discharge, or at midnight of the day of death if the patient dies earlier (during the admission,
afterwards or in a later stay: their earlier problems are re-closed); a closure after the end of the period leaves `end_date`
NULL. `load_date` follows the closure.

**Severity trajectory** (`sev_factory`): sev0 = N(0.62; 0.18) bounded to [0.2; 1], +0.08 if > 80 years, +0.04 per chronic
condition. If the patient survives, sev(t) = sev0 · e^(−d/τ) (≈ 11 % at discharge); if they die, it grows to sev0 · 1.35
(maximum 1.3). It modulates laboratory, vital signs, ICU, infusions and outcome.

Patient state that is modified: `p.busy`, `p.death`, `p.chronic`, `p.mdr`, `p.seen_spec`.

### 3.5 Row emitters (`clinical.py`)

`ClinicalMixin` has no state of its own: the caller decides what happens and when; these methods write the rows with the
DataNex shape and the codes of `catalogs.py`.

| Method | Tables | Details |
|---|---|---|
| `diag_row` | diagnostics | |
| `provision` | provisions (+ `PR` encounters for imaging) | quirks: duplicated accession 4 %, trailing `\n` 50 %, `_inferido` 3 % |
| `emit_lab_set` | labs | baseline + (peak − baseline)·U(0.85; 1.15)·sev + noise N(0; 0.3·sd), clipped (the ±15 % scales the distance to the peak, so the pH never changes direction); `SLOW_LABS` take the whole peak; result at 25 min–8 h; ABO/Rh from `p.abo` |
| `vitals_set`, `rc_weight` | rc | `episode_ref` and `care_level_ref` always NULL; FIO2 in ICU or with SpO2 < 92; artefacts TAS = 1 / SpO2 = 4 (0.15 %); the weight is the patient's current one |
| `prescribe` | prescriptions, administrations | doses according to `FREQ` within [start, end] for the whole prescription (no day cap); PRN on half of the days; 3.5 % not administered (`given = 'X'`) |
| `perfuse` | prescriptions (bag + ampoule), perfusions, administrations | noradrenaline in mL/h (µg/kg/min · kg · 60 / 80 µg/mL), weaned in the second half; insulin ≈ 0.1 U/kg/h; bag with the ATC of its diluent; from 2022-11-23 (`NORAD_QUIRK_DATE`), noradrenaline appears as `'N.D.'` without ATC in the bag prescription, the ampoule prescription and the bag administrations (only `drug_ref` and `perfusions` identify it) |
| `culture`, `antibiogram`, `micro_for_module`, `icu_screen` | micro, antibiograms | ESBL in Gram-negatives; second organism of a sample different from the first; antibiogram `load_date` after its result; a positive ICU screening sets `p.mdr` |
| `lab_micro` | lab_microbiologia | Catalan/Spanish texts, 3 % NULL, "No procedeix"; mojibake |
| `dyn`, `dynamic_anthro`, `scales`, `let_form` | dynamic_forms | PES/TALLA with the current size (PES = 0 in 0.5 %), Glasgow, Barthel, Braden |
| `special_wound`, `special_balance` | special_records | ulcer: a single stage draw for `value_text` and `value_descr`; balance: 07/15/23 h shifts cut to the ICU stay and prorated (a piece shorter than 30 min is not recorded) |
| `surgery` | surgery, surgery_team, surgery_timestamps | incision 20 min after entry; duration N(nominal, 22 %) in [25 min, 2 × nominal] (`SURGERY_MINUTES`); ENTRADAQ < SUTURA < SORTIDAQ; nobody holds two roles in the team (`staff_id(..., exclude=)`); 2 % with NULL dates and `mov_ref = 0` |
| `pathology` | pathology_sample, pathology_diagnostic | L and M rows with simulated SNOMED codes (`terminology.sctid`) |
| `cl_at` | — | `care_level_ref` of the level containing instant t (inclusive limits; NULL outside) |

With `--no-quirks` the random draws of the quirks disappear too, so **the whole** later random stream changes (it is not "the
same data without quirks").

## 4. Validation (`validate.py`)

`cli.py` calls it after writing the CSVs (unless `--skip-validate`), with the run's `Config`; if there are errors the CLI exits
with code 1, which **breaks the Docker build**. It reads everything as text (`""` is the only NULL) and produces errors (which
block), warnings and information. An error is never an exception: key lookups use the first row of a duplicated key
(`by_key`), so the duplicate is reported once in section 2 instead of breaking a later join, and a set without patients or
without surgeries validates like any other.

| Section | What it checks |
|---|---|
| 1. Files and formats | all exist, the header is identical to the schema, shape of int/float/timestamp/date with ASCII digits, **calendar validity** of dates and times (`2021-02-30` or `25:00:00` are format errors) and **range** of `integer` (int32) and `bigint` (int64). If it fails, the report ends here |
| 2. Keys | primary keys of `episodes`, `care_levels`, `demographics`, `exitus` and `(lab_sap_ref, loinc_code)` in `dic_lab_loinc`; `(treatment_ref, enum)` in `prescriptions` (the bag and the ampoule of an infusion share `treatment_ref`) and each `treatment_ref` in a single episode |
| 3–4. Foreign keys | `patient_ref`/`episode_ref` exist; the episode belongs to the same patient; `rc.episode_ref` and `rc.care_level_ref` always NULL |
| 5. Temporal order | in 12 start/end pairs, the end does not precede the start |
| 6. Levels and movements | only in EM/HAH/HOSP\*; each movement within its level and its episode |
| 7. Diagnoses | exactly one `P` per admission (and never more than one in any episode); `E` only in EM, `A` only in AM |
| 9. Links | `treatment_ref`, `surgery_ref`, `antibiogram_ref`, `sample_ref`; ENTRADAQ < SUTURA < SORTIDAQ (skipped if there are no surgeries; a missing label counts as a violation) |
| Clinical consistency | O codes only in women; nothing before birth nor more than one day after death; discharge by exitus ⇒ row in `exitus` |
| Plausibility | laboratory ranges of `catalogs.LABS`; vital signs outside `VITALS` (information, or an error if the run had `quirks` off); double encoding in `micro`/`lab_microbiologia` (an error if `mojibake` was off); adult weight 30–300 kg, PES = 0 (information or error depending on `quirks`), NULL PES ignored; age ≤ 110 |
| Profile (information) | episodes by type, length of stay, mortality, ICU, most frequent primary diagnoses |

`cfg` is optional: without it, the values of a normal run are assumed (quirks and mojibake on). The dates of the joins are read
with `pd.to_datetime(..., format="ISO8601")` (the strict shape was already checked in section 1). The default set
(`--patients 2000 --seed 42`) validates today with 0 errors and 0 warnings.

## 5. Export to Trino and image build

### 5.1 `trino_export.py`

`python -m datanex_fake.trino_export --data <csv> --text data/text --out <dir>` (`--text` defaults to `data/text`):
1. `check_text_refs`: each non-empty line of the versioned text must point to a patient that exists and to an episode of that
   patient, with the same birth date (ISO, as in the JSONL), the same sex and the same nation as `demographics.csv`, and a
   `creation_date` exactly `YYYY-MM-DD` within the days of the episode (no upper bound if it is open); an `IR_IMAGE` must
   instead have the start date of one of the imaging provisions (category 6) of its episode. If something does not match, it
   **aborts** (`SystemExit` 1) with the number of reports, the count per reason and the first id: the text was generated
   against other data.
2. CSV → Parquet (snappy, row groups of 500,000 rows) with this type mapping:

   | Context | Arrow/Parquet |
   |---|---|
   | `integer` / `bigint` | int32 / int64 |
   | `double` / `real` | float64 / float32 |
   | `varchar` | string |
   | `date` | date32 |
   | `timestamp(3)` | timestamp[ms], no time zone |
   | `row(...)` / `array(...)` | struct / list |

   An empty cell (quoted or not) is NULL in any type; line breaks inside a value are accepted (`prov_descr`). In the text,
   empty lines are skipped and `demographic_data.birth_date` is rewritten to `dd.MM.yyyy` (the only conversion: the JSONL stays
   in ISO).
3. Output: `warehouse/datascope_gestor_prod/<table>/<table>.parquet`, `ddl.sql` (CREATE SCHEMA + 31 external CREATE TABLE
   statements with `external_location = 'file:///data/warehouse/...'`) and `row_counts.json`.

**Invariant**: the DDL paths match where the Dockerfile copies the data and where `runtime/grow.py` adds its
`grow_NNNN.parquet` files (which reuse the Arrow schema of these files).

### 5.2 `trino/build-metastore.sh`

Only used during the build. It copies the configuration, removes the read-only rules and the resource groups (so the DDL can
run), starts a temporary Trino (1 GB, port 8081) and waits for it to answer `SELECT 1` (up to 90 attempts every 2 s; it stops
earlier if the JVM process dies). If it never answers, it prints the last 80 lines of its log and **fails the build**. Then it
runs `ddl.sql` (if that fails, the build fails) and checks that the schema has exactly as many tables as there are `CREATE
TABLE` statements in the DDL (31); if not, it fails. It stops the server (the `|| true` of the `wait` only covers exit code 143
of the JVM stopped with SIGTERM) and leaves `/data` readable. Result: the file-based metastore `/data/metastore`.

### 5.3 `Dockerfile` (three stages)

| Stage | Base | What it does |
|---|---|---|
| `gen` | `python:3.11-slim` | installs `requirements.txt` (exact versions); generates 2000 patients with seed 42 and validates; exports to Parquet + DDL (with `check_text_refs`); prepares `/gen/public`: `context.txt` = `runtime/context_header.txt` + context, `tool.txt` = the client, `guide.txt` = `docs/CONNECT.md` **verbatim** |
| `build` | `trinodb/trino:483` | strips the CRs of the configuration; creates with `jlink` a JRE with only the required modules (`jlink` is looked up in `$JAVA_HOME` or in `/usr/lib/jvm/*/bin/jlink`, with a clear message if it is missing); copies only `lib`, the Hive plugin and the resource-group managers (without their JDBC drivers); deletes binaries for other platforms and the S3/GCS/Azure file systems; runs `build-metastore.sh` |
| runtime | `python:3.11-slim-trixie` | `pip` of `requirements.txt` (the same sqlglot and pyarrow as stage 1 and CI, for the growth) plus JupyterLab `>=4.2,<5`, `trino[sqlalchemy]` `>=0.330,<0.400`, sqlalchemy 2.0.44, matplotlib 3.10.7 and jupysql `>=0.10,<0.12`; `jupyter labextension disable` without `|| true` (a failure breaks the build); user `app` (uid 65532); Caddy binary; JRE + Trino + CLI; `/etc/trino` owned by root; `resource-groups.properties` also in `/opt/trino/etc` (relative path Trino reads); `/data` owned by 65532 (for the growth); `/opt/public`; `runtime/*.py`, `datanex_fake`, `dicc`, IPython startup and notebooks. `WORKDIR /opt/trino`, `USER 65532`, `EXPOSE 8080`, `ENTRYPOINT launch.py` |

Only the last stage reaches the published image. Each `COPY` names explicit paths and `.dockerignore` excludes `.env`,
`.env.*` (also nested, `**/.env`) and `docs_seed/`, so neither keys nor seed documents can get in. The base images are still
referenced by tag (not by digest: pinning them needs network access), so two builds of the same commit can differ in system
packages or in the 2.x version of Caddy; the Python packages of the generator and the growth no longer can (and neither can the
data, because the simulator uses the standard library's `random`). `docker-compose.yml` publishes the port only on
`127.0.0.1:8080`.

If the generator changes and the versioned text is not regenerated, the `gen` stage fails in `check_text_refs`.

## 6. The running service

### 6.1 `runtime/launch.py`: startup and routes

It is PID 1 of the container (uid 65532, directory `/opt/trino`).

- **Configuration**: `DEBUG`, `JUPYTER_PASSWORD`, `FAKENEX_COMPLETE` and `FAKENEX_USER` from the environment or, if missing,
  from `/app/.env` or `./.env`; `PORT` and `TRINO_JAVA_OPTS` only from the environment. The `.env` reader follows the docker
  compose syntax: it accepts the `export ` prefix, strips a ` # comment` from an unquoted value (`a#b` keeps the `#`) and a
  quoted value ends at the closing quote (a `#` inside is kept).
- **Jupyter decision** (`jupyter_decision`): `DEBUG` true and a password of 12 or more characters that contains neither
  `password` nor `12345`. Otherwise `/jupyter` returns 404 and the reason is logged (`[launch] jupyter: OFF (...)`). There is
  no default password.
- **Startup order**:
  1. SQL proxy thread on `127.0.0.1:8082`, with `cohort.Augmenter` if `FAKENEX_COMPLETE` (on by default) and sqlglot is
     available (creating it cleans the remains of an interrupted growth, §6.3);
  2. Trino (trimmed JRE, default heap `-Xmx768m`, `ExitOnOutOfMemoryError`, `/etc/trino/config.properties`);
  3. optional Jupyter on `127.0.0.1:8888`, `base_url=/jupyter`, argon2 password, no token and no terminals. Its environment
     (`jupyter_env`) does not carry `JUPYTER_PASSWORD` and sets `TRINO_HOST/PORT/SCHEME` to the public port (the notebooks go
     through the proxy) and `FAKENEX_USER` to the configured value or to a `user-` + 8 random hex per container start, which is
     logged (`[launch] jupyter kernels query as user ...`);
  4. `/tmp/Caddyfile` is written and Caddy starts on `$PORT` (8080).
- **Caddy routes**:

  | Route | Destination |
  |---|---|
  | `@statement`: `POST` with path exactly `/v1/statement` or `/v1/statement/` | SQL proxy (8082), with `request_buffers 1MB` |
  | `/tool`, `/context`, `/guide` | files in `/opt/public` (plain text, no authentication) |
  | `/` | landing page, or redirect to `/jupyter/` if Jupyter is on |
  | `/jupyter*` | JupyterLab (8888), if on |
  | anything else | Trino (8081): `nextUri`, `/v1/info` (health check), `/v1/query`, `/v1/node`, `/v1/task`... (these routes are left open on purpose: they expose no data beyond what an anonymous read-only user can already query) |

  Caddy runs without an admin API or HTTPS of its own and only accepts `X-Forwarded-*` from private ranges.
- **Supervision**: every second; if Trino or Caddy dies, it stops everything and exits; if Jupyter dies, Trino keeps serving.
  `SIGTERM` stops the children (10 s grace) and exits with 0.

**Trino configuration** (`trino/etc/`; the `.properties` files only accept full-line comments):
- `config.properties`: single node (coordinator and worker), internal port 8081, `process-forwarded=true` (the `nextUri` links
  use the public host and scheme), static catalogs, file-based access control, web UI disabled; 384 MB per query (total and per
  node), 160 MB heap headroom (≈ 608 MB pool with a 768 MB heap), 10 min execution time. There is no authenticator and no
  `internal-communication.shared-secret`.
- `catalog/awsdatacatalog.properties`: Hive connector with a file metastore (`file:///data/metastore`), Hadoop file system for
  `file://`, Parquet by default and `non-managed-table-writes-enabled=false` (second barrier against `INSERT`).
- `access-control.properties` + `rules.json` (the rules are explained in the comments of the `.properties`, because JSON does
  not accept comments): catalogs `awsdatacatalog` and `system` read-only; nobody owns a schema; `tables` section:
  `awsdatacatalog` with `SELECT` and `OWNERSHIP` (only so that `SHOW CREATE TABLE` works), from `system` only `jdbc`, `metadata`
  and `information_schema` (what DBeaver/JDBC and SQLAlchemy read) and nothing else, so `system.runtime.*` is denied; no system
  or catalog session property (`SET SESSION` or `X-Trino-Session`); each user only runs queries (they neither see nor kill those
  of other user names); no access to system information.
- `resource-groups.properties` + `resource-groups.json`: root group `global` with 4 concurrent queries, 30 queued, an 80 % soft
  memory limit and `fair` scheduling, and one subgroup per **user bucket** `u_<last character of the name>` (the selectors take
  that character with a regular expression; names ending in another character go to `u_`) with 2 running and 10 queued: a
  single user takes at most half of the slots. Buckets, and not one subgroup per exact name, because Trino does not delete
  template-created subgroups and the clients use random names per run. The growth probes fall into a bucket like any other
  user.
- `log.properties`: `io.trino=WARN`.

### 6.2 `runtime/sqlshim.py`: the SQL compatibility layer

HTTP proxy on `127.0.0.1:8082`. Caddy sends it **only** `POST /v1/statement[/]`; everything else (the `nextUri` pages,
`/v1/info`...) goes straight to Trino.

**`UNNEST` rewrite** (the context document's forms):
1. `_mask` creates a same-length copy of the SQL with the `'…'` literals and the comments (`--`, `/* */`) blanked out and the
   `"…"` identifiers reduced to their two quotes, keeping the line breaks. So nothing inside them can match.
2. Each `UNNEST(<name>)` or `UNNEST(<qualifier>.<name>)` is searched for in that copy and its tail is parsed step by step:
   optional `WITH ORDINALITY`, optional `AS`, an optional relation alias (never a reserved word such as `ON` or `AS`,
   `RESERVED`) and an optional column-alias list. The names, quoted or not, are read from the **original** text and compared
   case-insensitively; only arrays named `sections` count. So `UNNEST("cr"."sections") AS "u"("sec")` is rewritten like the
   unquoted form, keeping the original spelling.
3. It is rewritten if the list has one name (two with `WITH ORDINALITY`) that does not clash with `section_id`,
   `section_index` or `section_text`:
   `UNNEST(X) AS u(sec)` → `UNNEST(transform(X, fnx_e -> ROW(fnx_e, fnx_e.section_id, fnx_e.section_index, fnx_e.section_text))) AS u(sec, section_id, section_index, section_text)`.
   The bare names are added **once per FROM clause**: if two `UNNEST`s of `sections` share a FROM (same parenthesis group and
   same SELECT), the first exposes `section_id`/`section_index`/`section_text` and the others become
   `UNNEST(transform(X, e -> ROW(e))) AS v(name)` (only the row alias, so the bare names are not ambiguous; their fields are
   reached through the alias, `b.section_id`). A form that already exposes those names (`AS s`, no alias or the full list)
   counts as that first one. The result is assembled from pieces of the original text.
4. Without matches it returns the same object; the operation is idempotent.

**Proxy:** threaded server (one thread per connection) with HTTP/1.1 keep-alive. It reads the whole body, at most 1 MiB:
`Content-Length` with ASCII digits only (up to 12) and, if repeated, with the same value; `chunked` with hexadecimal-only sizes,
lines ending in LF and complete chunks followed by CRLF. A body without a length returns 411, one too large 413 and a malformed
or incomplete one 400; those three responses carry `Connection: close`, and the proxy half-closes the socket and drains what is
left of the body (at most 2 MiB for 2 s) before closing, so that the client receives the error. If there is no
`Content-Encoding` and the text is valid UTF-8, it rewrites and calls `hook.augment` (the database growth) when the path,
without the query string and the trailing slash, is exactly `/v1/statement`; otherwise it forwards as is.

It forwards to Trino (new connection, 300 s timeout, same path with its query string) the headers **line by line in their
original order** (`putheader`), so repeated ones (one `X-Trino-Session` or `X-Trino-Prepared-Statement` line per value, as
JDBC sends them) all arrive. It removes the hop-by-hop ones, `Content-Length` (recomputed) and `Expect` (the proxy already
answered the `100 Continue`); it keeps `Host` so that Trino builds public `nextUri` links from `X-Forwarded-*` (and only adds one
if the request had none); and it removes from `X-Trino-Session` `query_max_run_time` and `query_max_execution_time`
(`DROPPED_SESSION_PROPERTIES`), which the JDBC driver sends on its own with `Statement.setQueryTimeout()` and which
`rules.json` would reject: so those clients work and the server's 10 min limit applies. It returns Trino's status, reason and
headers (repeated ones are kept; its `Date` and `Server` without a second copy from the proxy, which only adds `Date` if Trino
sent none) and also:
- `X-FakeNex-Generated-Cases` when the hook generated patients;
- `X-FakeNex-Notice` when the hook returned a notice (`cohort.Result.notice`: growth was needed but a limit prevented it), on a
  single ASCII line (line breaks folded, non-ASCII characters replaced).

If it cannot talk to Trino or its response is not HTTP it answers 502; a header that `http.client` cannot send returns 400. It
does not rewrite `nextUri`.

### 6.3 `runtime/cohort.py`: when to grow

It is the hook `launch.py` installs in the proxy: a single `Augmenter` per process if `FAKENEX_COMPLETE` is `true` (the
default) and `sqlglot` can be imported. On creation it calls `grow.cleanup`, which deletes the remains of an interrupted
growth (hidden files and batches without a `demographics` file).

1. **Gate**: it only examines statements that start with `WITH` or `SELECT` once spaces, comments (`--`, `/* */`) and opening
   parentheses are skipped (`is_query`); parentheses around the whole statement are also skipped when parsing.
2. It loads the schema from `information_schema` (cached) and parses with sqlglot (Trino dialect).
3. **It does not generate** if there is `HAVING`/`QUALIFY`, if a `WHERE`/`ON` looks at `section_text` directly or through an
   alias defined in a CTE or subquery (also the column lists of CTEs and derived tables, transitively), if
   `predicates.extract` raises `Implausible`, if there are no filters, if it filters on `patient_ref`/`episode_ref`, if there is
   an accent on the double-encoded columns (`ENCODING_TRAP`) or if no source exposes `patient_ref`.
4. **Probe**: `SELECT count(DISTINCT fnx_p)` over the real `FROM/JOIN/WHERE` (without `GROUP BY`, `ORDER BY` or `LIMIT`). The
   patient is taken from a source no outer join extends with NULLs (with `d RIGHT JOIN episodes e`, from `e`); in
   `INTERSECT`/`UNION` each branch keeps, where possible, the columns the user selects besides its patient, so an `INTERSECT` of
   episode lists counts the patients of the common episodes.
5. With **`MIN_RESULTS` = 10** patients or more it does nothing. With fewer, it waits for the lock at most until
   `MIN_GROW_SECONDS` = 45 s of the budget remain (otherwise note "busy" and the query runs without growing) and probes again
   (two identical simultaneous queries do not generate twice). If this process already tried those filters (`_unsatisfied`, a
   dict canonical form → reason), it stops with note "already tried". Otherwise: seed = 48 bits of the sha256 of the canonical
   form of the filters (stable between requests: aliases and group ids are numbered in traversal order) and
   `grow.grow(NEW_CASES = 10, deadline)`.
   - `GrowLimit` (growth limit): nothing written, not remembered, `Result` with a notice for the user.
   - `GrowTimeout` (the budget ran out): nothing written, not remembered.
   - `GrowError` (no possible patient): the canonical form is remembered with the reason.
   - If `grow` returned, the batch is written and is reported as generated no matter what: a final probe with its own client and
     budget (`FINAL_PROBE_SECONDS` = 30 s) decides whether the filters are remembered as unsatisfiable (still below 10); if that
     probe fails, nothing is remembered.
6. It returns `Result(sql unchanged, generated, note, notice)`. Any exception is caught and gives note `"error"`: the user's
   query runs anyway, and no path reports `"error"` after writing a batch.

`TrinoClient`: `POST /v1/statement` and `GET` of each `nextUri` over the same connection, as user `INTERNAL_USER`
(`fakenex-internal-` + 24 random hex per process, so nobody can impersonate it). It only retries when Trino answers
"initializing" (`INIT_ATTEMPTS` = 40 attempts every `INIT_PAUSE` = 1.5 s); a socket timeout is an error (not retried) and
cancels the query with a `DELETE` of its `nextUri` if it already knows it (`CANCEL_TIMEOUT` = 5 s). The socket timeout is 120 s
but never more than what is left of the budget; the budget (`BUDGET` = 150 s from the start of the request, lock wait included)
is checked before each request and each page, and a query abandoned when it runs out is cancelled.

**The budget is also enforced inside `grow`** (before each patient, each module and just before writing): a request either
writes a complete batch and reports it, or leaves the database as it was.

Concurrency: one `threading.Lock` per `Augmenter` (one growth at a time), held during the whole growth. There is no
coordination between processes. Variable `FAKENEX_WAREHOUSE` (default `/data/warehouse/datascope_gestor_prod`).

### 6.4 `runtime/grow.py`: how patients are generated

It opens no connections (all internal SQL goes through the `client` it receives); its only effects are writing Parquet in
`<warehouse>/<table>/` and deleting the remains of its own interrupted growths. Steps of `grow` → `Grower.build` →
`Grower.rekey` → `Grower.write`:

0. **Cleanup and limits** (`cleanup`, `check_quota`): the remains of an interrupted growth are deleted and the growth is
   refused with `GrowLimit` (nothing written; the message is for the user) if the database already has
   `MAX_GROWTHS_TOTAL` = 500 batches, if `MAX_GROWTHS_PER_HOUR` = 30 were written in the last hour (by the modification time of
   the `demographics` files, so it survives a restart) or if the batch number would not fit in int32 (`MAX_BATCHES` = 1147).
1. **Group filters**: `group` groups the positive filters by table instance (`Keyer`: each alias numbered by `predicates.py` is
   an instance with its own rows) and column; the `date_diff`s go into the pseudo-column `@span`; the negated ones form the
   forbidden groups (`forbid_groups`, by (group id, table)). Each `OR` contributes one branch per patient, alternating
   (`case_preds`).
2. **For each patient** (checking the budget before each patient and each module):
   1. *Birth and anchor*: `birth_date` resolves once the birth date from the `demographics` filters. `anchor` chooses t0 with
      the first resolvable temporal filter (`episodes` first, `exitus` last), never before birth + `BIRTH_MARGIN` (7 days),
      outside the date windows a complete negation on a table with a positive instance forbids (`windows`: "without E11
      outside 2020–2024" leaves t0 within 2020–2024; up to `ANCHOR_TRIES` = 12 draws) and at the latest now − (3 days + the
      longest requested duration); without a temporal filter, a day of `DEFAULT_RANGE` (2018-03 – 2025-06) after birth.
      `window` moves the simulator's calendar around t0. If the filters require an `exitus` row, `death_time` fixes the death
      (a date that satisfies them, after t0) and the simulator ends the stay there.
   2. *Choose a module*: `attempt` tries in random order the 20 candidates (the modules with incidence > 0, the two delivery
      modules and `am_visit`; with a fixed birth, only those that admit that age, plus `am_visit`), each with a new patient
      with the birth and sex of the filters, turns into AM episodes the follow-up visits the module scheduled (`follow_ups`)
      and undoes the rows after each attempt. A delivery gives two candidates, the mother and the newborn; with filters that
      ask for a newborn (`needs_newborn`: only `HOSP_RN`, or a code that accepts Z38.00/Z38.01 and none of other patients) only
      the delivery modules run, the baby is the patient and no birth or death is fixed for the mother. Only the rows of the
      chosen patient are kept, so every patient written is the one counted. Candidates whose episodes, `demographics` or
      `exitus` would break a negation are skipped (`blocked`). `score` adds, per instance, the best fraction of satisfied
      columns; the best wins, with attempts that have an episode of the requested type (or at least of the same kind:
      admission or not) first and those whose primary diagnosis would remove a negation (`harmed`) last.
   3. *Main episode*: the one that best satisfies the `episodes` filters (tie-break: of the requested type, then the longest).
   4. *Force*: `force` keeps, per instance, a row that already satisfies everything; otherwise it patches the best free rows of
      the main episode (`PATCH_ROWS` = 3 in the series tables, `SERIES`: labs, rc, administrations...; a single one in the
      others; the P row of diagnoses or procedures is only recoded if the class filter accepts 'P') or creates blank rows
      (`blank`: dates within the stay, end after start in the `PAIRS` pairs, keys of the simulator). It copies the content of a
      real row that satisfies the filters (seed: `SELECT … ORDER BY xxhash64 LIMIT 40`, with every literal quoted and escaped,
      `pred_sql`) except the coding-context columns (`CONTEXT_COLUMNS`: class, poa, catalog, diag_ref; `diag_ref` is recomputed
      from the forced code), and resolves each column with `predicates.solve` in the column's type. It also sets the sibling
      fields of the drug to NULL, labels invented descriptions with "(sintético)", lengthens the episode when a duration is
      forced (an upper bound is forced to about half: "< 30 days" gives 14) and completes laboratory and vital signs from the
      DataNex dictionaries (`sync_measure`). It returns the rows the positive filters require.
   5. *Text*: up to five reports of other patients, without repetition, copied and relabelled (`reports`): without a type
      filter, one clinical course (`NOTA_CLIN`) and others; with a type filter, of that type; if no report in the warehouse has
      the requested type, the patient is dropped. Copies that would break a complete negation on the text are skipped.
   6. *Negations*: `enforce` deletes the patient's rows that satisfy a forbidden group (text included) together with those that
      depend on them (`CASCADE`: prescriptions → administrations/perfusions, levels → movements, surgery → team/timestamps,
      micro → antibiograms, sample → pathology diagnosis; `care_level_ref` and `antibiogram_ref` set to NULL in the others). If
      the row belongs to an `UNREMOVABLE` table (`episodes`, `demographics`, `exitus`) or is a row the positive filters require
      (complete group), it drops the patient. A partial group (`Pred.partial`) never touches the required rows.
   7. *Consistency*: `cap_future` caps every future date at "now" (a future `health_issues.end_date` becomes NULL with its
      motive). `incoherent` drops the patient with activity before birth or after the day of death, care levels in an episode
      type that has none (`LEVEL_TYPES`), an admission (`INPATIENT`) without exactly one P diagnosis (or another episode with
      one), a newborn fact (`HOSP_RN`, a Z38 code) in an episode that does not start the day after the patient's birth, or the
      start motive "Nacimiento" in an episode that is neither a newborn's nor a delivery (primary diagnosis of chapter O). The
      drops are counted in the log; a batch can have fewer than 10.
3. **Keys**: `rekey` moves the simulator's integer keys (`INT_KEYS`: `care_level_ref`, `treatment_ref`, `surgery_ref`) into
   the batch block, `KEY_BASE` (10⁸) + batch × `KEY_BLOCK` (10⁶) + rank, with a map shared by all tables that keeps the order,
   and appends `~g<batch>` to the text keys (`STR_KEYS`: `case_ref`, `sample_ref`, `antibiogram_ref`, `accession_number`).
   `patient_ref`/`episode_ref` already come from the batch block (`ID_BASE` = 10⁹ + batch × `ID_BLOCK` (10⁶) + k, one counter
   for both) and the report ids from `TEXT_ID_BASE` = 10¹⁰ + batch × 10⁶ + k. No two batches share an id or a key, and
   everything fits in int32 for the batches below `MAX_BATCHES`.
4. **Write**: the budget is checked once more and `write` creates `.tmp_grow_NNNN.parquet` (hidden from Trino) per table and
   renames it to `grow_NNNN.parquet`, **`demographics` last**. It is all or nothing: any exception while writing or renaming
   deletes all the files of the batch already written. The batch number is the highest `demographics/grow_NNNN.parquet` + 1
   (`next_batch`), so a gap never makes a new batch overwrite an old one; a process killed halfway through the renames leaves a
   batch without `demographics`, which does not count and which `cleanup` deletes. A query running during the renames can
   briefly see part of the batch (one file per table; there is no atomic rename of several files). Names starting with "." or
   "_" are never read as data (`parquet_files`).

The result depends on the seed, on the current date (anchor and "now" caps) and on the content of the warehouse at that moment
(seed rows, reports, `diag_ref` map).

Constants: `PATCH_ROWS`, `SERIES`, `DEFAULT_RANGE`, `BIRTH_MARGIN`, `ANCHOR_TRIES`, `UNIT_SECONDS` (minute, hour, day, week,
month = 30.44 days, year = 365.25 days; it must match `predicates.SPAN_UNITS`), `ID_BASE`, `ID_BLOCK`, `KEY_BASE`, `KEY_BLOCK`,
`TEXT_ID_BASE`, `MAX_BATCHES`, `MAX_GROWTHS_PER_HOUR`, `MAX_GROWTHS_TOTAL`, `INT_KEYS`/`STR_KEYS` (they must match
`predicates.PATIENT_KEYS`), `KEEP_COLUMNS`, `CONTEXT_COLUMNS`, `CASCADE`, `UNREMOVABLE`, `NO_WRITE` (`dic_lab_loinc`),
`NULL_EPISODE` (`rc`), `PATIENT_LEVEL`, `LEVEL_TYPES`, `INPATIENT`, `NEWBORN_TYPES`/`NEWBORN_CODES`/`OTHER_CODES`. Exceptions:
`GrowError` (no possible patient), `GrowTimeout` (budget expired) and `GrowLimit` (limit); all three before writing anything.

### 6.5 `runtime/predicates.py`: from SQL to filters

It translates the filters of a Trino/Athena query into `Pred` objects on base tables, decides whether they describe possible
data and gives `grow.py` the functions that produce values satisfying them (`satisfies`, `candidates`, `solve`,
`regex_example`). Pure functions, no I/O.

**The `Pred` model** (frozen dataclass; `extract` deduplicates with `dict.fromkeys`):

| Field | Content |
|---|---|
| `table`, `column` | base table and column (in a `span`, the end column; in `any`, always `patient_ref`) |
| `op` | `eq`, `ne`, `in`, `nin`, `ge`, `gt`, `le`, `lt`, `like`, `nlike`, `regex`, `nregex`, `isnull`, `notnull`, `span` (`date_diff` duration within a row) and `any` (no row of that table) |
| `value` | scalar, tuple, or `(start_column, unit, op, n)` in a `span` |
| `ci` | `lower`/`upper` wrapper (case-insensitive comparison) |
| `alias` | the table instance: `""` for the first one met when walking the query, `"#1"`, `"#2"`... for the following ones (self-joins, subqueries on the same table, `INTERSECT`/`UNION` branches, a CTE referenced twice). `demographics` and `exitus` (`PER_PATIENT`) are always `""`. The instance is the source the column resolves to, not the written qualifier |
| `neg` | id of the forbidden group; empty if the filter is positive. Numbered in traversal order: `n<k>` (`NOT EXISTS` / `NOT IN` subquery), `a<k>` (anti-join), `x<k>` (right branch of `EXCEPT`), with `.<j>` when the `OR`s/`UNION`s of the negation split it |
| `partial` | last field (`grow.py` reads it with `getattr`): the forbidden group is **broader** than the query's negation, because some condition was lost (a correlation such as `d2.diag_date < d.diag_date`, a condition on the preserved side of an anti-join, a nested negation, an age at an event...) or it spans several tables. Always `False` for positives |

`Pred.key()` = `"table.column op value[ ci][ alias][ !neg][ partial]"`: it is the canonical form `cohort` uses for the seed and
the memory of attempts, and it is the same on every parse of the same SQL.

**Query walk** (`extract` → `_Walker`, over the scopes of `build_scope`), starting at the root scope with the positive target
and following only the scopes that restrict the cohort:
1. The `FROM`/`JOIN` sources that are CTEs, derived tables or `LATERAL` subqueries are read into the same target as the scope
   that uses them; a CTE is read **once per reference** (an unused CTE is not read; a recursive one is not followed inside
   itself).
2. Subqueries are only read when they are a conjunct of a `WHERE` or of the `ON` of an inner join (with their `NOT`s and
   parentheses), or of a branch of such an `OR` (in that alternative): `EXISTS (...)` with an equality correlation between two
   `PATIENT_KEYS` columns, and `<key> IN (SELECT ...)` with a `PATIENT_KEYS` column on the left. Those in the `SELECT` list, in a
   `CASE` or in a comparison, never; an `EXISTS` without correlation or a `d.code NOT IN (SELECT code ...)` are ignored.
3. The `NOT`s around a conjunct are counted through any number of parentheses: an odd number negates it (`NOT NOT EXISTS` is
   positive). A negated subquery read from the positive target is a new forbidden group, and **the negation propagates** to its
   CTEs, derived tables, nested subqueries and `LATERAL`s; inside a forbidden group (double negation) or an alternative of an
   `OR`/`UNION` it cannot be expressed and is dropped (the containing group becomes partial).
4. `UNION` branches are alternatives (like an `OR`); `INTERSECT` branches are all mandatory; in `EXCEPT` the left side is read
   and the right side is a forbidden group if it selects a `PATIENT_KEYS` column. Inside a forbidden group, a `UNION` splits it
   (NOT (A OR B) = NOT A AND NOT B) and `INTERSECT`/`EXCEPT` keep only the left branch (partial).
5. Joins: inner and cross joins contribute their `ON`. `LEFT JOIN b … WHERE b.col IS NULL` (top-level conjunct) is an anti-join
   when its `ON` correlates `b` with another source by `PATIENT_KEYS`: the `ON` conditions only on `b` go into the group and
   those on the preserved side are dropped (partial); if the column is not a key, the group also gets `notnull` on it. An outer
   join whose outer side has a null-rejecting conjunct in the `WHERE` (`l.result_num > 3`, `x.patient_ref IS NOT NULL`...) is
   actually inner and its `ON` is read; the `ON` of any other `LEFT/RIGHT/FULL JOIN` only decides which rows match and is not
   read. `IS NULL` on a column of an outer source means "there is no row" and gives no filter; `IS NOT NULL` on
   `patient_ref`/`episode_ref` of a joined source is always true and gives none either.
6. Columns: a qualified one must name a base table of the scope; an unqualified one must exist in exactly one base table of the
   scope and in no CTE, derived table or `UNNEST` of it (also in queries with `WITH`). Columns of CTEs, derived tables,
   `UNNEST`s and outer scopes are not resolved.
7. Each conjunct goes through `_preds_raw`:
   - comparisons, `BETWEEN`, `IN`/`NOT IN` of literals (converted to the column's type), `LIKE`, `regexp_like`,
     `IS [NOT] NULL`, and the `NOT` of any of them, of a comparison, of an `AND` or of an `OR`, which is pushed inwards;
   - wrappers: `lower`, `upper` (a literal the wrapper cannot produce, such as `upper(code) LIKE 'i21%'`, is `Implausible`, or is
     ignored if it is `<>`/`NOT LIKE`), `trim`, `coalesce`, `cast`, `date()`, `year()`, `substr(col, 1, n)` (a literal with `%`
     or `_` becomes an escaped regex);
   - on a temporal column converted to text, a date-shaped prefix (`substr(CAST(ts AS varchar), 1, 7) = '2024-05'`,
     `CAST(ts AS varchar) LIKE '2024-05%'`) is a range [start, end);
   - constants: `current_date`, `current_timestamp`/`now()`, `date_add`, intervals;
   - ages become bounds on `birth_date` with exact calendar arithmetic for each form (`date_diff('year', ...)` and
     `year() - year()`); for the age at an event, the event dates come from the bounds the same scope puts on that column
     (otherwise, the last `DATA_YEARS` = 9 years);
   - a `date_diff` between two columns of the same instance becomes a `span`, only for the units of `SPAN_UNITS` (minute, hour,
     day, week, month, year: those of `grow.UNIT_SECONDS`); upper bounds of more than 10 years are ignored.
8. `OR`s (at any depth) and `UNION`s give alternatives: in the positive target, each is an entry of `alts` (a tuple of branches;
   at most `MAX_BRANCHES` = 256) and each generated patient gets one branch, alternating; branches with nothing extractable are
   omitted and negations inside a branch are dropped. Inside a forbidden group the `OR`s are distributed:
   `NOT EXISTS (A AND (X OR Y))` gives the groups A∧X and A∧Y.
9. The forbidden groups are materialised: `op = "any"` only when a group has no filter at all, and on the instance that carries
   the patient key (the anti-join table, the projection of the `NOT IN` or the inner side of the `EXISTS` correlation); each
   anti-join is its own group; `partial` is set. An impossible conjunct inside a negation cancels the group (it forbids
   nothing).
10. Deduplication and `check_plausible`; each `OR` branch is validated together with the common filters and the impossible ones
    are dropped: the query is only `Implausible` when all the branches of an `OR` are, and if the possible ones have nothing
    extractable the `OR` is omitted.

**Ignored** (no attempt to build): comparisons between columns that are not `PATIENT_KEYS` correlations, non-invertible
functions (`length`, `month`, `date_trunc`, arithmetic...), `date()`/`year()`/`substr()` under `IN`/`LIKE`/`regexp_like`/`IS
NULL`, `NOT BETWEEN`, `LIKE … ESCAPE`, timestamps without seconds or with a time zone, `date_diff` in
`second`/`millisecond`/`quarter`, subqueries not tied to a patient key and columns that do not resolve. In a forbidden group, an
ignored condition makes it partial.

**Plausibility** (`check_plausible` raises `Implausible`): negative, contradictory durations, with inverted `date_diff`
arguments or of more than 10 years; a date later than today in `>=`, `>` or `=` (also `> current_timestamp` and, on `date`
columns, to day precision); `YEAR_RANGE` (1880–2100) **by direction**: a bound every real date satisfies (`< 9999-12-31`,
`>= 1800-01-01`) is ignored and one none satisfies (`>= 9999-01-01`, `year() = 30000`) is impossible; infinite literals
(`1e400`) likewise; |value| > `MAX_FLOAT` (1e7) on `double`/`real` columns; the birth window (age ≤ `MAX_AGE` = 120 today, birth
not in the future, to day precision); `LAB_LIMITS`/`RC_LIMITS` (physiological limits in the warehouse's units) **only when an
`=`/`IN` names the parameter** by code or by the exact warehouse description (a `LIKE` pattern is not checked; a named
parameter without limits, such as base excess or CVP, is not either), and the sign rule only when no parameter is named;
`DX_RULES` (possible sex and age by ICD-10 prefix in `diagnostics.code` and `pathology_diagnostic.diag_code`, with a margin of
`DATA_YEARS`; chapter P has no age rule, Z38 stays at 0–1 year); and contradictions within an instance and between the
positives and the non-partial groups ("has and does not have", `isnull` with another operator, a mandatory pattern against a
forbidden prefix).

**Exceptions:** `NotConst` (internal: the condition is ignored); `Implausible` (cohort catches it, generates nothing and runs
the query as is); any other is caught by cohort's catch-all (note `"error"`). `AND`/`OR` chains are walked iteratively
(thousands of terms do not exhaust the recursion).

**Solver** (used by `grow.py`): `candidates` proposes values always in the column's type (integers in integer columns,
`datetime` in temporal ones, `'YYYY-MM-DD'` in a `varchar` compared as a date, typed last resorts instead of `"N/A"`); `solve`
returns the first that satisfies all the filters of the column; `regex_example` builds an example of a simple regex (a random
alternative). The `DX_RULES` check uses `_regex_examples` instead, which deterministically enumerates up to 64 examples per
pattern (all alternatives and all characters of the listed classes).

**Who uses what:** `cohort` uses `IDENTITY_COLUMNS`, `Pred.key()` and the alternatives; `grow` uses `alias` (instances,
`Keyer`), `neg` and `partial` (`forbid_groups`/`enforce`), `span` (`span_ok`/`force_span`) and
`satisfies`/`solve`/`candidates`/`_to_dt`.

### 6.6 Security model of the public service

The service has no authentication: the user name is whatever the client puts in `X-Trino-User`. Protection rests on:

| Layer | What it prevents |
|---|---|
| `rules.json` (file-based access control) | writing, creating or deleting objects, `CALL`; setting session properties (`SET SESSION` or `X-Trino-Session`), which would lift the 384 MB and 10 min limits; reading `system.runtime.*` (queries, tasks, nodes) and system information; seeing or killing queries of **another user name** |
| `hive.non-managed-table-writes-enabled=false` | `INSERT` into the tables (all are external), even if the rules failed |
| SQL proxy | removes the two time properties JDBC sends with `setQueryTimeout` (the server limit applies) |
| Resource groups + query limits | more than 4 concurrent queries and 30 queued in total, more than 2 running and 10 queued per user bucket, more than 384 MB or 10 min per query |
| Growth limits | more than 30 growths per hour or 500 in total (bounded disk use and file listing); random internal user of the probes per process |
| Random default user names | the client uses `user-` + 8 new hex on every run and Jupyter one per container start, so nobody shares a name (and visible queries) unintentionally |
| Web UI disabled | seeing everyone's queries from the browser |
| Jupyter off by default, no default password | code execution: it only starts with `DEBUG=true` and a password of 12+ characters chosen by the operator |
| Unprivileged user (uid 65532) | root access inside the container |
| Data in the image, no volumes | persistent corruption: a redeployment rebuilds the database from scratch |

The only thing that writes to disk is the system itself (`runtime/grow.py`, as the same uid 65532 that runs Trino, Caddy and,
if enabled, Jupyter). Known residual points: Trino's internal routes are reachable through Caddy's catch-all route, without an
internal secret, so someone who deliberately uses the same user name as another person can still see and cancel that person's
queries through `/v1/query`; this exposes only synthetic data and query text. The rules, the resource groups and the rejection
of `CALL` are checked against a running Trino by `trino_check` in the image CI.

## 7. Phase 2: text reports (`datanex_fake/text/`)

It generates the `clinical_reports_gestor` table (free-text clinical reports, in Spanish) from the synthetic episodes of phase
1, with an LLM (DeepSeek by default; `--backend openai` uses any OpenAI-compatible server, cloud or local; `--backend mock`
works without network). The resulting text is versioned in `data/text/`
and the image build checks that it still matches the regenerated tables (`check_text_refs`).

### 7.1 End-to-end flow

`python -m datanex_fake.text [flags]`

1. **Flags**: input data (`--data`, the CSVs of phase 1), seeds (`--seeds`, default `docs_seed/`; a missing folder is an error
   and `--no-seeds` runs without seeds), output (`--out`), planning mode (`--limit`/`--types` or
   `--per-patient`/`--patients`/`--max-course`/`--allow-short`; `--types` accepts the six types in both modes), backend, random
   seed, threads, `--resume`/`--passes` and debugging (`--debug-keep-rejected`).
2. **Previous outputs**: the previous `run_manifest.json` is deleted; a new run also deletes `reports_audit_attempts.jsonl` and
   `rejected_debug.jsonl`; with `--resume` the previous outputs are read (if they are missing, there is nothing to resume;
   unreadable lines, such as one truncated by a `kill`, are skipped and counted), what was accepted is kept and the rest of the
   records go to `reports_audit_attempts.jsonl`.
3. **Seeds, local only** (`style.py`): with ≥ 5 documents an aggregate style profile and a fingerprint index (6-grams and rare
   tokens) are computed to audit leaks. With fewer than 5 nothing of the profile is published (and a warning is printed).
   `--style-profile FILE` replaces the profile with a precomputed one (`style.load_profile`, which filters it again with the
   current rules); `--seeds-synthetic` computes the profile from synthetic seeds but leaves the index empty, because there is
   no real text to protect. The versioned text of November 2026 was generated with
   `--no-seeds --style-profile data/style_profile.json` (the aggregate profile of 15 de-identified seed reports, already
   filtered; the seed documents themselves are not in the repository).
4. **Facts and plan** (`facts.py`, `make_jobs`): the synthetic CSVs are read and the jobs `(type, episode, day)` are planned;
   each gets a reproducible id (same random generator with `--seed`). A job is identified by (type, episode), which is unique in
   a plan: with `--resume` an already accepted one is not repeated and a new one never reuses the id of a kept report.
5. **Prompt** (`prompts.py`): fixed system message + user message with the type description, the expected sections, the style
   sentence and the fact sheet in JSON. `audit_prompt` checks it **before sending it**.
6. **Privacy boundary**: the only data that leave the machine is that prompt, sent to the LLM backend (`llm.py`; none
   leave the institution with a local OpenAI-compatible server).
7. **Response**: the JSON is parsed (a non-text response, such as a null `content`, counts as unparsable and is retried),
   normalised to the expected sections (up to 3 calls) and `audit_report` checks it **before saving it**.
8. **Writing** (`pipeline.py`, in the main thread and in job order): what is accepted goes to
   `clinical_reports_gestor.jsonl`; each job leaves a record in `reports_audit.jsonl`; the summary, in `run_manifest.json`.
   Rejected text is only saved with `--debug-keep-rejected`.
9. **Passes**: `--passes` (default 3) is the **total** number of passes; after the first, another (in `--resume` mode) is only
   started if some job was rejected or failed and the backend is not deterministic (with `mock` there is a single one). Blocked
   prompts never trigger another pass and are carried over as they are in the automatic ones.

### 7.2 Modules

**`pipeline.py`** — orchestrator and the only module that writes files.
- `main()` defines the flags and repeats `_run()` according to `--passes`; `make_backend(a)` builds the backend.
- `_run()`: previous outputs (step 2), profile, `SeedIndex`, `Facts` and backend; plans with `make_jobs`; assigns 10–11 digit
  ids; runs in a `ThreadPoolExecutor`. It computes `template_hash` once per pass.
- `_work()`: facts → messages → `audit_prompt` → **LLM call** → parsing and `normalise_sections` → `audit_report` → output row
  (or nothing). `usage` is summed over all the calls of the job.
- Outputs: `clinical_reports_gestor.jsonl` (id, `version=1`, `creation_date` `YYYY-MM-DD`, type, patient_ref, episode_ref,
  `demographic_data{birth_date (ISO), sex, nation}`, `sections[{section_id, section_index, section_text}]`);
  `reports_audit.jsonl` (status, failures, warnings, `day` of the course note, user prompt, sha256 of the prompt and of the last
  response, `response_sha256_all`, `llm_calls`, model, template version and hash, profile hash, `source_refs`, tokens; an error
  record keeps that provenance); `run_manifest.json` (parameters with the effective types, `resume` and `passes`; seed-set id,
  profile, counts, coverage, audit rules and, with `--resume`, a `resume` block).

**`facts.py`** — fact sheet, the only source of clinical data of the prompt (all synthetic).
- `Facts.__init__` loads 13 tables (no longer `exitus`: death comes from `adm_disch`) and 4 columns of `rc.csv`, groups by
  episode and patient and discards vital-sign artefacts (TAS < 40, SpO2 < 50).
- `build(kind, ep, day)` returns `facts` (goes to the LLM), `refs` (traceability; `REF_TABLES` includes `provisions`) and
  `meta` (birth, sex, nation, `creation_date`; stays local for the row and the audit).
- Windows per type (each sheet only contains what was known at that moment):
  - `IA_ALTA`: complete episode + vital signs of the stay and of the last 24 h; `creation_date` = discharge.
  - `IQ`: up to the end of the episode's first operation (SORTIDAQ): diagnoses present on admission, procedures, laboratory
    and drugs up to that cut-off, cultures reported before and only that operation; no discharge, length of stay, outcome or
    ICU days; `creation_date` = date of surgery.
  - `IR_IMAGE`: the first imaging provision; `creation_date` = its start.
  - `IA_VAL_INI`: vital signs of the first 6 h (`VAL_INI_VITALS_HOURS`) and, per parameter, the first value drawn in the first
    24 h (`VAL_INI_LABS_HOURS`).
  - `NOTA_CLIN`: "now" = admission + `day` days: laboratory and vital signs up to now, drugs started up to now, ICU time up to
    now, secondary diagnoses present on admission.
  - `IA_INTR`: outpatient episode.
  - In all of them, "history" is the problems **active at admission** (started before or without a start, and not ended
    before).
- `candidates(kind)` feeds the `--limit` mode for the six types (for `NOTA_CLIN`, `make_jobs` draws the day); `pools(kinds)` and
  `plan_patient()` the per-patient mode (rounds in random order spread across types, repeated if the patient has fewer types
  than documents; a (type, episode) pair at most once; `NOTA_CLIN` limited by `--max-course`, random day in [1, stay]).
- Constants: `SEX` (1 male, 2 female, 3 other, −1 not recorded), `KEY_LABS` (13 parameters), `VITALS`, `TABLES`, `REF_TABLES`.

**`style.py`** — strictly local processing of `docs_seed/` (`.txt` and `.md`, recursive).
- `CLINICAL_ABBR`: curated allowlist of 169 clinical abbreviations of 2–6 capital letters. It includes "CLÍNIC" (the name of
  the hospital, which appears in its report headers) and leaves out on purpose those that are also names (ANA, EVA, MIR, BAS,
  MAS, ARA, SALA).
- `build_profile()`: with ≥ `K_MIN` = 5 documents it publishes length in words (p10 and p50, each the mean of the k documents
  around the quantile, rounded to 10 words: no published value is the length of a document), mean sentence length and the
  abbreviations that are in the allowlist **and** in ≥ 5 documents. Everything it publishes can reach the prompt; it no longer
  computes headings or p90. Instead of a hash per document it keeps a single `seed_set_id` (SHA-256 of the sorted ids).
- `load_profile(path)`: reads a profile or a `run_manifest.json` (it uses its `style_profile`) and returns it with the shape of
  `build_profile`, applying today's rules: words only as p10/p50 rounded to 10 and with `n_docs` ≥ k, abbreviations only from
  the allowlist, and no headings, p90 or per-document ids (the `seed_set_id` is kept or derived from the `doc_ids`). The
  manifest records `style_profile_source` and `seed_docs.n` counts only the documents read in that run.
- `profile_hash()`: 16 hex of the SHA-256 of the profile.
- `SeedIndex`: hashes of 6-grams (`N = 6`) and identifier-like rare tokens (≥ 7 consecutive digits, or ≥ 7 alphanumeric
  characters without "/", present in < 5 documents). `overlaps()` and `rare_hits()` are queried by the audit.

**`prompts.py`** — templates (the prompts are in Spanish, the language of the reports).
- `SECTIONS`: `section_id` values from the context dictionary per type; their order sets `section_index`.
- `TYPE_DESCR`: description of each type (with temporal restrictions for `IQ`, which is written at the end of the operation,
  `IA_VAL_INI` and `NOTA_CLIN`).
- `SYSTEM`: fixed rules (only the facts, do not deny what is not recorded, no PII, dates dd/mm/yyyy, a single JSON object).
- `build_messages()`: `USER_TEMPLATE` with the style sentences (`STYLE_*`); target length [p10·`LEN_LO_FACTOR` (1.15),
  p50 + `LEN_HI_SLACK` (60)] words (half for `IR_IMAGE`); the abbreviation list goes after `ABBR_MARKER`.
- `PROMPT_VERSION` (`2026-11-v4`) and `template_hash()`: SHA-256 of `PROMPT_VERSION`, `SECTIONS` and the messages
  `build_messages` **renders** for one sheet and two test profiles, so it covers `SYSTEM`, `TYPE_DESCR`, the format and the
  length rules (today `8e89626eabca4134`); a comments-only change does not alter it. The markers `"Hechos (JSON):"`, the lines
  `"- CLAVE: descripción"` and `ABBR_MARKER` are used by the audit and the mock.

**`generic.py`** — the text phase for other context documents: fills the columns whose rule is `llm`, in place in the
generated CSVs. `Plan` finds the root table and the llm columns; `Facts` builds each row's fact sheet from the rows of
the root's subtree with the same root key, dated on or before the row (labelled with the column Descriptions, no
identifiers); the column's Description is the instruction; `audit.scan_pii` and, with seeds, `SeedIndex.overlaps` check
the prompt and the reply; `text_audit.jsonl` and `text_manifest.json` record the run. Same backends as the DataNex phase
(plus its own offline `Mock`).

**`llm.py`** — backends. `_ChatCompletions` holds the shared request and retry logic; the package's only network access.
- `OpenAICompatible` (`--backend openai --base-url ... --model ...`): any OpenAI-style `/chat/completions` server (OpenAI, a
  gateway, vLLM, Ollama, llama.cpp, LM Studio). Key from `--api-key-env` (default `LLM_API_KEY`), optional: without it no
  `Authorization` header is sent. `--no-json-mode` omits `response_format`. Same temperature, token limit and retries.
- `DeepSeek`: the backend of the versioned reports; its request is unchanged from 1.0.0. `POST api.deepseek.com/chat/completions` with
  `response_format=json_object`, temperature 0.7, `max_tokens` 3000, no reasoning; up to 7 attempts with a 2 to 60 s wait on
  429/5xx or network errors; 180 s timeout. The key is read from the environment variable or from `.env` when the backend is
  built. `deterministic = False`.
- `Mock`: no network and deterministic (`deterministic = True`); it re-parses the prompt and writes the diagnosis (and
  "Exitus" when it applies) in each section.

**`audit.py`** — heuristic audit, pure functions. The failure codes are rule names, at most with a count or a value from the
facts (`number_not_in_facts:2`, `afebrile_but_tmax_38.4`): they never quote text from the report.
- `audit_prompt()` (blocks sending): PII in the part of the prompt before the facts, `prompt:abbreviation_not_allowlisted` (an
  abbreviation after `ABBR_MARKER` that is not in `CLINICAL_ABBR`: second line of defence), any 6-gram shared with the seeds and
  the birth date in any format (`has_date`, with digit boundaries: "4/3/1950" does not match inside "14/3/1950").
- `audit_report(sections, facts, meta, seed_index)` (blocks saving): PII (email, URL, phone, DNI/NIE, long number, title +
  name — `person_title` also in capitals: "DR. GARCIA", "DRA. PÉREZ", "dr. García" —, signature, real centre — `real_centre` is
  case-sensitive: "CLÍNIC" and "HOSPITAL CLÍNIC" pass on purpose —, address and postcode — `C/` followed by a capitalised word,
  so "c/ 8 h" does not count; `CP`/`C.P.` + 5 digits —, birth date), ≥ 3 6-grams shared with seeds (`MIN_HITS_FAIL`), rare
  tokens, unsupported allergy (`al[eé]rg`), a number with a unit absent from the facts (`NUM_UNIT` ends in `(?!\w)`, so
  percentages are checked; readings such as "0,150" or "1.200" come from `_readings`), "afebril" with Tmax ≥ 38, sex
  contradiction and exitus mentioned or not according to the facts (only `IA_ALTA` carries `exitus`; the negations of
  `NEG_DEATH` admit up to four filler words: "no se produjo exitus"). Warnings (non-blocking): dates foreign to the facts, an
  ISO date in the text, fever with Tmax < 37.8 and primary diagnosis not mentioned.

**`__main__.py`** — exit codes: 0 if it finished (even with rejections), 2 if in the last pass some prompt was blocked before
sending or if argparse rejected the command line (e.g. an unknown `--types`), 1 if the `--seeds` folder does not exist (with a
message) or (with a traceback) on any other exception.

## 8. Client and Jupyter

**`tools/fakenex_query.py`** (served at `/tool`; standard library only, can be copied anywhere):
- `POST /v1/statement` with `X-Trino-User`, `X-Trino-Catalog` and `X-Trino-Schema`; follows the `nextUri` links; when
  `--max-rows` is exceeded it cancels the query with `DELETE` and warns that it truncates. Ctrl-C also cancels it (`DELETE` of
  the current `nextUri`) and exits with code 130.
- Timeouts: `POST_TIMEOUT` = 330 s for the `POST` (more than the proxy's 300 s and the growth's 150 s budget) and
  `PAGE_TIMEOUT` = 120 s per page.
- Retries: if Trino answers "initializing" on the `POST` or on any page before the first row, the whole query is resent, up to
  10 sends every 6 s.
- Errors: the SQL error goes to stderr with exit code 1. Connection failures, HTTP 403/407/451 and responses that are not Trino
  JSON (an HTML page from a proxy: "not a Trino answer", no traceback) add `NETWORK_HINT`, which asks the agent to request
  network access and **not to invent results**. A timeout while waiting for a response the server already accepted is reported
  without that hint ("did not answer within N s; the query may still be running there").
- Server notice: if the response carries `X-FakeNex-Notice`, it is printed on stderr as `NOTICE from FakeNex: ...`.
- Formats `table` (cells cut to `--width`, empty NULL, nested values in JSON), `csv` (nested in JSON) and `json` (repeated
  columns get suffixes `_2`, `_3`..., so no value is lost). SQL as an argument, with `-f FILE` or from stdin. Variables
  `FAKENEX_URL` (default `https://fakenex.sliplane.app`) and `FAKENEX_USER` (default `user-` + 8 random hex, new on every run;
  also `--user`).

**`jupyter/startup.py`** (installed as `00-datanex.py` in the IPython startup): takes `TRINO_HOST`, `TRINO_PORT` and
`TRINO_SCHEME` from the environment (`launch.py` sets them to the public port so that queries go through the SQL proxy) and
`FAKENEX_USER` (the one `launch.py` sets, or a random one per kernel if missing), defines `q(sql, user=None)` → DataFrame (one
connection per call) and pandas display options, and configures `%sql`/`%%sql` with the same user if jupysql is available.
The example notebook is `jupyter/notebooks/00_getting_started.ipynb`.

## 9. Tests and CI

| Test | What it covers |
|---|---|
| `test_generator.py` | generation, writing and validation; same seed ⇒ same files (across processes) |
| `test_dictionaries.py` | every laboratory code used exists in the DataNex dictionary and its description matches; the `dic_lab_loinc` table is the exported dictionary; `rows()` returns copies; normalised cells; first row of a repeated code |
| `test_sim_fixes.py` | generator fixes: patient model (given sex, chronic boosts, BMI and OBES, age bands, creatinine in CKD, mortality < 40, children's growth, blood group), events (AM blocks versus acute, spaced deliveries, COVID window, `--rate-scale 0`), catalogues (simulated SNOMED codes, bag ATC, vital-sign means), strict CLI and writer/schema |
| `test_clinical_fixes.py` | clinical fixes: invariants on a population (500 patients, seed 5) and forced scenarios with `process_acute` (deliveries, HAH, ICU, deaths, noradrenaline, overlapping drugs, fluid balance, procedures, acute problem) |
| `test_validate.py` | the validator with one injected defect per case (duplicated keys, impossible dates, int32, `(treatment_ref, enum)`, `rc.care_level_ref`, quirks with `--no-quirks`, NULL PES) and runs without surgeries or without patients |
| `test_reproducibility.py` | only with `FULL=1`: 2000 patients with seed 42 reproduce `data/expected_row_counts.json` and the versioned text still matches (`check_text_refs`) |
| `test_text.py`, `test_text_fixes.py` | text pipeline with the `mock` backend or fake in-process backends and a hand-written fixture: audit, allowlist, `template_hash`, sheets per type (`NOTA_CLIN`, `IA_VAL_INI`...), `--resume`, `--passes`, `--types`, `--seeds` |
| `test_sqlshim.py` | `UNNEST` rewrite (quoted names, reserved words, two `UNNEST`s in one FROM) and the proxy (repeated headers, session properties, invalid bodies and keep-alive with raw sockets, `Date`/`Server`, 502, `X-FakeNex-Generated-Cases` and `X-FakeNex-Notice`, paths with a trailing slash) |
| `test_predicates.py` | filter extraction with the real schema: negations and scopes, partial and "any" groups, instances, plausibility (ages, `DX_RULES`, contradictions), types when solving, outer joins |
| `test_cohort.py`, `test_grow.py`, `test_grow_fixes.py` | extraction, plausibility, probes and `Augmenter`, and patient generation without a real Trino (a small exported warehouse per test): birth and death, budgets, keys per batch, cascade, forced rows, files and cleanup, probes, internal client against a fake HTTP server, lock, limits, newborns, partial negations |
| `test_launch.py` | `.env` reading (`export`, comments), Jupyter decision, Caddyfile (`/v1/statement/`), kernel user |
| `test_jupyter_startup.py` | `jupyter/startup.py` with a fake `trino` module: the default user belongs to the kernel |
| `test_fakenex_query.py` | the client: formats, protocol against a fake server (timeouts, "initializing", Ctrl-C, HTML, truncation, notice), random user |
| `test_trino_check.py` | `trino_check` without a server: only an "Access Denied" counts as a refusal, refusal list, discrepancy report |
| `test_trino_export.py` | `check_text_refs` with small fixtures (never with the versioned text) and the export defaults |
| `test_image_config.py` | static checks (no Trino or Docker): valid JSON and `.properties`, emulated rules and resource-group selectors, exact `requirements.txt`, Dockerfile, `.dockerignore`, compose, CI and `build-metastore.sh` |

All tests pass with `FULL=1` (without `FULL` the reproducibility test is skipped). If the generator changes and the versioned
text is not regenerated, `test_reproducibility.py` fails with `FULL=1` (as expected). The regression tests of the November 2026
review name the finding they cover (`test_c4_...`, `test_g3_...`, `test_t5_...`).

Running: `python -m unittest discover -s tests` from the root (with `FULL=1` to include reproducibility). The form
`python -m unittest tests.test_x` can fail if a `tests` package is installed in `site-packages`, because the repository's
`tests/` folder has no `__init__.py`.

**CI** (`.github/workflows/ci.yml`, on every push and PR):
1. job `tests`: Python 3.11, `requirements.txt` (exact versions, those of the image), `unittest discover` with `FULL=1`;
2. job `image` (if the previous one passes): `docker build`, `docker run` without variables, wait for `"starting":false`
   (fails explicitly after 2 minutes), `python -m datanex_fake.trino_check` (counts and types of the 31 tables, a battery of
   Athena-dialect queries and of the context patterns, cohort growth with threshold 10, extra checks — the proxy removes the
   time limit from the header, `POST /v1/statement/` goes through the proxy, the resource group is the user's bucket — and the
   `REFUSED` list: `DROP`, `INSERT`, `DELETE`, `ALTER`, `CREATE TABLE`/`VIEW`, `CALL`, the two `SET SESSION`s, the session header
   and `system.runtime.queries`, each with "Access Denied"), download of `/tool`, `/context` and `/guide` with
   `curl -fsS ... || exit 1` and a check that they are not empty, and execution of the downloaded client. If anything fails, it
   prints the last 200 lines of `docker logs`.

CI **does not deploy**: deployments are manual.

## 10. How to change the code without breaking anything

**Determinism.** The image regenerates the data on every build and the versioned text must keep matching them. The output with
the same seed changes with:
- any change in the order or number of calls to `self.r` (a new random draw, removing a quirk, reordering a condition with
  `r.random()`...);
- reordering entries of `catalogs.py` or `modules.MODULES`, or adding and removing entries;
- iterating a `set` without sorting it (the order depends on `PYTHONHASHSEED`).

If a change alters the output, `data/expected_row_counts.json` (the counts of `--patients 2000 --seed 42`) and the text of
`data/text/` (`python -m datanex_fake.text ...`, with LLM cost) must be regenerated, or the build will fail in
`check_text_refs`, which also compares sex, nation and date of each report. Changing a code value that is not drawn (for
example a SNOMED identifier) changes only the tables that carry it: the PhysioNet release changed `health_issues` and
`pathology_diagnostic` and left the other 28 CSVs byte-identical, so the versioned text stayed valid.

**Adding a column or table to the simulator.** Update `sim_model.SIM_COLUMNS` together with the emitter and the context
document (column row with a `sim or <rule>` rule), or `spec_is_native` turns false and the default build stops using the
DataNex path. `tests/test_compose.py` fails until the three agree.

**Comments.** To check that a change only touches comments and docstrings, compare the AST without docstrings with that of
`HEAD` and regenerate a small set (e.g. 400 patients) to check that the 30 CSVs are byte-identical. In the `.properties` files
only full-line comments are valid: a `# ...` at the end of a line would become part of the value (`test_image_config.py`
checks it).

**LLM templates.** `template_hash()` is computed over the rendered prompt, so any change of a literal that reaches the prompt
(`SYSTEM`, `TYPE_DESCR`, `USER_TEMPLATE`, style sentences, length rules, `SECTIONS`) changes the published hash; bump
`PROMPT_VERSION` too. Do not touch the markers (`"Hechos (JSON):"`, `"- CLAVE: descripción"`, `ABBR_MARKER`): the audit and the
mock depend on them. Adding an entry to `style.CLINICAL_ABBR` changes which words from the seeds can reach the LLM: clinical
abbreviations only.

**Schema.** If the context document changes, just run again: the schema is parsed on every run. A new type (for example
`boolean`) makes `schema.base_type` fail on purpose: it needs a family in `FAMILIES`, formatting in `writer.fmt`, a check in
`validate.py` and a mapping in `trino_export.py`.

**Constants that go in pairs.** `grow.UNIT_SECONDS` ↔ `predicates.SPAN_UNITS`; `grow.INT_KEYS`/`STR_KEYS` ↔
`predicates.PATIENT_KEYS`; `cohort.MIN_RESULTS` ↔ `trino_check.GROWTH_MIN`; `launch.SHIM_PORT` ↔ `sqlshim.SHIM_PORT`; port 8081
of `config.properties` ↔ `launch.TRINO_PORT` and `build-metastore.sh`; `MAX_GROWTHS_TOTAL` ≤ `MAX_BATCHES` (an `assert` checks it
when `grow.py` is imported).

**Public documentation.** `docs/CONNECT.md` is published verbatim at `/guide` and `runtime/context_header.txt` goes in front
of the context at `/context`, both **without authentication**: whatever is written there is public. Never put passwords, keys
or deploy hooks in them.

## 11. Code glossary

| Field | Values |
|---|---|
| `episodes.episode_type_ref` | `AM` outpatient · `EM` emergency · `HOSP` admission · `HOSP_IQ` surgical admission · `HOSP_RN` newborn · `HAH` hospital at home. Only EM, HAH and HOSP\* have `care_levels` and `movements` |
| `care_levels.care_level_type_ref` | `WARD` ward · `ICU` · `EM` emergency · `HAH` · `SHORT` short stay (< 24 h) · (the context also lists `SPEC` and `PEND. CLAS`) |
| `diagnostics.class` | `P` primary (one per admission) · `S`/`H` secondary · `E` emergency · `A` outpatient |
| `procedures.place_ref` | `1` operating theatre (only if there was an operation) · `2` diagnostic and therapeutic unit · `3` minor surgery · `4` interventional radiology or nuclear medicine · `5` non-intervention room · `6` obstetric unit (at the time of birth) |
| `adm_disch.mot_type` | `ST` start motive · `END` end motive |
| `adm_disch.mot_ref` | start: `10` self-referred ED access (every EM episode) · `11` admission from the ED · `12` elective admission · `13` "Nacimiento" (the delivery admission and the newborn's `HOSP_RN` episode); end: `21` discharge home · `22` transfer to another centre · `23` exitus · `24` voluntary discharge · `25` hospital admission (EM followed by admission, also HAH). `14` and `26` are not used |
| `tags.tag_ref` | `1` UGO · `3` COVID · `4` QX · `5` PAL · `6` CRON (`2` is not used) |
| `demographics.sex` | 1 male · 2 female · 3 other · −1 not recorded (a given sex, e.g. from a growth filter, is respected as is) |
| `prescriptions.enum` | in an infusion, `0` the bag (ATC of the diluent) and `1` the ampoule; the key is `(treatment_ref, enum)` |
| `administrations.given` | `X` = **not** administered |
| `rc.meas_type_ref` | 0 manual (with `ou_loc_ref`, also in ICU) · 1/2 automatic (monitor) |
| `health_issues.snomed_ref`, `pathology_diagnostic.diag_code` | simulated SNOMED CT identifiers (`terminology.sctid`, namespace 9999999); not SNOMED CT concepts |
| `health_issues.end_motive` | `03` in the acute problem of a stay (closed 20–60 days after discharge or on the day of death; NULL if the closure falls after the period) |
| `surgery.mov_ref` | 1-based index of the operating-room movement within the episode; 0 in surgeries with NULL dates (quirk) |
| `patient_ref`, `episode_ref` | original database < 9,000,000; patients added by the growth ≥ 1,000,000,000 (`ID_BASE` + batch × 1,000,000) |
| added `care_level_ref`, `treatment_ref`, `surgery_ref` | ≥ 100,000,001 (`KEY_BASE` + batch × 1,000,000 + rank); added text keys with the suffix `~g<batch>`; added report ids ≥ 10¹⁰ |
| `POST` response headers | `X-FakeNex-Generated-Cases`: patients generated by that query · `X-FakeNex-Notice`: reason when growth was needed but a limit prevented it |
