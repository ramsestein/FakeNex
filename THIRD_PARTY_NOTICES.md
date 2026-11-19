# Third-party terminologies and software

FakeNex is distributed under the MIT License (see `LICENSE`). It contains **no patient data** and **does not redistribute** any
clinical terminology release or any dictionary exported from the production warehouse. This file lists the external standards
whose codes appear in the generated data, how FakeNex uses them, and where the official releases can be obtained.

## Clinical terminologies

| Terminology | Where it appears in FakeNex | What FakeNex ships | Official source and licence |
|---|---|---|---|
| **SNOMED CT** | `health_issues.snomed_ref`, `pathology_diagnostic.diag_code` | **Nothing from SNOMED CT.** The codes are simulated, SCTID-shaped identifiers in a fictitious namespace (`datanex_fake/terminology.py`); they are not SNOMED CT concepts. The descriptions are FakeNex's own labels. | SNOMED International, <https://www.snomed.org>. Use of SNOMED CT requires an Affiliate Licence (free in member countries through the National Release Centre). |
| **LOINC** | `dic_lab_loinc.loinc_code`, `labs.loinc_code` | The LOINC codes of the 29 laboratory parameters the simulator models (`datanex_fake/vocab/dic_lab_loinc/`). | Regenstrief Institute, <https://loinc.org>. See the notice below. |
| **ICD-10 / ICD-10-CM / CIE-10-ES, ICD-10-PCS, ICD-9-CM** | `diagnostics.code`, `procedures.code`, discharge coding | A small illustrative set of codes written in the simulator's catalogues (`datanex_fake/catalogs.py`, `modules.py`), not a classification release. Not validated against the official tables. | WHO (ICD-10), <https://icd.who.int>; CMS/NCHS (ICD-10-CM/PCS), <https://www.cms.gov/medicare/coding-billing/icd-10-codes>; Spanish Ministry of Health (CIE-10-ES), <https://www.eciemaps.sanidad.gob.es>. |
| **ATC** | `prescriptions.atc_ref`, `administrations.atc_ref` | The ATC codes of the ~35 drugs the simulator prescribes (`datanex_fake/catalogs.py`), including two national extension codes used by the warehouse (B05BA91, B05BB91). Not the ATC index. | WHO Collaborating Centre for Drug Statistics Methodology, <https://atcddd.fhi.no>. |
| **APR-DRG** and local codes (`ou_*`, `MIC*`, `Q*`, `prov_ref`, `LAB*`) | several tables | Plausible illustrative values in the simulator's catalogues. | The local codes are not a published standard. |

Users who have legitimate access to the full dictionary exports of the production warehouse can point the generator to them
with the `DATANEX_DICC` environment variable (see `datanex_fake/dictionaries.py`); those exports are not part of this
distribution and must not be redistributed with it.

### LOINC notice

This material contains content from LOINC® (<https://loinc.org>). LOINC is copyright © Regenstrief Institute, Inc. and the
Logical Observation Identifiers Names and Codes (LOINC) Committee and is available at no cost under the license at
<https://loinc.org/license>. LOINC® is a registered United States trademark of Regenstrief Institute, Inc.

## Software used at build or run time (not vendored)

These packages are downloaded when the image is built or the requirements are installed; their code is not part of this
repository.

| Component | Licence |
|---|---|
| Trino 483 (`trinodb/trino` image, used as the source of the server and Hive connector jars) | Apache License 2.0 |
| Eclipse Temurin / OpenJDK runtime (inside the Trino image, trimmed with `jlink`) | GPL v2 with the Classpath Exception |
| Caddy 2 | Apache License 2.0 |
| Python 3.11 | PSF License |
| numpy, pandas | BSD 3-Clause |
| pyarrow | Apache License 2.0 |
| sqlglot | MIT |
| JupyterLab, jupysql, trino (Python client), SQLAlchemy, matplotlib (optional Jupyter only) | BSD 3-Clause / Apache 2.0 / MIT / PSF-based (matplotlib) |

## Large language model used for the synthetic text

The versioned clinical reports in `data/text/` were written by the DeepSeek API (`deepseek-flash`) from synthetic facts only
(see README, "Text reports"). No model weights are distributed.
