"""Synthetic DataNex data generator (tabular phase).

FakeNex is a 100 % synthetic replica of DataNex (Hospital Clínic data warehouse, schema ``datascope_gestor_prod``). This
package builds the tabular part:

* ``schema``       parses table/column definitions from ``context_2026-09-09.txt`` (the schema source of truth).
* ``dictionaries`` reads the bundled vocabulary under ``vocab/`` (laboratory parameters for ``dic_lab_loinc``, rc observations).
* ``catalogs``     clinical catalogues (units, specialties, chronic conditions, labs, vitals, drugs, microbiology...).
* ``modules``      Synthea-style disease modules (incidence, length of stay, coding, drugs, labs per acute condition).
* ``sim``          ``Config``, ``Patient`` and ``SimBase``: patients, event sampling, the event loop, outpatient visits.
* ``inpatient``    admission pathway (ED -> ward / ICU / HAH / surgery / delivery / newborn) and coding.
* ``clinical``     row emitters for the clinical-event tables.
* ``generator``    ``Sim`` (the three classes combined) and ``generate(cfg)``.
* ``writer``       CSV per table + ``manifest.json``; ``validate`` checks them; ``cli`` / ``__main__`` the command line.
* ``trino_export`` / ``trino_check`` Parquet + Hive metastore for the Trino image and its smoke checks;
  ``text/`` the LLM-written clinical reports (phase 2).

Data flow: ``generate(Config(...))`` fills ``sim.t`` in memory -> ``writer.write_all`` -> ``validate.validate_dir`` ->
``trino_export``. ``runtime/grow.py`` reuses ``generator.Sim`` to add patients to a running warehouse.
Importing ``datanex_fake`` itself imports nothing else.
"""
