import contextlib
import csv
import http.server
import importlib.util
import io
import json
import os
import re
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location("fakenex_query", Path(__file__).resolve().parents[1] / "tools" / "fakenex_query.py")
fq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fq)

NAMES = ["tipo", "n"]
ROWS = [["AM", 19269], ["EM", None]]


class RenderTests(unittest.TestCase):
    def test_network_errors_tell_the_agent_to_ask_for_permission_not_to_invent(self):
        for exc in (urllib.error.URLError("Temporary failure in name resolution"), urllib.error.URLError(TimeoutError("timed out")),
                    urllib.error.HTTPError("http://x", 403, "Forbidden", {}, None), ConnectionResetError("reset")):
            with mock.patch.object(urllib.request, "urlopen", side_effect=exc):
                with self.assertRaises(SystemExit) as cm:
                    fq._call(urllib.request.Request("http://x"), 1)
            msg = str(cm.exception)
            self.assertIn("DO NOT invent", msg)
            self.assertIn("fakenex.sliplane.app", msg)
        with mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError("http://x", 500, "boom", {}, None)):
            with self.assertRaises(SystemExit) as cm:
                fq._call(urllib.request.Request("http://x"), 1)
        self.assertNotIn("DO NOT invent", str(cm.exception))  # a real server error is not a network block

    def test_read_timeout_is_not_reported_as_a_network_block(self):
        # urllib raises a bare TimeoutError (not URLError) when the request was sent but the answer did not come in time,
        # e.g. a POST waiting for a cohort growth: the server is reachable, so the sandbox hint would mislead the agent
        with mock.patch.object(urllib.request, "urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(SystemExit) as cm:
                fq._call(urllib.request.Request("http://x"), 7)
        msg = str(cm.exception)
        self.assertNotIn("sandbox", msg)
        self.assertNotIn("fakenex.sliplane.app:443", msg)
        self.assertIn("7 s", msg)
        self.assertIn("still be running", msg)

    def test_table_aligns_columns_and_shows_null_as_empty(self):
        out = fq.render(NAMES, ROWS).splitlines()
        self.assertEqual(len(out), 4)
        self.assertTrue(out[0].startswith("tipo"))
        self.assertIn("19269", out[2])
        self.assertTrue(out[3].rstrip().endswith("|"))

    def test_csv_and_json(self):
        self.assertEqual(fq.render(NAMES, ROWS, "csv").splitlines(), ["tipo,n", "AM,19269", "EM,"])
        self.assertIn('"tipo": "AM"', fq.render(NAMES, ROWS, "json"))

    def test_json_keeps_every_column_when_names_repeat(self):
        out = json.loads(fq.render(["n", "n", "n_2", "x"], [[1, 2, 3, 4]], "json"))
        self.assertEqual(out, [{"n": 1, "n_3": 2, "n_2": 3, "x": 4}])
        self.assertEqual(fq.unique_names(["a", "A", "a"]), ["a", "A", "a_2"])  # Trino names are case-sensitive in JSON keys

    def test_csv_writes_nested_values_as_json(self):
        out = fq.render(["r", "a"], [[{"t": "x", "v": None, "ok": True}, ["x", None]]], "csv")
        row = list(csv.reader(io.StringIO(out)))[1]
        self.assertEqual(json.loads(row[0]), {"t": "x", "v": None, "ok": True})
        self.assertEqual(json.loads(row[1]), ["x", None])

    def test_long_cells_and_newlines_are_cut_in_table_only(self):
        long = "x" * 300 + "\nmas"
        table = fq.render(["t"], [[long]], width=50)
        self.assertNotIn("\nmas", table)
        self.assertTrue(all(len(line) <= 50 for line in table.splitlines()))
        self.assertIn("x" * 300, fq.render(["t"], [[long]], "csv").replace("\n", ""))

    def test_nested_values_are_serialised(self):
        self.assertIn('"a": 1', fq.render(["r"], [[{"a": 1}]]))


class FakeTrino(http.server.BaseHTTPRequestHandler):
    """Minimal Trino statement protocol: POST -> queued page, then GET pages of 30 rows each (endless unless `pages` is set)."""
    mode = None
    fail_submissions = 0  # how many submissions fail with "still initializing" on their first GET
    pages = None
    log = []
    submissions = 0

    def log_message(self, *a):
        pass

    def _json(self, obj, ctype="application/json", extra=()):
        b = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            for k, v in extra:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except ConnectionError:  # the client already gave up (timeout tests)
            pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeTrino.log.append(("POST", self.path, self.headers.get("X-Trino-User")))
        FakeTrino.submissions += 1
        if self.mode == "slow":
            threading.Event().wait(1.5)  # not time.sleep: the tests patch time.sleep (it is the same module object)
        if self.mode == "html":
            return self._json("<html><body>Blocked by the proxy</body></html>", "text/html")
        base = "http://127.0.0.1:%d" % self.server.server_port
        # mode "notice": the SQL proxy refused a growth because of a limit and says so in a header
        extra = [("X-FakeNex-Notice", "growth limit: 30 growths in the last hour")] if self.mode == "notice" else []
        self._json({"id": "q%d" % FakeTrino.submissions, "nextUri": base + "/v1/statement/queued/q%d/1" % FakeTrino.submissions},
                   extra=extra)

    def do_GET(self):
        FakeTrino.log.append(("GET", self.path, self.headers.get("X-Trino-User")))
        qid, k = self.path.split("/")[-2], int(self.path.rsplit("/", 1)[1])
        if int(qid[1:]) <= FakeTrino.fail_submissions:
            return self._json({"id": qid, "error": {"message": "Trino server is still initializing"}})
        base = "http://127.0.0.1:%d" % self.server.server_port
        page = {"id": qid, "columns": [{"name": "x"}], "data": [[k]] * 30}
        if self.pages is None or k < self.pages:
            page["nextUri"] = base + "/v1/statement/executing/%s/%d" % (qid, k + 1)
        self._json(page)

    def do_DELETE(self):
        FakeTrino.log.append(("DELETE", self.path, self.headers.get("X-Trino-User")))
        self.send_response(204)
        self.end_headers()


class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTrino)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.srv.server_port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        FakeTrino.mode, FakeTrino.fail_submissions, FakeTrino.pages, FakeTrino.submissions = None, 0, None, 0
        FakeTrino.log = []
        self.sleep = mock.patch.object(fq.time, "sleep").start()  # no back-off waits in the tests
        self.addCleanup(mock.patch.stopall)

    def test_initializing_on_the_first_page_resubmits_the_query(self):
        # Trino accepts the POST and reports "still initializing" on the first GET of nextUri
        FakeTrino.fail_submissions, FakeTrino.pages = 2, 1
        names, rows, truncated = fq.run("SELECT 1", self.url, "u", 50)
        self.assertEqual((names, len(rows), truncated), (["x"], 30, False))
        self.assertEqual([e[0] for e in FakeTrino.log].count("POST"), 3)

    def test_growth_notice_header_is_printed_on_stderr(self):
        FakeTrino.mode, FakeTrino.pages = "notice", 1
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            names, rows, truncated = fq.run("SELECT 1", self.url, "u", 50)
        self.assertEqual(len(rows), 30)
        self.assertIn("NOTICE from FakeNex: growth limit: 30 growths in the last hour", err.getvalue())

    def test_initializing_gives_up_after_ten_submissions(self):
        FakeTrino.fail_submissions = 99
        with self.assertRaises(SystemExit) as cm:
            fq.run("SELECT 1", self.url, "u", 50)
        self.assertIn("initializing", str(cm.exception))
        self.assertEqual([e[0] for e in FakeTrino.log].count("POST"), 10)

    def test_post_waits_longer_than_the_server_growth_budget(self):
        self.assertGreaterEqual(fq.POST_TIMEOUT, 300)
        seen = []
        real = fq._call

        def spy(req, timeout):
            seen.append((req.get_method(), timeout))
            return real(req, timeout)

        FakeTrino.pages = 1
        with mock.patch.object(fq, "_call", side_effect=spy):
            fq.run("SELECT 1", self.url, "u", 50)
        self.assertEqual(seen[0], ("POST", fq.POST_TIMEOUT))
        self.assertTrue(all(t == fq.PAGE_TIMEOUT for m, t in seen[1:]))

    def test_slow_post_ends_without_the_network_hint(self):
        FakeTrino.mode = "slow"
        with self.assertRaises(SystemExit) as cm:
            fq.run("SELECT 1", self.url, "u", 50, post_timeout=0.3)
        self.assertNotIn("sandbox", str(cm.exception))

    def test_html_answer_from_a_proxy_is_reported_not_a_traceback(self):
        FakeTrino.mode = "html"
        with self.assertRaises(SystemExit) as cm:
            fq.run("SELECT 1", self.url, "u", 50)
        msg = str(cm.exception)
        self.assertIn("not a Trino answer", msg)
        self.assertIn("text/html", msg)
        self.assertIn("DO NOT invent", msg)

    def test_ctrl_c_cancels_the_running_query(self):
        self.sleep.side_effect = KeyboardInterrupt  # Ctrl-C while waiting between two pages
        with self.assertRaises(KeyboardInterrupt):
            fq.run("SELECT 1", self.url, "u", 500)
        deletes = [e for e in FakeTrino.log if e[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertIn("/v1/statement/queued/q1/1", deletes[0][1])  # the nextUri the client was about to fetch
        with mock.patch.object(fq, "run", side_effect=KeyboardInterrupt), mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(fq.main(["SELECT 1", "--url", self.url]), 130)
        self.assertIn("cancel", err.getvalue())

    def test_truncation_cancels_with_delete(self):
        names, rows, truncated = fq.run("SELECT 1", self.url, "u", 40)
        self.assertEqual((len(rows), truncated), (40, True))
        self.assertEqual([e[0] for e in FakeTrino.log][-1], "DELETE")


class UserTests(unittest.TestCase):
    def users(self, argv, env):
        got = []
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(fq, "run", side_effect=lambda *a, **k: got.append(a[2]) or ([], [], False)), \
                mock.patch("sys.stdout", new=io.StringIO()):
            if "FAKENEX_USER" not in env:
                os.environ.pop("FAKENEX_USER", None)
            fq.main(argv)
        return got[0]

    def test_default_user_is_unique_per_run(self):
        a, b = self.users(["SELECT 1"], {}), self.users(["SELECT 1"], {})
        self.assertRegex(a, r"^alumno-[0-9a-f]{8}$")
        self.assertNotEqual(a, b)  # other people's queries are not visible to a shared default name any more

    def test_user_can_be_chosen(self):
        self.assertEqual(self.users(["SELECT 1"], {"FAKENEX_USER": "ana"}), "ana")
        self.assertEqual(self.users(["SELECT 1", "--user", "bob"], {"FAKENEX_USER": "ana"}), "bob")
        self.assertTrue(re.match(r"alumno-", self.users(["SELECT 1"], {"FAKENEX_USER": ""})))


if __name__ == "__main__":
    unittest.main()
