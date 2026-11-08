"""Compatibility layer in front of Trino's POST /v1/statement.

The context document (the source of truth for FakeNex) writes the nested-text pattern as

    CROSS JOIN UNNEST(cr.sections) AS u(sec)                                 -- then sec.section_id, sec.section_text
    CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(sec, section_pos)

and also refers to bare `section_id` after the UNNEST. Plain Trino 483 expands an array(row) into one column per field, so the
single-name alias list is rejected. This module rewrites exactly those forms (and only those) before the query reaches Trino:

    UNNEST(X) AS u(sec)  ->  UNNEST(transform(X, e -> ROW(e, e.section_id, e.section_index, e.section_text)))
                             AS u(sec, section_id, section_index, section_text)

so `sec` is the whole row AND the fields are available by name. Other forms (`AS sec`, an alias list with all the fields) are left
untouched, as is everything inside string literals, quoted identifiers and comments. Quoted names are accepted wherever the
pattern has a name: UNNEST("cr"."sections") AS "u"("sec") is rewritten like the unquoted spelling.

Where this module sits in the request path
------------------------------------------
Client -> Caddy (public port, runtime/launch.py's Caddyfile) -> only `POST /v1/statement` (with or without a trailing "/") is sent
here (127.0.0.1:SHIM_PORT) -> rewrite_sql -> optional hook (cohort.Augmenter.augment: may grow the warehouse, returns the SQL
unchanged) -> the same POST, same path and headers, to Trino (127.0.0.1:8081) -> Trino's response relayed to Caddy. Every other
request (GET of nextUri pages, DELETE, /v1/info...) goes from Caddy straight to Trino and never reaches this module, so after the
first response the client talks to Trino directly. nextUri is not rewritten: the client's Host header (and Caddy's X-Forwarded-*
headers, honoured by Trino through http-server.process-forwarded=true) are passed through so that Trino itself builds public
nextUri values.

Rewrite algorithm (rewrite_sql)
-------------------------------
1. `_mask` produces a same-length copy of the SQL in which string literals and comments are replaced by spaces and double-quoted
   identifiers keep only their two quote characters (newlines kept), so positions in the copy are positions in the original and
   nothing inside a literal, a quoted name or a comment can match.
2. Every `UNNEST(<name>)` / `UNNEST(<qualifier>.<name>)` is found in the masked copy and its tail parsed: optional WITH ORDINALITY,
   optional AS, an optional relation alias (never a reserved keyword such as ON or AS) and an optional column alias list. Names
   (unquoted or quoted) are read from the ORIGINAL text and compared case-insensitively; only arrays named `sections` count.
3. A `sections` UNNEST whose list has exactly one name (two with WITH ORDINALITY) that does not collide with section_id /
   section_index / section_text (nor, with ordinality, with the other name) is rewritten. The bare field names are added only once
   per FROM clause: when two UNNESTs of sections share a FROM (same parenthesis group and same SELECT), the first one exposes
   section_id / section_index / section_text and the others are rewritten to `UNNEST(transform(X, e -> ROW(e))) AS v(name)` (only
   the row alias, so bare names stay unambiguous). A form that already exposes those names (`AS s`, no alias, or a list naming
   the fields) counts as that first one. The replacement is built from slices of the original text; everything outside the
   rewritten spans is copied byte for byte. No rewrite -> the very same string object is returned.

HTTP proxy
----------
ThreadingMixIn server (one daemon thread per connection), HTTP/1.1 keep-alive towards Caddy, bound to 127.0.0.1 only. The request
body (Content-Length or chunked, at most MAX_BODY) is read completely, decoded as UTF-8, rewritten, passed to the hook, re-encoded and
sent upstream with a new Content-Length; bodies with a Content-Encoding, or that are not valid UTF-8, are forwarded as received (no
rewrite, no hook). Request headers are forwarded line by line in their original order, so repeated names (one X-Trino-Session or
X-Trino-Prepared-Statement line per value, as JDBC sends them) all reach Trino; the client time limits listed in
DROPPED_SESSION_PROPERTIES are removed from X-Trino-Session first. The upstream response is read completely and relayed with its
status, reason and headers (hop-by-hop ones and Content-Length removed and recomputed; Trino's own Date and Server, no second copy
from this proxy), plus X-FakeNex-Generated-Cases when the hook generated patients. Errors: 411 without a length, 413 above MAX_BODY,
400 for a malformed length or chunked body (these three close the connection, because the rest of the body was not read), 502 when
the upstream connection fails or its answer is not HTTP. The hook runs synchronously, so a growth delays this response.

Constants and configuration
---------------------------
SHIM_PORT 8082 (launch.py passes the same value), UPSTREAM Trino at 127.0.0.1:8081, MAX_BODY 1 MiB (Caddy is configured with
request_buffers 1MB for this route), FIELDS of the sections row type, HOP_BY_HOP headers, DROPPED_SESSION_PROPERTIES, RESERVED
keywords. No environment variables are read here; launch.py decides whether a hook is installed (FAKENEX_COMPLETE).
"""
import http.client
import http.server
import re
import socket
import socketserver
import threading
import time
import urllib.parse

SHIM_PORT = 8082  # loopback port Caddy proxies POST /v1/statement to (launch.SHIM_PORT)
UPSTREAM = ("127.0.0.1", 8081)  # Trino's internal HTTP port; a third element, when truthy, selects HTTPS
MAX_BODY = 1024 * 1024  # 1 MiB: largest SQL text accepted (larger bodies get 413)
FIELDS = ("section_id", "section_index", "section_text")  # fields of clinical_reports_gestor.sections' row type, in order
# Headers that describe one hop and are not forwarded (RFC 7230 6.1), plus content-length, which is recomputed because the body may
# change, and expect, because this server already answered "100 Continue" itself (BaseHTTPRequestHandler) before reading the body.
# Header names listed inside a Connection header are not removed (only these fixed names are).
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding",
              "upgrade", "content-length", "expect"}
# Session properties removed from X-Trino-Session before forwarding. trino/etc/rules.json denies every session property (a client
# could otherwise lift the 10-minute limits or overcommit memory), but the Trino JDBC driver sends query_max_run_time on its own
# whenever an application calls Statement.setQueryTimeout(); dropping these two keeps such clients working, and the server's own
# limits (query.max-run-time / query.max-execution-time = 10 min) apply instead of the requested value.
DROPPED_SESSION_PROPERTIES = {"query_max_run_time", "query_max_execution_time"}
# Trino's reserved keywords (docs, "Reserved keywords"): an unquoted relation alias can never be one of them, so after an UNNEST
# such a word starts the next clause (ON (...), WHERE, CROSS JOIN...) instead of naming the relation.
RESERVED = frozenset("""alter and as between by case cast constraint create cross cube current_catalog current_date current_path
    current_role current_schema current_time current_timestamp current_user deallocate delete describe distinct drop else end escape
    except execute exists extract false for from full group grouping having in inner insert intersect into is join json_array
    json_exists json_object json_query json_table json_value left like listagg localtime localtimestamp natural normalize not null
    on or order outer prepare recursive right rollup select skip table then trim true uescape union unnest using values when where
    with""".split())
# After a 400/411/413 the unread rest of the request body is drained (at most this many bytes, for at most this many seconds) after
# the response and before the socket is closed, so the client receives the error instead of a TCP reset ("lingering close").
LINGER_BYTES = 2 * MAX_BODY
LINGER_SECONDS = 2.0

# One SQL name in the MASKED text: an unquoted identifier, or a double-quoted one (its content is blanked by _mask, so `[^"]*` is
# exactly the quoted interior). Names are compared through _name(), never on the masked text.
_IDENT = r'(?:[A-Za-z_]\w*|"[^"]*")'
# Matched against the MASKED text, case-insensitively. Groups:
#   \bUNNEST\s*\(\s*                    the keyword as a whole word (not my_unnest), its opening parenthesis
#   qual  (?:IDENT\s*\.\s*)?            at most one qualifier (cr.sections, r . sections, "cr"."sections"); a 3-part name or any
#                                       expression around the array does not match
#   name  IDENT                         the array name; rewrite_sql keeps the match only when it is `sections`
#   \s*\)                               the array must be UNNEST's only argument
_HEAD = re.compile(r"\bUNNEST\s*\(\s*(?:(?P<qual>%s)\s*\.\s*)?(?P<name>%s)\s*\)" % (_IDENT, _IDENT), re.IGNORECASE)
# The tail after the head, matched in this order at the position where the previous piece ended:
_ORD = re.compile(r"\s*WITH\s+ORDINALITY\b", re.IGNORECASE)  # optional WITH ORDINALITY
_ALIAS = re.compile(r"\s*(?:AS\b)?\s*(?P<alias>%s)" % _IDENT, re.IGNORECASE)  # optional AS + relation alias (checked vs RESERVED)
_COLS = re.compile(r"\s*\(\s*(?P<cols>%s(?:\s*,\s*%s)*)\s*\)" % (_IDENT, _IDENT))  # column alias list: names separated by commas
_ONE = re.compile(_IDENT)
# Tokens that delimit FROM clauses for _scope_keys: parentheses and the SELECT keyword.
_SCOPE = re.compile(r"[()]|\bSELECT\b", re.IGNORECASE)
_HEX = re.compile(rb"[0-9A-Fa-f]{1,8}")  # chunk size: hex digits only (int(x, 16) would also accept "0x", "+", "-" and "_")
_DIGITS = re.compile(r"[0-9]{1,12}")  # Content-Length: ASCII digits only (no sign, no exponent, no Unicode digits)


def _mask(sql):
    """Same-length copy of `sql` with string literals and comments blanked out and quoted identifiers reduced to their quotes.

    Recognised, scanning left to right: '...' and "..." (a doubled quote inside is an escaped quote; an unterminated one runs to the
    end), `-- ...` up to (not including) the end of the line, and `/* ... */` (not nested, as in Trino; unterminated runs to the end).
    Every character of those spans except newlines becomes a space, so offsets and line numbers are preserved; a terminated "..."
    identifier keeps its opening and closing quote, so the UNNEST pattern can see that a (quoted) name stands there. Prefixed
    literals such as X'..' or U&'..' are blanked from their quote on.
    """
    out = list(sql)
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        closed = False
        if c in ("'", '"'):
            j = i + 1
            while j < n:
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:  # doubled quote = escaped quote
                        j += 2
                        continue
                    break
                j += 1
            closed = j < n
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
        if c == '"' and closed:  # keep the delimiters of a quoted identifier (its content stays blank)
            out[i] = out[end - 1] = '"'
        i = end
    return "".join(out)


def _name(token):
    """Canonical (lower-case) name of one identifier token of the original text: "Sec""x" -> sec"x, Sections -> sections.

    Trino folds every identifier, quoted or not, to lower case, so both spellings compare equal."""
    if token.startswith('"'):
        return token[1:-1].replace('""', '"').lower()
    return token.lower()


def _scope_keys(masked, positions):
    """{position: FROM-clause key} for the given positions of the masked text.

    The key is (offset of the innermost enclosing "(" or -1 at the top level, number of SELECT keywords already seen directly at that
    level). Two UNNESTs share a FROM clause when their keys are equal: a subquery or CTE body is another parenthesis group, and the
    branches of a UNION / INTERSECT / EXCEPT start with another SELECT. A parenthesised join `FROM (a CROSS JOIN UNNEST(...))` is
    seen as a separate group too (not distinguished from a subquery).
    """
    keys, wanted, k = {}, sorted(positions), 0
    stack = [[-1, 0]]  # [offset of the group's "(", SELECT keywords seen in it]
    for m in _SCOPE.finditer(masked):
        while k < len(wanted) and wanted[k] < m.start():
            keys[wanted[k]] = tuple(stack[-1])
            k += 1
        tok = m.group()
        if tok == "(":
            stack.append([m.start(), 0])
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1][1] += 1
    for p in wanted[k:]:
        keys[p] = tuple(stack[-1])
    return keys


def _parse(sql, masked, m):
    """Parses one `_HEAD` match whose array is `sections`; returns a dict describing that UNNEST, or None for another array.

    Keys: start/end (span that a rewrite replaces), arr (original spelling of the array expression), ord (WITH ORDINALITY present),
    alias (original spelling or None), cols (original spellings, [] without a list), candidate (rewrite needed: one name, two with
    ordinality, no clash) and exposes (the UNNEST as written already makes section_id / section_index / section_text visible).
    """
    if _name(sql[m.start("name"):m.end("name")]) != "sections":
        return None
    end = m.end()
    ordm = _ORD.match(masked, end)
    if ordm:
        end = ordm.end()
    alias, cols = None, []
    am = _ALIAS.match(masked, end)
    if am and not (am.group("alias")[0] != '"' and am.group("alias").lower() in RESERVED):
        alias = sql[am.start("alias"):am.end("alias")]
        end = am.end()
        cm = _COLS.match(masked, end)
        if cm:
            # positions found in the masked copy, spellings taken from the original (quoted names keep their content)
            cols = [sql[t.start():t.end()] for t in _ONE.finditer(masked, cm.start("cols"), cm.end("cols"))]
            end = cm.end()
    names = [_name(c) for c in cols]
    want = 2 if ordm else 1
    clash = any(n in FIELDS for n in names) or (len(names) == 2 and names[0] == names[1])
    start_arr = m.start("qual") if m.group("qual") else m.start("name")
    return {"start": m.start(), "end": end, "arr": sql[start_arr:m.end("name")], "ord": bool(ordm), "alias": alias, "cols": cols,
            "candidate": len(names) == want and not clash, "exposes": not cols or any(n in FIELDS for n in names)}


def rewrite_sql(sql):
    """Returns `sql` with the documented UNNEST(…sections) alias forms made valid for Trino; unchanged if none is present.

    Each eligible match (see the module docstring) is replaced by `UNNEST(transform(<arr>, fnx_e -> ROW(fnx_e, fnx_e.section_id,
    fnx_e.section_index, fnx_e.section_text))) [WITH ORDINALITY ]AS <alias>(<name>, section_id, section_index, section_text[,
    <ordinality name>])`, or, for a second UNNEST of sections in the same FROM clause, by `UNNEST(transform(<arr>, fnx_e ->
    ROW(fnx_e))) [WITH ORDINALITY ]AS <alias>(<name>[, <ordinality name>])`. Names keep their original spelling (quotes included).
    The whole matched span is replaced, so a comment written between UNNEST and the alias list disappears. The output is
    idempotent: the rewritten form does not match again (the array is no longer a bare `sections`).
    """
    masked = _mask(sql)
    found = []
    for m in _HEAD.finditer(masked):
        u = _parse(sql, masked, m)
        if u is not None:
            found.append(u)
    if not any(u["candidate"] for u in found):
        return sql
    keys = _scope_keys(masked, [u["start"] for u in found])
    # FROM clauses where the bare field names are already taken (by a form that exposes them, or by the first rewritten one).
    taken = {keys[u["start"]] for u in found if u["exposes"]}
    pieces, last = [], 0  # output fragments; `last` = end of the previous rewritten match in the original text
    e = "fnx_e"  # lambda variable of transform()
    for u in found:
        if not u["candidate"]:
            continue  # an alias list that already names every field (or something else): valid as written
        key = keys[u["start"]]
        full = key not in taken
        taken.add(key)
        row = ", ".join([e] + (["%s.%s" % (e, f) for f in FIELDS] if full else []))
        names = ", ".join([u["cols"][0]] + (list(FIELDS) if full else []) + u["cols"][1:])  # the ordinality column comes last
        new = "UNNEST(transform(%s, %s -> ROW(%s))) %sAS %s(%s)" % (u["arr"], e, row, "WITH ORDINALITY " if u["ord"] else "",
                                                                    u["alias"], names)
        pieces.append(sql[last:u["start"]])
        pieces.append(new)
        last = u["end"]
    pieces.append(sql[last:])
    return "".join(pieces)


def _strip_session(value):
    """One X-Trino-Session header value without the DROPPED_SESSION_PROPERTIES entries ("" when nothing is left).

    The value is a comma-separated list of name=value pairs (values are URL-encoded by the clients, so a comma always separates two
    pairs). An untouched value is returned exactly as received."""
    entries = [x for x in value.split(",") if x.strip()]
    kept = [x.strip() for x in entries if x.split("=", 1)[0].strip().lower() not in DROPPED_SESSION_PROPERTIES]
    return value if len(kept) == len(entries) else ",".join(kept)


def forward_headers(items, host_override=None):
    """Request header lines to send upstream: [(name, value), ...] in the received order, repeated names kept.

    HOP_BY_HOP names are dropped and X-Trino-Session values go through _strip_session (a line left empty is dropped). Host is kept
    (Trino builds nextUri from it); `host_override` (tests only) replaces its value."""
    out = []
    for k, v in items:
        low = k.lower()
        if low in HOP_BY_HOP:
            continue
        if low == "host" and host_override:
            v = host_override
        if low == "x-trino-session":
            v = _strip_session(v)
            if not v:
                continue
        out.append((k, v))
    return out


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
        """Sends a complete response generated by the proxy itself (errors), with this server's Date and Server headers."""
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, status, body):
        """Error reply for a request whose body was not (completely) read: answers with Connection: close, then drains what the
        client is still sending (LINGER_BYTES / LINGER_SECONDS at most) and lets the connection close. Returns None."""
        self.close_connection = True
        self._reply(status, body, (("Connection", "close"),))
        try:
            self.connection.shutdown(socket.SHUT_WR)  # the response is complete: send FIN now
            deadline, left = time.monotonic() + LINGER_SECONDS, LINGER_BYTES
            while left > 0 and time.monotonic() < deadline:
                self.connection.settimeout(max(0.05, deadline - time.monotonic()))
                chunk = self.rfile.read1(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:  # timeout or reset while draining: the connection is closed anyway
            pass
        return None

    def _read_body(self):
        """Request body bytes, or None after replying with an error (the connection is then closed).

        Chunked (Transfer-Encoding wins over Content-Length): each size line must be hex digits (chunk extensions after ';'
        ignored), each chunk must arrive complete and be followed by CRLF, trailers are read and discarded; 413 as soon as the
        total would exceed MAX_BODY, 400 for anything malformed. Content-Length: 411 when missing, 400 unless it is one run of ASCII
        digits (negative or signed values used to block the read), 400 when repeated with different values or when the client
        sends fewer bytes, 413 above MAX_BODY.
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                line = self.rfile.readline(1024)
                size = line.split(b";", 1)[0].strip()
                if not line.endswith(b"\n") or not _HEX.fullmatch(size):
                    return self._refuse(400, b"malformed chunked body")
                size = int(size, 16)
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):  # optional trailers
                        pass
                    return data
                if len(data) + size > MAX_BODY:
                    return self._refuse(413, b"query too large")
                chunk = self.rfile.read(size)
                if len(chunk) < size or self.rfile.readline(8) not in (b"\r\n", b"\n"):  # truncated, or no CRLF after the chunk
                    return self._refuse(400, b"malformed chunked body")
                data += chunk
        lengths = {v.strip() for v in self.headers.get_all("Content-Length") or []}
        if not lengths:
            return self._refuse(411, b"Content-Length required")
        if len(lengths) > 1 or not _DIGITS.fullmatch(next(iter(lengths))):
            return self._refuse(400, b"invalid Content-Length")
        length = int(next(iter(lengths)))
        if length > MAX_BODY:
            return self._refuse(413, b"query too large")
        data = self.rfile.read(length)
        if len(data) < length:  # the client closed the connection before sending the whole body
            return self._refuse(400, b"incomplete body")
        return data

    def do_POST(self):
        """Proxies one POST: body -> rewrite_sql -> hook (only for the path /v1/statement, see below) -> Trino -> client.

        The hook runs when the path, without its query string and a trailing "/", is exactly /v1/statement (Trino serves the same
        resource for /v1/statement/ and /v1/statement?x); other paths only get the rewrite. Request headers: forward_headers(), sent
        line by line with putheader (repeated names preserved, Host kept; http.client adds no Host or Accept-Encoding of its own),
        plus the new Content-Length. Upstream: new connection per request, 300 s socket timeout, same path (query string
        included). Response: status, reason and every non-hop-by-hop header in order (repeated headers preserved; this server adds
        a Date only if Trino sent none and never a Server header of its own), X-FakeNex-Generated-Cases when the hook generated
        patients, X-FakeNex-Notice when the hook returned a notice (a growth refused by a limit, see cohort.Result), and the
        recomputed Content-Length. Failure modes: OSError or http.client.HTTPException towards the upstream ->
        502; a header value http.client refuses to send -> 400. The hook is expected not to raise (cohort.Augmenter.augment
        catches everything).
        """
        body = self._read_body()
        if body is None:
            return
        generated, notice = 0, ""
        path = urllib.parse.urlsplit(self.path).path
        if not self.headers.get("Content-Encoding"):  # a compressed body cannot be read as SQL: forwarded as received
            try:
                sql = rewrite_sql(body.decode("utf-8"))
                if self.hook is not None and path.rstrip("/") == "/v1/statement":
                    res = self.hook.augment(sql)
                    sql, generated = res.sql, res.generated
                    # cohort.Result.notice: a sentence for the user when a growth was needed but a limit refused it (getattr:
                    # test hooks return objects without it)
                    notice = getattr(res, "notice", "") or ""
                body = sql.encode("utf-8")
            except UnicodeDecodeError:
                pass  # not UTF-8: forwarded untouched, no rewrite, no hook
        headers = forward_headers(self.headers.items(), self.host_override)
        up = self.upstream
        conn = (http.client.HTTPSConnection if len(up) > 2 and up[2] else http.client.HTTPConnection)(up[0], up[1], timeout=300)
        try:
            conn.putrequest("POST", self.path, skip_host=True, skip_accept_encoding=True)
            for k, v in headers:
                conn.putheader(k, v)
            if not any(k.lower() == "host" for k, _ in headers):  # an HTTP/1.0 request without Host
                conn.putheader("Host", "%s:%d" % (up[0], up[1]))
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            resp = conn.getresponse()
            data = resp.read()  # Trino's first statement response is small JSON: buffered, not streamed
            out = [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP]
        except ValueError:  # putheader refuses a header name or value (control characters)
            return self._reply(400, b"invalid request header")
        except (OSError, http.client.HTTPException):
            return self._reply(502, b"upstream unavailable")
        finally:
            conn.close()
        self.send_response_only(resp.status, resp.reason or None)  # no Server/Date of our own: Trino's are relayed below
        for k, v in out:
            self.send_header(k, v)
        if not any(k.lower() == "date" for k, _ in out):
            self.send_header("Date", self.date_time_string())
        if generated:
            self.send_header("X-FakeNex-Generated-Cases", str(generated))  # number of patients this statement added
        if notice:
            # Header values must be latin-1 for http.server and a single line: anything else is replaced, so a notice can never
            # break the response. The text comes from cohort.py (ASCII today), never from the request.
            self.send_header("X-FakeNex-Notice", " ".join(notice.split()).encode("ascii", "replace").decode("ascii"))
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
