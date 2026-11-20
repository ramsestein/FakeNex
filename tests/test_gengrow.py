"""Online cohort completion for a non-DataNex context document (runtime/gengrow.py), end to end without Trino.

The toy document of test_compose is generated and exported to Parquet as the image would do; the filters of a query come
from predicates.extract as in cohort.Augmenter; after GenericGrower.grow the warehouse (base + batch Parquet files) is
loaded into SQLite and the query is run there, so the test checks what a user would see: at least cohort.NEW_CASES more
root entities that satisfy the whole query, joins included.
"""
import datetime as dt
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import pyarrow.parquet as pq
import sqlglot

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

import cohort  # noqa: E402
import gengrow  # noqa: E402
import grow as G  # noqa: E402
import predicates as P  # noqa: E402

from datanex_fake import cli, trino_export  # noqa: E402
from datanex_fake.spec import parse_spec  # noqa: E402
from test_compose import TOY  # noqa: E402

TRINO_TYPES = {"integer": "integer", "double": "double", "date": "date", "timestamp(3)": "timestamp(3)", "varchar": "varchar"}
NOW = dt.datetime(2026, 11, 20, 12, 0, 0)
S = "datascope_gestor_prod"


def _lite(v):
    """SQLite value: timestamps and dates as ISO text (they sort and compare like the real types)."""
    if isinstance(v, dt.datetime):
        return v.isoformat(" ")
    if isinstance(v, dt.date):
        return v.isoformat()
    return v


class _Client:
    """The part of cohort.TrinoClient that gengrow uses (dictionary values), answered from the Parquet files."""

    def __init__(self, wh):
        self.wh = wh

    def query(self, sql):
        tree = sqlglot.parse_one(sql, read="trino")
        col = tree.expressions[0].name
        table = tree.find(sqlglot.exp.Table).name
        vals = sorted({v for f in G.parquet_files(self.wh / table) for v in pq.read_table(f).column(col).to_pylist() if v is not None})
        return [col], [[v] for v in vals]


class GenericGrowthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.ctx = d / "toy.md"
        cls.ctx.write_text(TOY, encoding="utf-8")
        cli.main(["--context", str(cls.ctx), "--out", str(d / "csv"), "--patients", "200", "--seed", "5"])
        trino_export.export(str(cls.ctx), str(d / "csv"), str(d / "none"), str(d / "trino"))
        cls.wh = d / "trino" / "warehouse" / S
        spec = parse_spec(cls.ctx)
        cls.columns = {t: spec[t].names for t in spec}
        cls.ctypes = {t: {c.name: TRINO_TYPES[c.type] for c in spec[t].columns} for t in spec}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def sqlite(self):
        db = sqlite3.connect(":memory:")
        for tdir in sorted(self.wh.iterdir()):
            files = G.parquet_files(tdir)
            if not files:
                continue
            rows = [r for f in files for r in pq.read_table(f).to_pylist()]
            cols = pq.read_schema(files[0]).names
            db.execute("CREATE TABLE %s (%s)" % (tdir.name, ", ".join('"%s"' % c for c in cols)))
            db.executemany("INSERT INTO %s VALUES (%s)" % (tdir.name, ",".join("?" * len(cols))),
                           [[_lite(r[c]) for c in cols]
                            for r in rows])
        return db

    def count(self, sql_sqlite):
        return self.sqlite().execute(sql_sqlite).fetchone()[0]

    def test_root_and_identifiers(self):
        g = gengrow.GenericGrower(self.ctx)
        self.assertEqual((g.root, g.root_key), ("patients", "pid"))
        self.assertEqual(g.identity_columns, {"pid", "vid"})  # lab_codes.code is a dictionary key, not under the root
        self.assertEqual(g.chain("results"), ["results", "visits", "patients"])

    def test_growth_satisfies_a_join_query(self):
        code = self.sqlite().execute("SELECT code FROM lab_codes ORDER BY code LIMIT 1").fetchone()[0]
        trino_sql = (f"SELECT DISTINCT p.pid FROM {S}.patients p JOIN {S}.visits v ON v.pid = p.pid "
                     f"JOIN {S}.results r ON r.vid = v.vid WHERE p.sex = 'M' AND v.ward LIKE 'WZ%' "
                     f"AND r.code = '{code}' AND r.value >= 9.9")
        lite = ("SELECT count(DISTINCT p.pid) FROM patients p JOIN visits v ON v.pid = p.pid JOIN results r ON r.vid = v.vid "
                f"WHERE p.sex = 'M' AND v.ward LIKE 'WZ%' AND r.code = '{code}' AND r.value >= 9.9")
        before = self.count(lite)
        self.assertLess(before, cohort.MIN_RESULTS)
        preds, _, alts = P.extract(sqlglot.parse_one(trino_sql, read="trino"), self.columns, self.ctypes, NOW)
        g = gengrow.GenericGrower(self.ctx)
        out = g.grow(_Client(self.wh), self.ctypes, preds, alts, cohort.NEW_CASES, 1234, self.wh, log=lambda *_: None)
        self.assertEqual(out["patients"], cohort.NEW_CASES)
        self.assertEqual(self.count(lite), before + cohort.NEW_CASES)
        db = self.sqlite()
        # identifiers of the batch are outside the base range and every reference still resolves
        self.assertEqual(db.execute(f"SELECT count(*) FROM patients WHERE pid >= {G.ID_BASE}").fetchone()[0], cohort.NEW_CASES)
        self.assertEqual(db.execute("SELECT count(*) FROM visits v LEFT JOIN patients p ON p.pid = v.pid WHERE p.pid IS NULL").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM results r LEFT JOIN visits v ON v.vid = r.vid WHERE v.vid IS NULL").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM results r LEFT JOIN lab_codes c ON c.code = r.code WHERE c.code IS NULL").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM visits WHERE end_ts < start_ts").fetchone()[0], 0)
        # the dictionary table is never appended to
        self.assertFalse(list((self.wh / "lab_codes").glob("grow_*.parquet")))

    def test_refusals_write_nothing(self):
        g = gengrow.GenericGrower(self.ctx)
        files = sorted(str(f) for f in self.wh.rglob("*.parquet"))
        for sql in (f"SELECT p.pid FROM {S}.patients p WHERE p.pid = 3",
                    f"SELECT r.pid FROM {S}.results r JOIN {S}.lab_codes c ON c.code = r.code WHERE c.code LIKE 'Q%'"):
            preds, _, alts = P.extract(sqlglot.parse_one(sql, read="trino"), self.columns, self.ctypes, NOW)
            with self.assertRaises(G.GrowError):
                g.grow(_Client(self.wh), self.ctypes, preds, alts, 10, 1, self.wh, log=lambda *_: None)
        self.assertEqual(sorted(str(f) for f in self.wh.rglob("*.parquet")), files)

    def test_negations_are_refused_by_the_augmenter(self):
        for sql, neg in ((f"SELECT p.pid FROM {S}.patients p WHERE NOT EXISTS (SELECT 1 FROM {S}.visits v WHERE v.pid = p.pid)", True),
                         (f"SELECT pid FROM {S}.patients WHERE pid NOT IN (SELECT pid FROM {S}.visits)", True),
                         (f"SELECT pid FROM {S}.patients EXCEPT SELECT pid FROM {S}.visits", True),
                         (f"SELECT pid FROM {S}.patients WHERE sex NOT IN ('F')", False)):
            self.assertEqual(cohort.has_negation(sqlglot.parse_one(sql, read="trino")), neg, sql)

    def test_augmenter_uses_the_root_key(self):
        g = gengrow.GenericGrower(self.ctx)
        a = cohort.Augmenter(("127.0.0.1", 1), generic=g, warehouse=str(self.wh), log=lambda *_: None)
        self.assertEqual((a.key, a.identity), ("pid", {"pid", "vid"}))
        probe = cohort.build_probe(sqlglot.parse_one(f"SELECT * FROM {S}.visits v WHERE v.ward = 'WA1'", read="trino"),
                                   self.columns, key="pid")
        self.assertIn("pid AS fnx_p", probe)


if __name__ == "__main__":
    unittest.main()
