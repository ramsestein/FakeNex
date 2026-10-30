"""The real DataNex dictionaries (``dicc/``).

Each CSV under ``dicc/`` is a code -> description lookup exported from DataNex. The synthetic
warehouse has to speak the same vocabulary as production: ``dic_lab_loinc`` ships the exported
dictionary verbatim and every laboratory result is generated from it, so codes, descriptions and
LOINC codes cannot drift from the real ones.

Layout: ``dicc/<section>/<section>_<entity>.csv``; the lookup key is the file stem, so
``dicc/prescriptions/prescriptions_drug.csv`` is ``"prescriptions_drug"``.
"""
import csv
import io
import os
import re
from functools import lru_cache
from pathlib import Path

ENV_VAR = "DATANEX_DICC"
_WS = re.compile(r"\s+")


def dicc_dir():
    """Directory holding the exported dictionaries (overridable with ``DATANEX_DICC``)."""
    env = os.environ.get(ENV_VAR)
    if env:
        return Path(env)
    local = Path(__file__).resolve().parent.parent / "dicc"
    if local.is_dir():
        return local
    raise RuntimeError("DataNex dictionaries not found (expected %s, or set %s)" % (local, ENV_VAR))


def _clean(value):
    # The export closes long descriptions with "\\" + line break inside the quoted cell; the
    # backslash is dump noise, not part of the description.
    text = _WS.sub(" ", value).strip()
    if text.endswith("\\"):
        text = text[:-1].rstrip()
    return text


@lru_cache(maxsize=None)
def _read(key):
    path = Path(dicc_dir()) / _KEY_PATH[key]
    text = path.read_text(encoding="utf-8")
    reader = csv.reader(io.StringIO(text, newline=""))
    header = [_clean(c) for c in next(reader)]
    rows = []
    for raw in reader:
        if not raw or all(not c.strip() for c in raw):
            continue
        rows.append(dict(zip(header, (_clean(c) for c in raw))))
    return tuple(rows)


_KEY_PATH = {}


def _index():
    if not _KEY_PATH:
        root = Path(dicc_dir())
        for path in sorted(root.glob("*/*.csv")):
            _KEY_PATH[path.stem] = path.relative_to(root).as_posix()
    return _KEY_PATH


def keys():
    """Lookup keys available (file stems), for diagnostics and tests."""
    return sorted(_index())


def rows(key):
    """All rows of a dictionary as an ordered list of dicts (cells whitespace-normalised)."""
    _index()
    if key not in _KEY_PATH:
        raise KeyError("unknown DataNex dictionary %r (known: %s)" % (key, ", ".join(keys())))
    return _read(key)


@lru_cache(maxsize=None)
def _lab_index():
    return {row["lab_sap_ref"]: row for row in rows("dic_lab_loinc_descr")}


def lab(ref):
    """``(lab_descr, canonical units, loinc_code)`` of a laboratory parameter from dic_lab_loinc."""
    row = _lab_index().get(ref)
    if row is None:
        raise KeyError("generation is using lab code %r, which is not in dic_lab_loinc" % (ref,))
    return row["lab_descr"], row["units"], row["loinc_code"]
