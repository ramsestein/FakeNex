"""HIS 2.0 mockup extension of FakeNex: 100 patients, LES and EPID cohorts and a census cut at a demo instant.

``python -m datanex_fake.his2 --out out_his2`` writes the 30 DataNex tables (same format as ``python -m datanex_fake``)
plus ``his2_manifest.json`` (role, programme, scenario and census unit of every patient).  The documentation of every
episode is written afterwards by ``python -m datanex_fake.his2.text`` (LLM).  See build.py for how the data are made.
"""
