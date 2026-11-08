#!/usr/bin/env python3
"""Read-only SQL client for FakeNex (Trino HTTP API). Standard library only: copy this single file anywhere.

  python fakenex_query.py "SELECT count(*) FROM datascope_gestor_prod.episodes"
  python fakenex_query.py -f consulta.sql --format csv
  echo "SHOW TABLES" | python fakenex_query.py -

Environment: FAKENEX_URL (default https://fakenex.sliplane.app), FAKENEX_USER (default: a new random "alumno-xxxxxxxx" on every
run, so other people cannot see or cancel your queries; set it to keep one name across runs).
The server enforces read-only access; this client only sends the query and prints the result.
Run every query for real: never invent or simulate results. If the network is blocked (sandbox), ask the user for access to fakenex.sliplane.app:443.

How it works (Trino client protocol, HTTP + JSON):
  1. POST <url>/v1/statement with the SQL as the body and the X-Trino-User / -Catalog / -Schema headers. On FakeNex, Caddy sends
     this request to the SQL shim (UNNEST rewrite, possible cohort growth) and then to Trino; the answer carries a nextUri. The POST
     may wait for a cohort growth on the server, so it gets a long timeout (POST_TIMEOUT); every other request gets PAGE_TIMEOUT.
  2. GET each nextUri in turn; every page may carry "columns", a batch of "data" rows, an "error", and the next nextUri.
     The query is finished when a page has no nextUri.
  3. When more than --max-rows rows have arrived, the remaining query is cancelled with DELETE <nextUri> and the output is marked
     as truncated. Ctrl-C cancels the query the same way.
  Right after a deploy Trino answers "still initializing" (on the POST or on the first nextUri page); the whole query is then
  submitted again, up to 10 times 6 s apart.
Errors: a SQL error ends the program with "ERROR: <Trino message>" on stderr and exit status 1; HTTP errors and connection
problems also exit with status 1, and connection problems (plus HTTP 403/407/451 and answers that are not Trino JSON, such as an
HTML page from a proxy) add NETWORK_HINT, which tells an LLM agent to ask for network access instead of inventing results. A
timeout while waiting for an answer the server already accepted is reported without that hint (the server is reachable and the
query may still be running there). Ctrl-C exits with status 130.
Where it sits: the Dockerfile serves a verbatim copy of this file at GET /tool; docs/CONECTAR.md and docs/SKILL.md describe its use;
tests/test_fakenex_query.py covers rendering, the protocol loop and the error messages; the image CI job runs the downloaded copy once.
"""
import argparse
import csv
import http.client
import io
import json
import os
import secrets
import socket
import sys
import time
import urllib.error
import urllib.request

# Public FakeNex service (Sliplane, TLS on 443). Overridden by --url or FAKENEX_URL (CI uses http://localhost:8080).
DEFAULT_URL = "https://fakenex.sliplane.app"
# Default catalog/schema sent with every request, so unqualified table names resolve like in Athena.
CATALOG = "awsdatacatalog"
SCHEMA = "datascope_gestor_prod"
# Socket timeouts in seconds. The POST is answered only after the server's cohort growth (budget 150 s, plus waiting for another
# growth to finish) and the SQL shim waits up to 300 s for Trino, so the client waits longer than both; nextUri pages are answered
# by Trino within about a second.
POST_TIMEOUT = 330
PAGE_TIMEOUT = 120
# Submissions of a query while the server answers "still initializing" (6 s apart, about one minute in total).
INIT_ATTEMPTS = 10


# Appended to connection failures. Written for LLM agents running in sandboxes: they must ask for access instead of making up results.
NETWORK_HINT = (
    "\nThis is almost always a sandbox / network restriction, NOT a FakeNex failure.\n"
    "DO NOT invent, estimate or simulate results, and do not replace FakeNex with another database.\n"
    "Ask the user to allow HTTPS (port 443) to fakenex.sliplane.app, or to approve this command / run it outside the sandbox, then retry.\n"
    "If that is impossible, report the query as 'NOT EXECUTED: no access to FakeNex' and give no figures.\n"
    "(Es casi seguro un bloqueo de red del sandbox, no un fallo de FakeNex: pide permiso al usuario para fakenex.sliplane.app:443 y NO inventes resultados.)"
)


def default_user():
    """FAKENEX_USER when it is set and not empty, else a new random name "alumno-" + 8 hex digits.

    Trino lets every user list and cancel the queries sent under the same name (there is no password), so a name shared by
    everybody would expose each other's SQL; a random name per run keeps them apart."""
    return os.environ.get("FAKENEX_USER") or "alumno-" + secrets.token_hex(4)


def _call(req, timeout):
    """Sends one HTTP request and returns the decoded JSON body; every transport failure ends the program.

    Parameters: `req` is a prepared urllib Request (POST of the SQL or GET of a nextUri); `timeout` is the socket timeout in
    seconds, applied to connecting and to each read (urllib's semantics).
    Returns: the parsed JSON object (a Trino QueryResults page).
    Raises SystemExit (exit status 1, message on stderr) for HTTP errors, unreachable hosts, timeouts, resets and answers that
    are not JSON objects. Side effect: an X-FakeNex-Notice response header is printed on stderr as "NOTICE from FakeNex: ...".
    """
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        raw = resp.read()
        # Set by the SQL proxy on the POST when the server needed to add patients for this query but a growth limit refused it:
        # the result then comes from the existing data only. stderr keeps stdout clean for csv/json output.
        notice = resp.headers.get("X-FakeNex-Notice")
        if notice:
            print("NOTICE from FakeNex: %s" % notice, file=sys.stderr)
    except urllib.error.HTTPError as exc:
        # Trino reports SQL errors inside a 200 JSON page, so a non-2xx status comes from the HTTP layer: the shim (400, 411, 413,
        # 502), Caddy, the platform proxy, or a sandbox proxy. Only the status code is reported, not the body.
        hint = NETWORK_HINT if exc.code in (403, 407, 451) else ""  # a proxy / firewall answering instead of FakeNex
        raise SystemExit("ERROR: HTTP %s from the server%s" % (exc.code, hint))
    except (TimeoutError, socket.timeout):  # socket.timeout is TimeoutError from Python 3.10 on, a separate class before
        # urllib wraps failures to connect or to send in URLError (next branch); a bare timeout means the request was sent and
        # the answer did not arrive in time, e.g. a POST still waiting for a cohort growth. The server is reachable.
        raise SystemExit("ERROR: the server did not answer within %s s; the query may still be running there. Wait a minute and "
                         "run the same query again (a finished cohort growth is kept). Do not invent results." % timeout)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        # DNS, refused, connect timeout (URLError), reset while reading (OSError), a non-HTTP answer (HTTPException)
        raise SystemExit("ERROR: cannot reach the server (%s)%s" % (getattr(exc, "reason", exc), NETWORK_HINT))
    try:
        page = json.loads(raw.decode("utf-8"))
        if not isinstance(page, dict):
            raise ValueError("not an object")
        return page
    except ValueError:  # includes UnicodeDecodeError and json.JSONDecodeError
        # A 200 answer that is not Trino JSON: typically an HTML page from an intercepting proxy or a captive portal.
        ctype = resp.headers.get("Content-Type", "unknown content type")
        raise SystemExit("ERROR: the server's answer is not a Trino answer (%s, starts with %r)%s"
                         % (ctype, raw[:60].decode("utf-8", "replace"), NETWORK_HINT))


def _cancel(uri, headers):
    """Cancels a running query with DELETE <nextUri>; failures are ignored (the server also ends abandoned queries)."""
    try:
        urllib.request.urlopen(urllib.request.Request(uri, method="DELETE", headers=headers), timeout=15).close()
    except Exception:
        pass


def run(sql, url, user, max_rows, timeout=PAGE_TIMEOUT, post_timeout=POST_TIMEOUT):
    """Returns (column_names, rows, truncated). Stops (and cancels the query) once max_rows+1 rows were received.

    Parameters: `sql` statement text; `url` server base URL (scheme://host[:port], a trailing "/" is ignored); `user` sent as
    X-Trino-User (no password: any name is accepted); `max_rows` rows to keep; `timeout` socket timeout of each nextUri request and
    `post_timeout` of the POST, in seconds.
    Returns: column names (from the first page that has them), at most `max_rows` rows as JSON values (lists for arrays and rows),
    and whether more rows existed.
    Side effects: HTTP requests to `url` and to the nextUri links the server returns; a DELETE on the next nextUri to cancel the
    rest of a truncated or interrupted query (its outcome is ignored); sleeps between pages and between retries.
    Retries: when a page carries an error containing "initializing" before any row arrived (Trino accepts the POST while it starts
    and fails the query on the first nextUri page), the query is submitted again, at most INIT_ATTEMPTS times 6 s apart. Any other
    error ends the program at once.
    Ctrl-C (KeyboardInterrupt) while waiting for a page cancels the query on the server, then propagates.
    """
    headers = {"X-Trino-User": user, "X-Trino-Catalog": CATALOG, "X-Trino-Schema": SCHEMA, "Content-Type": "text/plain; charset=utf-8"}
    for attempt in range(INIT_ATTEMPTS):
        res = _call(urllib.request.Request(url.rstrip("/") + "/v1/statement", sql.encode("utf-8"), headers), post_timeout)
        names, rows, nxt = [], [], None
        try:
            while True:
                if "error" in res:
                    msg = res["error"].get("message", "")
                    # The query never ran: the server was still starting. Submit it again (the failed one holds nothing).
                    if "initializing" in msg and not rows and attempt < INIT_ATTEMPTS - 1:
                        break
                    # A failed query: Trino's message (syntax error, Access Denied, memory/time limit...) becomes the exit message.
                    raise SystemExit("ERROR: " + msg)
                # Column metadata appears on the first page that knows the result shape; later pages repeat it.
                if res.get("columns") and not names:
                    names = [c["name"] for c in res["columns"]]
                rows += res.get("data", [])
                nxt = res.get("nextUri")
                # One row more than requested proves that the output is truncated; stop reading and cancel the rest on the
                # server (frees one of the 4 concurrency slots instead of letting the query run to completion).
                if len(rows) > max_rows:
                    if nxt:
                        _cancel(nxt, headers)
                    return names, rows[:max_rows], True
                # No nextUri: the query has finished and every row has been received.
                if not nxt:
                    return names, rows, False
                # Short pause between pages; Trino itself holds each GET for up to about a second while the query runs.
                time.sleep(0.1)
                res = _call(urllib.request.Request(nxt, headers=headers), timeout)
        except KeyboardInterrupt:
            if nxt:
                _cancel(nxt, headers)
            raise
        time.sleep(6)  # "still initializing": wait, then submit again
    raise AssertionError("unreachable: the last attempt either returns or raises")


def unique_names(names):
    """Column names made unique for JSON objects: a repeated name gets "_2", "_3"... (skipping names that already exist).

    The first occurrence keeps its name, so results without repeated names are unchanged."""
    taken, out = set(names), []
    seen = set()
    for n in names:
        if n in seen:
            k = 2
            while "%s_%d" % (n, k) in taken:
                k += 1
            n = "%s_%d" % (n, k)
            taken.add(n)
        seen.add(n)
        out.append(n)
    return out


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
    Notes: in "json" a repeated column name gets a suffix (unique_names), so no value is lost; in "table" and "csv" nested values
    (arrays, rows, maps) are written as JSON; booleans print as True/False in table and csv.
    """
    if fmt == "json":
        keys = unique_names(names)
        return json.dumps([dict(zip(keys, r)) for r in rows], ensure_ascii=False, indent=1, default=str)
    if fmt == "csv":
        buf = io.StringIO()
        # "\n" line endings regardless of the platform; quoting is the csv module's default (only when needed).
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(names)
        w.writerows([["" if v is None else json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in r]
                     for r in rows])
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
    Failures exit through SystemExit from run() / _call() with status 1; Ctrl-C returns 130 after cancelling the query. The row
    count line goes to stdout in table format; for csv/json the truncation notice goes to stderr so the data on stdout stays
    machine-readable.
    """
    ap = argparse.ArgumentParser(description="Read-only SQL against FakeNex (Trino, Athena dialect)")
    ap.add_argument("sql", nargs="?", help='SQL text, or "-" to read it from stdin')
    ap.add_argument("-f", "--file", help="read the SQL from a file")
    ap.add_argument("--format", choices=["table", "csv", "json"], default="table")
    ap.add_argument("--max-rows", type=int, default=50, help="rows to print (default 50; keeps the output small)")
    ap.add_argument("--width", type=int, default=120, help="max characters per cell in table format (0 = no limit)")
    # Flags win over the environment variables, which win over the built-in defaults.
    ap.add_argument("--url", default=os.environ.get("FAKENEX_URL", DEFAULT_URL))
    ap.add_argument("--user", default=None, help="X-Trino-User (default: FAKENEX_USER, else a random alumno-xxxxxxxx per run)")
    a = ap.parse_args(argv)
    user = a.user or default_user()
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
    try:
        names, rows, truncated = run(sql, a.url, user, a.max_rows)
    except KeyboardInterrupt:
        print("interrupted: the query was cancelled on the server (if it had already started)", file=sys.stderr)
        return 130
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
