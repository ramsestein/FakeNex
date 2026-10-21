#!/usr/bin/env python3
"""Read-only SQL client for FakeNex (Trino HTTP API). Standard library only: copy this single file anywhere.

  python fakenex_query.py "SELECT count(*) FROM datascope_gestor_prod.episodes"
  python fakenex_query.py -f consulta.sql --format csv
  echo "SHOW TABLES" | python fakenex_query.py -

Environment: FAKENEX_URL (default https://fakenex.sliplane.app), FAKENEX_USER (default alumno).
The server enforces read-only access; this client only sends the query and prints the result.
Run every query for real: never invent or simulate results. If the network is blocked (sandbox), ask the user for access to fakenex.sliplane.app:443.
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

DEFAULT_URL = "https://fakenex.sliplane.app"
CATALOG = "awsdatacatalog"
SCHEMA = "datascope_gestor_prod"


NETWORK_HINT = (
    "\nThis is almost always a sandbox / network restriction, NOT a FakeNex failure.\n"
    "DO NOT invent, estimate or simulate results, and do not replace FakeNex with another database.\n"
    "Ask the user to allow HTTPS (port 443) to fakenex.sliplane.app, or to approve this command / run it outside the sandbox, then retry.\n"
    "If that is impossible, report the query as 'NOT EXECUTED: no access to FakeNex' and give no figures.\n"
    "(Es casi seguro un bloqueo de red del sandbox, no un fallo de FakeNex: pide permiso al usuario para fakenex.sliplane.app:443 y NO inventes resultados.)"
)


def _call(req, timeout):
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as exc:
        hint = NETWORK_HINT if exc.code in (403, 407, 451) else ""  # a proxy / firewall answering instead of FakeNex
        raise SystemExit("ERROR: HTTP %s from the server%s" % (exc.code, hint))
    except (urllib.error.URLError, OSError) as exc:  # OSError covers timeouts and resets raised while reading the body
        raise SystemExit("ERROR: cannot reach the server (%s)%s" % (getattr(exc, "reason", exc), NETWORK_HINT))


def run(sql, url, user, max_rows, timeout=120):
    """Returns (column_names, rows, truncated). Stops (and cancels the query) once max_rows+1 rows were received."""
    headers = {"X-Trino-User": user, "X-Trino-Catalog": CATALOG, "X-Trino-Schema": SCHEMA, "Content-Type": "text/plain; charset=utf-8"}
    for attempt in range(10):  # right after a deploy the server answers "still initializing" for a while
        res = _call(urllib.request.Request(url.rstrip("/") + "/v1/statement", sql.encode("utf-8"), headers), timeout)
        if "initializing" in res.get("error", {}).get("message", "") and attempt < 9:
            time.sleep(6)
            continue
        break
    names, rows = [], []
    while True:
        if "error" in res:
            raise SystemExit("ERROR: " + res["error"]["message"])
        if res.get("columns") and not names:
            names = [c["name"] for c in res["columns"]]
        rows += res.get("data", [])
        nxt = res.get("nextUri")
        if len(rows) > max_rows:
            if nxt:
                try:
                    urllib.request.urlopen(urllib.request.Request(nxt, method="DELETE", headers=headers), timeout=15)
                except Exception:
                    pass
            return names, rows[:max_rows], True
        if not nxt:
            return names, rows, False
        time.sleep(0.1)
        res = _call(urllib.request.Request(nxt, headers=headers), timeout)


def _cell(value, width):
    text = "" if value is None else (json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value))
    text = text.replace("\n", " ").replace("\r", " ")
    return text if width <= 0 or len(text) <= width else text[: width - 1] + "…"


def render(names, rows, fmt="table", width=120):
    if fmt == "json":
        return json.dumps([dict(zip(names, r)) for r in rows], ensure_ascii=False, indent=1, default=str)
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(names)
        w.writerows([["" if v is None else v for v in r] for r in rows])
        return buf.getvalue().rstrip("\n")
    cells = [[_cell(v, width) for v in r] for r in rows]
    widths = [max([len(n)] + [len(r[i]) for r in cells]) for i, n in enumerate(names)]
    line = lambda vals: " | ".join(v.ljust(widths[i]) for i, v in enumerate(vals))
    return "\n".join([line(names), "-+-".join("-" * w for w in widths)] + [line(r) for r in cells])


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only SQL against FakeNex (Trino, Athena dialect)")
    ap.add_argument("sql", nargs="?", help='SQL text, or "-" to read it from stdin')
    ap.add_argument("-f", "--file", help="read the SQL from a file")
    ap.add_argument("--format", choices=["table", "csv", "json"], default="table")
    ap.add_argument("--max-rows", type=int, default=50, help="rows to print (default 50; keeps the output small)")
    ap.add_argument("--width", type=int, default=120, help="max characters per cell in table format (0 = no limit)")
    ap.add_argument("--url", default=os.environ.get("FAKENEX_URL", DEFAULT_URL))
    ap.add_argument("--user", default=os.environ.get("FAKENEX_USER", "alumno"))
    a = ap.parse_args(argv)
    if a.file:
        sql = open(a.file, encoding="utf-8").read()
    elif a.sql == "-" or (a.sql is None and not sys.stdin.isatty()):
        sql = sys.stdin.read()
    elif a.sql:
        sql = a.sql
    else:
        ap.error("give a SQL text, -f FILE, or pipe it through stdin")
    sql = sql.strip().rstrip(";")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    names, rows, truncated = run(sql, a.url, a.user, a.max_rows)
    print(render(names, rows, a.format, a.width))
    if a.format == "table":
        print("\n(%d row%s%s)" % (len(rows), "" if len(rows) == 1 else "s", ", truncated: more rows exist, use LIMIT or aggregate" if truncated else ""))
    elif truncated:
        print("truncated at %d rows" % a.max_rows, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
