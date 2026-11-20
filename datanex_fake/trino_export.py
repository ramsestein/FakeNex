"""Exports every table (tabular CSV + clinical_reports_gestor JSONL) to Parquet and writes the Trino/Athena-style DDL.

Types come straight from the context file, so the warehouse has exactly the documented columns and types
(including the nested row/array columns of clinical_reports_gestor).

Pipeline position: datanex_fake (simulator) -> writer.py (CSV, validated by validate.py) -> THIS MODULE -> trino/build-metastore.sh
(runs ddl.sql on a temporary Trino) -> runtime image. The Dockerfile runs it as
    python -m datanex_fake.trino_export --context context_2026-09-09.txt --data /gen/csv --text data/text --out /gen/trino

Inputs: the context file (schema: 31 tables = 30 tabular + clinical_reports_gestor), one CSV per tabular table as written by
writer.py (UTF-8, header = schema column names, NULL = empty field, timestamps "YYYY-MM-DD HH:MM:SS", dates "YYYY-MM-DD"), and
data/text/clinical_reports_gestor.jsonl (versioned, generated once with an LLM by datanex_fake.text).
Outputs under --out: warehouse/datascope_gestor_prod/<table>/<table>.parquet (snappy), ddl.sql (CREATE SCHEMA + one
CREATE TABLE ... WITH (format = 'PARQUET', external_location = 'file:///data/warehouse/...') per table) and row_counts.json.

Type mapping (context type -> Arrow/Parquet -> what Trino's Hive connector shows):
    integer -> int32 -> integer          bigint -> int64 -> bigint         double -> float64 -> double     real -> float32 -> real
    varchar -> string -> varchar         date -> date32 -> date
    timestamp(3) -> timestamp[ms] without time zone (Parquet isAdjustedToUTC=false) -> timestamp(3)
    row(...) -> struct, array(...) -> list (nested, matched by field name)
Every "timestamp..." spelling maps to millisecond timestamps without a time zone (the context only uses timestamp(3)); any other
type spelling (for example varchar(n) or decimal) raises KeyError in arrow_type.
NULL handling: an empty CSV field, quoted or not, becomes NULL in every column type, so the warehouse cannot hold an empty string.
Invariants: the Parquet columns are written in schema order; the DDL uses the context types verbatim, so information_schema shows
exactly the documented types (datanex_fake/trino_check.py compares them); the external locations must match where the Dockerfile
copies the files (/data/warehouse) and where runtime/grow.py appends grow_NNNN.parquet files (it reuses the schema of these files).
"""
import argparse
import csv
import json
import re
import shutil
import sys
from collections import OrderedDict
from pathlib import Path

import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from .schema import TEXT_TABLES, parse_schema

# Names of the production warehouse (Athena): catalog awsdatacatalog, schema datascope_gestor_prod. trino_check imports SCHEMA_NAME.
SCHEMA_NAME = "datascope_gestor_prod"
CATALOG = "awsdatacatalog"
# Location written into the DDL: the path inside the image where the Dockerfile copies the warehouse (not the local --out path).
WAREHOUSE = "file:///data/warehouse/" + SCHEMA_NAME


def split_top(s):
    """Splits `s` on the commas that are not inside parentheses and strips each piece.

    Used for the field list of row(...) types, where a field type can itself contain commas (row(a varchar, b row(c integer, d
    varchar))). Returns the list of pieces; an empty trailing piece is dropped. Parentheses are assumed to be balanced.
    """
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
    """Arrow type for one context type string (case-insensitive); see the mapping table in the module docstring.

    Recurses into array(<type>) and row(<name> <type>, ...). Raises KeyError for a type spelling that is not in the table.
    """
    t = t.strip().lower()
    if t.startswith("array(") and t.endswith(")"):
        return pa.list_(arrow_type(t[6:-1]))
    if t.startswith("row(") and t.endswith(")"):
        fields = []
        for part in split_top(t[4:-1]):
            # "<field name> <field type>": the name is the first word, the rest (possibly nested) is the type.
            name, typ = part.split(" ", 1)
            fields.append(pa.field(name, arrow_type(typ)))
        return pa.struct(fields)
    # timestamp(3) in the context = Trino timestamp with millisecond precision and no time zone, which is what the Hive connector
    # reads from an INT64 millisecond Parquet timestamp with isAdjustedToUTC=false (pyarrow's encoding of a tz-naive "ms" type).
    if t.startswith("timestamp"):
        return pa.timestamp("ms")
    # integer is 32-bit (values above 2147483647 cannot be stored), real is 32-bit floating point, varchar has no length limit.
    return {"integer": pa.int32(), "bigint": pa.int64(), "double": pa.float64(), "real": pa.float32(), "varchar": pa.string(),
            "date": pa.date32()}[t]


def ddl_for(table, cols):
    """CREATE TABLE statement for one table: quoted column names, the context types verbatim, Parquet, external location.

    `cols` is the parse_schema() list [(name, type, key), ...]. The table is external (data not managed by Trino), located at
    WAREHOUSE/<table>; IF NOT EXISTS keeps the statement idempotent. Returns the statement text ending with ";\n".
    """
    body = ",\n".join('  "%s" %s' % (c[0], c[1]) for c in cols)
    return ('CREATE TABLE IF NOT EXISTS %s.%s.%s (\n%s\n)\nWITH (format = \'PARQUET\', external_location = \'%s/%s\');\n'
            % (CATALOG, SCHEMA_NAME, table, body, WAREHOUSE, table))


def csv_to_parquet(csv_path, cols, dest):
    """Converts one writer.py CSV into a Parquet file with the schema types; returns the number of rows.

    Every column gets an explicit type (no inference), so a value that does not parse as its type (for example an integer above
    the int32 range or an impossible date) raises pyarrow.ArrowInvalid and stops the export.
    """
    types = {c[0]: arrow_type(c[1]) for c in cols}
    # Only the empty string means NULL (pyarrow's default null list also contains "NA", "NULL", "N/A", "nan"..., which would then
    # be lost as values); strings_can_be_null / quoted_strings_can_be_null apply that rule to varchar columns too, quoted or not.
    conv = pacsv.ConvertOptions(column_types=types, null_values=[""], strings_can_be_null=True, quoted_strings_can_be_null=True)
    # newlines_in_values: some text values contain line breaks inside quotes (provisions.prov_descr ends with "\n").
    tbl = pacsv.read_csv(csv_path, convert_options=conv, read_options=pacsv.ReadOptions(encoding="utf8"),
                         parse_options=pacsv.ParseOptions(newlines_in_values=True))
    # Columns in schema order (Trino matches Parquet columns by name, so order is cosmetic); one row group per 500k rows
    # (rc, the largest table with about 640k rows, gets two).
    pq.write_table(tbl.select([c[0] for c in cols]), dest, compression="snappy", row_group_size=500_000)
    return tbl.num_rows


def reports_to_parquet(jsonl_path, cols, dest):
    """Converts data/text/clinical_reports_gestor.jsonl (one JSON object per line) to Parquet; returns the number of rows.

    Blank lines are skipped. demographic_data.birth_date is rewritten from YYYY-MM-DD (as stored, and as compared by
    check_text_refs) to dd.MM.yyyy (as documented by the context). pa.Table.from_pylist keeps only the schema's keys: a JSON key
    that is not a schema column is dropped and a missing one becomes NULL, without an error.
    """
    schema = pa.schema([pa.field(c[0], arrow_type(c[1])) for c in cols])
    rows = [json.loads(ln) for ln in Path(jsonl_path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    for r in rows:  # the context documents demographic_data.birth_date as dd.MM.yyyy
        y, m, d = r["demographic_data"]["birth_date"].split("-")
        r["demographic_data"]["birth_date"] = "%s.%s.%s" % (d, m, y)
    tbl = pa.Table.from_pylist(rows, schema=schema)
    pq.write_table(tbl, dest, compression="snappy")
    return tbl.num_rows


# creation_date of a report: the context's varchar date, exactly "YYYY-MM-DD".
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _rows(path):
    """csv.DictReader rows of one writer.py CSV (newline="" so quoted values with line breaks, e.g. prov_descr, stay whole)."""
    with open(path, encoding="utf-8", newline="") as fh:
        yield from csv.DictReader(fh)


def check_text_refs(data_dir, jsonl_path):
    """Fails loudly if the versioned text reports do not belong to the tabular data generated with this code/seed.

    The text is generated once (it costs LLM calls) and versioned, while the tabular data are regenerated at every image build;
    a change in the generator or the seed would leave reports pointing at other patients. For every report line (blank lines are
    skipped, as in reports_to_parquet) it checks, in this order, and records the first failure:
      unknown patient                        patient_ref exists in demographics.csv;
      episode missing or of another patient  episode_ref exists in episodes.csv and belongs to that patient;
      birth date / sex / nation              demographic_data.birth_date, .sex and .nation equal the patient's birth_date
                                             (ISO, as stored in the JSONL; only reports_to_parquet writes dd.MM.yyyy), sex code
                                             and natio_ref;
      creation_date not YYYY-MM-DD           the context's varchar date format;
      date outside its episode               the date lies between the episode's start and end days (no upper bound for an open
                                             episode); for IR_IMAGE instead:
      date of no imaging request             the date is the start day of one of the episode's imaging provisions (category 6):
                                             that is where datanex_fake/text/facts.py takes it from, and the generator can place
                                             that row outside the episode (pre-operative CT, tests after an emergency discharge).
    Raises SystemExit (status 1, which fails the Docker build) with the number of mismatching reports, the count per reason and
    the first offending report id.
    """
    d = Path(data_dir)
    # All values are compared as the strings written in the CSV; episode and provision dates are reduced to their day.
    demo = {r["patient_ref"]: (r["birth_date"], r["sex"], r["natio_ref"]) for r in _rows(d / "demographics.csv")}
    eps = {r["episode_ref"]: (r["patient_ref"], r["start_date"][:10], (r["end_date"] or "")[:10]) for r in _rows(d / "episodes.csv")}
    imaging = None  # {(episode_ref, day)} of the category-6 rows of provisions.csv, read only if an IR_IMAGE report needs it
    reasons, first = {}, None
    for ln in Path(jsonl_path).read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        dd = r.get("demographic_data") or {}
        # The JSON holds numbers; str() makes them comparable with the CSV strings (a null would become "None" and not match).
        p, e, day = str(r.get("patient_ref")), str(r.get("episode_ref")), str(r.get("creation_date"))
        reason = None
        if p not in demo:
            reason = "unknown patient"
        elif e not in eps or eps[e][0] != p:
            reason = "episode missing or of another patient"
        elif demo[p][0] != dd.get("birth_date"):
            reason = "birth date"
        elif demo[p][1] != str(dd.get("sex")):
            reason = "sex"
        elif demo[p][2] != dd.get("nation"):
            reason = "nation"
        elif not _ISO_DAY.fullmatch(day):
            reason = "creation_date not YYYY-MM-DD"
        elif r.get("type") == "IR_IMAGE":
            if imaging is None:
                imaging = {(x["episode_ref"], x["start_date"][:10]) for x in _rows(d / "provisions.csv") if x["category"] == "6"}
            if (e, day) not in imaging:
                reason = "date of no imaging request"
        elif not (eps[e][1] <= day and (not eps[e][2] or day <= eps[e][2])):
            reason = "date outside its episode"
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
            first = first or "report id %s (%s)" % (r.get("id"), reason)
    if reasons:
        raise SystemExit("ERROR: %d text reports do not match the generated tabular data (%s; first: %s). Different seed/code "
                         "version? Regenerate data/text or restore the matching generator."
                         % (sum(reasons.values()), ", ".join("%s: %d" % kv for kv in sorted(reasons.items())), first))


def export(context, data_dir, text_dir, out_dir):
    """Runs the whole export; returns {table: rows written} (also saved as row_counts.json).

    Parameters: `context` path of the context file; `data_dir` directory with the 30 CSV files; `text_dir` directory with
    clinical_reports_gestor.jsonl; `out_dir` output directory.
    Side effects: deletes and recreates <out_dir>/warehouse/datascope_gestor_prod (other content of out_dir is left alone) and
    writes ddl.sql (LF line endings, read by trino/build-metastore.sh inside Linux) and row_counts.json. Stops before writing
    anything if check_text_refs fails. The counts are not compared with data/expected_row_counts.json here (the FULL=1 test and
    trino_check do that).
    """
    schema = parse_schema(context)
    from .compose import spec_is_native  # late import: compose pulls in the rule engine only when exporting
    from .spec import parse_spec
    native = spec_is_native(parse_spec(context))
    if native:
        check_text_refs(data_dir, Path(text_dir) / "clinical_reports_gestor.jsonl")
    else:  # another schema (see docs/CONTEXT_SPEC.md): the versioned DataNex reports do not belong to it
        schema = OrderedDict((t, c) for t, c in schema.items() if t not in TEXT_TABLES)
        print("non-DataNex document: free-text tables skipped, cohort completion will use the document's rules", file=sys.stderr)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    wh = out / "warehouse" / SCHEMA_NAME
    if wh.exists():
        shutil.rmtree(wh)
    # The schema location is set so that tables created without an explicit location would also land under /data/warehouse.
    ddl = ["CREATE SCHEMA IF NOT EXISTS %s.%s WITH (location = '%s');\n" % (CATALOG, SCHEMA_NAME, WAREHOUSE)]
    counts = {}
    for table, cols in schema.items():
        # One directory per table (the external_location) holding one file; mkdir fails if it already exists.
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
    # spec.json tells the runtime (runtime/launch.py) whether the warehouse is the DataNex model (clinical growth, runtime/grow.py) or another
    # document (rule-based growth, runtime/gengrow.py).
    (out / "spec.json").write_text(json.dumps({"native": native}), encoding="utf-8")
    return counts


def main(argv=None):
    """Command-line entry point (python -m datanex_fake.trino_export); prints the row count of every table and returns 0.

    Defaults: --data out (the generator's default output), --text data/text (the versioned reports, as the Dockerfile passes;
    a freshly generated text directory can be given instead), --out trino/data (git-ignored).
    """
    ap = argparse.ArgumentParser(prog="datanex_fake.trino_export")
    ap.add_argument("--context", default="context_2026-09-09.txt")
    ap.add_argument("--data", default="out")
    ap.add_argument("--text", default="data/text")
    ap.add_argument("--out", default="trino/data")
    a = ap.parse_args(argv)
    counts = export(a.context, a.data, a.text, a.out)
    for t, n in counts.items():
        print("  %-28s %9d" % (t, n))
    print("parquet + ddl.sql written to", Path(a.out).resolve())
    # Errors surface as exceptions (traceback, exit status 1) or as SystemExit from check_text_refs; both fail the Docker build.
    return 0


if __name__ == "__main__":
    sys.exit(main())
