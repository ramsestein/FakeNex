import http.server
import importlib.util
import threading
import unittest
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


class _Upstream(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Upstream.seen.append((self.path, dict(self.headers), body))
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
        cls.up.shutdown()

    def post(self, sql, headers=None):
        _Upstream.seen.clear()
        req = urllib.request.Request(self.base + "/v1/statement", sql.encode("utf-8"),
                                     dict({"X-Trino-User": "alumno", "X-Forwarded-Proto": "https", "Content-Type": "text/plain"}, **(headers or {})))
        resp = urllib.request.urlopen(req, timeout=10)
        return resp, resp.read()

    def test_query_is_rewritten_and_headers_and_response_pass_through(self):
        resp, body = self.post("SELECT sec.section_id FROM t cr CROSS JOIN UNNEST(cr.sections) AS u(sec) -- ñ")
        path, headers, sent = _Upstream.seen[0]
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

    def test_unreachable_upstream_gives_502(self):
        dead = shim.start(port=0, upstream=("127.0.0.1", 1))
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/v1/statement" % dead.server_address[1], b"SELECT 1")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(cm.exception.code, 502)
        finally:
            dead.shutdown()


class HookTests(unittest.TestCase):
    class Hook:
        calls = []

        def augment(self, sql):
            self.calls.append(sql)
            return type("R", (), {"sql": sql + " /*aug*/", "generated": 10})()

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
            self.assertEqual(hook.calls, ["SELECT 1"])
            # Other paths do not reach the hook
            urllib.request.urlopen(urllib.request.Request(base + "/v1/statement/other", b"SELECT 2"), timeout=10).read()
            self.assertEqual(hook.calls, ["SELECT 1"])
        finally:
            srv.shutdown()
            up.shutdown()


if __name__ == "__main__":
    unittest.main()
