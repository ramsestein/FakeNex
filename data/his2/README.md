# data/his2 — dataset of the HIS 2.0 mockup (v2)

Output of `python -m datanex_fake.his2 --out data/his2` (seed 7, pool 600, demo instant 2026-11-17 10:30) followed by
`python -m datanex_fake.his2.text --data data/his2` (deepseek-flash). 100 synthetic patients; the tabular part is
reproducible with the same seed and the code of this branch (checked byte by byte), the text is not (LLM), which is why it
is versioned here, like `data/text/`. v2 adds serologies (VDRL with real codes, IGRA in lab_microbiologia), cyclophosphamide
and rituximab, adverse-reaction forms, and TACAR reports of the EPID cohort written from structured findings (pattern
from the diagnosis, extent from the FVC, comparison with the previous study). 3,102 reports.

Consumed by the mockup repository (`mockup_his2_clinic`): copy this folder to its `data/his2/` and run the importer.
`reports_audit.jsonl` keeps the provenance of every report (prompt hash, model, audit result, tokens).
