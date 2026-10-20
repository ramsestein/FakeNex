"""Exports every table (tabular CSV + clinical_reports_gestor JSONL) to Parquet and writes the Trino/Athena-style DDL.

Types come straight from the context file, so the warehouse has exactly the documented columns and types
(including the nested row/array columns of clinical_reports_gestor).
"""
import argparse
import json
import re
import shutil
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from .schema import parse_schema

SCHEMA_NAME = "datascope_gestor_prod"
CATALOG = "awsdatacatalog"
WAREHOUSE = "file:///data/warehouse/" + SCHEMA_NAME


def split_top(s):
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def arrow_type(t):
    t = t.strip().lower()
    if t.startswith("array(") and t.endswith(")"):
        return pa.list_(arrow_type(t[6:-1]))
    if t.startswith("row(") and t.endswith(")"):
        fields = []
        for part in split_top(t[4:-1]):
            name, typ = part.split(" ", 1)
            fields.append(pa.field(name, arrow_type(typ)))
        return pa.struct(fields)
    if t.startswith("timestamp"):
        return pa.timestamp("ms")
    return {"integer": pa.int32(), "bigint": pa.int64(), "double": pa.float64(), "real": pa.float32(), "varchar": pa.string(),
            "date": pa.date32()}[t]


def ddl_for(table, cols):
    body = ",\n".join('  "%s" %s' % (c[0], c[1]) for c in cols)
    return ('CREATE TABLE IF NOT EXISTS %s.%s.%s (\n%s\n)\nWITH (format = \'PARQUET\', external_location = \'%s/%s\');\n'
            % (CATALOG, SCHEMA_NAME, table, body, WAREHOUSE, table))


def csv_to_parquet(csv_path, cols, dest):
    types = {c[0]: arrow_type(c[1]) for c in cols}
    conv = pacsv.ConvertOptions(column_types=types, null_values=[""], strings_can_be_null=True, quoted_strings_can_be_null=True)
    tbl = pacsv.read_csv(csv_path, convert_options=conv, read_options=pacsv.ReadOptions(encoding="utf8"),
                         parse_options=pacsv.ParseOptions(newlines_in_values=True))
    pq.write_table(tbl.select([c[0] for c in cols]), dest, compression="snappy", row_group_size=500_000)
    return tbl.num_rows


def reports_to_parquet(jsonl_path, cols, dest):
    schema = pa.schema([pa.field(c[0], arrow_type(c[1])) for c in cols])
    rows = [json.loads(ln) for ln in Path(jsonl_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    for r in rows:  # the context documents demographic_data.birth_date as dd.MM.yyyy
        y, m, d = r["demographic_data"]["birth_date"].split("-")
        r["demographic_data"]["birth_date"] = "%s.%s.%s" % (d, m, y)
    tbl = pa.Table.from_pylist(rows, schema=schema)
    pq.write_table(tbl, dest, compression="snappy")
    return tbl.num_rows


def check_text_refs(data_dir, jsonl_path):
    """Fails loudly if the versioned text reports do not belong to the tabular data generated with this code/seed."""
    import csv
    demo = {r["patient_ref"]: r["birth_date"] for r in csv.DictReader(open(Path(data_dir) / "demographics.csv", encoding="utf-8"))}
    eps = {r["episode_ref"]: r["patient_ref"] for r in csv.DictReader(open(Path(data_dir) / "episodes.csv", encoding="utf-8"))}
    bad = 0
    for ln in Path(jsonl_path).read_text(encoding="utf-8").splitlines():
        r = json.loads(ln)
        p, e = str(r["patient_ref"]), str(r["episode_ref"])
        ok = p in demo and eps.get(e) == p and demo[p] == r["demographic_data"]["birth_date"]
        bad += not ok
    if bad:
        raise SystemExit("ERROR: %d text reports do not match the generated tabular data (different seed/code version?). "
                         "Regenerate data/text or restore the matching generator." % bad)


def export(context, data_dir, text_dir, out_dir):
    schema = parse_schema(context)
    check_text_refs(data_dir, Path(text_dir) / "clinical_reports_gestor.jsonl")
    out = Path(out_dir)
    wh = out / "warehouse" / SCHEMA_NAME
    if wh.exists():
        shutil.rmtree(wh)
    ddl = ["CREATE SCHEMA IF NOT EXISTS %s.%s WITH (location = '%s');\n" % (CATALOG, SCHEMA_NAME, WAREHOUSE)]
    counts = {}
    for table, cols in schema.items():
        d = wh / table
        d.mkdir(parents=True)
        dest = d / (table + ".parquet")
        if table == "clinical_reports_gestor":
            counts[table] = reports_to_parquet(Path(text_dir) / "clinical_reports_gestor.jsonl", cols, dest)
        else:
            counts[table] = csv_to_parquet(Path(data_dir) / (table + ".csv"), cols, dest)
        ddl.append(ddl_for(table, cols))
    (out / "ddl.sql").write_text("\n".join(ddl), encoding="utf-8", newline="\n")
    (out / "row_counts.json").write_text(json.dumps(counts, indent=2), encoding="utf-8")
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datanex_fake.trino_export")
    ap.add_argument("--context", default="context_2026-09-09.txt")
    ap.add_argument("--data", default="out")
    ap.add_argument("--text", default="out_text_full")
    ap.add_argument("--out", default="trino/data")
    a = ap.parse_args(argv)
    counts = export(a.context, a.data, a.text, a.out)
    for t, n in counts.items():
        print("  %-28s %9d" % (t, n))
    print("parquet + ddl.sql written to", Path(a.out).resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
