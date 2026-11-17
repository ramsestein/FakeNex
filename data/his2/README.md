# data/his2 — dataset of the HIS 2.0 mockup (v1)

Output of `python -m datanex_fake.his2 --out data/his2` (seed 7, pool 600, demo instant 2026-11-17 10:30) followed by
`python -m datanex_fake.his2.text --data data/his2` (deepseek-flash). 100 synthetic patients; the tabular part is
reproducible with the same seed, the text is not (LLM), which is why it is versioned here, like `data/text/`.

Consumed by the mockup repository (`mockup_his2_clinic`): copy this folder to its `data/his2/` and run the importer.
`reports_audit.jsonl` keeps the provenance of every report (prompt hash, model, audit result, tokens).
