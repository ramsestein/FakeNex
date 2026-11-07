#!/usr/bin/env python3
"""Read-only SQL client for FakeNex (Trino HTTP API). Standard library only: copy this single file anywhere.

  python fakenex_query.py "SELECT count(*) FROM datascope_gestor_prod.episodes"
  python fakenex_query.py -f consulta.sql --format csv
  echo "SHOW TABLES" | python fakenex_query.py -

Environment: FAKENEX_URL (default https://fakenex.sliplane.app), FAKENEX_USER (default alumno).
The server enforces read-only access; this client only sends the query and prints the result.
Run every query for real: never invent or simulate results. If the network is blocked (sandbox), ask the user for access to fakenex.sliplane.app:443.

How it works (Trino client protocol, HTTP + JSON):
  1. POST <url>/v1/statement with the SQL as the body and the X-Trino-User / -Catalog / -Schema headers. On FakeNex, Caddy sends
     this request to the SQL shim (UNNEST rewrite, possible cohort growth) and then to Trino; the answer carries a nextUri.
  2. GET each nextUri in turn; every page may carry "columns", a batch of "data" rows, an "error", and the next nextUri.
     The query is finished when a page has no nextUri.
  3. When more than --max-rows rows have arrived, the remaining query is cancelled with DELETE <nextUri> and the output is marked
     as truncated.
Errors: a SQL error ends the program with "ERROR: <Trino message>" on stderr and exit status 1; HTTP errors and connection
problems also exit with status 1, and connection problems (plus HTTP 403/407/451) add NETWORK_HINT, which tells an LLM agent to
ask for network access instead of inventing results.
Where it sits: the Dockerfile serves a verbatim copy of this file at GET /tool; docs/CONECTAR.md and docs/SKILL.md describe its use;
tests/test_fakenex_query.py covers rendering and the error messages; the image CI job runs the downloaded copy once.
"""
import argparse
import csv
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

# Public FakeNex service (Sliplane, TLS on 443). Overridden by --url or FAKENEX_URL (CI uses http://localhost:8080).
DEFAULT_URL = "https://fakenex.sliplane.app"
# Default catalog/schema sent with every request, so unqualified table names resolve like in Athena.
CATALOG = "awsdatacatalog"
SCHEMA = "datascope_gestor_prod"


# Appended to connection failures. Written for LLM agents running in sandboxes: they must ask for access instead of making up results.
NETWORK_HINT = (
    "\nThis is almost always a sandbox / network restriction, NOT a FakeNex failure.\n"
    "DO NOT invent, estimate or simulate results, and do not replace FakeNex with another database.\n"
    "Ask the user to allow HTTPS (port 443) to fakenex.sliplane.app, or to approve this command / run it outside the sandbox, then retry.\n"
    "If that is impossible, report the query as 'NOT EXECUTED: no access to FakeNex' and give no figures.\n"
    "(Es casi seguro un bloqueo de red del sandbox, no un fallo de FakeNex: pide permiso al usuario para fakenex.sliplane.app:443 y NO inventes resultados.)"
)


def _call(req, timeout):
    """Sends one HTTP request and returns the decoded JSON body; every transport failure ends the program.

    Parameters: `req` is a prepared urllib Request (POST of the SQL or GET of a nextUri); `timeout` is the socket timeout in
    seconds, applied to connecting and to each read (urllib's semantics).
    Returns: the parsed JSON object (a Trino QueryResults page).
    Raises SystemExit (exit status 1, message on stderr) for HTTP errors and for unreachable hosts / timeouts / resets. A 200
    answer that is not JSON (for example an HTML page from an intercepting proxy) is not caught here: json raises ValueError.
    """
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as exc:
        # Trino reports SQL errors inside a 200 JSON page, so a non-2xx status comes from the HTTP layer: the shim (411, 413, 502),
        # Caddy, the platform proxy, or a sandbox proxy. Only the status code is reported, not the body.
        hint = NETWORK_HINT if exc.code in (403, 407, 451) else ""  # a proxy / firewall answering instead of FakeNex
        raise SystemExit("ERROR: HTTP %s from the server%s" % (exc.code, hint))
    except (urllib.error.URLError, OSError) as exc:  # OSError covers timeouts and resets raised while reading the body
        # This branch also receives a read timeout on a request the server did accept (for example a POST that is still
        # waiting for a cohort growth on the server): it is reported with the same network hint.
        raise SystemExit("ERROR: cannot reach the server (%s)%s" % (getattr(exc, "reason", exc), NETWORK_HINT))


def run(sql, url, user, max_rows, timeout=120):
    """Returns (column_names, rows, truncated). Stops (and cancels the query) once max_rows+1 rows were received.

    Parameters: `sql` statement text; `url` server base URL (scheme://host[:port], a trailing "/" is ignored); `user` sent as
    X-Trino-User (no password: any name is accepted); `max_rows` rows to keep; `timeout` socket timeout per HTTP request in seconds.
    Returns: column names (from the first page that has them), at most `max_rows` rows as JSON values (lists for arrays and rows),
    and whether more rows existed.
    Side effects: HTTP requests to `url` and to the nextUri links the server returns; a DELETE on the next nextUri to cancel the
    rest of a truncated query (its outcome is ignored); sleeps between pages and between retries.
    Retries: only the POST is retried, up to 10 times 6 s apart, when the POST answer itself carries an error message containing
    "initializing". An error that arrives on a later page (GET of a nextUri) ends the program at once, whatever its text.
    The 120 s default timeout also bounds the POST, which on FakeNex can wait for a cohort growth (cohort.py's budget is 150 s).
    """
    headers = {"X-Trino-User": user, "X-Trino-Catalog": CATALOG, "X-Trino-Schema": SCHEMA, "Content-Type": "text/plain; charset=utf-8"}
    for attempt in range(10):  # right after a deploy the server answers "still initializing" for a while
        res = _call(urllib.request.Request(url.rstrip("/") + "/v1/statement", sql.encode("utf-8"), headers), timeout)
        # Re-submit only if this first answer is already an "initializing" failure and attempts remain (at most ~54 s of waiting).
        if "initializing" in res.get("error", {}).get("message", "") and attempt < 9:
            time.sleep(6)
            continue
        break
    names, rows = [], []
    while True:
        # A failed query: Trino's message (syntax error, Access Denied, memory/time limit...) becomes the exit message.
        if "error" in res:
            raise SystemExit("ERROR: " + res["error"]["message"])
        # Column metadata appears on the first page that knows the result shape; later pages repeat it.
        if res.get("columns") and not names:
            names = [c["name"] for c in res["columns"]]
        rows += res.get("data", [])
        nxt = res.get("nextUri")
        # One row more than requested proves that the output is truncated; stop reading and cancel the rest on the server
        # (frees one of the 4 concurrency slots instead of letting the query run to completion).
        if len(rows) > max_rows:
            if nxt:
                try:
                    urllib.request.urlopen(urllib.request.Request(nxt, method="DELETE", headers=headers), timeout=15)
                except Exception:
                    pass
            return names, rows[:max_rows], True
        # No nextUri: the query has finished and every row has been received.
        if not nxt:
            return names, rows, False
        # Short pause between pages; Trino itself holds each GET for up to about a second while the query runs.
        time.sleep(0.1)
        res = _call(urllib.request.Request(nxt, headers=headers), timeout)


def _cell(value, width):
    """Text of one value for the table format: NULL -> "", arrays/rows/maps -> JSON, line breaks -> spaces, cut to `width`.

    `width` <= 0 disables the cut; otherwise the text is at most `width` characters, the last one being "…" when it was cut.
    """
    text = "" if value is None else (json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value))
    # Keep one result row on one output line (report sections and provisions.prov_descr contain newlines).
    text = text.replace("\n", " ").replace("\r", " ")
    return text if width <= 0 or len(text) <= width else text[: width - 1] + "…"


def render(names, rows, fmt="table", width=120):
    """Formats a result as text.

    Parameters: `names` column names; `rows` lists of JSON values; `fmt` "table" (aligned columns, cells cut to `width`),
    "csv" (header + rows, NULL as an empty field, values not cut) or "json" (a list of {column: value} objects, values not cut).
    Returns: the text without a trailing newline.
    Notes: in "json" each row becomes a dict, so when two result columns share a name only the last one is kept; in "csv"
    nested values (arrays, rows) are written with Python's str(), not as JSON; booleans print as True/False in table and csv.
    """
    if fmt == "json":
        return json.dumps([dict(zip(names, r)) for r in rows], ensure_ascii=False, indent=1, default=str)
    if fmt == "csv":
        buf = io.StringIO()
        # "\n" line endings regardless of the platform; quoting is the csv module's default (only when needed).
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(names)
        w.writerows([["" if v is None else v for v in r] for r in rows])
        return buf.getvalue().rstrip("\n")
    cells = [[_cell(v, width) for v in r] for r in rows]
    # Column width = the longest of the header and every (already cut) cell of that column.
    widths = [max([len(n)] + [len(r[i]) for r in cells]) for i, n in enumerate(names)]
    line = lambda vals: " | ".join(v.ljust(widths[i]) for i, v in enumerate(vals))
    # Header, a "---+---" separator, then one line per row.
    return "\n".join([line(names), "-+-".join("-" * w for w in widths)] + [line(r) for r in cells])


def main(argv=None):
    """Command-line entry point: reads the SQL (argument, -f FILE or stdin), runs it, prints the result; returns 0 on success.

    The SQL source is chosen in this order: -f FILE; "-" or no argument with a non-interactive stdin (pipe); the positional
    argument. Surrounding whitespace and trailing semicolons are removed (Trino accepts a single statement without ";").
    Failures exit through SystemExit from run() / _call() with status 1. The row count line goes to stdout in table format;
    for csv/json the truncation notice goes to stderr so the data on stdout stays machine-readable.
    """
    ap = argparse.ArgumentParser(description="Read-only SQL against FakeNex (Trino, Athena dialect)")
    ap.add_argument("sql", nargs="?", help='SQL text, or "-" to read it from stdin')
    ap.add_argument("-f", "--file", help="read the SQL from a file")
    ap.add_argument("--format", choices=["table", "csv", "json"], default="table")
    ap.add_argument("--max-rows", type=int, default=50, help="rows to print (default 50; keeps the output small)")
    ap.add_argument("--width", type=int, default=120, help="max characters per cell in table format (0 = no limit)")
    # Flags win over the environment variables, which win over the built-in defaults.
    ap.add_argument("--url", default=os.environ.get("FAKENEX_URL", DEFAULT_URL))
    # "alumno" is the shared default identity of this client, of the Jupyter q() helper and of the docs' examples.
    ap.add_argument("--user", default=os.environ.get("FAKENEX_USER", "alumno"))
    a = ap.parse_args(argv)
    if a.file:
        sql = open(a.file, encoding="utf-8").read()
    # Without an argument, a piped stdin is read; with a terminal (interactive) stdin the usage error below is shown instead.
    elif a.sql == "-" or (a.sql is None and not sys.stdin.isatty()):
        sql = sys.stdin.read()
    elif a.sql:
        sql = a.sql
    else:
        ap.error("give a SQL text, -f FILE, or pipe it through stdin")
    sql = sql.strip().rstrip(";")
    # Print UTF-8 even on consoles with another default encoding (Windows code pages), for accents and the "…" marker.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    names, rows, truncated = run(sql, a.url, a.user, a.max_rows)
    print(render(names, rows, a.format, a.width))
    # The footer tells a reader (often an LLM) that the output was cut and how to avoid it.
    if a.format == "table":
        print("\n(%d row%s%s)" % (len(rows), "" if len(rows) == 1 else "s", ", truncated: more rows exist, use LIMIT or aggregate" if truncated else ""))
    elif truncated:
        print("truncated at %d rows" % a.max_rows, file=sys.stderr)
    return 0


# Run as a script (python fakenex_query.py ... or python /tmp/tool.txt ...); importing it (tests) does not execute anything.
if __name__ == "__main__":
    sys.exit(main())
