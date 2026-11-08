import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("launch", Path(__file__).resolve().parents[1] / "runtime" / "launch.py")
launch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch)


class LaunchTests(unittest.TestCase):
    def test_jupyter_needs_debug_and_strong_password(self):
        strong = "BuMi3AIsT55IpaU0qy5ay1Zi"
        self.assertTrue(launch.jupyter_decision("true", strong)[0])
        self.assertTrue(launch.jupyter_decision("TRUE", strong)[0])
        self.assertFalse(launch.jupyter_decision("false", strong)[0])
        self.assertFalse(launch.jupyter_decision("", strong)[0])
        self.assertFalse(launch.jupyter_decision("true", "")[0])

    def test_weak_passwords_disable_jupyter(self):
        for weak in ("password", "short1", "MyPassword12345!", "abcdefgh12345678"):
            enabled, reason = launch.jupyter_decision("true", weak)
            self.assertFalse(enabled, weak)
            self.assertTrue(reason)

    def test_setting_prefers_environment_then_dotenv(self):
        self.assertEqual(launch.setting("X", {"X": "env"}, {"X": "file"}), "env")
        self.assertEqual(launch.setting("X", {}, {"X": "file"}), "file")
        self.assertEqual(launch.setting("X", {"X": ""}, {"X": "file"}), "file")
        self.assertEqual(launch.setting("X", {}, {}), "")

    def test_read_dotenv_parses_quotes_and_comments(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text('# c\nDEBUG=true\nJUPYTER_PASSWORD="abc def"\nEMPTY=\n', encoding="utf-8")
            v = launch.read_dotenv([p])
            self.assertEqual(v["DEBUG"], "true")
            self.assertEqual(v["JUPYTER_PASSWORD"], "abc def")

    def test_read_dotenv_understands_export_and_inline_comments(self):
        # the same syntax docker compose accepts in the .env next to docker-compose.yml
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("export DEBUG=true\nexport\tFAKENEX_COMPLETE=false  # off for a test\nJUPYTER_PASSWORD=Abcdefgh9876 # note\n"
                         "A=\"x # not a comment\" # comment\nB='y'  # c\nC=p#q\nD=  \nE=\"unterminated\n", encoding="utf-8")
            v = launch.read_dotenv([p])
            self.assertEqual(v["DEBUG"], "true")
            self.assertEqual(v["FAKENEX_COMPLETE"], "false")
            self.assertEqual(v["JUPYTER_PASSWORD"], "Abcdefgh9876")
            self.assertEqual(v["A"], "x # not a comment")
            self.assertEqual(v["B"], "y")
            self.assertEqual(v["C"], "p#q")  # "#" starts a comment only after whitespace
            self.assertEqual(v["D"], "")
            self.assertEqual(v["E"], "unterminated")
            self.assertNotIn("export DEBUG", v)

    def test_jupyter_kernels_get_a_private_user_name(self):
        env = {"PATH": "/bin", "JUPYTER_PASSWORD": "secret-value-123"}
        a, b = launch.jupyter_env("8080", env, {}), launch.jupyter_env("8080", env, {})
        self.assertNotIn("JUPYTER_PASSWORD", a)
        self.assertEqual((a["TRINO_HOST"], a["TRINO_PORT"], a["TRINO_SCHEME"]), ("127.0.0.1", "8080", "http"))
        self.assertRegex(a["FAKENEX_USER"], r"^alumno-[0-9a-f]{8}$")
        self.assertNotEqual(a["FAKENEX_USER"], b["FAKENEX_USER"])  # one name per container start, never the shared "alumno"
        self.assertEqual(launch.jupyter_env("8080", dict(env, FAKENEX_USER="ana"), {})["FAKENEX_USER"], "ana")
        self.assertEqual(launch.jupyter_env("8080", env, {"FAKENEX_USER": "eva"})["FAKENEX_USER"], "eva")

    def test_statement_with_trailing_slash_also_goes_through_the_shim(self):
        # Trino serves POST /v1/statement/ too; without this route it reached Trino directly (no UNNEST rewrite, no growth)
        for jupyter in (True, False):
            self.assertIn("path /v1/statement /v1/statement/\n", launch.caddyfile("8080", jupyter))

    def test_caddyfile_routes_jupyter_only_when_enabled(self):
        on, off = launch.caddyfile("8080", True), launch.caddyfile("8080", False)
        self.assertIn("handle /jupyter*", on)
        self.assertIn("127.0.0.1:8888", on)
        # explicit "*" matcher: without it Caddy reads a first argument starting with "/" as a path matcher, not as the target
        self.assertIn("redir * /jupyter/ 302", on)  # root opens the notebook
        self.assertNotIn("/jupyter", off)
        self.assertNotIn("8888", off)
        self.assertIn("respond `", off)  # root shows the landing page instead of Trino's "disabled" page
        self.assertNotIn("`", launch.LANDING)
        for cfg in (on, off):
            self.assertIn("127.0.0.1:8081", cfg)
            self.assertIn("trusted_proxies static private_ranges", cfg)  # keep X-Forwarded-Proto from the platform proxy

    def test_statement_posts_go_through_the_sql_shim(self):
        for jupyter in (True, False):
            cfg = launch.caddyfile("8080", jupyter)
            self.assertIn("method POST", cfg)
            self.assertIn("path /v1/statement", cfg)
            self.assertIn("reverse_proxy 127.0.0.1:8082", cfg)
            self.assertIn("request_buffers 1MB", cfg)  # chunked request bodies get a Content-Length before reaching the shim
            self.assertLess(cfg.index("@statement"), cfg.index("127.0.0.1:8081"))  # matched before the catch-all to Trino

    def test_public_routes_exist_in_both_modes(self):
        for jupyter in (True, False):
            cfg = launch.caddyfile("8080", jupyter)
            for route, name in launch.PUBLIC_ROUTES.items():
                self.assertIn("handle %s {" % route, cfg)
                self.assertIn("rewrite * /%s" % name, cfg)
            self.assertIn("root * /opt/public", cfg)
            self.assertIn("file_server", cfg)
        self.assertEqual(set(launch.PUBLIC_ROUTES), {"/tool", "/context", "/guide"})

    def test_jupyter_config_is_valid_python_with_base_url(self):
        cfg = launch.jupyter_config("argon2:$hash")
        compile(cfg, "jupyter_server_config.py", "exec")
        self.assertIn("base_url = '/jupyter'", cfg)
        self.assertIn("allow_remote_access = True", cfg)
        self.assertIn("terminals_enabled = False", cfg)
        self.assertNotIn("BuMi3", cfg)


if __name__ == "__main__":
    unittest.main()
