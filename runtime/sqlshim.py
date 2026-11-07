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

Where this module sits in the request path
------------------------------------------
Client -> Caddy (public port, runtime/launch.py's Caddyfile) -> only `POST /v1/statement` is sent here (127.0.0.1:SHIM_PORT) ->
rewrite_sql -> optional hook (cohort.Augmenter.augment: may grow the warehouse, returns the SQL unchanged) -> the same POST, same path
and headers, to Trino (127.0.0.1:8081) -> Trino's response relayed to Caddy. Every other request (GET of nextUri pages, DELETE,
/v1/info...) goes from Caddy straight to Trino and never reaches this module, so after the first response the client talks to Trino
directly. nextUri is not rewritten: the client's Host header (and Caddy's X-Forwarded-* headers, honoured by Trino through
http-server.process-forwarded=true) are passed through so that Trino itself builds public nextUri values.

Rewrite algorithm (rewrite_sql)
-------------------------------
1. `_mask` produces a same-length copy of the SQL with string literals, double-quoted identifiers and comments replaced by spaces
   (newlines kept), so positions in the copy are positions in the original.
2. The `_UNNEST` regex is run over the masked copy; text inside literals / quoted identifiers / comments can therefore never match,
   and a match that needs a quoted name does not match either.
3. A match is rewritten only when its alias list has exactly one name (two with WITH ORDINALITY) and none of the names collides with
   section_id / section_index / section_text (nor, with ordinality, with each other). The replacement is built from slices of the
   ORIGINAL text (the array expression and the alias names are unquoted identifiers, identical in both copies), and everything outside
   the matches is copied byte for byte. No match -> the very same string object is returned.

HTTP proxy
----------
ThreadingMixIn server (one daemon thread per connection), HTTP/1.1 keep-alive towards Caddy, bound to 127.0.0.1 only. The request
body (Content-Length or chunked, at most MAX_BODY) is read completely, decoded as UTF-8, rewritten, passed to the hook, re-encoded and
sent upstream with a new Content-Length; bodies with a Content-Encoding, or that are not valid UTF-8, are forwarded as received (no
rewrite, no hook). The upstream response is read completely and relayed with its status, reason and headers (hop-by-hop ones and
Content-Length removed and recomputed), plus X-FakeNex-Generated-Cases when the hook generated patients. Errors: 411 without a length,
413 above MAX_BODY, 502 when the upstream connection fails (OSError). The hook runs synchronously, so a growth delays this response.

Constants and configuration
---------------------------
SHIM_PORT 8082 (launch.py passes the same value), UPSTREAM Trino at 127.0.0.1:8081, MAX_BODY 1 MiB (Caddy is configured with
request_buffers 1MB for this route), FIELDS of the sections row type, HOP_BY_HOP headers. No environment variables are read here;
launch.py decides whether a hook is installed (FAKENEX_COMPLETE).
"""
import http.client
import http.server
import re
import socketserver
import threading

SHIM_PORT = 8082  # loopback port Caddy proxies POST /v1/statement to (launch.SHIM_PORT)
UPSTREAM = ("127.0.0.1", 8081)  # Trino's internal HTTP port; a third element, when truthy, selects HTTPS
MAX_BODY = 1024 * 1024  # 1 MiB: largest SQL text accepted (larger bodies get 413)
FIELDS = ("section_id", "section_index", "section_text")  # fields of clinical_reports_gestor.sections' row type, in order
# Headers that describe one hop and are not forwarded (RFC 7230 6.1), plus content-length, which is recomputed because the body may change.
# Header names listed inside a Connection header are not removed (only these fixed names are).
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding",
              "upgrade", "content-length"}

# Matched against the MASKED text, case-insensitively. Groups:
#   \bUNNEST\s*\(\s*                    the keyword as a whole word (not my_unnest), its opening parenthesis
#   arr   (?:[A-Za-z_]\w*\s*\.\s*)?sections   `sections` with at most one unquoted qualifier (cr.sections, sections, r . sections);
#                                     a quoted name ("cr"."sections"), a 3-part name or any expression around it does not match
#   \s*\)                               the array must be UNNEST's only argument
#   ord   WITH\s+ORDINALITY\s+          optional
#   (?:AS\s+)?                          optional AS
#   alias [A-Za-z_]\w*                  the relation alias, unquoted. Because AS is optional and a quoted alias is blanked by _mask,
#                                     `AS "u"(sec)` matches with the word AS itself as the alias
#   \s*\(\s*cols\s*\)                   the column alias list: one or more unquoted identifiers separated by commas
_UNNEST = re.compile(
    r"\bUNNEST\s*\(\s*(?P<arr>(?:[A-Za-z_]\w*\s*\.\s*)?sections)\s*\)\s*(?P<ord>WITH\s+ORDINALITY\s+)?(?:AS\s+)?"
    r"(?P<alias>[A-Za-z_]\w*)\s*\(\s*(?P<cols>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*\)", re.IGNORECASE)


def _mask(sql):
    """Same-length copy of `sql` with string literals, quoted identifiers and comments blanked out.

    Recognised, scanning left to right: '...' and "..." (a doubled quote inside is an escaped quote; an unterminated one runs to the
    end), `-- ...` up to (not including) the end of the line, and `/* ... */` (not nested, as in Trino; unterminated runs to the end).
    Every character of those spans except newlines becomes a space, so offsets and line numbers are preserved. Prefixed literals such
    as X'..' or U&'..' are blanked from their quote on.
    """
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
            end = min(j + 1, n)  # include the closing quote (or stop at the end of an unterminated literal)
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
    """Returns `sql` with the documented UNNEST(…sections) alias forms made valid for Trino; unchanged if none is present.

    Each eligible match (see the module docstring) is replaced by
    `UNNEST(transform(<arr>, fnx_e -> ROW(fnx_e, fnx_e.section_id, fnx_e.section_index, fnx_e.section_text))) [WITH ORDINALITY ]AS
    <alias>(<name>, section_id, section_index, section_text[, <ordinality name>])`. The whole matched span is replaced, so a comment
    written between UNNEST and the alias list disappears. The output is idempotent: the rewritten form does not match again (the
    array is no longer a bare `sections`). Several UNNESTs are rewritten independently; two of them in one FROM both expose
    section_id / section_index / section_text, so a bare reference to those names is then ambiguous.
    """
    masked = _mask(sql)
    pieces, last = [], 0  # output fragments; `last` = end of the previous rewritten match in the original text
    for m in _UNNEST.finditer(masked):
        cols = [c.strip() for c in m.group("cols").split(",")]
        ordinality = bool(m.group("ord"))
        if len(cols) != (2 if ordinality else 1):
            continue  # an alias list that already names every field (or something else): valid as written
        # a user name equal to a field would duplicate a column name; so would two equal ordinality names
        if any(c.lower() in FIELDS for c in cols) or (ordinality and cols[0].lower() == cols[1].lower()):
            continue
        arr = sql[m.start("arr"):m.end("arr")]  # the original spelling (case, spaces) of the array expression
        e = "fnx_e"  # lambda variable of transform()
        row = ", ".join([e] + ["%s.%s" % (e, f) for f in FIELDS])
        names = ", ".join([cols[0]] + list(FIELDS) + ([cols[1]] if ordinality else []))  # the ordinality column comes last
        new = "UNNEST(transform(%s, %s -> ROW(%s))) %sAS %s(%s)" % (arr, e, row, "WITH ORDINALITY " if ordinality else "", m.group("alias"), names)
        pieces.append(sql[last:m.start()])
        pieces.append(new)
        last = m.end()
    if not pieces:
        return sql
    pieces.append(sql[last:])
    return "".join(pieces)


class _Handler(http.server.BaseHTTPRequestHandler):
    """Request handler of the proxy. `start` creates a subclass whose class attributes carry the configuration:
    `upstream` (host, port[, https]), `hook` (object with augment(sql), or None) and `host_override` (tests only)."""
    protocol_version = "HTTP/1.1"  # keep-alive with Caddy; every response carries an explicit Content-Length
    upstream = UPSTREAM
    hook = None
    host_override = None

    def log_message(self, *args):
        """Access logging is switched off (BaseHTTPRequestHandler would write one stderr line per request)."""
        pass

    def _reply(self, status, body=b"", headers=()):
        """Sends a complete response generated by the proxy itself (errors). The connection stays keep-alive; when the request body was
        not read (411 / 413), its bytes are still pending on the connection."""
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        """Request body bytes, or None after replying with an error. Supports Content-Length and chunked bodies.

        Chunked: each size line is read with readline(64), chunk extensions after ';' ignored, trailers read and discarded; 413 as soon
        as the total would exceed MAX_BODY. Content-Length: 411 when missing, 413 above MAX_BODY. A malformed size or length raises
        ValueError, which reaches socketserver: it prints a traceback and closes the connection without a response.
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                size = int(self.rfile.readline(64).split(b";")[0].strip() or b"0", 16)  # hex size; an empty line counts as 0 (end)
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
        """Proxies one POST: body -> rewrite_sql -> hook (only for path /v1/statement) -> Trino -> response back to the client.

        Request headers: copied except HOP_BY_HOP, through a dict, so a header name sent on several lines (e.g. one X-Trino-Session or
        X-Trino-Prepared-Statement line per value) is forwarded with its LAST value only; Host is kept (Trino uses it for nextUri).
        http.client adds Content-Length for the new body. Upstream: new connection per request, 300 s socket timeout, same path (query
        string included). Response: status, reason and every non-hop-by-hop header in order (repeated headers preserved), then this
        server's own Server and Date headers (added by send_response), X-FakeNex-Generated-Cases when the hook generated patients,
        and the recomputed Content-Length. Failure modes: OSError towards the upstream -> 502; other exceptions (e.g. an
        http.client.HTTPException) are not caught here and the connection is dropped. The hook is expected not to raise
        (cohort.Augmenter.augment catches everything).
        """
        body = self._read_body()
        if body is None:
            return
        generated = 0
        if not self.headers.get("Content-Encoding"):  # a compressed body cannot be read as SQL: forwarded as received
            try:
                sql = rewrite_sql(body.decode("utf-8"))
                if self.hook is not None and self.path.rstrip("/") == "/v1/statement":  # exact path: a query string skips the hook
                    res = self.hook.augment(sql)
                    sql, generated = res.sql, res.generated
                body = sql.encode("utf-8")
            except UnicodeDecodeError:
                pass  # not UTF-8: forwarded untouched, no rewrite, no hook
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        if self.host_override:  # tests only: the public Host must be kept in production so Trino builds correct nextUri values
            headers["Host"] = self.host_override
        try:
            up = self.upstream
            conn = (http.client.HTTPSConnection if len(up) > 2 and up[2] else http.client.HTTPConnection)(up[0], up[1], timeout=300)
            conn.request("POST", self.path, body, headers)
            resp = conn.getresponse()
            data = resp.read()  # Trino's first statement response is small JSON: buffered, not streamed
            out = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP]
            conn.close()
        except OSError:
            return self._reply(502, b"upstream unavailable")
        self.send_response(resp.status, resp.reason)
        for k, v in out:
            self.send_header(k, v)
        if generated:
            self.send_header("X-FakeNex-Generated-Cases", str(generated))  # number of patients this statement added
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """HTTP server with one thread per connection; threads are daemons (they do not keep the process alive) and the port can be
    re-bound right after a restart (SO_REUSEADDR). The number of threads is not limited."""
    daemon_threads = True
    allow_reuse_address = True


def start(port=SHIM_PORT, upstream=UPSTREAM, hook=None, host_override=None):
    """Binds 127.0.0.1:port (raises if it cannot) and serves in a daemon thread. Returns the server.

    `hook` (optional) has `augment(sql) -> object with .sql and .generated`; it sees every POST /v1/statement after the UNNEST rewrite.
    `port=0` binds an ephemeral port (tests read it from server.server_address). `host_override` replaces the Host header sent
    upstream (tests only). Stop with server.shutdown().
    """
    handler = type("Handler", (_Handler,), {"upstream": upstream, "hook": hook, "host_override": host_override})
    server = _Server(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
