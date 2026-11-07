"""Growing the FakeNex warehouse with patients that satisfy a query's filters (the generation step of cohort completion).

Given the filters extracted from a query (see predicates.py), `grow` uses the same patient simulator that built the base data
(datanex_fake) to create NEW patients in every table: for each new patient it tries the clinical modules (pneumonia, sepsis,
hip fracture, birth...) and keeps the one that naturally satisfies most filters; whatever is still missing (a drug, a lab value, a
code that no module emits...) is forced onto rows of that same patient. Everything else (episodes, care levels, labs,
vitals, administrations, microbiology, surgery...) is what the simulator produces. Text: one clinical course plus four reports
picked at random from other patients, re-keyed.

The new rows are appended to the warehouse as extra Parquet files next to the existing ones, so they are real data from then on
for every query (until the service is redeployed and rebuilt from the image). Generated patient_ref / episode_ref are >= ID_BASE.

Where this module sits in the request path
------------------------------------------
Caddy (public port) -> runtime/sqlshim.py (only POST /v1/statement; UNNEST rewrite) -> cohort.Augmenter.augment() -> the probe finds
fewer than cohort.MIN_RESULTS patients -> grow.grow() (this module) -> new Parquet files under the warehouse -> the user's query is sent
to Trino unchanged. This module never opens a network connection itself: every SQL statement it needs goes through the `client` object
it receives (cohort.TrinoClient in production, an in-memory stub in tests/test_grow.py), and its only side effect is writing files under
`<warehouse>/<table>/`.

Algorithm (grow -> Grower.build -> Grower.rekey -> Grower.write)
----------------------------------------------------------------
1. Filters. The positive filters (Pred objects, minus the key columns in KEEP_COLUMNS) are grouped per table *instance* and per column
   (`Keyer`, `group`): a self-join or a subquery over the same table is a separate instance that needs a row of its own. A
   `date_diff(unit, start, end) op n` filter is kept under the pseudo column SPAN. Negated filters (NOT EXISTS / NOT IN / anti-join) are
   grouped into forbidden groups (`forbid_groups`). Every top-level OR contributes one of its branches to each patient, alternating
   between patients (`case_preds`).
2. For each of the `n` patients (`Grower.build`):
   a. `anchor` picks the timeline date t0 from the first temporal filter it can solve (episodes first), capped so that the stay can end
      before today; without temporal filters, a random day of DEFAULT_RANGE. `window` moves the simulator's calendar around t0.
   b. `attempt` runs every candidate module (MODULES with inc70 > 0, the two birth modules that datanex_fake/sim.py adds to MODULES at
      import time, and the outpatient visit "am_visit") in random order, each on a fresh patient (filters on demographics.sex /
      birth_date are passed to make_patient), and rolls the simulator's tables back after each run. `score` adds, per table instance,
      the best fraction of filtered columns that one of the patient's rows satisfies. The best-scoring module wins; the loop stops
      early when a module satisfies every instance.
   c. The main episode is the patient's episode that best satisfies the episode filters (ties and no filters: the longest stay);
      every forced row of an episodic table is attached to it.
   d. `force` makes the remaining filters true on that patient's rows: per instance it keeps one row that already satisfies all its
      filters; otherwise it patches up to PATCH_ROWS of the best-scoring unclaimed rows of the main episode, or creates blank rows
      when there are none, copying the payload of a real matching row (a "seed", fetched with SQL through the client) and solving
      every filtered column with predicates.solve. Span filters are forced on the row and may lengthen its episode; laboratory and
      vital-sign names/codes are completed from the DataNex dictionaries (`sync_measure`).
   e. `enforce` deletes the patient's rows that satisfy a forbidden group; when such a row is an episode or the demographics row,
      the patient is dropped (not counted).
   f. Text: five reports copied from the clinical_reports_gestor Parquet files and re-keyed to the patient (`reports`).
3. `rekey` moves the simulator's own surrogate keys (INT_KEYS, STR_KEYS) out of the base data's range, per batch. patient_ref and
   episode_ref already come from a reserved range (GrowSim / _Ids: ID_BASE + batch * 1_000_000 + k, one counter for both).
4. `write` writes one Parquet file per table, `grow_NNNN.parquet` (NNNN = batch number), first under the hidden name
   `.tmp_grow_NNNN.parquet` (Trino's Hive connector skips files whose name starts with '.'), and then renames all of them.

Batches, keys and determinism
-----------------------------
The batch number is the number of `demographics/grow_*.parquet` files (`next_batch`), so it is derived from disk and survives a process
restart for as long as the warehouse files do. INT_KEYS get + 100_000_000 * (batch % 20 + 1): the offset cycles through 20 values, so
batch b and batch b + 20 use the same offset. STR_KEYS get the suffix "~g<batch>", unique per batch. All random choices come from
random.Random(seed) (cohort derives the seed from the canonical form of the filters), but the result also depends on the current date
(anchoring and the "never after now" caps) and on the warehouse content at that moment (seed rows, the text pool, the diag_ref map).

Atomicity and failure model
---------------------------
- Nothing is written until every patient has been built: an exception raised before `write` (a module that fails inside `attempt` is
  caught and skipped; any other exception propagates) leaves the warehouse as it was.
- Inside `write` each table's file appears atomically (os.replace of a fully written file), but the batch as a whole does not: the renames
  run one table after another, so a query running at that moment can see some tables of the batch and not others, and a crash between two
  renames leaves the batch partly visible (and counted by next_batch once demographics has been renamed). An exception while the hidden
  files are being built (for example a forced value that does not fit the column's Parquet type) leaves the `.tmp_grow_NNNN.parquet`
  files already written; Trino ignores them and the next growth with the same batch number overwrites them (but a truncated one, left
  by a process killed in the middle of pq.write_table, is read by Grower.write / text_pool before it can be overwritten: see write).
- There is no time limit inside this module: the caller's budget (cohort.Augmenter, 150 s) is only checked when `client.query` is called,
  so CPU-bound simulation and the final `write` run to completion even after the budget is spent.
- No locking here: cohort.Augmenter runs one growth at a time per process.

Interactions
------------
- runtime/predicates.py (P): Pred, satisfies, solve, _to_dt (filter evaluation and constraint solving).
- datanex_fake: generator.Sim (the simulator), modules.MODULES, sim.Config, catalogs / dictionaries (lab and vital vocabularies), and the
  Parquet layout written by datanex_fake/trino_export.py (one directory per table, schema read back from the existing files).
- runtime/cohort.py calls `grow()` and owns the lock, the time budget and the warehouse path (FAKENEX_WAREHOUSE). This module reads no
  environment variables.
"""
import copy
import datetime as dt
import math
import os
import random
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

try:
    import predicates as P  # runtime/ is on sys.path (tests, /opt in the container)
except ImportError:  # imported as part of a package
    from . import predicates as P

# Run from the repository (runtime/grow.py), the repository root holds datanex_fake/. In the container grow.py is /opt/grow.py, this
# inserts "/" (harmless) and datanex_fake is found as /opt/datanex_fake because /opt is already on sys.path (launch.py's directory).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from datanex_fake.generator import Sim  # noqa: E402
from datanex_fake.modules import MODULES  # noqa: E402
from datanex_fake.sim import Config  # noqa: E402

SCHEMA = "datascope_gestor_prod"  # schema prefix of the internal SQL statements (seed rows, diag_ref map)
ID_BASE = 1_000_000_000  # first generated patient_ref / episode_ref; the base data draws them from 1_000_000..8_499_999 (SimBase.uid)
PATCH_ROWS = 3  # per table instance: rows patched, or blank rows created, when no row satisfies the instance's filters yet
TEXT_TABLE = "clinical_reports_gestor"  # nested text table: never scored nor forced row by row, filled by Grower.reports
NO_WRITE = {"dic_lab_loinc"}  # the real DataNex dictionary: never forced and never appended to
NULL_EPISODE = {"rc"}  # documented: rc.episode_ref is always NULL
PATIENT_LEVEL = {"demographics", "exitus", "health_issues"}  # rows of these tables are not tied to the main episode in Grower.force
# When a drug name / ATC is forced without a seed row, the columns that describe the previous drug are cleared so the row never shows the
# name of one drug with the code of another: forced column -> columns set to NULL (unless they are filtered themselves).
SIBLINGS = {"drug_descr": ("drug_ref", "atc_ref", "atc_descr"), "atc_descr": ("atc_ref",), "atc_ref": ("atc_descr",)}
# A forced laboratory / vital name or code cannot keep the code, units (or panel) of a different parameter: the row is completed
# from the DataNex vocabulary (dic_lab_loinc for labs, dicc/rc/rc_sap.csv for rc) and, when the name is not in it, the row keeps
# no code at all. Same idea as SIBLINGS for drugs.
# table -> (code column, name column, panel column or None)
MEASURE_SYNC = {"labs": ("lab_sap_ref", "lab_descr", "lab_group_ref"), "rc": ("rc_sap_ref", "rc_descr", None)}
INT_KEYS = ("care_level_ref", "treatment_ref", "surgery_ref")  # integer surrogate keys of the simulator: shifted by Grower.rekey
STR_KEYS = ("case_ref", "sample_ref", "antibiogram_ref", "accession_number")  # varchar keys: Grower.rekey appends "~g<batch>"
# Identity and key columns: never grouped as filters, never forced, never copied from a seed row (they must stay the generated ones).
KEEP_COLUMNS = {"patient_ref", "episode_ref", *INT_KEYS, *STR_KEYS, "id"}
MAX_ATTEMPTS = 24  # cap on modules tried per patient; Grower.build has 20 candidates today, so every candidate is tried
DEFAULT_RANGE = (dt.datetime(2018, 3, 1), dt.datetime(2025, 6, 30))  # anchor dates when no temporal filter can be solved (base data window)
H = lambda h: dt.timedelta(hours=h)  # hours -> timedelta (same helper as datanex_fake/sim.py)
D = lambda d: dt.timedelta(days=d)  # days -> timedelta


class GrowError(Exception):
    """No patient could be generated (every patient was skipped or dropped); raised by `grow` before anything is written."""
    pass


class _Ids:
    """Sequential id counter shared by patients and episodes of one batch: the first `next()` returns start + 1."""

    def __init__(self, start):
        self.n = start

    def next(self):
        """Advances and returns the next id. Ids consumed by rolled-back attempts are not reused (gaps are expected)."""
        self.n += 1
        return self.n


class GrowSim(Sim):
    """The base simulator, with patient/episode ids from a reserved range.

    `ids` is an _Ids counter starting at ID_BASE + batch * 1_000_000 (Grower.make_sim), so every generated patient_ref and episode_ref
    is unique across batches as long as one batch consumes fewer than 1_000_000 ids. Every other kind of id keeps the base behaviour
    (random, unique within this simulator only), which is why Grower.rekey shifts those keys afterwards.
    """

    def __init__(self, cfg, ids):
        super().__init__(cfg)
        self.ids = ids

    def uid(self, kind, lo=1_000_000, hi=8_499_999):
        """Id of `kind`: "p" (patient) and "e" (episode) from the reserved counter; any other kind from SimBase.uid(kind, lo, hi)."""
        if kind in ("p", "e"):
            return self.ids.next()
        return super().uid(kind, lo, hi)


# ------------------------------------------------------------------ predicates
def _q(s):
    """SQL string literal for `s` (single quotes doubled), so a value taken from the user's query cannot end the literal."""
    return "'" + str(s).replace("'", "''") + "'"


def pred_sql(p):
    """Trino SQL condition equivalent to Pred `p`, used only to look up seed rows (Grower.seeds); None when not translatable.

    Returns None for datetime values (temporal filters are never used to pick seeds) and for the ops that have no entry below
    (nin, span, any). The column name comes from the schema and is double-quoted. String values go through _q in eq / ne / in / like /
    nlike; regex patterns too. The ge / gt / le / lt entries insert `p.value` with plain %s: a numeric value gives a valid literal, a
    string value (a range over a varchar column, e.g. code >= 'I20') is inserted unquoted, and so is a datetime inside an IN tuple
    (str(datetime)). Failure mode: the statement is rejected by Trino and client.query raises, which aborts the whole growth.
    """
    c = '"%s"' % p.column
    if isinstance(p.value, dt.datetime):
        return None
    q = lambda v: _q(v) if isinstance(v, str) else str(v)  # strings quoted, numbers as written by Python
    if p.ci and p.op in ("eq", "in", "like"):  # lower()/upper() in the query: look for the real values ignoring case
        c = 'lower("%s")' % p.column
        q = lambda v: "lower(%s)" % _q(v) if isinstance(v, str) else str(v)
    rx = "(?i)" if p.ci else ""  # case-insensitive flag prefixed to regexp_like patterns of a lower()/upper() filter
    # op -> SQL text; built lazily so only the entry for p.op is evaluated (ne / nlike / nregex / ranges keep the column unwrapped)
    return {"eq": lambda: "%s = %s" % (c, q(p.value)), "ne": lambda: "%s <> %s" % (c, q(p.value)),
            "in": lambda: "%s IN (%s)" % (c, ", ".join(q(x) for x in p.value)), "like": lambda: "%s LIKE %s" % (c, q(p.value)),
            "regex": lambda: "regexp_like(%s, %s)" % (c, _q(rx + p.value)),             "nlike": lambda: "%s NOT LIKE %s" % (c, q(p.value)), "nregex": lambda: "NOT regexp_like(%s, %s)" % (c, _q(rx + p.value)),
            "ge": lambda: "%s >= %s" % (c, p.value),
            "gt": lambda: "%s > %s" % (c, p.value), "le": lambda: "%s <= %s" % (c, p.value), "lt": lambda: "%s < %s" % (c, p.value),
            "isnull": lambda: "%s IS NULL" % c, "notnull": lambda: "%s IS NOT NULL" % c}.get(p.op, lambda: None)()


SPAN = "@span"  # pseudo column holding the date_diff(start, end) filters of one table instance


class Keyer:
    """Names the instances of each table in the filters: 'diagnostics' for the first alias, 'diagnostics#1' for the second (self-joins,
    subqueries over the same table). Every instance needs its own rows, since e.g. one diagnosis row cannot be both N10 and J18.

    The instance identity is (Pred.table, Pred.alias); predicates.py builds the alias from the SQL alias plus the id() of its scope, so
    one Keyer is only meaningful for the Preds of a single `extract` call. `grow` shares one Keyer between `group` and `case_preds`, so
    the common filters and the OR branches of the same alias land in the same instance.
    """

    def __init__(self):
        self.m = {}  # (table, alias) -> instance name, in order of first appearance

    def key(self, p):
        """Instance name for Pred `p`: the table name for the first alias seen on that table, then 'table#1', 'table#2'..."""
        k = (p.table, p.alias)
        if k not in self.m:
            n = sum(1 for kk in self.m if kk[0] == p.table)  # instances of this table already named
            self.m[k] = p.table if n == 0 else "%s#%d" % (p.table, n)
        return self.m[k]


def tbl(key):
    """Table name of an instance name ('diagnostics#1' -> 'diagnostics')."""
    return key.split("#", 1)[0]


def group(preds, keyer):
    """{instance: {column or SPAN: [Pred]}} of the positive filters. Negated filters (Pred.neg) and filters on KEEP_COLUMNS are left out."""
    out = {}
    for p in preds:
        if p.column not in KEEP_COLUMNS and not p.neg:
            out.setdefault(keyer.key(p), {}).setdefault(SPAN if p.op == "span" else p.column, []).append(p)
    return out


def forbid_groups(preds):
    """{(group, table): [Pred]}: conjunctions of filters that NO row of the generated patient may satisfy (NOT EXISTS / NOT IN / anti-join).

    `group` is Pred.neg, the id that predicates.py gives to one negated scope (or to one branch of a negated OR); filters on several
    tables inside the same negation become one group per table. Filters on KEEP_COLUMNS are kept here (unlike `group`), because
    the "any row of the table" marker of predicates.py is a Pred on patient_ref with op "any".
    """
    out = {}
    for p in preds:
        if p.neg:
            out.setdefault((p.neg, p.table), []).append(p)
    return out


UNREMOVABLE = {"episodes", "demographics"}  # a patient cannot lose these rows: if they violate a negation, the patient is not valid


def violates(row, preds, ctypes_t):
    """True when `row` satisfies EVERY Pred of one forbidden group (so the row must go). Span preds are evaluated with span_ok;
    an "any" pred is always satisfied (P.satisfies), so a group made only of it matches every row of the table."""
    for p in preds:
        if p.op == "span":
            if not span_ok(p, row):
                return False
        elif not P.satisfies(p, row.get(p.column), ctypes_t.get(p.column, "varchar")):
            return False
    return True


def case_preds(common, alts, i, keyer):
    """{instance: {column: [Pred]}} for patient i: the common filters plus one branch of every OR (alternating between patients).

    `common` is copied (new dicts and lists) so the branches added for one patient never leak into the next one. Branch
    i % len(alt) is used, so with two branches patients 0, 2, 4... take the first one and 1, 3, 5... the second one.
    """
    merged = {t: {c: list(ps) for c, ps in cols.items()} for t, cols in common.items()}
    for alt in alts:
        for p in alt[i % len(alt)]:
            if p.column not in KEEP_COLUMNS and not p.neg:
                merged.setdefault(keyer.key(p), {}).setdefault(SPAN if p.op == "span" else p.column, []).append(p)
    return merged


# ------------------------------------------------------------------ values and rows
def _is_temporal(ctype):
    """True for Trino types `date` and `timestamp(...)` (ctype as reported by information_schema, lower case)."""
    return ctype == "date" or ctype.startswith("timestamp")


def norm_row(r):
    """Simulator row -> warehouse column names: a trailing '_' is dropped (the simulator writes `class_` because `class` is a
    Python keyword; the column is diagnostics."class" / procedures."class")."""
    return {(k[:-1] if k.endswith("_") else k): v for k, v in r.items()}


# Seconds per date_diff unit, used by span_ok / force_span / Grower.anchor. month = 30.4375 days and year = 365.25 days (averages):
# Trino's date_diff('month' | 'year', ...) counts calendar boundaries instead, so near a boundary the two can differ by one unit.
UNIT_SECONDS = {"minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2629800, "year": 31557600}


def span_ok(p, row):
    """date_diff(unit, start, end) op n on one row; p.column is the end column, p.value = (start column, unit, op, n).

    The difference is floor((end - start) / UNIT_SECONDS[unit]); a NULL start or end never satisfies the filter.
    """
    start, unit, op, n = p.value
    s, e = row.get(start), row.get(p.column)
    if s is None or e is None:
        return False
    v = math.floor((P._to_dt(e) - P._to_dt(s)).total_seconds() / UNIT_SECONDS[unit])
    return {"gt": v > n, "ge": v >= n, "lt": v < n, "le": v <= n, "eq": v == n}[op]


def force_span(p, row):
    """Changes `row` in place so that the span Pred `p` holds: the end becomes start + (k + 0.25) units.

    k is the smallest whole number of units that satisfies op n (n + 1 for gt, n - 1 for lt, n otherwise, never below 0); the extra
    quarter unit keeps the floor() of span_ok on k. With a start, the end is moved; when that end would be after now, the end is set to
    now - 1 h and the start is moved back by the same span instead (the start may then fall before its episode's start: the caller,
    Grower.force, only lengthens the episode's end through Grower.extend_episode). Without a start but with an end, the start is set to
    end - span. With neither, nothing changes.
    """
    start, unit, op, n = p.value
    k = max({"gt": n + 1, "ge": n, "lt": n - 1, "le": n, "eq": n}[op], 0)  # whole units that satisfy `op n`
    delta = dt.timedelta(seconds=(k + 0.25) * UNIT_SECONDS[unit])
    s, e = row.get(start), row.get(p.column)
    now = dt.datetime.now().replace(microsecond=0)
    if s is not None:
        end = P._to_dt(s) + delta
        if end > now:  # never end in the future: move the start back instead
            end, s = now - dt.timedelta(hours=1), now - dt.timedelta(hours=1) - delta
            row[start] = s
        row[p.column] = end
    elif e is not None:
        row[start] = P._to_dt(e) - delta


def row_score(row, cols, ctypes_t):
    """Fraction of the filtered columns of one table instance that this row satisfies.

    `cols` is {column or SPAN: [Pred]}; a column counts when all its preds hold. A NULL value only counts when one of its preds is
    `isnull` (so a NULL does not "satisfy" ne / nlike / nregex here). An instance without filters scores 1.0.
    """
    if not cols:
        return 1.0
    ok = 0
    for c, ps in cols.items():
        if c == SPAN:
            ok += all(span_ok(p, row) for p in ps)
        elif (row.get(c) is not None or any(p.op == "isnull" for p in ps)) and all(P.satisfies(p, row.get(c), ctypes_t[c]) for p in ps):
            ok += 1
    return ok / len(cols)


def coerce(v, t):
    """Python value `v` converted to what pyarrow expects for Parquet field type `t` (the type of the existing warehouse file).

    timestamp -> datetime truncated to whole seconds (the files are timestamp[ms], Trino timestamp(3)); date -> date; integer -> int(v);
    floating -> float(v); string -> the value as text (datetimes as 'YYYY-MM-DD HH:MM:SS', dates as ISO). Other types pass through.
    Failure mode: a value that cannot be converted (for example the "N/A" that predicates.candidates offers as a last resort for a
    "not X" filter, forced into an integer column) raises ValueError, which propagates out of Grower.write.
    """
    if v is None:
        return None
    if pa.types.is_timestamp(t):
        return P._to_dt(v).replace(microsecond=0)
    if pa.types.is_date(t):
        return P._to_dt(v).date()
    if pa.types.is_integer(t):
        return int(v)
    if pa.types.is_floating(t):
        return float(v)
    if pa.types.is_string(t):
        if isinstance(v, dt.datetime):
            return v.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(v, dt.date):
            return v.isoformat()
        return str(v)
    return v


def _norm(value):
    """Lookup key for a parameter name: whitespace collapsed to single spaces and casefolded."""
    return " ".join(str(value).split()).casefold()


_MEASURE_VOCAB = {}  # table -> (by_ref, by_descr), filled once per process by measure_vocab


def measure_vocab(table):
    """``(by_ref, by_descr)`` for ``labs`` / ``rc``: ref -> (descr, units, group), norm(descr) -> (ref, units, group).

    The vocabulary is the exported DataNex dictionary; the parameters the simulator models keep the units the warehouse
    reports (``catalogs``), and the rest of the dictionary is used as exported, without a panel.

    Sources: datanex_fake.dictionaries rows of "dic_lab_loinc_descr" (labs) or "rc_sap" (rc), then the catalog entries
    (catalogs.LABS / catalogs.VITALS: (ref, descr, units, ...); for labs the last element is the panel) override them by ref. When two
    refs share a normalised name, by_descr keeps the first one met. Cached in _MEASURE_VOCAB (read-only afterwards).
    """
    if table not in _MEASURE_VOCAB:
        from datanex_fake import catalogs as C, dictionaries as D  # local import: D shadows the module-level days helper here
        ref_col, descr_col, _ = MEASURE_SYNC[table]
        modeled = C.LABS if table == "labs" else C.VITALS
        by_ref = {}
        for row in D.rows("dic_lab_loinc_descr" if table == "labs" else "rc_sap"):
            by_ref[row[ref_col]] = (row[descr_col], row.get("units"), None)  # the dictionary has no panel column
        for ref, descr, units, *_rest in modeled.values():
            by_ref[ref] = (descr, units, _rest[-1] if table == "labs" else None)  # modelled parameters: the units the warehouse reports
        by_descr = {}
        for ref, (descr, units, group) in by_ref.items():
            by_descr.setdefault(_norm(descr), (ref, units, group))
        _MEASURE_VOCAB[table] = (by_ref, by_descr)
    return _MEASURE_VOCAB[table]


class Grower:
    """State of one growth (one batch): the internal SQL client, the schema, the warehouse path and the random generator.

    One Grower is created per `grow` call. Its methods build patients (`build`), shift the keys (`rekey`) and write the batch
    (`write`). Seed rows are cached per (table, filters) for the life of the Grower, i.e. for one batch.
    """

    def __init__(self, client, columns, ctypes, warehouse, rng, log=print):
        """`client`: object with query(sql) -> (columns, rows) (cohort.TrinoClient or a test stub); `columns` / `ctypes`: the schema as
        {table: [column]} / {table: {column: trino type}}; `warehouse`: directory with one sub-directory per table; `rng`: random.Random
        driving every choice; `log`: callable for one-line messages."""
        self.client, self.columns, self.ctypes, self.rng, self.log = client, columns, ctypes, rng, log
        self.wh = Path(warehouse)
        self._seed_cache = {}  # (table, sorted Pred keys) -> list of seed rows (possibly empty)
        self.keyer = Keyer()
        self.salt = "%012x" % rng.getrandbits(48)  # 48 random bits as 12 hex digits: varies the seed-row order between growths

    # -- seeds: real rows (via Trino) whose content satisfies the categorical filters; copied so a forced value stays coherent
    def _rowkey(self, t):
        """SQL expression used to ORDER the seed rows of table `t`: xxhash64 over the salt and the first 8 scalar columns as text.

        Deterministic for a given salt and table content, and without the bias of the physical row order. row(...) / array(...)
        columns are left out (they cannot be CAST to varchar). concat_ws skips NULLs.
        """
        scalar = [c for c in self.columns[t] if not self.ctypes[t][c].startswith(("row(", "array("))][:8]
        return "xxhash64(to_utf8('%s' || concat_ws('|', %s)))" % (self.salt, ", ".join('CAST("%s" AS varchar)' % c for c in scalar))

    def seeds(self, t, cols):
        """Up to 40 real rows of table `t` that satisfy the instance's filters, fetched through the client; cached per filters.

        First try: every filter that pred_sql can translate (temporal ones never are). Second try, when the first one finds nothing or has
        no translatable filter: only the categorical ops listed below ("nin" has no pred_sql translation, so it never takes part). The
        result may be empty (a value that does not exist in the warehouse). Side effect: one or two SELECTs on Trino. Failure mode: a
        statement Trino rejects (see pred_sql) raises from client.query and aborts the growth.
        """
        preds = [p for ps in cols.values() for p in ps]
        key = (t, tuple(sorted(p.key() for p in preds)))
        if key not in self._seed_cache:
            rows = []
            for kinds in (None, ("eq", "in", "like", "regex", "ne", "nin")):
                conds = [s for p in preds if kinds is None or p.op in kinds for s in [pred_sql(p)] if s]
                if not conds:
                    continue
                cols_, data = self.client.query("SELECT * FROM %s.%s WHERE %s ORDER BY %s LIMIT 40"
                                                % (SCHEMA, t, " AND ".join(conds), self._rowkey(t)))
                names = [c["name"] for c in cols_]  # Trino's column descriptors: {"name": ..., "type": ...}
                rows = [dict(zip(names, r)) for r in data]  # JSON values: temporal columns arrive as strings (never copied, see payload)
                if rows:
                    break
            self._seed_cache[key] = rows
        return self._seed_cache[key]

    def payload(self, t):
        """Columns copied from a seed row onto a patched row: everything except KEEP_COLUMNS (ids and keys), temporal columns (the
        dates stay those of the generated timeline) and creation_date (a varchar date in the text table)."""
        return [c for c in self.columns[t] if c not in KEEP_COLUMNS and not _is_temporal(self.ctypes[t][c]) and c != "creation_date"]

    # -- the simulator
    def make_sim(self, batch):
        """A fresh GrowSim for `batch`: ids from ID_BASE + batch * 1_000_000, its own random stream, the warehouse's diag_ref map.

        Config(n_patients=0) keeps the defaults (seed 42, calendar 2018-2025). SimBase.__init__ draws the staff ids, cl_counter
        (care_level_ref sequence) and case_counter from random.Random(cfg.seed) before `sim.r` is replaced here, so those starting
        values are the same in every batch (and in the base data); Grower.rekey's offsets are what keeps the batches apart.
        cur_heap / seq exist because process_acute -> after_stay -> schedule_followup pushes follow-up visits onto the heap that
        SimBase.run normally drains; nothing drains it here, so those follow-up visits are never generated.
        Side effect: one SELECT on Trino (code -> min(diag_ref) over diagnostics, base and generated rows).
        """
        cfg = Config(n_patients=0)
        sim = GrowSim(cfg, _Ids(ID_BASE + batch * 1_000_000))
        sim.r = random.Random(self.rng.getrandbits(48))
        sim.cur_heap, sim.seq = [], 0
        _, rows = self.client.query("SELECT code, min(diag_ref) FROM %s.diagnostics GROUP BY 1" % SCHEMA)
        # SimBase.diag_ref gives a code missing from this map the number len(map) + 1
        sim.diag_refs = {c: int(r) for c, r in rows}  # the base data's code -> diag_ref map, so new codes do not collide
        return sim

    @staticmethod
    def window(sim, t0):
        """Moves the simulator's calendar around the anchor `t0` (called once per patient; mutates `sim`).

        cfg.start = t0 - 20 days (make_patient measures ages at cfg.start); sim.end = t0 + 150 days but never later than now - 1 h,
        and at least t0 + 1 day (process_acute caps a stay at sim.end; an exitus row is only written up to sim.end); load_cap (the
        latest load_date) = min(sim.end + 2 days, now).
        """
        now = dt.datetime.now().replace(microsecond=0)
        sim.cfg.start = (t0 - D(20)).date()
        sim.cfg.end = (min(t0 + D(150), now)).date()
        sim.start = dt.datetime.combine(sim.cfg.start, dt.time(0))
        sim.end = max(min(t0 + D(150), now - H(1)), t0 + D(1))  # nothing happens after today
        sim.load_cap = min(sim.end + D(2), now)

    def anchor(self, preds):
        """Anchor datetime t0 of one patient's timeline, from the filters `preds` ({instance: {column: [Pred]}}).

        Instances are visited episodes first, then by name; the first temporal column (or a column compared with a datetime) whose
        filters predicates.solve can satisfy gives the date. birth_date (handled by `attempt`), load_date and SPAN are skipped. The
        time of day is replaced by a random 07:00-20:59, and t0 is capped at now - (3 days + the longest gt/ge/eq span), so a stay that
        starts at t0 (and a forced long span) can end before today. Without a usable filter: a random day of DEFAULT_RANGE.
        Failure mode: a solved value that _to_dt cannot read (e.g. the string that a LIKE filter over a timestamp column produces)
        raises NotConst, which aborts the growth.
        """
        now = dt.datetime.now().replace(microsecond=0)
        # longest lower-bounded span filter, in days (a `> 30 days in ICU` stay needs 30 days of room before today)
        span_days = max([abs(p.value[3]) * UNIT_SECONDS[p.value[1]] / 86400 for ps in preds.values() for p in ps.get(SPAN, [])
                         if p.value[2] in ("gt", "ge", "eq")] or [0])
        latest = now - D(3 + span_days)  # the stay must end before today

        def pick(d):
            """The day of `d` at a random time between 07:00 and 20:59, never later than `latest`."""
            d = d.replace(hour=0, minute=0, second=0, microsecond=0) + H(self.rng.randint(7, 20)) + dt.timedelta(minutes=self.rng.randint(0, 59))
            return min(d, latest)

        for t in sorted(preds, key=lambda t: (tbl(t) != "episodes", t)):  # False sorts first: episodes instances lead
            for col, ps in preds[t].items():
                if col in ("birth_date", "load_date", SPAN):
                    continue
                ctype = self.ctypes[tbl(t)][col]
                if not (_is_temporal(ctype) or any(isinstance(p.value, dt.datetime) for p in ps)):
                    continue
                ok, val = P.solve(ps, ctype, None, self.rng)
                if ok and val is not None:
                    return pick(P._to_dt(val))
        a, b = DEFAULT_RANGE
        return pick(a + D(self.rng.randint(0, (b - a).days)))

    def attempt(self, sim, name, t0, prefs):
        """Runs one module for a fresh patient; returns (patient, new rows by table). The simulator is rolled back.

        `name` is a MODULES key (process_acute at t0) or "am_visit" (process_am at t0). The patient's sex and birth date come from the
        filters on the "demographics" instance when predicates.solve can satisfy them (only that first instance is read); otherwise
        the age is drawn uniformly from the module's age range (at least 0.5 years; 18-90 for am_visit). Birth modules always
        create a woman. Background mortality is switched off (p.death = None): only the module itself can make the patient die, and
        then an exitus row is added when the death is not after sim.end. The anchor t0 is not checked against the birth date.
        The rows returned are those appended to sim.t during the run, column names normalised (norm_row); they include any other
        patient the module creates (the newborn of a birth module). `finally` truncates every sim.t table back to its length before
        the run, so the simulator keeps no rows; other simulator state (used ids, counters, diag_refs, p.busy) is not rolled back.
        Failure mode: any exception from the module is logged and gives (None, {}): that module is just not a candidate.
        """
        mark = {t: len(v) for t, v in sim.t.items()}  # rows per table before the run (rollback point)
        try:
            kw = {}
            demo = prefs.get("demographics", {})
            if "sex" in demo:
                ok, v = P.solve(demo["sex"], "integer", None, self.rng)
                if ok:
                    kw["sex"] = int(v)
            if "birth_date" in demo:
                ok, v = P.solve(demo["birth_date"], "date", None, self.rng)
                if ok:
                    kw["birth"] = P._to_dt(v).date()
            m = MODULES.get(name)  # None for "am_visit"
            if "birth" not in kw:
                lo, hi = (m["age"] if m else (18, 90))
                kw["age"] = sim.r.uniform(max(lo, 0.5), hi)
            if name.startswith("birth_"):
                kw["sex"] = 2  # overrides a sex filter: a delivery is always a woman's
            p = sim.make_patient(**kw)
            p.death = None
            p.busy = sim.start  # the patient is free from the start of the window
            sim.emit_patient(p)
            if m is None:
                sim.process_am(p, t0)
            else:
                sim.process_acute(p, name, m, t0)
            if p.death and p.death <= sim.end:  # SimBase.finish is not called here, so the exitus row is added explicitly
                sim.add("exitus", patient_ref=p.pid, exitus_date=p.death.date(), load_date=sim.load_cap)
            new = {t: [norm_row(r) for r in sim.t[t][mark.get(t, 0):]] for t in sim.t if len(sim.t[t]) > mark.get(t, 0)}
            return p, new
        except Exception as exc:  # a module that cannot run at this date/age is just not a candidate
            self.log("[grow] attempt %s failed: %s: %s" % (name, type(exc).__name__, str(exc)[:120]))
            return None, {}
        finally:
            for t in list(sim.t):
                del sim.t[t][mark.get(t, 0):]  # tables first created during the run (mark 0) are emptied

    def score(self, new, pid, prefs):
        """How well the rows of one attempt fit the filters: for every table instance (text table and unknown tables excluded), the
        best row_score among patient `pid`'s rows of that table, summed. Rows of any episode count, and two instances of one table
        may be scored on the same row (Grower.force separates them later)."""
        total = 0.0
        for t, cols in prefs.items():
            tt = tbl(t)
            if tt == TEXT_TABLE or tt not in self.columns:
                continue
            mine = [r for r in new.get(tt, []) if r.get("patient_ref") == pid]
            total += max((row_score(r, cols, self.ctypes[tt]) for r in mine), default=0.0)
        return total

    def need(self, prefs):
        """The score of a perfect attempt: the number of scored table instances (see `score`)."""
        return float(sum(1 for t in prefs if tbl(t) != TEXT_TABLE and tbl(t) in self.columns))

    # -- forcing what the simulator did not produce
    def blank(self, t, pid, ep, win):
        """A new row of table `t` for patient `pid` with every column NULL except the ids and the temporal columns.

        episode_ref = `ep` (except rc, whose episode_ref stays NULL). Every temporal column other than birth_date gets its own random
        time in win[0] .. win[0] + 10 h (600 minutes), drawn independently per column, so a start/end pair of a blank row is not ordered;
        load_date = min(win[1] + 1 h, now). Keys in KEEP_COLUMNS (care_level_ref, surgery_ref...) stay NULL: they are never forced and
        rekey skips NULLs. The row is not attached anywhere: the caller appends it to the batch.
        """
        row = {c: None for c in self.columns[t]}
        row["patient_ref"] = pid
        if "episode_ref" in row and t not in NULL_EPISODE:
            row["episode_ref"] = ep
        for c in self.columns[t]:
            ct = self.ctypes[t][c]
            if _is_temporal(ct) and c != "birth_date":
                row[c] = min(win[1] + H(1), dt.datetime.now()) if c == "load_date" else win[0] + dt.timedelta(minutes=self.rng.randint(0, 600))
        return row

    @staticmethod
    def extend_episode(new, table, row, end):
        """A forced long stay (care level, movement...) must fit inside its episode.

        Moves the end_date of `row`'s episode (in the batch rows `new`) forward to `end` when it ends earlier. Only the end is moved;
        the episode's start, its adm_disch / care-level rows and the patient's later episodes are left as they are.
        """
        if table == "episodes" or row.get("episode_ref") is None or end is None:
            return
        end = P._to_dt(end)
        for e in new.get("episodes", []):
            if e.get("episode_ref") == row["episode_ref"] and e.get("end_date") is not None and P._to_dt(e["end_date"]) < end:
                e["end_date"] = end

    def sync_measure(self, t, r, cols):
        """Completes a forced name/code of `labs` / `rc` from the dictionary, so the row never mixes two parameters.

        Mutates row `r`. Precedence: a filtered code that the vocabulary knows sets the name, units and panel; else a filtered name
        sets the code, units and panel of that name, or NULLs when the name is unknown; else a filtered code unknown to the vocabulary
        gets the synthetic name "Parámetro <code> (sintético)" / "Constante <code> (sintético)" and no units / panel. When neither the
        code nor the name is filtered, the row is left as it is (e.g. a result_num filter alone keeps the parameter of the patched row).
        """
        ref_col, descr_col, group_col = MEASURE_SYNC[t]
        by_ref, by_descr = measure_vocab(t)
        if ref_col in cols and r.get(ref_col) in by_ref:  # a real code is the key: the description follows it
            r[descr_col], units, group = by_ref[r[ref_col]]
        elif descr_col in cols:
            ref, units, group = by_descr.get(_norm(r.get(descr_col)), (None, None, None))
            r[ref_col] = ref
        elif ref_col in cols:  # a code the dictionary does not know: no description or units can be claimed for it
            r[descr_col] = "%s %s (sintético)" % ("Parámetro" if t == "labs" else "Constante", r.get(ref_col))
            units, group = None, None
        else:
            return
        r["units"] = units
        if group_col:
            r[group_col] = group

    def force(self, new, pid, ep, win, prefs):
        """Makes every table instance's filters true on patient `pid`'s rows of the batch `new` (mutated in place).

        `ep` is the main episode (None when the patient has none), `win` its (start, end), `prefs` {instance: {column: [Pred]}}.
        Per instance (text table, unknown tables and NO_WRITE skipped):
          1. Scope: the patient's rows of the table; for episodic tables only those of the main episode, so that a join on episode_ref
             finds the forced rows together. Patient-level tables (PATIENT_LEVEL) and rc use every row of the patient.
          2. If an unclaimed row of the scope already satisfies everything (row_score 1.0) it is claimed and nothing is changed.
          3. Otherwise the targets are the PATCH_ROWS best-scoring unclaimed rows of the scope or, when there are none, new blank rows
             (1 for demographics / exitus, PATCH_ROWS otherwise) appended to the batch. Claiming keeps the rows of one instance away
             from the next instance of the same table (a self-join needs two different rows).
          4. Each target gets the payload of one random seed row (when Grower.seeds found any), then every filtered column that does
             not hold yet is solved (predicates.solve, the current value as template); a column that cannot be solved keeps its value.
          5. Coherence fixes: without seeds, the SIBLINGS of a forced drug column are cleared and a forced diagnosis code gets the
             description "Diagnóstico <code> (sintético)"; span filters are forced (force_span) and lengthen the episode
             (extend_episode); labs / rc rows are completed from the vocabulary (sync_measure).
        A patched row keeps everything that is not in its payload or filters (e.g. a patched diagnosis keeps its own class, or takes
        the seed's class with a seed); a blank row has NULL in every column that is neither filtered nor in the payload.
        Side effects: rows of `new` changed, blank rows appended, Grower.seeds queries (cached).
        """
        rng = self.rng
        claimed = set()  # a row can only satisfy one instance of the table (a self-join needs two different rows)
        for t, cols in prefs.items():
            tt = tbl(t)
            if tt == TEXT_TABLE or tt not in self.columns or tt in NO_WRITE:
                continue
            ct = self.ctypes[tt]
            mine = [r for r in new.setdefault(tt, []) if r.get("patient_ref") == pid]
            # rows that belong to an episode must sit in the patient's main episode, or a join by episode_ref would not find them together
            episodic = ep is not None and "episode_ref" in self.columns[tt] and tt not in NULL_EPISODE and tt not in PATIENT_LEVEL
            scope = [r for r in mine if r.get("episode_ref") == ep] if episodic else mine
            done = [r for r in scope if id(r) not in claimed and row_score(r, cols, ct) >= 1.0]
            if done:
                claimed.add(id(done[0]))
                continue
            free = [r for r in scope if id(r) not in claimed]
            if free:
                targets = sorted(free, key=lambda r: -row_score(r, cols, ct))[:PATCH_ROWS]  # stable sort: ties keep the simulator's order
            else:
                targets = [self.blank(tt, pid, ep, win) for _ in range(1 if tt in ("demographics", "exitus") else PATCH_ROWS)]
                new[tt].extend(targets)
            claimed.update(id(r) for r in targets)
            seeds = self.seeds(tt, cols)
            for r in targets:
                if seeds:
                    seed = rng.choice(seeds)
                    for c in self.payload(tt):
                        if c in seed:
                            r[c] = seed[c]
                for c, ps in cols.items():
                    if c == SPAN:
                        continue
                    cur = r.get(c)
                    if cur is not None and all(P.satisfies(p, cur, ct[c]) for p in ps):
                        continue
                    ok, val = P.solve(ps, ct[c], cur, rng)
                    if ok:
                        r[c] = val
                if not seeds:  # a forced name/code the base does not know: never keep the previous item's siblings
                    for c, sibs in SIBLINGS.items():
                        if c in cols:
                            for s in sibs:
                                if s in self.columns[tt] and s not in cols:
                                    r[s] = None
                for p in cols.get(SPAN, []):
                    if not span_ok(p, r):
                        force_span(p, r)
                        self.extend_episode(new, tt, r, r.get(p.column))
                if tt == "diagnostics" and not seeds and "code" in cols and "diag_descr" not in cols and r.get("code"):
                    r["diag_descr"] = "Diagnóstico %s (sintético)" % r["code"]  # never keep another diagnosis' description on a forced code
                if tt in MEASURE_SYNC:
                    self.sync_measure(tt, r, cols)

    # -- text
    def text_pool(self):
        """Every clinical_reports_gestor row currently in the warehouse (base file and earlier grow files), as Python dicts sorted by
        id. Reads the whole text table into memory once per growth; its nested `demographic_data` / `sections` stay dicts / lists."""
        d = self.wh / TEXT_TABLE
        files = sorted(f for f in d.glob("*.parquet"))  # Path.glob also matches hidden names: a leftover .tmp_grow_* file is read too
        pool = pq.read_table([str(f) for f in files]).to_pylist() if files else []
        pool.sort(key=lambda r: str(r["id"]))  # a fixed order, so rng.choice is reproducible for a given pool
        return pool

    def reports(self, pool, pid, ep, win, demo, tprefs, used):
        """Five reports for patient `pid`, copied from `pool` and re-keyed; returns the new rows (dicts in the Parquet layout).

        Choice: with a filter on `type`, five reports (drawn with replacement) among those of a matching type; when none matches, the
        whole pool is used and the type filter is not forced (the reports keep their own types). Without a type filter, one NOTA_CLIN
        (clinical course) plus four other reports, or five of any type when there are not enough of both kinds.
        Each copy gets a new id (random 10_000_000_000..20_000_000_000, unique within this batch through `used`; the base ids are below
        1e10), the patient and episode `ep`, creation_date a random day of the stay `win` (varchar 'YYYY-MM-DD'), and its
        demographic_data aligned with the patient's demographics row (birth_date as dd.MM.yyyy, sex in the type the copy had,
        nation). Filters on other columns of the table (`tprefs`, except type and id) are solved when not met: the solver works on
        'varchar' for text values and 'integer' otherwise, and its value is stored as is (no conversion to the column's type).
        Section text is copied verbatim.
        """
        rng = self.rng
        if not pool:
            return []
        tp = tprefs.get("type", [])
        usable = [d for d in pool if all(P.satisfies(p, d["type"], "varchar") for p in tp)] if tp else pool
        usable = usable or pool
        course = [d for d in usable if d["type"] == "NOTA_CLIN"]
        others = [d for d in usable if d["type"] != "NOTA_CLIN"]
        docs = [rng.choice(usable) for _ in range(5)] if (tp or not course or len(others) < 4) else [rng.choice(course)] + [rng.choice(others) for _ in range(4)]
        out = []
        span = max(1, (win[1] - win[0]).days)  # days of the stay (at least 1) over which creation_date is spread
        for d in docs:
            nd = copy.deepcopy(d)  # the pool rows are shared between patients: copy the nested structures too
            while True:
                rid = rng.randint(10_000_000_000, 20_000_000_000)
                if rid not in used:
                    used.add(rid)
                    break
            nd.update(id=rid, patient_ref=pid, episode_ref=ep)
            nd["creation_date"] = (win[0] + D(rng.randint(0, span))).strftime("%Y-%m-%d")
            if demo and isinstance(nd.get("demographic_data"), dict):
                dd = nd["demographic_data"]
                b = P._to_dt(demo["birth_date"])
                dd["birth_date"] = b.strftime("%d.%m.%Y")  # documented format of demographic_data.birth_date (see trino_export)
                if demo.get("sex") is not None:
                    dd["sex"] = type(dd.get("sex"))(demo["sex"]) if dd.get("sex") is not None else demo["sex"]
                if demo.get("natio_ref") is not None:
                    dd["nation"] = demo["natio_ref"]
            for c, ps in tprefs.items():
                if c in ("type", "id"):
                    continue
                cur = nd.get(c)
                if cur is None or not all(P.satisfies(p, cur, "varchar" if isinstance(cur, str) else "integer") for p in ps):
                    ok, val = P.solve(ps, "varchar" if isinstance(cur, str) or cur is None else "integer", cur, rng)
                    if ok:
                        nd[c] = val
            out.append(nd)
        return out

    def enforce(self, new, pid, forbids):
        """Removes the patient's rows that satisfy a forbidden group (NOT EXISTS / NOT IN / anti-join). False when a row that cannot be
        removed (an episode, the demographics) violates it: that patient cannot answer the query.

        Mutates `new` (the table's row list is replaced). Only rows of patient `pid` are checked (not other patients the module
        created, such as a newborn), and only the table named in the group: rows of other tables that point to a removed row (e.g. the
        administrations / perfusions of a removed prescription, the movements of a removed care level, the adm_disch "Exitus" of a
        removed exitus row) are kept. Called before Grower.reports, so the text rows are not checked.
        """
        for (_neg, t), ps in forbids.items():
            if t not in self.columns:
                continue
            ct = self.ctypes[t]
            rows = new.get(t, [])
            bad = {id(r) for r in rows if r.get("patient_ref") == pid and violates(r, ps, ct)}
            if not bad:
                continue
            if t in UNREMOVABLE:
                return False
            new[t] = [r for r in rows if id(r) not in bad]
        return True

    # -- main
    def build(self, n, common, alts, batch, forbids=None):
        """Generates up to `n` patients; returns (rows by table for the whole batch, number of patients kept).

        `common`: grouped positive filters (see `group`); `alts`: OR alternatives; `forbids`: forbidden groups. For each patient: OR
        branches (case_preds), anchor + window, every candidate module tried in a random order (attempt / score; stops at the first
        perfect score; the first successful attempt is the initial best and only a strictly higher score replaces it), main episode,
        force, enforce (the patient is dropped when it fails), text reports, and the rows join the batch. A patient for whom every
        attempt failed is skipped. Any exception outside `attempt` (e.g. from anchor, seeds or predicates.solve) propagates and nothing is
        written. The candidates are the modules with an incidence (inc70 > 0), the two birth modules and the outpatient visit.
        """
        forbids = forbids or {}
        sim = self.make_sim(batch)
        names = [k for k, m in MODULES.items() if m.get("inc70", 0) > 0 or k.startswith("birth_")] + ["am_visit"]
        out = {}
        pool = self.text_pool() if TEXT_TABLE in self.columns else []
        used_ids = set()  # text ids handed out in this batch
        made = 0
        for i in range(n):
            prefs = case_preds(common, alts, i, self.keyer)
            t0 = self.anchor(prefs)
            self.window(sim, t0)
            best, best_s, need = None, -1.0, self.need(prefs)  # -1: any successful attempt beats "nothing yet"
            order = self.rng.sample(names, len(names))  # a random permutation of the candidates
            for name in order[:MAX_ATTEMPTS]:
                p, new = self.attempt(sim, name, t0, prefs)
                if p is None:
                    continue
                s = self.score(new, p.pid, prefs)
                if s > best_s:
                    best, best_s = (p, new), s
                if s >= need:
                    break
            if best is None:
                continue
            p, new = best
            eps = [r for r in new.get("episodes", []) if r.get("patient_ref") == p.pid]
            epc = prefs.get("episodes")
            dur = lambda r: ((P._to_dt(r["end_date"]) - P._to_dt(r["start_date"])) if r.get("end_date") and r.get("start_date") else dt.timedelta(0))
            # the episode every other table's rows are tied to: the one that best satisfies the episode filters, else the longest stay
            main = max(eps, key=lambda r: ((row_score(r, epc, self.ctypes["episodes"]) if epc else 0), dur(r)), default=None)
            ep = main["episode_ref"] if main else None
            # the stay that blank rows, report dates and creation_date are drawn in; (t0, t0 + 3 days) when there is no episode
            win = (P._to_dt(main["start_date"]), P._to_dt(main.get("end_date") or main["start_date"])) if main and main.get("start_date") else (t0, t0 + D(3))
            self.force(new, p.pid, ep, win, prefs)
            if forbids and not self.enforce(new, p.pid, forbids):
                continue
            demo = next((r for r in new.get("demographics", []) if r.get("patient_ref") == p.pid), None)
            if TEXT_TABLE in self.columns:
                new[TEXT_TABLE] = self.reports(pool, p.pid, ep, win, demo, prefs.get(TEXT_TABLE, {}), used_ids)
            for t, rows in new.items():  # every row of the winning attempt, including other patients it created (a newborn)
                out.setdefault(t, []).extend(rows)
            made += 1
        return out, made

    def rekey(self, out, batch):
        """Moves the simulator's own surrogate keys out of the range the base data uses; applied to every table, so joins hold.

        Integer keys (INT_KEYS) get + 100_000_000 * (batch % 20 + 1), i.e. +100M for batch 0 up to +2,000M for batch 19, and the same
        offsets again from batch 20 on; the shifted values stay below the int32 limit (2,147,483,647) of these integer columns. Varchar keys
        (STR_KEYS) get the suffix "~g<batch>". NULL keys (blank rows) and columns a table does not have are skipped. Mutates `out`.
        """
        off, suffix = 100_000_000 * (batch % 20 + 1), "~g%d" % batch
        for t, rows in out.items():
            ct = self.ctypes.get(t, {})
            for r in rows:
                for c in INT_KEYS + STR_KEYS:
                    if r.get(c) is None or c not in ct:
                        continue
                    r[c] = (str(r[c]) + suffix) if ct[c] == "varchar" else int(r[c]) + off

    def write(self, out, batch):
        """Writes the batch: one `<table>/grow_NNNN.parquet` per table with rows; returns {table: rows written}.

        Tables in NO_WRITE, without rows, or without a directory / Parquet file in the warehouse are skipped. The Arrow schema is read
        from the table's first file in name order, so the new file has exactly the types of the base file. Path.glob also lists hidden
        names and '.' sorts first, so a leftover `.tmp_grow_*` file is the one whose schema is read (a truncated one makes read_schema
        raise, before it could be overwritten, on every later growth that reaches this table). Values go through `coerce`
        (except the text table, whose nested rows are passed as they are). Phase 1 writes every table under the hidden name
        `.tmp_grow_NNNN.parquet`; phase 2 renames them one by one with os.replace (atomic per file on the same filesystem). An exception
        in phase 1 leaves the hidden files already written (invisible to Trino, not cleaned up); a failure during phase 2 leaves the
        batch partly visible. A file of the same name from an earlier attempt with this batch number is overwritten.
        """
        written = {}
        tmp = []  # (hidden path, final path) of every file written in phase 1
        for t, rows in out.items():
            d = self.wh / t
            if t in NO_WRITE or not rows or not d.is_dir():
                continue
            files = sorted(d.glob("*.parquet"))
            if not files:
                continue
            schema = pq.read_schema(files[0])
            data = [{f.name: coerce(r.get(f.name), f.type) if t != TEXT_TABLE else r.get(f.name) for f in schema} for r in rows]
            table = pa.Table.from_pylist(data, schema=schema)
            part = d / (".tmp_grow_%04d.parquet" % batch)
            pq.write_table(table, part, compression="snappy")  # same compression as datanex_fake/trino_export.py
            tmp.append((part, d / ("grow_%04d.parquet" % batch)))
            written[t] = len(rows)
        for part, final in tmp:  # hidden names are ignored by Trino until the rename
            os.replace(part, final)
        return written


def next_batch(warehouse):
    """Number of the next batch: how many `demographics/grow_*.parquet` files exist (every successful growth writes one).

    Derived from disk on every call, so it needs no persisted counter and survives restarts. Hidden `.tmp_grow_*` files do not count.
    A batch whose demographics file is missing (never renamed) is not counted, and its number is used again by the next growth.
    """
    d = Path(warehouse) / "demographics"
    return len(list(d.glob("grow_*.parquet")))


def grow(client, columns, ctypes, preds, alts, n, seed, warehouse, log=print):
    """Appends `n` new patients satisfying the filters to the warehouse. Returns {"patients": made, "rows": {table: count}}.

    `client`: object with query(sql) -> (columns, rows); `columns` / `ctypes`: schema; `preds`: Preds from predicates.extract
    (positive and negated); `alts`: its OR alternatives; `n`: patients wanted (cohort.NEW_CASES); `seed`: integer for random.Random
    (cohort: from the canonical filters); `warehouse`: directory of the Parquet tables; `log`: message sink.
    "patients" counts the patients built for the query (a newborn created alongside a delivery is written but not counted); it may be
    below `n` when some were skipped or dropped. Raises GrowError when none could be made (nothing written); any other exception
    from the simulation, the internal SQL, the solver or the Parquet writing propagates (see the module docstring for what may
    remain on disk). Side effects: internal SELECTs through `client`, files under `warehouse`.
    """
    rng = random.Random(seed)
    g = Grower(client, columns, ctypes, warehouse, rng, log)
    batch = next_batch(warehouse)
    common = group(preds, g.keyer)
    forbids = forbid_groups(preds)
    # OR branches without their key / identity filters (a branch may become empty and then adds nothing)
    alts = [tuple(tuple(p for p in br if p.column not in KEEP_COLUMNS) for br in alt) for alt in alts]
    out, made = g.build(n, common, alts, batch, forbids)
    if not made:
        raise GrowError("no patient could be generated")
    g.rekey(out, batch)
    return {"patients": made, "rows": g.write(out, batch)}
