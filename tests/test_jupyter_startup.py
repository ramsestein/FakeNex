"""jupyter/startup.py (the IPython startup file of the built-in JupyterLab), loaded with a stand-in `trino` module."""
import importlib.util
import io
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / "jupyter" / "startup.py"


class _Cursor:
    description = [("x", "integer")]

    def execute(self, sql):
        self.sql = sql

    def fetchall(self):
        return [[1]]


class _Conn:
    def cursor(self):
        return _Cursor()

    def close(self):
        pass


def load(user=None):
    """Executes startup.py with FAKENEX_USER = `user` (unset when None); returns (module, list of trino.dbapi.connect kwargs)."""
    calls = []
    fake = types.ModuleType("trino")
    fake.dbapi = types.SimpleNamespace(connect=lambda **kw: calls.append(kw) or _Conn())
    env = {} if user is None else {"FAKENEX_USER": user}
    with mock.patch.dict(sys.modules, {"trino": fake}), mock.patch.dict(os.environ, env), mock.patch("sys.stdout", new=io.StringIO()):
        if user is None:
            os.environ.pop("FAKENEX_USER", None)
        spec = importlib.util.spec_from_file_location("fakenex_startup_under_test", PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod, calls


class StartupTests(unittest.TestCase):
    def test_default_user_is_private_to_the_kernel(self):
        a, calls = load()
        b, _ = load()
        self.assertRegex(a.USER, r"^alumno-[0-9a-f]{8}$")
        self.assertNotEqual(a.USER, b.USER)  # never the shared name "alumno"
        df = a.q("SELECT 1")
        self.assertEqual(list(df.columns), ["x"])
        self.assertEqual(calls[0]["user"], a.USER)

    def test_user_comes_from_fakenex_user_and_can_be_overridden(self):
        mod, calls = load("ana")
        self.assertEqual(mod.USER, "ana")
        mod.q("SELECT 1")
        mod.q("SELECT 1", user="bob")
        self.assertEqual([c["user"] for c in calls], ["ana", "bob"])


if __name__ == "__main__":
    unittest.main()
