"""Compatibility layer in front of Trino's POST /v1/statement.

The context document (the source of truth for FakeNex) writes the nested-text pattern as

    CROSS JOIN UNNEST(cr.sections) AS u(sec)                                 -- then sec.section_id, sec.section_text
    CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(sec, section_pos)

and also refers to bare `section_id` after the UNNEST. Plain Trino 483 expands an array(row) into one column per field, so the
single-name alias list is rejected. This module rewrites exactly those forms (and only those) before the query reaches Trino:

    UNNEST(X) AS u(sec)  ->  UNNEST(transform(X, e -> ROW(e, e.section_id, e.section_index, e.section_text)))
                             AS u(sec, section_id, section_index, section_text)

so `sec` is the whole row AND the fields are available by name. Other forms (`AS sec`, an alias list with all the fields) are left
untouched, as is everything inside string literals, quoted identifiers and comments.
"""
import http.client
import http.server
import re
import socketserver
import threading

SHIM_PORT = 8082
UPSTREAM = ("127.0.0.1", 8081)
MAX_BODY = 1024 * 1024
FIELDS = ("section_id", "section_index", "section_text")
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding",
              "upgrade", "content-length"}

_UNNEST = re.compile(
    r"\bUNNEST\s*\(\s*(?P<arr>(?:[A-Za-z_]\w*\s*\.\s*)?sections)\s*\)\s*(?P<ord>WITH\s+ORDINALITY\s+)?(?:AS\s+)?"
    r"(?P<alias>[A-Za-z_]\w*)\s*\(\s*(?P<cols>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*\)", re.IGNORECASE)


def _mask(sql):
    """Same-length copy of `sql` with string literals, quoted identifiers and comments blanked out."""
    out = list(sql)
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in ("'", '"'):
            j = i + 1
            while j < n:
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:  # doubled quote = escaped quote
                        j += 2
                        continue
                    break
                j += 1
            end = min(j + 1, n)
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            end = n if j < 0 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            end = n if j < 0 else j + 2
        else:
            i += 1
            continue
        for k in range(i, end):
            if out[k] != "\n":
                out[k] = " "
        i = end
    return "".join(out)


def rewrite_sql(sql):
    """Returns `sql` with the documented UNNEST(…sections) alias forms made valid for Trino; unchanged if none is present."""
    masked = _mask(sql)
    pieces, last = [], 0
    for m in _UNNEST.finditer(masked):
        cols = [c.strip() for c in m.group("cols").split(",")]
        ordinality = bool(m.group("ord"))
        if len(cols) != (2 if ordinality else 1):
            continue  # an alias list that already names every field (or something else): valid as written
        if any(c.lower() in FIELDS for c in cols) or (ordinality and cols[0].lower() == cols[1].lower()):
            continue
        arr = sql[m.start("arr"):m.end("arr")]
        e = "fnx_e"
        row = ", ".join([e] + ["%s.%s" % (e, f) for f in FIELDS])
        names = ", ".join([cols[0]] + list(FIELDS) + ([cols[1]] if ordinality else []))
        new = "UNNEST(transform(%s, %s -> ROW(%s))) %sAS %s(%s)" % (arr, e, row, "WITH ORDINALITY " if ordinality else "", m.group("alias"), names)
        pieces.append(sql[last:m.start()])
        pieces.append(new)
        last = m.end()
    if not pieces:
        return sql
    pieces.append(sql[last:])
    return "".join(pieces)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream = UPSTREAM
    hook = None
    host_override = None

    def log_message(self, *args):
        pass

    def _reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        """Request body bytes, or None after replying with an error. Supports Content-Length and chunked bodies."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                size = int(self.rfile.readline(64).split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):  # optional trailers
                        pass
                    return data
                if len(data) + size > MAX_BODY:
                    self._reply(413, b"query too large")
                    return None
                data += self.rfile.read(size)
                self.rfile.readline(8)  # CRLF after the chunk
        length = self.headers.get("Content-Length")
        if length is None:
            self._reply(411, b"Content-Length required")
            return None
        if int(length) > MAX_BODY:
            self._reply(413, b"query too large")
            return None
        return self.rfile.read(int(length))

    def do_POST(self):
        body = self._read_body()
        if body is None:
            return
        generated = 0
        if not self.headers.get("Content-Encoding"):
            try:
                sql = rewrite_sql(body.decode("utf-8"))
                if self.hook is not None and self.path.rstrip("/") == "/v1/statement":
                    res = self.hook.augment(sql)
                    sql, generated = res.sql, res.generated
                body = sql.encode("utf-8")
            except UnicodeDecodeError:
                pass
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        if self.host_override:  # tests only: the public Host must be kept in production so Trino builds correct nextUri values
            headers["Host"] = self.host_override
        try:
            up = self.upstream
            conn = (http.client.HTTPSConnection if len(up) > 2 and up[2] else http.client.HTTPConnection)(up[0], up[1], timeout=300)
            conn.request("POST", self.path, body, headers)
            resp = conn.getresponse()
            data = resp.read()
            out = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP]
            conn.close()
        except OSError:
            return self._reply(502, b"upstream unavailable")
        self.send_response(resp.status, resp.reason)
        for k, v in out:
            self.send_header(k, v)
        if generated:
            self.send_header("X-FakeNex-Generated-Cases", str(generated))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(port=SHIM_PORT, upstream=UPSTREAM, hook=None, host_override=None):
    """Binds 127.0.0.1:port (raises if it cannot) and serves in a daemon thread. Returns the server.

    `hook` (optional) has `augment(sql) -> object with .sql and .generated`; it sees every POST /v1/statement after the UNNEST rewrite.
    """
    handler = type("Handler", (_Handler,), {"upstream": upstream, "hook": hook, "host_override": host_override})
    server = _Server(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
