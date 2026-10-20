"""Schema-driven CSV writer: column order, names and formats come from the context file."""
import csv
import datetime as dt
import json
from pathlib import Path

from .schema import base_type

TS_FMT = "%Y-%m-%d %H:%M:%S"


def fmt(value, btype):
    if value is None:
        return ""
    if btype == "timestamp":
        if isinstance(value, dt.datetime):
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
    return str(value)


def write_all(sim, schema, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    for table, cols in schema.items():
        names = [c[0] for c in cols]
        types = [base_type(c[1]) for c in cols]
        rows = sim.t.get(table, [])
        for row in rows[:1] or []:
            unknown = {k.rstrip("_") if k.endswith("_") else k for k in row} - set(names)
            if unknown:
                raise ValueError("%s: columns not in schema: %s" % (table, sorted(unknown)))
        with open(out / (table + ".csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(names)
            for row in rows:
                row = {(k[:-1] if k.endswith("_") else k): v for k, v in row.items()}
                w.writerow([fmt(row.get(n), t) for n, t in zip(names, types)])
        counts[table] = len(rows)
    manifest = {"generator": "datanex_fake (python, synthea-inspired)", "seed": sim.cfg.seed, "n_patients_initial": sim.cfg.n_patients,
                "period": [sim.cfg.start.isoformat(), sim.cfg.end.isoformat()], "rate_scale": sim.cfg.rate_scale,
                "mojibake": sim.cfg.mojibake, "quirks": sim.cfg.quirks, "rows": counts,
                "module_counts": dict(sim.mod_count)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return counts
