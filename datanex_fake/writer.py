"""Schema-driven CSV writer: column order, names and formats come from the context file.

Pipeline position: after ``generator.generate`` (the in-memory rows in ``sim.t``) and before ``validate.validate_dir``
and ``trino_export`` (which turns these CSVs into Parquet + the Hive metastore). Output contract (README "Usage"): one
``<table>.csv`` per tabular table, UTF-8, header = schema column names in schema order, NULL = empty cell, timestamps
``YYYY-MM-DD HH:MM:SS`` (sub-second parts dropped), dates ``YYYY-MM-DD``; plus ``manifest.json``.
The csv module's default dialect is used: comma separator, minimal quoting (cells with commas, quotes or line breaks are
quoted, e.g. the provisions.prov_descr quirk ending in "\\n") and "\\r\\n" row terminators on every platform.
An empty string and None both become an empty cell, so they cannot be told apart in the CSV.
"""
import csv
import datetime as dt
import json
from pathlib import Path

from .schema import base_type

TS_FMT = "%Y-%m-%d %H:%M:%S"  # timestamp(3) columns are written to the second; microseconds are truncated, not rounded


def fmt(value, btype):
    """Format one Python value for a column of type family ``btype`` (``schema.base_type``); returns a str.

    None -> "" (NULL). timestamp: datetime -> TS_FMT, date -> midnight, other -> str(). date: datetime -> its date, date ->
    ISO, other -> str(). int: ``str(int(value))`` (a float would be truncated toward zero; the generator passes ints, and
    bools would become "1"/"0"). float: ``format(float(value), ".10g")``, i.e. up to 10 significant digits, no trailing
    ".0", exponent notation for very large/small magnitudes (which validate.RX accepts). varchar, row, array ->
    ``str(value)``. Any other ``btype`` raises ValueError (``schema.base_type`` already rejects unknown context types).
    """
    if value is None:
        return ""
    if btype == "timestamp":
        if isinstance(value, dt.datetime):  # checked before dt.date because datetime is a subclass of date
            return value.strftime(TS_FMT)
        if isinstance(value, dt.date):
            return value.strftime("%Y-%m-%d 00:00:00")
        return str(value)
    if btype == "date":
        if isinstance(value, dt.datetime):
            return value.date().isoformat()
        return value.isoformat() if isinstance(value, dt.date) else str(value)
    if btype == "int":
        return str(int(value))
    if btype == "float":
        return format(float(value), ".10g")
    if btype in ("varchar", "row", "array"):
        return str(value)
    raise ValueError("no CSV format for type family %r" % (btype,))


def _plan(table, keys, names):
    """Positions in a row of one key tuple for every schema column, or raise ValueError for a key outside the schema.

    keys: the row's keys in insertion order (Python-keyword columns carry one trailing "_", e.g. "class_" -> "class").
    Returns a list aligned with ``names``: the index of the column's value in ``tuple(row.values())``, or None when the
    row lacks the column (written as NULL). Two keys naming the same column ("class" and "class_") are rejected too.
    """
    pos = {}
    for i, k in enumerate(keys):
        col = k[:-1] if k.endswith("_") else k
        if col in pos:
            raise ValueError("%s: column %r given twice in one row (%r)" % (table, col, keys))
        pos[col] = i
    unknown = set(pos) - set(names)
    if unknown:
        raise ValueError("%s: columns not in schema: %s" % (table, sorted(unknown)))
    return [pos.get(n) for n in names]


def write_all(sim, schema, out_dir):
    """Write every table of ``schema`` (``schema.tabular_schema``) from ``sim.t`` to ``out_dir``; return the row counts.

    sim: a finished simulator (needs ``.t``, ``.cfg``, ``.mod_count``). out_dir: created if missing; existing files of the
    same names are overwritten, other files are left in place. A schema table with no rows still gets a header-only
    CSV. Rows are written in emission order with the schema's column order; a column missing from a row is NULL.
    Checks, all raising ValueError before anything is written: every row's keys must be schema columns of its table (the
    check runs once per distinct key tuple, so it costs one tuple per row); ``sim.t`` must not hold rows for a table the
    schema does not list; and every column type must be a known family (``schema.base_type``).
    Returns {table: row count} in schema order (also stored in the manifest).
    """
    extra = sorted(t for t, rows in sim.t.items() if rows and t not in schema)
    if extra:
        raise ValueError("rows for tables that are not in the schema: %s" % extra)
    plans = {}  # table -> (names, types, {key tuple: positions})
    for table, cols in schema.items():
        names = [c[0] for c in cols]
        types = [base_type(c[1]) for c in cols]
        seen = {}
        for row in sim.t.get(table, []):
            keys = tuple(row)
            if keys not in seen:
                seen[keys] = _plan(table, keys, names)
        plans[table] = (names, types, seen)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    for table, (names, types, seen) in plans.items():
        rows = sim.t.get(table, [])
        with open(out / (table + ".csv"), "w", newline="", encoding="utf-8") as fh:  # newline="": csv controls line ends
            w = csv.writer(fh)
            w.writerow(names)
            for row in rows:
                vals = tuple(row.values())
                w.writerow([fmt(None if i is None else vals[i], t) for i, t in zip(seen[tuple(row)], types)])
        counts[table] = len(rows)
    # manifest.json: run parameters plus rows per table and module_counts (times each module's admission pathway was
    # entered, sim.mod_count, in first-occurrence order). No timestamp or host data, so it is reproducible too.
    manifest = {"generator": "datanex_fake (python, synthea-inspired)", "seed": sim.cfg.seed, "n_patients_initial": sim.cfg.n_patients,
                "period": [sim.cfg.start.isoformat(), sim.cfg.end.isoformat()], "rate_scale": sim.cfg.rate_scale,
                "mojibake": sim.cfg.mojibake, "quirks": sim.cfg.quirks, "rows": counts,
                "module_counts": dict(sim.mod_count)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return counts
