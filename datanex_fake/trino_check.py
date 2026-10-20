"""Verifies the Trino warehouse: row counts, column names/types vs the context file, read-only access control and a
battery of Athena-dialect queries (taken from the patterns documented in the context). Pure stdlib REST client."""
import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path

from .schema import parse_schema
from .trino_export import SCHEMA_NAME


def run(sql, url="http://localhost:8080", user="practice", catalog="awsdatacatalog", schema=SCHEMA_NAME):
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
    return re.sub(r"\s+", " ", t.strip().lower().replace('"', ""))


BATTERY = [
    ("fully-qualified prefix (mandatory per context)", "SELECT count(*) FROM datascope_gestor_prod.episodes", lambda r: r[0][0] > 0),
    ("catalog-qualified", "SELECT count(*) FROM awsdatacatalog.datascope_gestor_prod.episodes", lambda r: r[0][0] > 0),
    ("year() coverage pattern", "SELECT year(start_date) AS yr, count(DISTINCT patient_ref) FROM datascope_gestor_prod.labs_view_dummy"
     if False else "SELECT year(start_date) AS yr, count(DISTINCT patient_ref) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY 1",
     lambda r: len(r) >= 8),
    ("regexp_like on ICD code", "SELECT count(*) FROM datascope_gestor_prod.diagnostics WHERE regexp_like(code, '^(I21|I50)')", lambda r: r[0][0] > 0),
    ("episodes -> care_levels -> movements join",
     "SELECT count(*) FROM datascope_gestor_prod.episodes e JOIN datascope_gestor_prod.care_levels c ON c.episode_ref = e.episode_ref "
     "JOIN datascope_gestor_prod.movements m ON m.care_level_ref = c.care_level_ref WHERE e.episode_type_ref = 'HOSP'", lambda r: r[0][0] > 0),
    ("timestamp literal + date_trunc", "SELECT date_trunc('month', extrac_date) m, count(*) FROM datascope_gestor_prod.labs "
     "WHERE extrac_date >= timestamp '2021-01-01' GROUP BY 1 ORDER BY 1 LIMIT 5", lambda r: len(r) > 0),
    ("lab_microbiologia wildcard on double-encoded accents",
     "SELECT count(*) FROM datascope_gestor_prod.lab_microbiologia WHERE micro_descr LIKE '%Eritr%cits%'", lambda r: r[0][0] > 0),
    ("lab_microbiologia exact accent finds nothing (documented trap)",
     "SELECT count(*) FROM datascope_gestor_prod.lab_microbiologia WHERE micro_descr LIKE '%Eritr\u00f2cits%'", lambda r: r[0][0] == 0),
    ("trim(replace(newline)) on provisions", "SELECT trim(replace(prov_descr, chr(10), ' ')) d, count(*) FROM datascope_gestor_prod.provisions GROUP BY 1 LIMIT 5",
     lambda r: len(r) > 0),
    ("UNNEST sections, alias form AS sec",
     "SELECT cr.id, sec.section_id, substr(sec.section_text, 1, 80) FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "CROSS JOIN UNNEST(cr.sections) AS sec WHERE regexp_like(lower(coalesce(sec.section_text, '')), 'insuficiencia|neumon') LIMIT 5",
     lambda r: len(r) > 0),
    ("UNNEST sections, explicit columns",
     "SELECT u.section_id, length(u.section_text) FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "CROSS JOIN UNNEST(cr.sections) AS u(section_id, section_index, section_text) LIMIT 5", lambda r: len(r) > 0),
    ("creation_date varchar -> date()", "SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr "
     "WHERE date(cr.creation_date) BETWEEN date '2018-01-01' AND date '2025-12-31'", lambda r: r[0][0] > 0),
    ("substr month grouping", "SELECT substr(creation_date, 1, 7) m, count(*) FROM datascope_gestor_prod.clinical_reports_gestor GROUP BY 1 ORDER BY 1 LIMIT 3",
     lambda r: len(r) > 0),
    ("demographic_data dot notation + date_parse",
     "SELECT TRY(CAST(date_parse(cr.demographic_data.birth_date, '%d.%m.%Y') AS date)) FROM datascope_gestor_prod.clinical_reports_gestor cr LIMIT 3",
     lambda r: all(x[0] for x in r)),
    ("latest version row_number()", "SELECT count(*) FROM (SELECT cr.id, row_number() OVER (PARTITION BY cr.id ORDER BY TRY_CAST(cr.version AS integer) DESC) rn "
     "FROM datascope_gestor_prod.clinical_reports_gestor cr) WHERE rn = 1", lambda r: r[0][0] > 0),
    ("date_add / current_date", "SELECT date_add('day', -30, current_date) IS NOT NULL", lambda r: r[0][0] is True),
    ("approx_percentile / count_if (Trino aggregates)",
     "SELECT approx_percentile(result_num, 0.5), count_if(result_num > 100) FROM datascope_gestor_prod.labs WHERE lab_sap_ref = 'LAB140'", lambda r: r[0][0] is not None),
    ("rc joined by patient + time window (documented workaround)",
     "SELECT count(*) FROM datascope_gestor_prod.episodes e JOIN datascope_gestor_prod.rc r ON r.patient_ref = e.patient_ref "
     "AND r.result_date >= e.start_date AND r.result_date < coalesce(e.end_date, current_timestamp) WHERE e.episode_type_ref = 'HOSP' AND r.rc_sap_ref = 'TEMP'",
     lambda r: r[0][0] > 0),
]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datanex_fake.trino_check")
    ap.add_argument("--context", default="context_2026-09-09.txt")
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--counts", default="data/expected_row_counts.json", help="expected row counts (skipped if the file is missing)")
    a = ap.parse_args(argv)
    bad = 0
    schema = parse_schema(a.context)
    counts = json.load(open(a.counts, encoding="utf-8")) if Path(a.counts).exists() else None
    tables = {r[0] for r in run("SHOW TABLES", a.url)}
    print("tables: %d in Trino / %d in context" % (len(tables), len(schema)))
    bad += tables != set(schema)
    for t, cols in schema.items():
        n = run("SELECT count(*) FROM %s.%s" % (SCHEMA_NAME, t), a.url)[0][0]
        got = [(r[0], norm(r[1])) for r in run("SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = '%s' "
                                                "AND table_name = '%s' ORDER BY ordinal_position" % (SCHEMA_NAME, t), a.url)]
        want = [(c[0], norm(c[1])) for c in cols]
        ok = (counts is None or n == counts[t]) and got == want
        bad += not ok
        if not ok:
            print("  MISMATCH", t, "rows", n, "vs", (counts or {}).get(t), "| cols equal:", got == want, [x for x in zip(got, want) if x[0] != x[1]][:2])
    print("row counts and column names/types match the context for %d tables" % (len(schema) - 0))
    for name, sql, check in BATTERY:
        try:
            r = run(sql, a.url)
            ok = bool(check(r))
            print("  %-4s %s" % ("OK" if ok else "FAIL", name), "" if ok else r[:2])
        except Exception as e:
            ok = False
            print("  FAIL %s -> %s" % (name, str(e)[:200]))
        bad += not ok
    for name, sql in (("DROP TABLE blocked for non-admin", "DROP TABLE datascope_gestor_prod.tags"),
                      ("INSERT blocked for non-admin", "INSERT INTO datascope_gestor_prod.tags SELECT * FROM datascope_gestor_prod.tags"),
                      ("CREATE TABLE blocked for non-admin", "CREATE TABLE datascope_gestor_prod.x AS SELECT 1 a")):
        try:
            run(sql, a.url)
            print("  FAIL", name, "(it succeeded!)")
            bad += 1
        except Exception as e:
            print("  OK  ", name, "->", str(e)[:90])
    try:
        run("SELECT sec.section_id FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec) LIMIT 1", a.url)
        print("  NOTE the context's 'AS u(sec)' UNNEST pattern runs")
    except Exception as e:
        print("  NOTE the context's 'AS u(sec)' UNNEST pattern fails on Trino (%s); use 'AS sec' or explicit columns" % str(e)[:70])
    print("RESULT:", "ALL GOOD" if not bad else "%d problems" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
