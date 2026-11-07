import http.client
import http.server
import importlib.util
import socket
import socketserver
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

spec = importlib.util.spec_from_file_location("sqlshim", Path(__file__).resolve().parents[1] / "runtime" / "sqlshim.py")
shim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shim)

R = shim.rewrite_sql
ROW = "ROW(fnx_e, fnx_e.section_id, fnx_e.section_index, fnx_e.section_text)"


class RewriteTests(unittest.TestCase):
    def test_context_pattern_single_alias(self):
        out = R("SELECT sec.section_id FROM t cr\nCROSS JOIN UNNEST(cr.sections) AS u(sec)\nWHERE sec.section_id = 'X'")
        self.assertIn("UNNEST(transform(cr.sections, fnx_e -> %s)) AS u(sec, section_id, section_index, section_text)" % ROW, out)
        self.assertTrue(out.endswith("WHERE sec.section_id = 'X'"))

    def test_context_pattern_with_ordinality(self):
        out = R("CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(sec, section_pos)")
        self.assertIn("WITH ORDINALITY AS u(sec, section_id, section_index, section_text, section_pos)", out)
        self.assertIn("transform(cr.sections", out)

    def test_variants_case_spacing_and_join_types(self):
        for sql in ("cross join unnest ( cr.sections )  as  U ( s )", "LEFT JOIN UNNEST(cr.sections) u(s) ON TRUE",
                    ", UNNEST(sections) AS t(s)", "CROSS JOIN UNNEST(  r . sections ) AS t(s)"):
            self.assertIn("transform(", R(sql), sql)

    def test_forms_that_already_work_are_untouched(self):
        for sql in ("CROSS JOIN UNNEST(cr.sections) AS sec",
                    "CROSS JOIN UNNEST(cr.sections) AS u(section_id, section_index, section_text)",
                    "CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(a, b, c, d)",
                    "CROSS JOIN UNNEST(cr.sections) AS u(section_id)",
                    "CROSS JOIN UNNEST(ARRAY[1,2]) AS t(x)",
                    "CROSS JOIN UNNEST(cr.other) AS u(sec)"):
            self.assertEqual(R(sql), sql, sql)

    def test_literals_comments_and_quoted_identifiers_are_skipped(self):
        for sql in ("SELECT 'CROSS JOIN UNNEST(cr.sections) AS u(sec)'",
                    "SELECT 1 -- UNNEST(cr.sections) AS u(sec)\nFROM t",
                    "SELECT 1 /* UNNEST(cr.sections) AS u(sec) */ FROM t",
                    'SELECT "UNNEST(cr.sections) AS u(sec)" FROM t',
                    "SELECT 'it''s UNNEST(cr.sections) AS u(sec)'"):
            self.assertEqual(R(sql), sql, sql)

    def test_pattern_after_a_literal_is_still_rewritten(self):
        out = R("SELECT 'a''b' FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(sec)")
        self.assertIn("transform(cr.sections", out)
        self.assertTrue(out.startswith("SELECT 'a''b' FROM t cr"))

    def test_several_occurrences_and_idempotence(self):
        sql = ("WITH a AS (SELECT 1 FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(sec)), "
               "b AS (SELECT 1 FROM t cr CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS v(x, p)) SELECT * FROM a, b")
        once = R(sql)
        self.assertEqual(once.count("transform("), 2)
        self.assertEqual(R(once), once)

    def test_name_clashes_are_not_rewritten(self):
        for sql in ("UNNEST(cr.sections) AS u(section_text)", "UNNEST(cr.sections) WITH ORDINALITY AS u(a, a)"):
            self.assertEqual(R(sql), sql)

    def test_queries_without_the_pattern_are_byte_identical(self):
        sql = "SELECT count(*) FROM datascope_gestor_prod.episodes WHERE start_date > timestamp '2021-01-01'"
        self.assertIs(R(sql), sql)

    def test_quoted_relation_alias_is_kept(self):
        # `AS "u"(sec)` used to become `AS AS(sec, ...)` (the quoted alias was blanked and AS itself taken as the alias)
        out = R('SELECT sec.section_id FROM t cr CROSS JOIN UNNEST(cr.sections) AS "u"(sec)')
        self.assertIn('UNNEST(transform(cr.sections, fnx_e -> %s)) AS "u"(sec, section_id, section_index, section_text)' % ROW, out)
        self.assertNotIn("AS AS", out)

    def test_quoted_array_and_column_names_are_rewritten(self):
        out = R('CROSS JOIN UNNEST("cr"."sections") AS u("sec")')
        self.assertIn('UNNEST(transform("cr"."sections", fnx_e -> %s)) AS u("sec", section_id, section_index, section_text)' % ROW, out)
        out = R('CROSS JOIN UNNEST(cr."SECTIONS") WITH ORDINALITY AS "u"("sec", "pos")')
        self.assertIn('WITH ORDINALITY AS "u"("sec", section_id, section_index, section_text, "pos")', out)
        self.assertEqual(R(out), out)  # still idempotent

    def test_quoted_names_that_are_not_sections_or_that_clash_are_untouched(self):
        for sql in ('CROSS JOIN UNNEST("cr"."other") AS u(sec)', 'CROSS JOIN UNNEST("cr.sections") AS u(sec)',
                    'CROSS JOIN UNNEST(cr.sections) AS u("Section_Id")', 'CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u("a", A)'):
            self.assertEqual(R(sql), sql, sql)

    def test_keywords_are_never_taken_as_the_alias(self):
        # without AS, the word after the UNNEST is not an alias when it is a reserved keyword (ON (...), AS(...))
        for sql in ("LEFT JOIN UNNEST(cr.sections) ON (true)", "CROSS JOIN UNNEST(cr.sections) AS(sec)"):
            self.assertEqual(R(sql), sql, sql)

    def test_two_unnests_in_one_from_expose_the_bare_fields_once(self):
        out = R("SELECT a.section_id, b.section_id FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(a) "
                "CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS v(b, p)")
        self.assertIn("AS u(a, section_id, section_index, section_text)", out)
        self.assertIn("UNNEST(transform(cr.sections, fnx_e -> ROW(fnx_e))) WITH ORDINALITY AS v(b, p)", out)
        self.assertEqual(out.count("section_index"), 2)  # the ROW(...) of the first one and its column list
        self.assertEqual(R(out), out)
        # a form that already exposes the field names (no column list, or the fields named) counts as the first one
        for first in ("CROSS JOIN UNNEST(cr.sections) AS s", "CROSS JOIN UNNEST(cr.sections)",
                      "CROSS JOIN UNNEST(cr.sections) AS w(section_id, section_index, section_text)"):
            for sql in ("SELECT 1 FROM t cr %s CROSS JOIN UNNEST(cr.sections) AS v(b)" % first,
                        "SELECT 1 FROM t cr CROSS JOIN UNNEST(cr.sections) AS v(b) %s" % first):
                out = R(sql)
                self.assertIn("ROW(fnx_e))) AS v(b)", out, sql)
                self.assertIn(first, out, sql)

    def test_separate_from_clauses_each_expose_the_bare_fields(self):
        full = "section_id, section_index, section_text)"
        for sql in ("SELECT 1 FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(a) UNION ALL "
                    "SELECT 1 FROM t cr CROSS JOIN UNNEST(cr.sections) AS v(b)",
                    "SELECT 1 FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(a) WHERE EXISTS "
                    "(SELECT 1 FROM t c2 CROSS JOIN UNNEST(c2.sections) AS v(b))"):
            self.assertEqual(R(sql).count(full), 2, sql)


class _Upstream(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Upstream.seen.append((self.path, dict(self.headers), body, list(self.headers.items())))
        out = b'{"id":"q1","nextUri":"https://example/v1/statement/q1/1"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Custom", "kept")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.srv = shim.start(port=0, upstream=("127.0.0.1", cls.up.server_address[1]))
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.up.shutdown()
        cls.up.server_close()

    def post(self, sql, headers=None):
        _Upstream.seen.clear()
        req = urllib.request.Request(self.base + "/v1/statement", sql.encode("utf-8"),
                                     dict({"X-Trino-User": "alumno", "X-Forwarded-Proto": "https", "Content-Type": "text/plain"}, **(headers or {})))
        resp = urllib.request.urlopen(req, timeout=10)
        return resp, resp.read()

    def test_query_is_rewritten_and_headers_and_response_pass_through(self):
        resp, body = self.post("SELECT sec.section_id FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(sec) -- ñ")
        path, headers, sent, _ = _Upstream.seen[0]
        self.assertEqual(path, "/v1/statement")
        self.assertIn(b"transform(cr.sections", sent)
        self.assertTrue(sent.decode("utf-8").endswith("-- ñ"))
        self.assertEqual(headers["X-Trino-User"], "alumno")
        self.assertEqual(headers["X-Forwarded-Proto"], "https")
        self.assertEqual(int(headers["Content-Length"]), len(sent))
        self.assertEqual(resp.headers["X-Custom"], "kept")
        self.assertIn(b"nextUri", body)

    def test_plain_query_is_forwarded_unchanged(self):
        self.post("SELECT 1")
        self.assertEqual(_Upstream.seen[0][2], b"SELECT 1")

    def test_chunked_request_body_is_decoded_and_rewritten(self):
        import http.client

        _Upstream.seen.clear()
        sql = "SELECT sec.section_id FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(sec)"
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.putrequest("POST", "/v1/statement")
        c.putheader("Transfer-Encoding", "chunked")
        c.putheader("X-Trino-User", "alumno")
        c.endheaders()
        for part in (sql[:30], sql[30:]):
            c.send(("%x\r\n" % len(part)).encode() + part.encode() + b"\r\n")
        c.send(b"0\r\n\r\n")
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 200)
        self.assertIn(b"transform(cr.sections", _Upstream.seen[0][2])

    def raw(self, data, timeout=3):
        """Sends raw bytes on a new connection; returns (bytes received, True if the server closed the connection)."""
        s = socket.create_connection(("127.0.0.1", self.srv.server_address[1]), timeout=timeout)
        out = b""
        try:
            s.sendall(data)
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    return out, True
                out += chunk
        except (socket.timeout, ConnectionError):
            return out, False
        finally:
            s.close()

    def test_rejected_bodies_close_the_connection(self):
        # 411/413/400 leave (part of) the body unread, so the connection must not be reused for another request
        head = b"POST /v1/statement HTTP/1.1\r\nHost: x\r\n"
        cases = ((b"Content-Length: 2000000\r\n\r\n" + b"x" * 100, b"413"),
                 (b"\r\nSELECT 1", b"411"),
                 (b"Content-Length: -5\r\n\r\nSELECT 1", b"400"),
                 (b"Content-Length: +8\r\n\r\nSELECT 1", b"400"),
                 (b"Transfer-Encoding: chunked\r\n\r\nzz\r\nSELECT 1\r\n0\r\n\r\n", b"400"),
                 (b"Transfer-Encoding: chunked\r\n\r\n-8\r\nSELECT 1\r\n0\r\n\r\n", b"400"),
                 (b"Transfer-Encoding: chunked\r\n\r\n%x\r\n" % (shim.MAX_BODY + 1), b"413"))
        for extra, status in cases:
            out, closed = self.raw(head + extra)
            self.assertTrue(out.startswith(b"HTTP/1.1 " + status), (extra[:60], out[:80]))
            self.assertIn(b"connection: close", out.lower(), extra[:60])
            self.assertTrue(closed, extra[:60])

    def test_keep_alive_still_serves_several_requests(self):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        try:
            for sql in (b"SELECT 1", b"SELECT 2"):
                c.request("POST", "/v1/statement", sql, {"X-Trino-User": "u"})
                r = c.getresponse()
                r.read()
                self.assertEqual(r.status, 200)
                self.assertNotEqual((r.getheader("Connection") or "").lower(), "close")
        finally:
            c.close()

    def _post_with(self, header_lines, body=b"SELECT 1"):
        """POST through the shim with the given (name, value) header lines (repeated names allowed); returns the upstream's view."""
        _Upstream.seen.clear()
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.putrequest("POST", "/v1/statement")
        for k, v in header_lines:
            c.putheader(k, v)
        c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        c.getresponse().read()
        c.close()
        return _Upstream.seen[0][3]

    def test_repeated_request_headers_are_all_forwarded(self):
        # JDBC sends one X-Trino-Prepared-Statement / X-Trino-Session line per value; a dict kept only the last one
        items = self._post_with([("X-Trino-User", "u"), ("X-Trino-Prepared-Statement", "a=SELECT+1"),
                                 ("X-Trino-Prepared-Statement", "b=SELECT+2"), ("X-Trino-Session", "join_distribution_type=BROADCAST"),
                                 ("X-Trino-Session", "spill_enabled=false")], b"EXECUTE a")
        self.assertEqual([v for k, v in items if k.lower() == "x-trino-prepared-statement"], ["a=SELECT+1", "b=SELECT+2"])
        self.assertEqual([v for k, v in items if k.lower() == "x-trino-session"], ["join_distribution_type=BROADCAST", "spill_enabled=false"])
        self.assertEqual([v for k, v in items if k.lower() == "content-length"], ["9"])
        self.assertEqual(len([k for k, v in items if k.lower() == "host"]), 1)

    def test_client_time_limits_are_dropped_from_the_session_header(self):
        # JDBC's Statement.setQueryTimeout sends query_max_run_time; the server's own limits apply instead (rules.json
        # denies every session property, so forwarding it would fail the query with Access Denied)
        items = self._post_with([("X-Trino-Session", "query_max_run_time=30s, join_distribution_type=BROADCAST"),
                                 ("X-Trino-Session", "QUERY_MAX_EXECUTION_TIME=24h")])
        self.assertEqual([v for k, v in items if k.lower() == "x-trino-session"], ["join_distribution_type=BROADCAST"])

    def test_response_has_one_date_and_no_proxy_server_header(self):
        resp, _ = self.post("SELECT 1")
        self.assertEqual(len(resp.headers.get_all("Date")), 1)
        self.assertEqual(len(resp.headers.get_all("Server") or []), 1)  # the upstream's own Server header only

    def test_invalid_upstream_response_gives_502(self):
        class Garbage(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(65536)
                self.request.sendall(b"this is not HTTP\r\n\r\n")

        bad = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Garbage)
        threading.Thread(target=bad.serve_forever, daemon=True).start()
        srv = shim.start(port=0, upstream=("127.0.0.1", bad.server_address[1]))
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/v1/statement" % srv.server_address[1], b"SELECT 1")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(cm.exception.code, 502)
        finally:
            srv.shutdown()
            srv.server_close()
            bad.shutdown()
            bad.server_close()

    def test_unreachable_upstream_gives_502(self):
        dead = shim.start(port=0, upstream=("127.0.0.1", 1))
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/v1/statement" % dead.server_address[1], b"SELECT 1")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(cm.exception.code, 502)
        finally:
            dead.shutdown()
            dead.server_close()


class HookTests(unittest.TestCase):
    class Hook:
        calls = []

        def augment(self, sql):
            self.calls.append(sql)
            return type("R", (), {"sql": sql + " /*aug*/", "generated": 10, "notice": "growth limit: 30 growths\nin the last hour é"})()

    def test_hook_rewrites_post_statement_and_sets_header(self):
        hook = self.Hook()
        hook.calls = []
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        srv = shim.start(port=0, upstream=("127.0.0.1", up.server_address[1]), hook=hook)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            _Upstream.seen.clear()
            resp = urllib.request.urlopen(urllib.request.Request(base + "/v1/statement", b"SELECT 1"), timeout=10)
            resp.read()
            self.assertEqual(_Upstream.seen[0][2], b"SELECT 1 /*aug*/")
            self.assertEqual(resp.headers["X-FakeNex-Generated-Cases"], "10")
            # the notice is sent on one ASCII line (newline folded, non-ASCII replaced)
            self.assertEqual(resp.headers["X-FakeNex-Notice"], "growth limit: 30 growths in the last hour ?")
            self.assertEqual(hook.calls, ["SELECT 1"])
            # Other paths do not reach the hook
            urllib.request.urlopen(urllib.request.Request(base + "/v1/statement/other", b"SELECT 2"), timeout=10).read()
            self.assertEqual(hook.calls, ["SELECT 1"])
            # ... but a trailing slash or a query string is still the statement resource (Trino accepts both)
            for path in ("/v1/statement/", "/v1/statement?x=1"):
                urllib.request.urlopen(urllib.request.Request(base + path, b"SELECT 3"), timeout=10).read()
            self.assertEqual(hook.calls, ["SELECT 1", "SELECT 3", "SELECT 3"])
        finally:
            srv.shutdown()
            srv.server_close()
            up.shutdown()
            up.server_close()


if __name__ == "__main__":
    unittest.main()
