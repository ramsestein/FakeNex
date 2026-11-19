"""The DataNex code -> description dictionaries (``dicc/``).

Each CSV under ``dicc/`` is a code -> description lookup exported from DataNex, the clinical data warehouse of Hospital
Clínic de Barcelona, and published with its permission. The synthetic warehouse speaks the same vocabulary as production:
the ``dic_lab_loinc`` table holds the rows of the exported laboratory dictionary (same rows, same order, cells normalised as
described below) and every laboratory result is generated from it, so codes, descriptions and LOINC codes cannot drift
from the real ones.

Dictionaries that are third-party terminologies under licence are NOT distributed (SNOMED CT descriptions, the ATC index,
the SNOMED and ACR catalogues of ``diagnostics_code``) and neither is any list of record identifiers; see
THIRD_PARTY_NOTICES.md. A user with access to the complete export can point the generator to it with the ``DATANEX_DICC``
environment variable (same layout).

Layout: ``dicc/<section>/<section>_<entity>.csv``; the lookup key is the file stem, so
``dicc/prescriptions/prescriptions_drug.csv`` is ``"prescriptions_drug"``.

The cells are normalised, not copied byte for byte: every cell goes through ``_clean``, which collapses each run of
whitespace (spaces, tabs, line breaks, non-breaking spaces) to one space, strips the ends and drops a trailing backslash
(export noise). In ``dic_lab_loinc_descr.csv`` this changes 57 cells; for example a LOINC cell holding two codes
separated by a line break ("13926-1\\n56540-8") becomes "13926-1 56540-8", and "GLU  1" becomes "GLU 1". Every consumer
(catalogs, the ``dic_lab_loinc`` table, runtime/grow.py, the tests) sees the same normalised text.

Consumers: ``catalogs`` (``lab`` at import, for every modelled laboratory code), ``sim.SimBase.finish`` (the
``dic_lab_loinc`` table), ``runtime/grow.py`` (``rows`` of ``dic_lab_loinc_descr`` and ``rc_sap`` as the measure
vocabulary) and the tests. Nothing here depends on randomness; results are cached for the life of the process.
"""
import csv
import io
import os
import re
from functools import lru_cache
from pathlib import Path

ENV_VAR = "DATANEX_DICC"  # environment variable that points to another copy of the dictionaries
_WS = re.compile(r"\s+")  # Unicode whitespace, so it also matches tabs, line breaks and U+00A0 (no-break space)


def dicc_dir():
    """Directory holding the dictionaries (overridable with ``DATANEX_DICC``).

    Order: the environment variable (taken as is, not checked for existence), else ``<repo>/dicc`` next to the package.
    Raises RuntimeError when neither applies. Evaluated on each call, but ``_index`` and ``_read`` cache what they find,
    so changing the variable after the first lookup has no effect in the same process.
    """
    env = os.environ.get(ENV_VAR)
    if env:
        return Path(env)
    local = Path(__file__).resolve().parent.parent / "dicc"
    if local.is_dir():
        return local
    raise RuntimeError("DataNex dictionaries not found (expected %s, or set %s)" % (local, ENV_VAR))


def _clean(value):
    """Normalise one CSV cell: whitespace runs -> one space, ends stripped, trailing backslash removed."""
    # The export closes long descriptions with "\\" + line break inside the quoted cell; the
    # backslash is dump noise, not part of the description.
    text = _WS.sub(" ", value).strip()
    if text.endswith("\\"):
        text = text[:-1].rstrip()
    return text


@lru_cache(maxsize=None)
def _read(key):
    """Parse the CSV of dictionary ``key`` into a tuple of row dicts (header cell -> cleaned value), cached.

    Requires ``_index`` to have run (``rows`` does it). The file is read as UTF-8 (a byte-order mark would stay in the
    first header name; none of the shipped files has one). Blank rows are skipped. A row is zipped with the header, so a
    row with fewer cells silently lacks the trailing keys and extra cells are dropped (all shipped files have one width
    per file). Internal: the cached dicts are only handed out as copies (``rows``).
    """
    path = Path(dicc_dir()) / _KEY_PATH[key]
    text = path.read_text(encoding="utf-8")
    reader = csv.reader(io.StringIO(text, newline=""))  # newline="" keeps line breaks inside quoted cells intact
    header = [_clean(c) for c in next(reader)]
    rows = []
    for raw in reader:
        if not raw or all(not c.strip() for c in raw):
            continue
        rows.append(dict(zip(header, (_clean(c) for c in raw))))
    return tuple(rows)


# lookup key (file stem) -> path relative to dicc_dir() with forward slashes; filled once by _index
_KEY_PATH = {}


def _index():
    """Fill ``_KEY_PATH`` from ``dicc/*/*.csv`` on first use (sorted, so a repeated stem would keep the last path)."""
    if not _KEY_PATH:
        root = Path(dicc_dir())
        for path in sorted(root.glob("*/*.csv")):
            _KEY_PATH[path.stem] = path.relative_to(root).as_posix()
    return _KEY_PATH


def keys():
    """Lookup keys available (file stems), for diagnostics and tests."""
    return sorted(_index())


def rows(key):
    """All rows of a dictionary as a new list of new dicts (header -> whitespace-normalised cell), in file order.

    The file is parsed once per process (``_read``); each call returns fresh copies, so a caller may modify what it gets
    without affecting other callers. Raises KeyError naming the known keys when ``key`` is not a file stem under ``dicc_dir()``.
    """
    _index()
    if key not in _KEY_PATH:
        raise KeyError("unknown DataNex dictionary %r (known: %s)" % (key, ", ".join(keys())))
    return [dict(row) for row in _read(key)]


@lru_cache(maxsize=None)
def _lab_index():
    """lab_sap_ref -> row of dic_lab_loinc_descr. A reference listed twice (two LOINC codes) keeps its FIRST row.

    Same rule as tests/test_dictionaries.py, which indexes the file with ``setdefault``. Built once per process.
    """
    index = {}
    for row in rows("dic_lab_loinc_descr"):
        index.setdefault(row["lab_sap_ref"], row)
    return index


def lab(ref):
    """``(lab_descr, canonical units, loinc_code)`` of a laboratory parameter from dic_lab_loinc.

    Raises KeyError when ``ref`` is not in the dictionary, which makes importing catalogs fail for an invented code.
    """
    row = _lab_index().get(ref)
    if row is None:
        raise KeyError("generation is using lab code %r, which is not in dic_lab_loinc" % (ref,))
    return row["lab_descr"], row["units"], row["loinc_code"]
