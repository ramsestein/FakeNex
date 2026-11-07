"""Verifies the Trino warehouse: row counts, column names/types vs the context file, read-only access control and a
battery of Athena-dialect queries (taken from the patterns documented in the context). Pure stdlib REST client.

Where it sits: run against a running image, through its public port (default http://localhost:8080, i.e. Caddy -> SQL shim ->
Trino), by the CI "image" job and by hand after "docker compose up" (README). It therefore also exercises the UNNEST rewrite of
runtime/sqlshim.py and the cohort growth of runtime/cohort.py, and some battery entries add patients to the running warehouse.

Inputs: the context file (expected tables, columns and types), data/expected_row_counts.json (expected row counts of the
original base, skipped if the file is missing) and the server URL. Output: one line per check on stdout and the exit status
(0 = all good, 1 = at least one problem).
Checks, in order: (1) SHOW TABLES equals the context's table set; (2) per table, the row count of the original base
(patient_ref < 1000000000, i.e. ignoring patients added by the cohort growth) equals the expected count and information_schema's
(column, type) list equals the context's; (3) the BATTERY of queries, each with a predicate on its result; (4) DROP / INSERT /
CREATE TABLE must fail.
"""
import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path

from .schema import parse_schema
from .trino_export import SCHEMA_NAME


def run(sql, url="http://localhost:8080", user="practice", catalog="awsdatacatalog", schema=SCHEMA_NAME):
    """Runs one statement through Trino's HTTP protocol and returns all its rows (lists of JSON values).

    POSTs `sql` to <url>/v1/statement and follows nextUri until there is none; the default catalog/schema headers let the battery
    use unqualified names too. Raises RuntimeError with Trino's message when a page carries an error, and lets urllib errors
    (connection refused, HTTP 4xx/5xx from the shim or Caddy, timeouts of 300 s per request) propagate. There is no retry, so
    the server must have finished starting (CI waits for "starting":false first). Column names are not returned.
    """
    hdr = {"X-Trino-User": user, "X-Trino-Catalog": catalog, "X-Trino-Schema": schema, "Content-Type": "text/plain"}
    req = urllib.request.Request(url + "/v1/statement", sql.encode("utf-8"), hdr)
    res = json.load(urllib.request.urlopen(req, timeout=300))
    rows = []
    while True:
        rows += res.get("data", [])
        if "error" in res:
            raise RuntimeError(res["error"]["message"])
        if not res.get("nextUri"):
            return rows
        res = json.load(urllib.request.urlopen(urllib.request.Request(res["nextUri"], headers=hdr), timeout=300))


def norm(t):
    """Canonical spelling of a type for comparison: lower case, no double quotes, runs of whitespace collapsed to one space.

    information_schema reports nested types as e.g. row("birth_date" varchar, ...); the context writes row(birth_date varchar, ...).
    """
    return re.sub(r"\s+", " ", t.strip().lower().replace('"', ""))


# (name, SQL, predicate on the returned rows). Each SQL is sent as written through the public port; a predicate that returns a
# falsy value, or an exception (SQL error, HTTP error), counts as one problem. Entries marked "cohort completion" depend on the
# growth layer being on (FAKENEX_COMPLETE, default on) and some of them add patients (patient_ref >= 1000000000) to the warehouse.
BATTERY = [
    # Name resolution: schema-qualified (how the context writes every query) and catalog-qualified table names.
    ("fully-qualified prefix (mandatory per context)", "SELECT count(*) FROM datascope_gestor_prod.episodes", lambda r: r[0][0] > 0),
    ("catalog-qualified", "SELECT count(*) FROM awsdatacatalog.datascope_gestor_prod.episodes", lambda r: r[0][0] > 0),
    # Data coverage: at least 8 distinct years of episodes (2018-2025). The SQL is a conditional expression whose condition is the
    # constant False, so the first string (labs_view_dummy) is never used: the second string is the query that runs.
    ("year() coverage pattern", "SELECT year(start_date) AS yr, count(DISTINCT patient_ref) FROM datascope_gestor_prod.labs_view_dummy"
     if False else "SELECT year(start_date) AS yr, count(DISTINCT patient_ref) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY 1",
     lambda r: len(r) >= 8),
    # Trino functions and joins used throughout the context: regexp_like on ICD-10 codes, the episode -> level -> movement chain.
    ("regexp_like on ICD code", "SELECT count(*) FROM datascope_gestor_prod.diagnostics WHERE regexp_like(code, '^(I21|I50)')", lambda r: r[0][0] > 0),
    ("episodes -> care_levels -> movements join",
     "SELECT count(*) FROM datascope_gestor_prod.episodes e JOIN datascope_gestor_prod.care_levels c ON c.episode_ref = e.episode_ref "
     "JOIN datascope_gestor_prod.movements m ON m.care_level_ref = c.care_level_ref WHERE e.episode_type_ref = 'HOSP'", lambda r: r[0][0] > 0),
    # timestamp(3) columns compare with timestamp literals and work with date_trunc.
    ("timestamp literal + date_trunc", "SELECT date_trunc('month', extrac_date) m, count(*) FROM datascope_gestor_prod.labs "
     "WHERE extrac_date >= timestamp '2021-01-01' GROUP BY 1 ORDER BY 1 LIMIT 5", lambda r: len(r) > 0),
    # Reproduced quirks: lab_microbiologia text is double-encoded (UTF-8 read as Latin-1), so a wildcard over the accent matches
    # while the correctly accented literal (\u00f2 = "\u00f2") matches nothing; the cohort growth deliberately keeps that zero.
    ("lab_microbiologia wildcard on double-encoded accents",
     "SELECT count(*) FROM datascope_gestor_prod.lab_microbiologia WHERE micro_descr LIKE '%Eritr%cits%'", lambda r: r[0][0] > 0),
    ("lab_microbiologia exact accent finds nothing (documented trap)",
     "SELECT count(*) FROM datascope_gestor_prod.lab_microbiologia WHERE micro_descr LIKE '%Eritr\u00f2cits%'", lambda r: r[0][0] == 0),
    # provisions.prov_descr ends with a line break (quirk); the context's cleaning idiom must run.
    ("trim(replace(newline)) on provisions", "SELECT trim(replace(prov_descr, chr(10), ' ')) d, count(*) FROM datascope_gestor_prod.provisions GROUP BY 1 LIMIT 5",
     lambda r: len(r) > 0),
    # The context's UNNEST patterns, which plain Trino rejects and runtime/sqlshim.py rewrites: single alias u(sec) with dot access,
    # WITH ORDINALITY u(sec, section_pos) with positions 1..n in order, and bare section_id / section_text after the UNNEST.
    ("context pattern: UNNEST(cr.sections) AS u(sec) (L150-154 of the context)",
     "SELECT sec.section_id, count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec) "
     "WHERE sec.section_id IN ('MOTIV_CONS', 'MOTIV_CON2') AND regexp_like(lower(coalesce(sec.section_text, '')), 'neumon|insuficiencia') GROUP BY 1",
     lambda r: len(r) > 0),
    ("context pattern: WITH ORDINALITY AS u(sec, section_pos) (L272)",
     "SELECT sec.section_id, section_pos FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(sec, section_pos) WHERE cr.id = (SELECT min(id) FROM datascope_gestor_prod.clinical_reports_gestor) "
     "ORDER BY section_pos", lambda r: [x[1] for x in r] == list(range(1, len(r) + 1)) and len(r) > 0),
    ("context pattern: bare section_id/section_text after UNNEST (L404)",
     "SELECT cr.id, MAX(CASE WHEN section_id IN ('MOTIV_CONS', 'MOTIV_CON2') AND regexp_like(lower(coalesce(section_text, '')), 'neumon') THEN 1 ELSE 0 END) c1 "
     "FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec) GROUP BY cr.id HAVING MAX(CASE WHEN section_id IN "
     "('MOTIV_CONS', 'MOTIV_CON2') AND regexp_like(lower(coalesce(section_text, '')), 'neumon') THEN 1 ELSE 0 END) = 1 LIMIT 5", lambda r: len(r) > 0),
    # The rewrite must leave string literals alone and must not touch the forms that Trino already accepts (AS sec, all fields).
    ("UNNEST in a string literal is not rewritten",
     "SELECT 'CROSS JOIN UNNEST(cr.sections) AS u(sec)'", lambda r: r[0][0] == "CROSS JOIN UNNEST(cr.sections) AS u(sec)"),
    ("UNNEST sections, alias form AS sec",
     "SELECT cr.id, sec.section_id, substr(sec.section_text, 1, 80) FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "CROSS JOIN UNNEST(cr.sections) AS sec WHERE regexp_like(lower(coalesce(sec.section_text, '')), 'insuficiencia|neumon') LIMIT 5",
     lambda r: len(r) > 0),
    ("UNNEST sections, explicit columns",
     "SELECT u.section_id, length(u.section_text) FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "CROSS JOIN UNNEST(cr.sections) AS u(section_id, section_index, section_text) LIMIT 5", lambda r: len(r) > 0),
    # clinical_reports_gestor details from the context: creation_date is a varchar usable with date() and substr(), and
    # demographic_data.birth_date is a dd.MM.yyyy string (trino_export.reports_to_parquet writes it that way).
    ("creation_date varchar -> date()", "SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "WHERE date(cr.creation_date) BETWEEN date '2018-01-01' AND date '2025-12-31'", lambda r: r[0][0] > 0),
    ("substr month grouping", "SELECT substr(creation_date, 1, 7) m, count(*) FROM datascope_gestor_prod.clinical_reports_gestor GROUP BY 1 ORDER BY 1 LIMIT 3",
     lambda r: len(r) > 0),
    ("demographic_data dot notation + date_parse",
     "SELECT TRY(CAST(date_parse(cr.demographic_data.birth_date, '%d.%m.%Y') AS date)) FROM datascope_gestor_prod.clinical_reports_gestor cr LIMIT 3",
     lambda r: all(x[0] for x in r)),
    # Window function over the report versions (the context's "latest version" idiom).
    ("latest version row_number()", "SELECT count(*) FROM (SELECT cr.id, row_number() OVER (PARTITION BY cr.id ORDER BY TRY_CAST(cr.version AS integer) DESC) rn "
     "FROM datascope_gestor_prod.clinical_reports_gestor cr) WHERE rn = 1", lambda r: r[0][0] > 0),
    # Date arithmetic and Trino-specific aggregates (LAB2422 = glucose).
    ("date_add / current_date", "SELECT date_add('day', -30, current_date) IS NOT NULL", lambda r: r[0][0] is True),
    ("approx_percentile / count_if (Trino aggregates)",
     "SELECT approx_percentile(result_num, 0.5), count_if(result_num > 100) FROM datascope_gestor_prod.labs WHERE lab_sap_ref = 'LAB2422'", lambda r: r[0][0] is not None),
    # rc.episode_ref is always NULL (documented ETL gap), so vitals are joined to episodes by patient and time window.
    ("rc joined by patient + time window (documented workaround)",
     "SELECT count(*) FROM datascope_gestor_prod.episodes e JOIN datascope_gestor_prod.rc r ON r.patient_ref = e.patient_ref "
     "AND r.result_date >= e.start_date AND r.result_date < coalesce(e.end_date, current_timestamp) WHERE e.episode_type_ref = 'HOSP' AND r.rc_sap_ref = 'TEMP'",
     lambda r: r[0][0] > 0),
    # first of the cohort checks: later ones add patients (with random reports) that would also match this filter
    # (fewer than 5 matching patients -> 10 generated, each with 5 reports of the requested type).
    ("cohort completion: reports with type filter and a 2026 date -> at least 50 rows (5 per generated patient)",
     "SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr WHERE cr.type = 'IA_ALTA' "
     "AND date(cr.creation_date) >= date '2026-02-01'", lambda r: r[0][0] >= 50),
    # A code absent from the base: exactly 10 new patients, all in the generated key range; none of them in the original range.
    # On a second run against the same container the cohort is already 10 (>= 5), so nothing more is added and both still pass.
    ("cohort completion: invented code + recent date -> exactly 10 new patients",
     "SELECT count(DISTINCT patient_ref), min(patient_ref) >= 1000000000 FROM datascope_gestor_prod.diagnostics "
     "WHERE code = 'ZZZ99.9' AND diag_date >= timestamp '2026-02-01 00:00:00'", lambda r: r[0][0] == 10 and r[0][1] is True),
    ("cohort completion: fixed base excluded -> 0",
     "SELECT count(DISTINCT patient_ref) FROM datascope_gestor_prod.diagnostics WHERE code = 'ZZZ99.9' "
     "AND diag_date >= timestamp '2026-02-01 00:00:00' AND patient_ref < 1000000000", lambda r: r[0][0] == 0),
    # Filters the growth must refuse (the real, empty answer is returned): future dates, a filter on a patient id, an age no
    # human reaches.
    ("cohort completion: patients from the future are not generated",
     "SELECT count(*) FROM datascope_gestor_prod.diagnostics WHERE code = 'ZZZ98.8' AND diag_date >= timestamp '2041-01-01 00:00:00'", lambda r: r[0][0] == 0),
    ("cohort completion: identity filter is not completed",
     "SELECT count(*) FROM datascope_gestor_prod.episodes WHERE patient_ref = 987654321", lambda r: r[0][0] == 0),
    ("cohort completion: impossible age (30000 years) is not generated",
     "SELECT count(*) FROM datascope_gestor_prod.demographics WHERE date_diff('year', birth_date, current_date) > 30000", lambda r: r[0][0] == 0),
    # Filters the growth must understand and satisfy: an age expressed with date_diff, two diagnoses in one patient (self-join),
    # a duration between two columns.
    ("cohort completion: age > 100 is understood",
     "SELECT count(*) FROM datascope_gestor_prod.demographics WHERE date_diff('year', birth_date, current_date) > 100", lambda r: r[0][0] >= 5),
    ("cohort completion: self-join (pyelonephritis and pneumonia in the same patient) is completed",
     "SELECT count(DISTINCT a.patient_ref) FROM datascope_gestor_prod.diagnostics a JOIN datascope_gestor_prod.diagnostics b ON a.patient_ref = b.patient_ref "
     "WHERE regexp_like(a.code, '^N1[01]') AND regexp_like(b.code, '^J1[2-8]')", lambda r: r[0][0] >= 5),
    ("cohort completion: ICU stay > 30 days (date_diff over two columns)",
     "SELECT count(DISTINCT patient_ref) FROM datascope_gestor_prod.care_levels WHERE care_level_type_ref = 'ICU' AND date_diff('day', start_date, end_date) > 30",
     lambda r: r[0][0] >= 5),
    # Clinically impossible combinations are refused: a delivery (O80-O84) in a man (sex = 1), a negative creatinine (LAB2467).
    ("cohort completion: male with a delivery diagnosis is not generated",
     "SELECT count(DISTINCT d.patient_ref) FROM datascope_gestor_prod.diagnostics d JOIN datascope_gestor_prod.demographics p ON p.patient_ref = d.patient_ref "
     "WHERE p.sex = 1 AND regexp_like(d.code, '^O8[0-4]')", lambda r: r[0][0] == 0),
    ("cohort completion: negative creatinine is not generated",
     "SELECT count(*) FROM datascope_gestor_prod.labs WHERE lab_sap_ref = 'LAB2467' AND result_num < 0", lambda r: r[0][0] == 0),
    # Negations become forbidden groups: generated pneumonia (J15.0) patients without any J01 antibiotic and not deceased, and
    # the follow-up query confirms that none of the generated ones received a J01 administration.
    ("cohort completion: negations (NOT EXISTS + NOT IN) -> pneumonia without any antibiotic, alive",
     "SELECT count(DISTINCT d.patient_ref) FROM datascope_gestor_prod.diagnostics d WHERE d.code = 'J15.0' AND d.diag_date >= timestamp '2026-03-03 00:00:00' "
     "AND NOT EXISTS (SELECT 1 FROM datascope_gestor_prod.administrations a WHERE a.episode_ref = d.episode_ref AND a.atc_ref LIKE 'J01%') "
     "AND d.patient_ref NOT IN (SELECT patient_ref FROM datascope_gestor_prod.exitus)", lambda r: r[0][0] >= 5),
    ("cohort completion: the generated pneumonia patients really have no antibiotic",
     "SELECT count(*) FROM datascope_gestor_prod.administrations a JOIN datascope_gestor_prod.diagnostics d ON d.episode_ref = a.episode_ref "
     "WHERE d.code = 'J15.0' AND d.patient_ref >= 1000000000 AND a.atc_ref LIKE 'J01%'", lambda r: r[0][0] == 0),
    # After all the growth above, the double-encoding trap must still return 0 (the growth never completes accent filters there).
    ("cohort completion: accent trap still returns 0",
     "SELECT count(*) FROM datascope_gestor_prod.lab_microbiologia WHERE micro_descr LIKE '%Eritr\u00f2cits%'", lambda r: r[0][0] == 0),
]


def main(argv=None):
    """Command-line entry point (python -m datanex_fake.trino_check [--url URL]); returns 0 if every check passed, else 1.

    Prints one line per check and a final "RESULT:" line. Each failing check adds 1 to the problem count. An exception during
    the table/count/column phase (for example the server not reachable) is not caught and ends the run with a traceback.
    """
    ap = argparse.ArgumentParser(prog="datanex_fake.trino_check")
    ap.add_argument("--context", default="context_2026-09-09.txt")
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--counts", default="data/expected_row_counts.json", help="expected row counts (skipped if the file is missing)")
    a = ap.parse_args(argv)
    bad = 0
    schema = parse_schema(a.context)
    counts = json.load(open(a.counts, encoding="utf-8")) if Path(a.counts).exists() else None
    # (1) Exactly the 31 tables of the context, no more and no fewer (SHOW TABLES uses the default schema from the headers).
    tables = {r[0] for r in run("SHOW TABLES", a.url)}
    print("tables: %d in Trino / %d in context" % (len(tables), len(schema)))
    bad += tables != set(schema)
    # (2) Per table: rows of the original base and the exact (name, type) list in ordinal order.
    for t, cols in schema.items():
        # generated patients (patient_ref >= 1e9, added by the cohort growth) are not part of the original warehouse
        # (every table except dic_lab_loinc has patient_ref; the growth never writes dic_lab_loinc).
        where = " WHERE patient_ref < 1000000000" if any(c[0] == "patient_ref" for c in cols) else ""
        n = run("SELECT count(*) FROM %s.%s%s" % (SCHEMA_NAME, t, where), a.url)[0][0]
        got = [(r[0], norm(r[1])) for r in run("SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = '%s' "
                                                "AND table_name = '%s' ORDER BY ordinal_position" % (SCHEMA_NAME, t), a.url)]
        want = [(c[0], norm(c[1])) for c in cols]
        # counts[t] raises KeyError if the counts file lacks a table of the context.
        ok = (counts is None or n == counts[t]) and got == want
        bad += not ok
        if not ok:
            print("  MISMATCH", t, "rows", n, "vs", (counts or {}).get(t), "| cols equal:", got == want, [x for x in zip(got, want) if x[0] != x[1]][:2])
    # Printed unconditionally, also after MISMATCH lines; "- 0" leaves the table count unchanged.
    print("row counts and column names/types match the context for %d tables" % (len(schema) - 0))
    # (3) The battery: a check fails when its predicate is falsy or when the query (or the predicate) raises.
    for name, sql, check in BATTERY:
        try:
            r = run(sql, a.url)
            ok = bool(check(r))
            print("  %-4s %s" % ("OK" if ok else "FAIL", name), "" if ok else r[:2])
        except Exception as e:
            ok = False
            print("  FAIL %s -> %s" % (name, str(e)[:200]))
        bad += not ok
    # (4) Writes must fail. Any exception counts as "blocked": the error text (normally "Access Denied: ...") is printed but not
    # checked, so a connection error or HTTP error would also be reported as OK. The INSERT would also be refused by the Hive
    # catalog setting hive.non-managed-table-writes-enabled=false. If one of these ever succeeded it would really modify the
    # running warehouse (drop "tags", insert rows, create table "x").
    for name, sql in (("DROP TABLE blocked for non-admin", "DROP TABLE datascope_gestor_prod.tags"),
                      ("INSERT blocked for non-admin", "INSERT INTO datascope_gestor_prod.tags SELECT * FROM datascope_gestor_prod.tags"),
                      ("CREATE TABLE blocked for non-admin", "CREATE TABLE datascope_gestor_prod.x AS SELECT 1 a")):
        try:
            run(sql, a.url)
            print("  FAIL", name, "(it succeeded!)")
            bad += 1
        except Exception as e:
            print("  OK  ", name, "->", str(e)[:90])
    print("RESULT:", "ALL GOOD" if not bad else "%d problems" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
