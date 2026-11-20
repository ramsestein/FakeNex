"""Growing the FakeNex warehouse with patients that satisfy a query's filters (the generation step of cohort completion).

Given the filters extracted from a query (see predicates.py), `grow` uses the same patient simulator that built the base data
(datanex_fake) to create NEW patients in every table: for each new patient it tries the clinical modules (pneumonia, sepsis,
hip fracture, birth...) and keeps the one that naturally satisfies most filters; whatever is still missing (a drug, a lab value, a
code that no module emits...) is forced onto rows of that same patient. Everything else (episodes, care levels, labs,
vitals, administrations, microbiology, surgery, follow-up visits...) is what the simulator produces. Text: one clinical course plus
four other reports picked at random (without repetition) from other patients, re-keyed.

The new rows are appended to the warehouse as extra Parquet files next to the existing ones, so they are real data from then on
for every query (until the service is redeployed and rebuilt from the image). Generated patient_ref / episode_ref are >= ID_BASE.

Where this module sits in the request path
------------------------------------------
Caddy (public port) -> runtime/sqlshim.py (only POST /v1/statement[/]; UNNEST rewrite) -> cohort.Augmenter.augment() -> the probe finds
fewer than cohort.MIN_RESULTS patients -> grow.grow() (this module) -> new Parquet files under the warehouse -> the user's query is sent
to Trino unchanged. This module never opens a network connection itself: every SQL statement it needs goes through the `client` object
it receives (cohort.TrinoClient in production, an in-memory stub in tests/test_grow.py), and its only side effects are writing (and,
for leftovers of an interrupted growth, removing) its own files under `<warehouse>/<table>/`.

Algorithm (grow -> Grower.build -> Grower.rekey -> Grower.write)
----------------------------------------------------------------
0. Housekeeping and limits (`cleanup`, `check_quota`): files left by an interrupted growth are removed; the growth is refused
   (GrowLimit, nothing written) when the warehouse already holds MAX_GROWTHS_TOTAL batches, when MAX_GROWTHS_PER_HOUR batches were
   written in the last hour, or when the next batch number would not fit the int32 id ranges (MAX_BATCHES).
1. Filters. The positive filters (Pred objects, minus the key columns in KEEP_COLUMNS) are grouped per table *instance* and per column
   (`Keyer`, `group`): a self-join or a subquery over the same table is a separate instance that needs a row of its own. A
   `date_diff(unit, start, end) op n` filter is kept under the pseudo column SPAN. Negated filters (NOT EXISTS / NOT IN / anti-join) are
   grouped into forbidden groups (`forbid_groups`). Every top-level OR contributes one of its branches to each patient, alternating
   between patients (`case_preds`).
2. For each of the `n` patients (`Grower.build`; the caller's deadline is checked before every patient and every module run):
   a. The birth date is solved once from the demographics filters (`birth_date`). `anchor` picks the timeline date t0 from the first
      temporal filter it can solve (episodes first, exitus last), never earlier than BIRTH_MARGIN after that birth date, outside the
      date windows that a complete negation forbids on a table with a positive instance (`windows`: "no E11 diagnosis outside 2020-2024"
      keeps t0 inside 2020-2024) and capped so that the stay can end before today; without temporal filters, a random day of
      DEFAULT_RANGE (moved after the birth date when needed). `window` moves the simulator's calendar around t0. When the filters ask
      for an exitus row, `death_time` pins the patient's death (a date that satisfies the exitus filters, after t0), so the simulator
      itself ends the stay at the death.
   b. `attempt` runs every candidate module (MODULES with inc70 > 0, the two birth modules that datanex_fake/sim.py adds to MODULES at
      import time, and the outpatient visit "am_visit"; with a birth date fixed by the filters, only the modules whose age range
      contains the patient's age at t0, plus am_visit) in random order, each on a fresh patient (with the solved birth date and the
      sex filter), turns the follow-up visits the module scheduled into outpatient episodes, and rolls the simulator's tables back
      after each run. A delivery gives two candidate patients, the mother and the newborn (only the newborn when the filters ask
      for one, `needs_newborn`: then only the birth modules run, the birth filters anchor t0 and no birth or death is pinned); only
      the rows of the patient chosen are kept, so every written patient is the counted one. A candidate whose episodes /
      demographics / exitus would break a negation is skipped (`blocked`). `score` adds, per table instance, the
      best fraction of filtered columns that one of the patient's rows satisfies. The best-scoring module wins, an attempt that has an
      episode of the requested episode_type_ref (else of the same kind: admission or not) ranking above the others, and an attempt
      whose principal diagnosis a negation would remove (`harmed`) below them; the loop stops early when a module satisfies every
      instance with neither problem.
   c. The main episode is the patient's episode that best satisfies the episode filters (ties: one of the requested kind, then the
      longest stay); every forced row of an episodic table is attached to it.
   d. `force` makes the remaining filters true on that patient's rows: per instance it keeps one row that already satisfies all its
      filters; otherwise it patches the best-scoring unclaimed rows of the main episode (PATCH_ROWS for measurement-like tables in
      SERIES, one row elsewhere; the principal diagnosis / procedure is only re-coded when the class filter asks for 'P'), or creates
      blank rows when there are none, copying the payload of a real matching row (a "seed", fetched with SQL through the client; the
      coding context of the row, CONTEXT_COLUMNS, is never copied) and solving every filtered column with predicates.solve. Span
      filters are forced on the row and may lengthen its episode; laboratory and vital-sign names/codes are completed from the DataNex
      dictionaries (`sync_measure`). It returns the rows the positive filters need.
   e. Text: up to five reports copied from the clinical_reports_gestor Parquet files and re-keyed to the patient (`reports`); a type
      filter that no report of the warehouse satisfies drops the patient.
   f. `enforce` deletes the patient's rows that satisfy a forbidden group (text rows included), with the rows that depend on them
      (CASCADE); when such a row is an episode, the demographics row or the exitus row, or a row the positive filters need (complete
      groups), the patient is dropped. Groups that lost conditions during extraction (Pred.partial) never touch the needed rows.
   g. `cap_future` clamps every date after "now"; `incoherent` drops a patient with activity before birth or after death, with care
      levels on an episode type that has none (LEVEL_TYPES), or with an admission (INPATIENT) that does not have exactly one
      principal diagnosis (or another episode that has one): the trace of an episode type forced across kinds of episode; or with
      a newborn-only fact (HOSP_RN, a Z38 liveborn code, the "Nacimiento" start motive outside a delivery) on an episode that does
      not start at the patient's birth.
3. `rekey` maps the simulator's integer surrogate keys (INT_KEYS) onto the batch's own block of KEY_BLOCK values above KEY_BASE and
   suffixes the varchar keys (STR_KEYS) with "~g<batch>". patient_ref and episode_ref already come from the batch's block
   (GrowSim / _Ids: ID_BASE + batch * ID_BLOCK + k, one counter for both); report ids from TEXT_ID_BASE + batch * ID_BLOCK + k.
4. The deadline is checked once more; `write` writes one Parquet file per table, `grow_NNNN.parquet` (NNNN = batch number), first under
   the hidden name `.tmp_grow_NNNN.parquet` (Trino's Hive connector skips files whose name starts with '.' or '_'), and then renames
   them, demographics last.

Batches, keys and determinism
-----------------------------
The batch number is one more than the highest `demographics/grow_NNNN.parquet` number (`next_batch`), so it is derived from disk and
survives a process restart for as long as the warehouse files do; the demographics file is what makes a batch count. Every batch owns
disjoint id and key blocks, so no two batches share a patient_ref, episode_ref, care_level_ref, treatment_ref, surgery_ref, report id or
varchar key, and every integer stays inside int32 (the schema's `integer`) for batch numbers below MAX_BATCHES. All random choices
come from random.Random(seed) (cohort derives the seed from the canonical form of the filters), but the result also depends on the
current date (anchoring and the "never after now" caps) and on the warehouse content at that moment (seed rows, the text pool, the
diag_ref map).

Atomicity and failure model
---------------------------
- Nothing is written until every patient has been built: an exception raised before `write` (a module that fails inside `attempt` is
  caught and skipped; any other exception propagates) leaves the warehouse as it was. GrowError (no patient could be made), GrowTimeout
  (the caller's deadline passed: checked before every patient, every module run and right before writing) and GrowLimit (growth
  refused) are raised before anything is written.
- `write` is all-or-nothing for the batch: any exception while the hidden files are written or renamed removes every file of the batch
  written so far (hidden or renamed) before propagating. demographics is renamed last, so a process killed in the middle of the renames
  leaves a batch without its demographics file: next_batch does not count it, and `cleanup` (called by cohort.Augmenter at start and
  at the start of every growth) removes its files and any hidden `.tmp_grow_*` leftover. A query that runs during the renames can still
  see some tables of the batch and not others for that moment (one file per table; there is no multi-file atomic rename).
- Hidden names ('.' / '_' prefixes) are never read as data (`parquet_files`), so a truncated leftover cannot break later growths.
- No locking here: cohort.Augmenter runs one growth at a time per process.

Limits (module constants)
-------------------------
MAX_GROWTHS_PER_HOUR = 30 and MAX_GROWTHS_TOTAL = 500 batches (10 patients and about 30 Parquet files each): together they bound the
disk and the file listing that every query pays (S6). Both are counted from the demographics files on disk (modification time for the
hourly one), so they survive restarts. A refusal raises GrowLimit with a message meant for the user.

Interactions
------------
- runtime/predicates.py (P): Pred, satisfies, solve, _to_dt (filter evaluation and constraint solving). Pred.partial (read with getattr,
  default False) marks a negated group from which conditions were dropped, or that spans several tables (enforced table by table).
- datanex_fake: generator.Sim (the simulator), modules.MODULES, sim.Config, catalogs / dictionaries (lab and vital vocabularies), and the
  Parquet layout written by datanex_fake/trino_export.py (one directory per table, schema read back from the existing files).
- runtime/cohort.py calls `cleanup` and `grow()` and owns the lock, the time budget (passed down as `deadline`) and the warehouse path
  (FAKENEX_WAREHOUSE). This module reads no environment variables.
"""
import copy
import datetime as dt
import heapq
import math
import os
import random
import re
import sys
import time
from collections import Counter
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
from datanex_fake.modules import ADM_MOTIVES, MODULES  # noqa: E402
from datanex_fake.sim import Config  # noqa: E402

SCHEMA = "datascope_gestor_prod"  # schema prefix of the internal SQL statements (seed rows, diag_ref map)
INT32_MAX = 2 ** 31 - 1  # patient_ref, episode_ref, care_level_ref, treatment_ref and surgery_ref are Trino `integer` (int32)
ID_BASE = 1_000_000_000  # first generated patient_ref / episode_ref; the base data draws them from 1_000_000..8_499_999 (SimBase.uid)
ID_BLOCK = 1_000_000  # patient_ref / episode_ref values (one counter for both) and report ids reserved per batch
# First care_level_ref / treatment_ref / surgery_ref of generated rows: the base data stays below it (care levels from ~20_000 up,
# treatment_ref 20M..90M, surgery_ref 30M..40M). Each batch gets the next KEY_BLOCK values of each of these keys.
KEY_BASE = 100_000_000
KEY_BLOCK = 1_000_000
TEXT_ID_BASE = 10_000_000_000  # first generated clinical_reports_gestor.id (bigint); the base ids are below it
# Batch numbers 0 .. MAX_BATCHES - 1 keep every generated id and key inside int32: the last patient id is
# ID_BASE + MAX_BATCHES * ID_BLOCK - 1 = 2_146_999_999 and the last key KEY_BASE + MAX_BATCHES * KEY_BLOCK - 1 = 1_246_999_999.
MAX_BATCHES = (INT32_MAX + 1 - ID_BASE) // ID_BLOCK  # 1147
assert KEY_BASE + MAX_BATCHES * KEY_BLOCK - 1 <= INT32_MAX
MAX_GROWTHS_PER_HOUR = 30  # growths (batches) written in the last hour beyond which `grow` refuses with GrowLimit
MAX_GROWTHS_TOTAL = 500  # batches the warehouse may hold in total (about 5_000 patients and 15_000 files); then GrowLimit until redeploy
assert MAX_GROWTHS_TOTAL <= MAX_BATCHES
PATCH_ROWS = 3  # per table instance of a SERIES table: rows patched, or blank rows created, when no row satisfies the instance yet
# Measurement-like tables, where a patient naturally has a series of rows (several creatinine results, doses, vital signs...): a forced
# value is put on up to PATCH_ROWS rows. Every other table (a diagnosis, a procedure, a surgery, a care level, a prescription...) gets
# ONE forced row: three identical forced diagnosis codes in one episode are not a coded episode.
SERIES = {"labs", "rc", "administrations", "perfusions", "movements", "encounters", "provisions", "dynamic_forms", "special_records",
          "micro", "lab_microbiologia", "antibiograms"}
TEXT_TABLE = "clinical_reports_gestor"  # nested text table: never scored nor forced row by row, filled by Grower.reports
NO_WRITE = {"dic_lab_loinc"}  # the dictionary table: never forced and never appended to
NULL_EPISODE = {"rc"}  # documented: rc.episode_ref is always NULL
PATIENT_LEVEL = {"demographics", "exitus", "health_issues"}  # rows of these tables are not tied to the main episode in Grower.force
# When a drug name / ATC is forced without a seed row, the columns that describe the previous drug are cleared so the row never shows the
# name of one drug with the code of another: forced column -> columns set to NULL (unless they are filtered themselves).
SIBLINGS = {"drug_descr": ("drug_ref", "atc_ref", "atc_descr"), "atc_descr": ("atc_ref",), "atc_ref": ("atc_descr",)}
# Columns that describe how a row is coded in ITS episode (principal / secondary, present on admission, inpatient or outpatient
# catalogue, the code's reference number), not what it says: they are never copied from a seed row of another episode. diag_ref is
# recomputed from the forced code (SimBase.diag_ref, preloaded with the warehouse's map).
CONTEXT_COLUMNS = {"diagnostics": ("class", "poa", "catalog", "diag_ref"), "procedures": ("class", "catalog")}
PRINCIPAL = {"diagnostics", "procedures"}  # tables whose class 'P' row (one per episode) is only patched when a class filter accepts 'P'
# Context of a blank diagnostics row when the episode has no other diagnosis to take it from: episode type -> (class, poa, catalog),
# as the simulator codes them (inpatient.hospital_coding / ed_episode, sim.process_am); any other type -> secondary inpatient code.
BLANK_CODING = {"AM": ("A", "-", 13), "EM": ("E", "-", 12)}
# A forced laboratory / vital name or code cannot keep the code, units (or panel) of a different parameter: the row is completed
# from the DataNex vocabulary (dic_lab_loinc for labs, dicc/rc/rc_sap.csv for rc) and, when the name is not in it, the row keeps
# no code at all. Same idea as SIBLINGS for drugs.
# table -> (code column, name column, panel column or None)
MEASURE_SYNC = {"labs": ("lab_sap_ref", "lab_descr", "lab_group_ref"), "rc": ("rc_sap_ref", "rc_descr", None)}
# Surrogate keys that link rows of one patient. Keep INT_KEYS / STR_KEYS in sync with predicates.PATIENT_KEYS (identity columns +
# these keys + surgery.mov_ref): a correlation through them keeps a negated subquery about the patient's own rows.
INT_KEYS = ("care_level_ref", "treatment_ref", "surgery_ref")  # integer surrogate keys of the simulator: remapped by Grower.rekey
STR_KEYS = ("case_ref", "sample_ref", "antibiogram_ref", "accession_number")  # varchar keys: Grower.rekey appends "~g<batch>"
# Identity and key columns: never grouped as filters, never forced, never copied from a seed row (they must stay the generated ones).
KEEP_COLUMNS = {"patient_ref", "episode_ref", *INT_KEYS, *STR_KEYS, "id"}
# (start column, end column) of one row: a blank row gets the end after the start (Grower.blank), whatever the table.
PAIRS = (("start_date", "end_date"), ("start_drug_date", "end_drug_date"), ("extrac_date", "result_date"), ("extrac_date", "res_date"),
         ("start_date_plan", "end_date_plan"), ("registration_date", "planned_date"), ("case_date", "diag_date"))
# The column that dates the START of each kind of clinical activity. A patient can do none of it before the day of birth or after the
# day of death (`incoherent`); end dates, load dates and the problem list (health_issues) are not activity.
ACTIVITY = {"episodes": "start_date", "labs": "extrac_date", "rc": "result_date", "administrations": "administration_date",
            "prescriptions": "start_drug_date", "provisions": "start_date", "encounters": "date", "care_levels": "start_date",
            "movements": "start_date", "surgery": "start_date", "micro": "extrac_date", "lab_microbiologia": "extrac_date",
            "diagnostics": "diag_date", "procedures": "start_date", "perfusions": "start_date", "dynamic_forms": "form_date",
            "special_records": "start_date", "surgery_waiting_list": "registration_date"}
LEVEL_TYPES = {"HOSP", "HOSP_IQ", "HOSP_RN", "HAH", "EM"}  # episode types that have care levels and movements in the simulator
INPATIENT = {"HOSP", "HOSP_IQ", "HOSP_RN", "HAH"}  # admissions: exactly one principal ('P') diagnosis each; other episodes have none
EPISODE_TYPES = ("AM", "EM", "HOSP", "HOSP_IQ", "HOSP_RN", "HAH")  # every episodes.episode_type_ref of the warehouse
# Newborn-only facts: only a patient born at that episode's start (the newborn of a delivery, inpatient.newborn) may have them
# (`incoherent`), and filters that ask for them make the newborn the generated patient (`needs_newborn`).
NEWBORN_TYPES = {"HOSP_RN"}  # the newborn's own admission
NEWBORN_CODES = ("Z38.00", "Z38.01")  # liveborn infant codes the simulator gives a newborn (class P of its HOSP_RN episode)
# Codes of other patients: a code filter that accepts a NEWBORN_CODES value and none of these asks for a newborn ("Z38%")
OTHER_CODES = ("J18.9", "I50.9", "I21.4", "O80", "O82", "Z00.00", "Z37.0", "R53.83")
BIRTH_MOTIVE = ADM_MOTIVES["birth"][0]  # adm_disch.mot_ref 13 "Nacimiento": only a delivery admission or a newborn's episode
DEFAULT_RANGE = (dt.datetime(2018, 3, 1), dt.datetime(2025, 6, 30))  # anchor dates when no temporal filter can be solved (base data window)
H = lambda h: dt.timedelta(hours=h)  # hours -> timedelta (same helper as datanex_fake/sim.py)
D = lambda d: dt.timedelta(days=d)  # days -> timedelta
BIRTH_MARGIN = D(7)  # t0 is at least this long after the birth date (outpatient lab sets are drawn up to 6 days before a visit)
ANCHOR_TRIES = 12  # draws per set of bounds when Grower.anchor must keep t0 out of forbidden date windows


class GrowError(Exception):
    """No patient could be generated (every patient was skipped or dropped); raised by `grow` before anything is written.

    cohort.Augmenter remembers the filters that raised it, so the same query does not run the whole simulation again."""
    pass


class GrowTimeout(Exception):
    """The caller's deadline passed while the batch was being built (or right before writing it); nothing was written."""
    pass


class GrowLimit(Exception):
    """Growth refused by a limit (MAX_GROWTHS_PER_HOUR, MAX_GROWTHS_TOTAL, MAX_BATCHES); nothing was written. The message is meant
    for the user (cohort passes it on as the Result notice)."""
    pass


def _check_deadline(deadline, what="building the batch"):
    """Raises GrowTimeout when `deadline` (a time.monotonic() value, or None for no limit) has passed."""
    if deadline is not None and time.monotonic() > deadline:
        raise GrowTimeout("time budget exceeded while %s: nothing was written" % what)


class _Ids:
    """Sequential id counter over the half-open block (start, stop): the first `next()` returns start + 1, the last stop - 1."""

    def __init__(self, start, stop=None):
        self.n, self.stop = start, stop

    def next(self):
        """Advances and returns the next id. Ids consumed by rolled-back attempts are not reused (gaps are expected). Raises
        GrowError when the block is exhausted (never with the batch sizes used: a batch consumes a few thousand ids)."""
        self.n += 1
        if self.stop is not None and self.n >= self.stop:
            raise GrowError("id block of the batch exhausted")
        return self.n


class GrowSim(Sim):
    """The base simulator, with patient/episode ids from a reserved range.

    `ids` is an _Ids counter over ID_BASE + batch * ID_BLOCK .. ID_BASE + (batch + 1) * ID_BLOCK (Grower.make_sim), so every generated
    patient_ref and episode_ref is unique across batches and stays inside int32. Every other kind of id keeps the base behaviour
    (random, unique within this simulator only), which is why Grower.rekey moves those keys afterwards.
    """

    def __init__(self, cfg, ids):
        super().__init__(cfg)
        self.ids = ids

    def uid(self, kind, lo=1_000_000, hi=8_499_999):
        """Id of `kind`: "p" (patient) and "e" (episode) from the reserved counter; any other kind from SimBase.uid(kind, lo, hi)."""
        if kind in ("p", "e"):
            return self.ids.next()
        return super().uid(kind, lo, hi)


# ------------------------------------------------------------------ files
_GROW_FILE = re.compile(r"grow_(\d+)\.parquet")


def parquet_files(d):
    """The data files of one table directory, in name order: `*.parquet` without hidden names (a leading '.' or '_', which Trino's Hive
    connector skips too), so an interrupted growth's `.tmp_grow_*` leftover is never read as data."""
    return sorted(f for f in Path(d).glob("*.parquet") if not f.name.startswith((".", "_")))


COMMIT_TABLE = "demographics"  # the table whose grow_NNNN.parquet commits a batch (another root table for non-DataNex documents)


def batches(warehouse, commit=COMMIT_TABLE):
    """{batch number: path} of the committed batches: one `<commit>/grow_NNNN.parquet` per batch (written last), by default
    `demographics/grow_NNNN.parquet` (Grower.write); datanex_fake.gengrow commits with its own root table."""
    out = {}
    for f in (Path(warehouse) / commit).glob("grow_*.parquet"):
        m = _GROW_FILE.fullmatch(f.name)
        if m:
            out[int(m.group(1))] = f
    return out


def next_batch(warehouse, commit=COMMIT_TABLE):
    """Number of the next batch: one more than the highest committed batch number (0 for the first growth).

    Derived from disk on every call, so it needs no persisted counter and survives restarts. Hidden `.tmp_grow_*` files do not count,
    and neither does a batch whose demographics file is missing (never committed): its number is used again, after `cleanup` removed
    its files. A gap left by a removed batch is never reused, so a new batch can never overwrite a committed one.
    """
    b = batches(warehouse, commit)
    return max(b) + 1 if b else 0


def cleanup(warehouse, log=None, commit=COMMIT_TABLE):
    """Removes what an interrupted growth may have left: hidden `.tmp_grow_*` files and the `grow_NNNN.parquet` files of batches that
    were never committed (no demographics/grow_NNNN.parquet). Returns the paths removed; a missing warehouse is not an error.

    Only this module's own file names are touched. Called by cohort.Augmenter when it starts and by `grow` before every growth (both
    run with no other growth in progress in the process).
    """
    wh = Path(warehouse)
    if not wh.is_dir():
        return []
    committed = set(batches(wh, commit))
    removed = []
    for d in wh.iterdir():
        if not d.is_dir():
            continue
        for f in d.iterdir():
            m = _GROW_FILE.fullmatch(f.name)
            if f.name.startswith(".tmp_grow_") or (m and int(m.group(1)) not in committed):
                try:
                    f.unlink()
                    removed.append(f)
                except OSError as exc:
                    if log:
                        log("[grow] could not remove %s: %s" % (f, exc))
    return removed


def check_quota(warehouse, now=None, commit=COMMIT_TABLE):
    """Raises GrowLimit when a new batch is not allowed; returns the batch number it would get otherwise.

    Limits, in this order: MAX_GROWTHS_TOTAL committed batches; MAX_GROWTHS_PER_HOUR batches whose demographics file was written in
    the last hour (file modification time; `now` is a time.time() value, default the clock); MAX_BATCHES (the next batch number must
    keep its ids and keys inside int32). The messages are written for the user who sent the query.
    """
    b = batches(warehouse, commit)
    now = time.time() if now is None else now
    if len(b) >= MAX_GROWTHS_TOTAL:
        raise GrowLimit("growth limit: the warehouse already holds %d generated batches (limit %d); no more patients are generated "
                        "until the service is redeployed" % (len(b), MAX_GROWTHS_TOTAL))
    recent = sum(1 for f in b.values() if now - f.stat().st_mtime < 3600)
    if recent >= MAX_GROWTHS_PER_HOUR:
        raise GrowLimit("growth limit: %d growths in the last hour (limit %d per hour); the query ran on the existing data, try "
                        "again later" % (recent, MAX_GROWTHS_PER_HOUR))
    nb = max(b) + 1 if b else 0
    if nb >= MAX_BATCHES:
        raise GrowLimit("growth limit: batch number %d would overflow the int32 identifiers (limit %d batches)" % (nb, MAX_BATCHES))
    return nb


# ------------------------------------------------------------------ predicates
def _q(s):
    """SQL string literal for `s` (single quotes doubled), so a value taken from the user's query cannot end the literal."""
    return "'" + str(s).replace("'", "''") + "'"


def _lit(v):
    """SQL literal for one filter value used in a seed query, or None when the value has no literal there.

    Strings go through _q (quoted and escaped), integers as written, finite floats with repr; booleans, NaN / infinities, dates and
    datetimes (temporal filters never pick seeds) and anything else give None.
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        return _q(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v) if math.isfinite(v) else None
    return None


def pred_sql(p):
    """Trino SQL condition equivalent to Pred `p`, used only to look up seed rows (Grower.seeds); None when not translatable.

    Every value goes through _lit, so strings are always quoted and escaped, whatever the operator (a range over a varchar column,
    code >= 'I20', is valid SQL), and a value without a literal makes the whole condition None. Temporal filters (datetime values,
    also inside IN lists) give None: seeds only provide the non-temporal payload of a row. The ops span and any give None too. The
    column name comes from the schema and is double-quoted. With ci (lower()/upper() in the query), eq / ne / in / nin / like / nlike
    compare lower(column) with lower(literal) and regex / nregex get the (?i) flag; ranges keep the column unwrapped.
    """
    c = '"%s"' % p.column.replace('"', '""')
    vals = p.value if isinstance(p.value, (tuple, list)) else (p.value,)
    if any(isinstance(v, (dt.date, dt.datetime)) for v in vals):
        return None
    op = p.op
    if op in ("isnull", "notnull"):
        return "%s IS %sNULL" % (c, "NOT " if op == "notnull" else "")
    if op in ("regex", "nregex"):
        if not isinstance(p.value, str):
            return None
        return "%sregexp_like(%s, %s)" % ("NOT " if op == "nregex" else "", c, _q(("(?i)" if p.ci else "") + p.value))
    ci = p.ci and op in ("eq", "ne", "in", "nin", "like", "nlike")
    col = 'lower(%s)' % c if ci else c

    def lit(v):
        s = _lit(v)
        return "lower(%s)" % s if s is not None and ci and isinstance(v, str) else s
    if op in ("in", "nin"):
        items = [lit(x) for x in vals]
        if not items or any(s is None for s in items):
            return None
        return "%s %sIN (%s)" % (col, "NOT " if op == "nin" else "", ", ".join(items))
    sym = {"eq": "=", "ne": "<>", "ge": ">=", "gt": ">", "le": "<=", "lt": "<", "like": "LIKE", "nlike": "NOT LIKE"}.get(op)
    v = lit(p.value) if sym else None
    return None if v is None else "%s %s %s" % (col, sym, v)


SPAN = "@span"  # pseudo column holding the date_diff(start, end) filters of one table instance


class Keyer:
    """Names the instances of each table in the filters: 'diagnostics' for the first alias, 'diagnostics#1' for the second (self-joins,
    subqueries over the same table). Every instance needs its own rows, since e.g. one diagnosis row cannot be both N10 and J18.

    The instance identity is (Pred.table, Pred.alias); predicates.py numbers the aliases itself ("" for the first instance of a table,
    "#k" for the others, in walking order), so they are the same for a given SQL on every parse, whatever the SQL aliases are spelt.
    One Keyer still belongs to the Preds of a single `extract` call. `grow` shares one Keyer between `group` and `case_preds`, so the
    common filters and the OR branches of the same alias land in the same instance.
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

    `group` is Pred.neg, the id that predicates.py gives to one negated scope, numbered in walking order: "n1" (NOT EXISTS / NOT IN),
    "a2" (anti-join), "x3" (right branch of EXCEPT), with ".k" appended when an OR / UNION inside the negation splits it ("n1.0",
    "n1.1"). Filters on several tables inside the same negation become one group per table (predicates.py marks such a group partial,
    since each part alone forbids more than the conjunction). Filters on KEEP_COLUMNS are kept here (unlike `group`), because
    the "any row of the table" marker of predicates.py is a Pred on patient_ref with op "any".
    """
    out = {}
    for p in preds:
        if p.neg:
            out.setdefault((p.neg, p.table), []).append(p)
    return out


def needs_newborn(prefs):
    """True when the filters of one patient (`prefs`, {instance: {column: [Pred]}}) can only be met by a newborn: an episodes instance
    whose episode_type_ref filters allow no type but NEWBORN_TYPES, or a diagnostics instance whose code filters accept a liveborn
    code (NEWBORN_CODES) and none of OTHER_CODES. Grower.build then builds a delivery and keeps its newborn as the patient."""
    for t, cols in prefs.items():
        if tbl(t) == "episodes" and cols.get("episode_type_ref"):
            allowed = {k for k in EPISODE_TYPES if all(P.satisfies(q, k, "varchar") for q in cols["episode_type_ref"])}
            if allowed and allowed <= NEWBORN_TYPES:
                return True
        if tbl(t) == "diagnostics" and cols.get("code"):
            ok = lambda v: all(P.satisfies(q, v, "varchar") for q in cols["code"])
            if any(ok(v) for v in NEWBORN_CODES) and not any(ok(v) for v in OTHER_CODES):
                return True
    return False


def is_partial(ps):
    """True when a forbidden group lost conditions during extraction (Pred.partial on any of its Preds; False when predicates.py does
    not set the field): the group then forbids MORE than the query, so it must not remove the rows the positive filters need."""
    return any(getattr(p, "partial", False) for p in ps)


# A patient cannot lose these rows: if they violate a negation, the patient is not valid. exitus is here because a death cannot be
# undone by deleting its row (the stay, its "Exitus" discharge motive and the end of the record would stay).
UNREMOVABLE = {"episodes", "demographics", "exitus"}
# Rows that only make sense with another row: (child table, key column, parent table, action). When Grower.enforce removes parent rows,
# the child rows of the same patient whose key pointed to a removed value (and to no remaining parent row) are removed ("drop",
# which cascades further) or keep the row with that key set to NULL ("null": a lab result no longer attached to a care level).
CASCADE = (("administrations", "treatment_ref", "prescriptions", "drop"), ("perfusions", "treatment_ref", "prescriptions", "drop"),
           ("movements", "care_level_ref", "care_levels", "drop"), ("surgery_team", "surgery_ref", "surgery", "drop"),
           ("surgery_timestamps", "surgery_ref", "surgery", "drop"), ("antibiograms", "antibiogram_ref", "micro", "drop"),
           ("pathology_diagnostic", "sample_ref", "pathology_sample", "drop"), ("micro", "antibiogram_ref", "antibiograms", "null"),
           *((t, "care_level_ref", "care_levels", "null") for t in ("labs", "rc", "administrations", "prescriptions", "perfusions",
                                                                     "micro", "antibiograms")))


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


def _as_dt(v):
    """`v` as a naive datetime when it is a date or a datetime (dates at 00:00), else None (strings are not dates here)."""
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    return None


def norm_row(r):
    """Simulator row -> warehouse column names: a trailing '_' is dropped (the simulator writes `class_` because `class` is a
    Python keyword; the column is diagnostics."class" / procedures."class")."""
    return {(k[:-1] if k.endswith("_") else k): v for k, v in r.items()}


# Seconds per date_diff unit, used by span_ok / force_span / Grower.anchor. month = 30.4375 days and year = 365.25 days (averages):
# Trino's date_diff('month' | 'year', ...) counts calendar boundaries instead, so near a boundary the two can differ by one unit.
# Keep the keys in sync with predicates.SPAN_UNITS: predicates.py only makes spans of these units (any other unit would be a KeyError
# here).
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

    k is a whole number of units that satisfies op n: the smallest for lower bounds and equality (n + 1 for gt, n for ge / eq) and
    about half the bound for upper bounds ((n - 1) // 2 for lt, n // 2 for le: "less than 30 days" becomes 14, a stay well inside the
    limit rather than at it), never below 0; the extra quarter unit keeps the floor() of span_ok on k. With a start, the end is moved;
    when that end would be after now, the end is set to now - 1 h and the start is moved back by the same span instead (the start may
    then fall before its episode's start: the caller, Grower.force, only lengthens the episode's end through Grower.extend_episode).
    Without a start but with an end, the start is set to end - span. With neither, nothing changes.
    """
    start, unit, op, n = p.value
    k = max({"gt": n + 1, "ge": n, "lt": (n - 1) // 2, "le": n // 2, "eq": n}[op], 0)  # whole units that satisfy `op n`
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
    Failure mode: a value that cannot be converted raises ValueError / NotConst, which propagates out of Grower.write (which then
    removes every file of the batch it had written). predicates.solve only proposes values of the column's type, so this is a
    safety net, not an expected path.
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
    """State of one growth (one batch): the internal SQL client, the schema, the warehouse path, the random generator, the simulator.

    One Grower is created per `grow` call. Its methods build patients (`build`), move the keys (`rekey`) and write the batch
    (`write`). Seed rows are cached per (table, filters) for the life of the Grower, i.e. for one batch. `now` (fixed at creation) is
    the "never after now" bound of every generated date; `dropped` counts the patients dropped by reason (for the cohort log).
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
        self.now = dt.datetime.now().replace(microsecond=0)
        self.sim = None  # the GrowSim of the batch (make_sim); blank rows take their own keys from it
        self.dropped = Counter()  # reason -> patients dropped in this batch

    def _solve(self, ps, ctype, template):
        """predicates.solve(ps, ctype, template, rng), with a value the solver cannot handle (TypeError from a range over strings,
        ValueError, OverflowError, NotConst) treated as "cannot be solved" instead of aborting the growth."""
        try:
            return P.solve(ps, ctype, template, self.rng)
        except (TypeError, ValueError, OverflowError, P.NotConst):
            return False, None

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
        no translatable filter: only the categorical ops eq, in, like, regex, ne and nin. The result may be empty (a value that does not
        exist in the warehouse). Every literal is quoted by pred_sql, so the statement is valid whatever the filter; a failure of the
        client (Trino down, the caller's deadline) propagates and aborts the growth before anything is written.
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
        dates stay those of the generated timeline), creation_date (a varchar date in the text table) and CONTEXT_COLUMNS (how the
        row is coded in its own episode: class, poa, catalog, diag_ref)."""
        ctx = CONTEXT_COLUMNS.get(t, ())
        return [c for c in self.columns[t] if c not in KEEP_COLUMNS and not _is_temporal(self.ctypes[t][c]) and c != "creation_date"
                and c not in ctx]

    # -- the simulator
    def make_sim(self, batch):
        """A fresh GrowSim for `batch` (also kept as self.sim): ids from the batch's block, its own random stream, the warehouse's
        diag_ref map.

        Config(n_patients=0) keeps the defaults (seed 42, calendar 2018-2025). SimBase.__init__ draws the staff ids, cl_counter
        (care_level_ref sequence) and case_counter from random.Random(cfg.seed) before `sim.r` is replaced here, so those starting
        values are the same in every batch (and in the base data); Grower.rekey maps the integer keys onto the batch's own block,
        which is what keeps the batches apart. cur_heap / seq are the follow-up queue that inpatient.after_stay -> schedule_followup
        fills; Grower.attempt resets it before every module run and turns what was scheduled into outpatient visits.
        Side effect: one SELECT on Trino (code -> min(diag_ref) over diagnostics, base and generated rows).
        """
        cfg = Config(n_patients=0)
        sim = GrowSim(cfg, _Ids(ID_BASE + batch * ID_BLOCK, ID_BASE + (batch + 1) * ID_BLOCK))
        sim.r = random.Random(self.rng.getrandbits(48))
        sim.cur_heap, sim.seq = [], 0
        _, rows = self.client.query("SELECT code, min(diag_ref) FROM %s.diagnostics GROUP BY 1" % SCHEMA)
        # SimBase.diag_ref gives a code missing from this map the number len(map) + 1
        sim.diag_refs = {c: int(r) for c, r in rows}  # the base data's code -> diag_ref map, so new codes do not collide
        self.sim = sim
        return sim

    @staticmethod
    def window(sim, t0):
        """Moves the simulator's calendar around the anchor `t0` (called once per patient; mutates `sim`).

        cfg.start = t0 - 20 days (make_patient measures ages at cfg.start); sim.end = t0 + 150 days but never later than now - 1 h,
        and at least t0 + 1 day (process_acute caps a stay at sim.end); load_cap (the latest load_date) = min(sim.end + 2 days, now).
        """
        now = dt.datetime.now().replace(microsecond=0)
        sim.cfg.start = (t0 - D(20)).date()
        sim.cfg.end = (min(t0 + D(150), now)).date()
        sim.start = dt.datetime.combine(sim.cfg.start, dt.time(0))
        sim.end = max(min(t0 + D(150), now - H(1)), t0 + D(1))  # nothing happens after today
        sim.load_cap = min(sim.end + D(2), now)

    def birth_date(self, prefs):
        """The patient's birth date (a date) solved once from the filters on the "demographics" instance, or None without such
        filters (the module then draws an age). Solved before anchoring, so the timeline can start after it."""
        demo = prefs.get("demographics", {})
        if "birth_date" in demo:
            ok, v = self._solve(demo["birth_date"], "date", None)
            if ok and v is not None:
                return P._to_dt(v).date()
        return None

    def windows(self, forbids, prefs):
        """The forbidden date windows that a positive row of `prefs` could fall in: for every complete (not partial) forbidden group on
        a table that has a positive instance, the list of its date bounds (lt / le / gt / ge / eq Preds with a datetime value). A
        group "no E11 diagnosis dated before 2020" gives [diag_date lt 2020-01-01]. Partial groups never remove the required rows, so
        they need no window. Used by `anchor`."""
        tables = {tbl(t) for t in prefs}
        out = []
        for (_neg, t), ps in forbids.items():
            if t in tables and not is_partial(ps):
                w = [q for q in ps if q.op in ("lt", "le", "gt", "ge", "eq") and isinstance(q.value, dt.datetime)]
                if w:
                    out.append(w)
        return out

    def anchor(self, preds, birth=None, avoid=(), newborn=False):
        """Anchor datetime t0 of one patient's timeline, from the filters `preds` ({instance: {column: [Pred]}}); None when the
        timeline cannot fit between `birth` and today.

        Instances are visited episodes first, exitus last (a death is anchored a few days later than the stay that leads to it), the
        rest by name; the first temporal column (or a column compared with a datetime) whose filters predicates.solve can satisfy gives
        the date. birth_date (solved by `birth_date`), load_date and SPAN are skipped (and, defensively, a solved value that is not a
        date); with `newborn` (the patient is the newborn of a delivery that starts at t0) birth_date is read like any date column. With a birth date, t0 is solved with an extra lower bound of birth + BIRTH_MARGIN (birth + 1 day when there is no room
        for the margin); when the filters only allow earlier dates the unbounded solution is kept and `incoherent` drops the patient
        later. `avoid` are forbidden date windows (`windows`): t0 is chosen so that neither t0 nor t0 + 30 days (the rows of the stay
        that follows) falls inside one, with the complement of every one-bound window added to the solve ("no E11 before 2020" ->
        ge 2020) and up to ANCHOR_TRIES draws per set of bounds; when no draw avoids them, the first solution is kept (`enforce` then
        decides). The time of day is replaced by a random 07:00-20:59, and t0 is capped at now - (3 days + the longest gt/ge/eq span),
        so a stay that starts at t0 (and a forced long span) can end before today. Without a usable filter: a random day of
        DEFAULT_RANGE, restricted to the days after the birth bound (or between that bound and the cap when DEFAULT_RANGE ends before),
        and then of the whole span up to the cap when every day of DEFAULT_RANGE is inside a forbidden window.
        """
        now = self.now
        # longest lower-bounded span filter, in days (a `> 30 days in ICU` stay needs 30 days of room before today)
        span_days = max([abs(p.value[3]) * UNIT_SECONDS[p.value[1]] / 86400 for ps in preds.values() for p in ps.get(SPAN, [])
                         if p.value[2] in ("gt", "ge", "eq")] or [0])
        latest = now - D(3 + span_days)  # the stay must end before today
        earliest = None
        if birth is not None:
            b0 = dt.datetime.combine(birth, dt.time(0))
            earliest = b0 + BIRTH_MARGIN if b0 + BIRTH_MARGIN <= latest else b0 + D(1)
            if earliest > latest:
                return None
        flip = {"lt": "ge", "le": "gt", "gt": "le", "ge": "lt"}
        outside = [(flip[w[0].op], w[0].value) for w in avoid if len(w) == 1 and w[0].op in flip]  # exact complements
        tries = ANCHOR_TRIES if avoid else 1

        def pick(d):
            """The day of `d` at a random time between 07:00 and 20:59, never later than `latest`."""
            d = d.replace(hour=0, minute=0, second=0, microsecond=0) + H(self.rng.randint(7, 20)) + dt.timedelta(minutes=self.rng.randint(0, 59))
            return min(d, latest)

        def bad(d):
            """t0 = `d`, or a row of the stay that follows it, inside a forbidden window."""
            return any(all(P.satisfies(q, x, "timestamp(3)") for q in w) for w in avoid for x in (d, d + D(30)))

        for t in sorted(preds, key=lambda t: (tbl(t) == "exitus", tbl(t) != "episodes", t)):  # False sorts first
            for col, ps in preds[t].items():
                if col in ("load_date", SPAN) or (col == "birth_date" and not newborn):
                    continue
                ctype = self.ctypes[tbl(t)][col]
                if not (_is_temporal(ctype) or any(isinstance(p.value, dt.datetime) for p in ps)):
                    continue
                born = [P.Pred(tbl(t), col, "ge", earliest)] if earliest is not None else []
                first = None
                for extra in (born + [P.Pred(tbl(t), col, op, v) for op, v in outside], born, []):  # strictest set with a solution
                    for _ in range(tries):
                        ok, val = self._solve(ps + extra, ctype, None)
                        try:
                            d = P._to_dt(val) if ok and val is not None else None
                        except P.NotConst:
                            d = None
                        if d is None:
                            break
                        if tbl(t) == "exitus":
                            d -= D(self.rng.randint(1, 10))  # the stay that ends in this death starts a few days earlier
                            if earliest is not None:
                                d = max(d, earliest)
                        d = pick(d)
                        first = first or d
                        if not bad(d):
                            return d
                if first is not None:
                    return first
        a, b = DEFAULT_RANGE
        if earliest is not None:
            a = max(a, earliest)
            b = b if b >= a else latest
        first = None
        for lo, hi in ((a, b), (a, latest)):
            for _ in range(tries):
                d = pick(lo + D(self.rng.randint(0, max(0, (hi - lo).days))))
                first = first or d
                if not bad(d):
                    return d
        return first

    def death_time(self, prefs, t0):
        """The death to pin on the patient when the filters ask for an exitus row (an "exitus" instance), else None.

        The day satisfies the exitus_date filters and is not before t0's day: first within 30 days of t0 (the stay that leads to it),
        then any later day, solved by predicates.solve; None when no such day exists (Grower.force then creates the row and `incoherent`
        drops the patient if it ends up before the activity). The time is random between t0 + 2 h and the end of that day, never later
        than now - 1 h; None when that window is empty (t0 late on the only allowed day).
        """
        cols = next((c for t, c in prefs.items() if tbl(t) == "exitus"), None)
        if cols is None:
            return None
        ps = cols.get("exitus_date", [])
        day0 = t0.replace(hour=0, minute=0, second=0, microsecond=0)
        for extra in ([P.Pred("exitus", "exitus_date", "ge", day0), P.Pred("exitus", "exitus_date", "le", day0 + D(30))],
                      [P.Pred("exitus", "exitus_date", "ge", day0)]):
            ok, v = self._solve(ps + extra, "date", None)
            if ok and v is not None:
                break
        else:
            return None
        d = P._to_dt(v).replace(hour=0, minute=0, second=0)
        lo, hi = max(d, t0 + H(2)), min(d + H(23) + dt.timedelta(minutes=59), self.now - H(1))
        if lo > hi:
            return None
        return (lo + (hi - lo) * self.rng.random()).replace(microsecond=0)

    @staticmethod
    def follow_ups(sim, p):
        """Turns the follow-up visits that the module scheduled for `p` (inpatient.after_stay -> schedule_followup pushes them on
        sim.cur_heap) into outpatient episodes, as SimBase.run does for the base data: one non-blocking process_am visit each, skipped
        when it is not at least one day before sim.end (so no row passes today) or not before the patient's death."""
        while sim.cur_heap:
            t, _seq, _kind, (spec, reason) = heapq.heappop(sim.cur_heap)
            if t > sim.end - D(1) or (p.death and t >= p.death):
                continue
            sim.process_am(p, t, spec=spec, reason=reason, block=False)

    def attempt(self, sim, name, t0, prefs, birth=None, death=None):
        """Runs one module for a fresh patient; returns (patient, new rows by table). The simulator is rolled back.

        `name` is a MODULES key (process_acute at t0) or "am_visit" (process_am at t0). The patient's sex comes from the filters on the
        "demographics" instance when predicates.solve can satisfy them (only that first instance is read), the birth date is `birth`
        (Grower.birth_date); without it the age is drawn uniformly from the module's age range (at least 0.5 years; 18-90 for
        am_visit). Birth modules always create a woman. Background mortality is switched off: p.death is `death` (Grower.death_time,
        None when the filters ask for no exitus row), so only that pinned death or the module itself can end the patient's life, and
        the simulator ends a stay that reaches the death there. Follow-up visits scheduled by the module are generated (follow_ups);
        then an exitus row is added for a death that is not after now. The rows returned are those appended to sim.t during the run,
        column names normalised (norm_row); they include any other patient the module creates (the newborn of a birth module, a
        candidate patient of its own in Grower.build). `finally` truncates every sim.t table back to its length before the run and empties the follow-up
        queue, so the simulator keeps no rows; other simulator state (used ids, counters, diag_refs) is not rolled back.
        Failure mode: any exception from the module is logged and gives (None, {}): that module is just not a candidate.
        """
        mark = {t: len(v) for t, v in sim.t.items()}  # rows per table before the run (rollback point)
        try:
            kw = {}
            demo = prefs.get("demographics", {})
            if "sex" in demo:
                ok, v = self._solve(demo["sex"], "integer", None)
                if ok and v is not None:
                    kw["sex"] = int(v)
            if birth is not None:
                kw["birth"] = birth
            m = MODULES.get(name)  # None for "am_visit"
            if "birth" not in kw:
                lo, hi = (m["age"] if m else (18, 90))
                kw["age"] = sim.r.uniform(max(lo, 0.5), hi)
            if name.startswith("birth_"):
                kw["sex"] = 2  # overrides a sex filter: a delivery is always a woman's
            p = sim.make_patient(**kw)
            p.death = death
            p.busy = sim.start  # the patient is free from the start of the window
            sim.emit_patient(p)
            sim.cur_heap, sim.seq = [], 0
            if m is None:
                sim.process_am(p, t0)
            else:
                sim.process_acute(p, name, m, t0)
            self.follow_ups(sim, p)
            if p.death and p.death <= self.now:  # SimBase.finish is not called here, so the exitus row is added explicitly
                sim.add("exitus", patient_ref=p.pid, exitus_date=p.death.date(), load_date=min(max(sim.load_cap, p.death + H(2)), self.now))
            new = {t: [norm_row(r) for r in sim.t[t][mark.get(t, 0):]] for t in sim.t if len(sim.t[t]) > mark.get(t, 0)}
            return p, new
        except Exception as exc:  # a module that cannot run at this date/age is just not a candidate
            self.log("[grow] attempt %s failed: %s: %s" % (name, type(exc).__name__, str(exc)[:120]))
            return None, {}
        finally:
            for t in list(sim.t):
                del sim.t[t][mark.get(t, 0):]  # tables first created during the run (mark 0) are emptied
            sim.cur_heap = []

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

    def blocked(self, new, pid, forbids):
        """True when a row of an UNREMOVABLE table (episodes, demographics, exitus) of patient `pid` violates a complete forbidden
        group: Grower.enforce would drop that patient, so the attempt is not a candidate (e.g. a module whose patient dies in hospital,
        for a query that asks for patients without exitus). Partial groups are left to enforce."""
        for (_neg, t), ps in forbids.items():
            if t in UNREMOVABLE and t in self.columns and not is_partial(ps):
                if any(r.get("patient_ref") == pid and violates(r, ps, self.ctypes[t]) for r in new.get(t, [])):
                    return True
        return False

    def harmed(self, new, pid, forbids, prefs):
        """True when Grower.enforce would remove a principal ('P') diagnosis / procedure of patient `pid`: a class 'P' row that
        violates a forbidden group (complete or partial) and does not itself satisfy a positive instance of its table (such a row would
        be required, hence kept). The episode would lose its principal code and `incoherent` would drop the patient, so Grower.build
        ranks these attempts below the others (e.g. a pneumonia module for "admissions without a J18 diagnosis")."""
        for (_neg, t), ps in forbids.items():
            if t not in PRINCIPAL or t not in self.columns:
                continue
            inst = [cols for k, cols in prefs.items() if tbl(k) == t]
            for r in new.get(t, []):
                if (r.get("patient_ref") == pid and r.get("class") == "P" and violates(r, ps, self.ctypes[t])
                        and not any(row_score(r, cols, self.ctypes[t]) >= 1.0 for cols in inst)):
                    return True
        return False

    # -- forcing what the simulator did not produce
    def blank(self, t, pid, ep, win):
        """A new row of table `t` for patient `pid`, inside the stay `win` = (start, end): NULL content, coherent dates and own keys.

        episode_ref = `ep` (except rc, whose episode_ref stays NULL). Every temporal column other than birth_date, load_date and the
        end of a PAIRS pair gets its own random minute between win[0] and the earlier of win[0] + 10 h and win[1]; the end of a pair
        is its start + 1-24 h, capped at the stay's end (or the start, if later); load_date = min(win[1] + 1 h, now). Nothing is ever
        after now. The table's own surrogate key comes from the batch's simulator when there is one (self.sim): care_levels.care_level_ref
        (new_cl), prescriptions.treatment_ref (new_treat), surgery.surgery_ref, antibiograms.antibiogram_ref, provisions.accession_number
        and the pathology_sample case / sample, so Grower.rekey moves them like the simulator's own. Keys that point to another row
        (care_level_ref of a lab, treatment_ref of an administration...) stay NULL here (Grower.complete_blank attaches care levels).
        The row is not attached anywhere: the caller appends it to the batch.
        """
        rng, now = self.rng, self.now
        row = {c: None for c in self.columns[t]}
        row["patient_ref"] = pid
        if "episode_ref" in row and t not in NULL_EPISODE:
            row["episode_ref"] = ep
        ct = self.ctypes[t]
        start, end = win[0], max(win[0], win[1])
        ends = {b for a, b in PAIRS if a in row and b in row}

        def moment():  # a random minute of the first 10 hours of the stay (or of the whole stay when shorter), never after now
            hi = min(start + H(10), end)
            return min(start + dt.timedelta(minutes=rng.randint(0, max(0, int((hi - start).total_seconds() // 60)))), now)
        for c in self.columns[t]:
            if _is_temporal(ct[c]) and c not in ("birth_date", "load_date") and c not in ends:
                row[c] = moment()
        for a, b in PAIRS:
            if b in ends and row.get(a) is not None:
                s = row[a]
                row[b] = min(s + H(rng.uniform(1, 24)), max(end, s), now)
        if "load_date" in row:
            row["load_date"] = min(end + H(1), now)
        sim = self.sim
        if sim is not None:
            when = row.get("start_date") or start
            if t == "care_levels":
                row["care_level_ref"] = sim.new_cl()
            elif t == "prescriptions":
                row["treatment_ref"] = sim.new_treat()
            elif t == "surgery":
                row["surgery_ref"] = sim.uid("su", 30_000_000, 39_999_999)  # same pool and range as clinical.surgery
            elif t == "antibiograms":
                row["antibiogram_ref"] = str(sim.uid("su", 40_000_000, 89_999_999))  # same pool and range as clinical.micro
            elif t == "provisions":
                row["accession_number"] = "%d%08d" % (when.year, sim.uid("acc", 10_000_000, 99_999_999))
            elif t == "pathology_sample":
                sim.case_counter += rng.randint(1, 30)
                row["case_ref"] = "B%02d-%06d" % ((row.get("case_date") or start).year % 100, sim.case_counter)
                row["sample_ref"] = row["case_ref"] + "-A"
        return row

    def complete_blank(self, new, t, row, pid, ep):
        """Fills the context of a blank row from the patient's own record (mutates `row`), before the filters are solved on it.

        diagnostics / procedures: class, poa and catalog from another row of the same table and episode, else from the episode type
        (BLANK_CODING; procedures get class 'S'), so a forced code is a secondary code of its episode. Tables with care_level_ref (other
        than care_levels): the patient's care level of episode `ep` that contains the row's activity date, else NULL. exitus: a day 1-30
        days after the patient's last activity (never after today), so a forced death does not come before what the patient did; the
        exitus filters may still change it (Grower.force solves them next, and `incoherent` has the last word).
        """
        if t in CONTEXT_COLUMNS:
            sib = next((r for r in new.get(t, []) if r is not row and r.get("patient_ref") == pid and r.get("episode_ref") == ep
                        and r.get("class") is not None), None)
            etype = next((e.get("episode_type_ref") for e in new.get("episodes", []) if e.get("episode_ref") == ep), None)
            cls, poa, cat = BLANK_CODING.get(etype, ("S", "Y", 12))
            fill = {"class": "S" if t == "procedures" else cls, "poa": poa, "catalog": cat if t == "diagnostics" else "10"}
            for c in CONTEXT_COLUMNS[t]:
                if c in row and c != "diag_ref":
                    v = sib.get(c) if sib else fill[c]
                    row[c] = fill[c] if c == "class" and v == "P" else v  # never a second principal code in the episode
        if "care_level_ref" in row and t != "care_levels" and row.get("care_level_ref") is None:
            when = _as_dt(row.get(ACTIVITY.get(t, ""))) or next((_as_dt(v) for c, v in row.items() if c != "load_date" and _as_dt(v)), None)
            row["care_level_ref"] = next((c["care_level_ref"] for c in new.get("care_levels", []) if c.get("patient_ref") == pid
                                          and c.get("episode_ref") == ep and when and c.get("start_date") and c.get("end_date")
                                          and c["start_date"] <= when <= c["end_date"]), None)
        if t == "exitus":
            last = max((v for v in self.activity(new, pid)), default=None)
            if last is not None:
                row["exitus_date"] = min(last + D(self.rng.randint(1, 30)), self.now).date()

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
        """Makes every table instance's filters true on patient `pid`'s rows of the batch `new` (mutated in place); returns the set of
        id() of the rows the positive filters need (the rows claimed below), for Grower.enforce.

        `ep` is the main episode (None when the patient has none), `win` its (start, end), `prefs` {instance: {column: [Pred]}}.
        Per instance (text table, unknown tables and NO_WRITE skipped):
          1. Scope: the patient's rows of the table; for episodic tables only those of the main episode, so that a join on episode_ref
             finds the forced rows together. Patient-level tables (PATIENT_LEVEL) and rc use every row of the patient.
          2. If an unclaimed row of the scope already satisfies everything (row_score 1.0) it is claimed and nothing is changed.
          3. Otherwise the targets are the best-scoring unclaimed rows of the scope (PATCH_ROWS of them in SERIES tables, one
             elsewhere; the class 'P' row of diagnostics / procedures is a target only when the instance's class filters accept 'P') or, when
             there are none, as many new blank rows (Grower.blank + complete_blank) appended to the batch. Claiming keeps the rows of
             one instance away from the next instance of the same table (a self-join needs two different rows).
          4. Each target gets the payload of one random seed row (when Grower.seeds found any; never the CONTEXT_COLUMNS), then every
             filtered column that does not hold yet is solved (predicates.solve, the current value as template); a column that cannot
             be solved keeps its value.
          5. Coherence fixes: without seeds, the SIBLINGS of a forced drug column are cleared and a forced diagnosis code gets the
             description "Diagnóstico <code> (sintético)"; diag_ref follows the code (SimBase.diag_ref); span filters are forced
             (force_span) and lengthen the episode (extend_episode); labs / rc rows are completed from the vocabulary (sync_measure).
        A patched row keeps everything that is not in its payload or filters (its own class, poa, catalog...).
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
            if tt in PRINCIPAL and not ("class" in cols and all(P.satisfies(p, "P", "varchar") for p in cols["class"])):
                free = [r for r in free if r.get("class") != "P"]  # the episode's principal code is only re-coded when 'P' is asked for
            k = PATCH_ROWS if tt in SERIES else 1
            if free:
                targets = sorted(free, key=lambda r: -row_score(r, cols, ct))[:k]  # stable sort: ties keep the simulator's order
            else:
                targets = [self.blank(tt, pid, ep, win) for _ in range(k)]
                for r in targets:
                    self.complete_blank(new, tt, r, pid, ep)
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
                    ok, val = self._solve(ps, ct[c], cur)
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
                if tt == "diagnostics" and "diag_ref" in r and r.get("code") and self.sim is not None:
                    r["diag_ref"] = self.sim.diag_ref(r["code"])  # the reference number of the code the row now carries
                if tt in MEASURE_SYNC:
                    self.sync_measure(tt, r, cols)
        return claimed

    # -- text
    def text_pool(self):
        """Every clinical_reports_gestor row currently in the warehouse (base file and earlier grow files, hidden names excluded), as
        Python dicts sorted by id. Reads the whole text table into memory once per growth; its nested `demographic_data` / `sections`
        stay dicts / lists."""
        files = parquet_files(self.wh / TEXT_TABLE)
        pool = pq.read_table([str(f) for f in files]).to_pylist() if files else []
        pool.sort(key=lambda r: str(r["id"]))  # a fixed order, so the random choices are reproducible for a given pool
        return pool

    def reports(self, pool, pid, ep, win, demo, tprefs, ids, forbids=None):
        """Up to five reports for patient `pid`, copied from `pool` (without repetition) and re-keyed; returns the new rows (dicts in
        the Parquet layout), or None when a type filter matches no report of the pool (nothing honest can be copied: the caller drops
        the patient).

        Choice: with a filter on `type`, up to five distinct reports among those of a matching type. Without a type filter, one NOTA_CLIN
        (clinical course) followed by other reports, or any five when there are not enough of both kinds. A copy that, once re-keyed,
        violates a complete forbidden group of the text table (Grower.enforce applies the partial ones) is skipped and the next one is
        tried, so a negation such as "no discharge report" is met by choosing other reports.
        Each copy gets the next id of the batch's block `ids` (an _Ids over TEXT_ID_BASE + batch * ID_BLOCK..., unique across batches;
        the base ids are below TEXT_ID_BASE), the patient and episode `ep`, creation_date a random day of the stay `win` (varchar
        'YYYY-MM-DD'), and its demographic_data aligned with the patient's demographics row (birth_date as dd.MM.yyyy, sex in the type the
        copy had, nation). Filters on other scalar columns of the table (`tprefs`, except type and id) are solved when not met, with
        the column's type (integer for integer / bigint); a solved date or datetime on a varchar column is stored as 'YYYY-MM-DD' and any
        other value as text or integer, so the row always fits the column's type; a value that cannot be solved or converted leaves the
        copy's own value. Nested columns (demographic_data, sections) are never solved. Section text is copied verbatim.
        """
        rng = self.rng
        if not pool:
            return []
        tp = tprefs.get("type", [])
        usable = [d for d in pool if all(P.satisfies(p, d["type"], "varchar") for p in tp)] if tp else pool
        if not usable:
            return None
        course = [d for d in usable if d["type"] == "NOTA_CLIN"]
        others = [d for d in usable if d["type"] != "NOTA_CLIN"]
        if tp or not course or len(others) < 4:
            order = rng.sample(usable, len(usable))
        else:
            first = rng.choice(course)
            order = [first] + rng.sample(others, len(others)) + [d for d in rng.sample(course, len(course)) if d is not first]
        groups = [ps for (_n, t), ps in (forbids or {}).items() if t == TEXT_TABLE and not is_partial(ps)]
        ct = self.ctypes.get(TEXT_TABLE, {})
        out = []
        span = max(1, (win[1] - win[0]).days)  # days of the stay (at least 1) over which creation_date is spread
        for d in order:
            if len(out) == 5:
                break
            nd = copy.deepcopy(d)  # the pool rows are shared between patients: copy the nested structures too
            nd.update(id=ids.next(), patient_ref=pid, episode_ref=ep)
            nd["creation_date"] = min(win[0] + D(rng.randint(0, span)), self.now).strftime("%Y-%m-%d")
            if demo and isinstance(nd.get("demographic_data"), dict):
                dd = nd["demographic_data"]
                b = P._to_dt(demo["birth_date"])
                dd["birth_date"] = b.strftime("%d.%m.%Y")  # documented format of demographic_data.birth_date (see trino_export)
                if demo.get("sex") is not None:
                    dd["sex"] = type(dd.get("sex"))(demo["sex"]) if dd.get("sex") is not None else demo["sex"]
                if demo.get("natio_ref") is not None:
                    dd["nation"] = demo["natio_ref"]
            for c, ps in tprefs.items():
                col_t = ct.get(c, "varchar")
                if c in ("type", "id") or col_t.startswith(("row(", "array(")):
                    continue  # nested columns are copied as they are
                solve_t = "integer" if col_t in ("integer", "bigint") else col_t
                cur = nd.get(c)
                if cur is None or not all(P.satisfies(p, cur, solve_t) for p in ps):
                    ok, val = self._solve(ps, solve_t, cur)
                    if not ok or val is None:
                        continue
                    if col_t == "varchar":  # e.g. date(creation_date) = date 'X' solves to a datetime: stored as the column's text
                        val = val.strftime("%Y-%m-%d") if isinstance(val, (dt.date, dt.datetime)) else str(val)
                    elif solve_t == "integer":
                        try:
                            val = int(val)
                        except (TypeError, ValueError):
                            continue
                    nd[c] = val
            if any(violates(nd, ps, ct) for ps in groups):
                continue
            out.append(nd)
        return out

    @staticmethod
    def activity(new, pid):
        """The datetimes of every clinical activity of patient `pid` in the batch rows `new` (ACTIVITY columns)."""
        for t, c in ACTIVITY.items():
            for r in new.get(t, []):
                if r.get("patient_ref") == pid:
                    v = _as_dt(r.get(c))
                    if v is not None:
                        yield v

    def cascade(self, new, pid, removed):
        """Removes or detaches (CASCADE) the rows of patient `pid` that pointed to rows just removed by `enforce`; `removed` is
        {table: [removed rows]}. Repeats until nothing changes (a removed prescription takes its administrations, a removed micro row its
        antibiogram rows, which may leave a micro row without antibiogram...). Mutates `new`."""
        queue = {t: list(rows) for t, rows in removed.items()}
        while queue:
            parent, rows = queue.popitem()
            for child, key, ptable, action in CASCADE:
                if ptable != parent or child not in new:
                    continue
                gone = {r.get(key) for r in rows} - {None}
                gone -= {r.get(key) for r in new.get(parent, []) if r.get("patient_ref") == pid}  # still held by a remaining row
                hit = [r for r in new[child] if r.get("patient_ref") == pid and r.get(key) in gone] if gone else []
                if not hit:
                    continue
                if action == "null":
                    for r in hit:
                        r[key] = None
                    continue
                ids = {id(r) for r in hit}
                new[child] = [r for r in new[child] if id(r) not in ids]
                queue.setdefault(child, []).extend(hit)

    def enforce(self, new, pid, forbids, required=()):
        """Removes the patient's rows that satisfy a forbidden group (NOT EXISTS / NOT IN / anti-join), with the rows that depend on
        them (`cascade`). False when the patient cannot answer the query: a row that cannot be removed (UNREMOVABLE: an episode, the
        demographics, the exitus row) violates a group, or a complete group forbids one of the `required` rows (id() of the rows the
        positive filters need, from Grower.force plus the main episode, the demographics row and the forced reports).

        A partial group (`is_partial`: conditions such as a correlation with the outer query were dropped, so the group forbids more
        than the query does) never removes a required row and never drops the patient because of one; its other matching rows are
        removed as usual. Mutates `new` (a table's row list is replaced). Only rows of patient `pid` are checked; text rows are checked
        too (Grower.build calls this after Grower.reports).
        """
        for (_neg, t), ps in forbids.items():
            if t not in self.columns:
                continue
            ct = self.ctypes[t]
            rows = new.get(t, [])
            bad = [r for r in rows if r.get("patient_ref") == pid and violates(r, ps, ct)]
            if is_partial(ps):
                bad = [r for r in bad if id(r) not in required]
            elif any(id(r) in required for r in bad):
                return False
            if not bad:
                continue
            if t in UNREMOVABLE:
                return False
            ids = {id(r) for r in bad}
            new[t] = [r for r in rows if id(r) not in ids]
            self.cascade(new, pid, {t: bad})
        return True

    def cap_future(self, new, pid):
        """Clamps every date of patient `pid`'s rows that is after `now` (the simulator's derived dates, such as a problem-list end
        20-60 days after discharge or a culture result days after extraction, can pass today). health_issues.end_date then becomes NULL
        with its end_motive (the problem is still open today); any other column takes `now` (its date for a date column). Clamping
        keeps start <= end pairs ordered. Text rows are left out (their only date is a creation_date inside the stay)."""
        now = self.now
        for t, rows in new.items():
            if t == TEXT_TABLE:
                continue
            for r in rows:
                if r.get("patient_ref") != pid:
                    continue
                for c, v in list(r.items()):
                    d = _as_dt(v)
                    if d is None or d <= now:
                        continue
                    if t == "health_issues" and c == "end_date":
                        r[c] = None
                        if "end_motive" in r:
                            r["end_motive"] = None
                    else:
                        r[c] = now if isinstance(v, dt.datetime) else now.date()

    def incoherent(self, new, pid):
        """Why patient `pid`'s rows cannot be a real record, or None when they can: clinical activity (ACTIVITY) on a day before the
        birth date or after the day of death; care levels / movements on an episode whose type has none (LEVEL_TYPES, e.g. an
        outpatient episode forced by an episode_type_ref filter); an admission (INPATIENT types) without exactly one principal ('P')
        diagnosis, or another episode with one (e.g. an emergency visit forced into a home-hospitalisation episode keeps the coding of
        an emergency visit); a newborn-only fact (a NEWBORN_TYPES episode, a liveborn code of NEWBORN_CODES' family Z38) on an episode
        that does not start within a day of the patient's birth (e.g. HOSP_RN forced onto an adult's admission); a BIRTH_MOTIVE start
        motive on an episode that is neither a newborn's nor a delivery (principal diagnosis of chapter O). Grower.build drops such a
        patient."""
        demo = next((r for r in new.get("demographics", []) if r.get("patient_ref") == pid), None)
        birth = _as_dt(demo.get("birth_date")) if demo else None
        deaths = [_as_dt(r.get("exitus_date")) for r in new.get("exitus", []) if r.get("patient_ref") == pid and _as_dt(r.get("exitus_date"))]
        acts = list(self.activity(new, pid))
        if birth and acts and min(acts).date() < birth.date():
            return "activity before birth"
        if deaths and acts and max(acts).date() > min(deaths).date():
            return "activity after death"
        types = {e.get("episode_ref"): e.get("episode_type_ref") for e in new.get("episodes", []) if e.get("patient_ref") == pid}
        for t in ("care_levels", "movements"):
            for r in new.get(t, []):
                if r.get("patient_ref") == pid and types.get(r.get("episode_ref")) not in LEVEL_TYPES:
                    return "care levels on a %s episode" % types.get(r.get("episode_ref"))
        if "diagnostics" in self.columns:
            principal = Counter(r.get("episode_ref") for r in new.get("diagnostics", []) if r.get("patient_ref") == pid and r.get("class") == "P")
            for e, typ in types.items():
                if principal[e] != (1 if typ in INPATIENT else 0):
                    return "%s episode with %d principal diagnoses" % (typ, principal[e])
        starts = {e.get("episode_ref"): _as_dt(e.get("start_date")) for e in new.get("episodes", []) if e.get("patient_ref") == pid}
        born_then = lambda e: birth is not None and starts.get(e) is not None and abs((starts[e].date() - birth.date()).days) <= 1
        liveborn = {r.get("episode_ref") for r in new.get("diagnostics", []) if r.get("patient_ref") == pid
                    and str(r.get("code") or "").startswith(NEWBORN_CODES[0][:3])}
        for e, typ in types.items():
            if (typ in NEWBORN_TYPES or e in liveborn) and not born_then(e):
                return "newborn episode of a patient not born then"
        delivery = {r.get("episode_ref") for r in new.get("diagnostics", []) if r.get("patient_ref") == pid and r.get("class") == "P"
                    and str(r.get("code") or "").startswith("O")}
        for r in new.get("adm_disch", []):
            if (r.get("patient_ref") == pid and r.get("mot_type") == "ST" and r.get("mot_ref") == BIRTH_MOTIVE
                    and types.get(r.get("episode_ref")) not in NEWBORN_TYPES and r.get("episode_ref") not in delivery):
                return "birth motive on an episode that is not a delivery"
        return None

    # -- main
    def build(self, n, common, alts, batch, forbids=None, deadline=None):
        """Generates up to `n` patients; returns (rows by table for the whole batch, number of patients kept).

        `common`: grouped positive filters (see `group`); `alts`: OR alternatives; `forbids`: forbidden groups; `deadline`: a
        time.monotonic() value or None, checked before every patient and every module run (GrowTimeout, nothing kept). For each patient:
        OR branches (case_preds), newborn mode (`needs_newborn`), birth date, anchor + window, pinned death, every candidate module
        tried in a random order (attempt; each patient of the attempt is a candidate, the mother and the newborn of a delivery, only
        the newborn in newborn mode; blocked candidates skipped; ranked by (episode type rank, explained in the code below; no principal
        code lost to a negation, `harmed`; score); stops at the first perfect rank; the first candidate is the initial best and only a
        strictly higher rank replaces it), main episode, force, reports, enforce, cap_future, incoherent, and the rows join the batch. A
        patient that cannot be placed after its birth, for whom no attempt is a candidate, whose requested report type does not exist,
        or that enforce / incoherent reject is not kept (counted in self.dropped). Any exception outside `attempt` (e.g. from seeds)
        propagates and nothing is written. The candidates are the modules with an incidence (inc70 > 0), the two birth modules and the
        outpatient visit; when the filters fix the birth date, a module whose age range (MODULES[name]["age"]) does not contain the
        patient's age at t0 is left out (no knee arthroplasty waiting list for an infant).
        """
        forbids = forbids or {}
        sim = self.make_sim(batch)
        names = [k for k, m in MODULES.items() if m.get("inc70", 0) > 0 or k.startswith("birth_")] + ["am_visit"]
        out = {}
        pool = self.text_pool() if TEXT_TABLE in self.columns else []
        text_ids = _Ids(TEXT_ID_BASE + batch * ID_BLOCK, TEXT_ID_BASE + (batch + 1) * ID_BLOCK)  # report ids of this batch
        made = 0
        for i in range(n):
            _check_deadline(deadline)
            prefs = case_preds(common, alts, i, self.keyer)
            # A newborn is asked for (a HOSP_RN episode, a liveborn code): the patient is the newborn of a delivery, born at t0, so
            # the birth filters anchor t0 instead of pinning the birth of the module's patient (the mother), and no death is pinned.
            newborn = needs_newborn(prefs)
            birth = None if newborn else self.birth_date(prefs)
            t0 = self.anchor(prefs, birth, self.windows(forbids, prefs), newborn=newborn)
            if t0 is None:
                self.dropped["no room between birth and today"] += 1
                continue
            self.window(sim, t0)
            death = None if newborn else self.death_time(prefs, t0)
            cands = names
            if newborn:  # only a delivery produces a newborn
                cands = [k for k in names if k.startswith("birth_")]
            elif birth is not None:  # a fixed birth date: only the modules of that age (outpatient visits happen at any age)
                age = (t0.date() - birth).days / 365.25
                cands = [k for k in names if k == "am_visit" or MODULES[k]["age"][0] <= age <= MODULES[k]["age"][1]]
            # Rank of an attempt by the episode types it has (episode_type_ref filters of the "episodes" instance): 2 = one of the
            # requested types, 1 = the same kind of episode (admission or not, INPATIENT), 0 = neither. Forcing the type onto another
            # kind of episode (an emergency visit relabelled as an admission) is what `incoherent` rejects later.
            etype = prefs.get("episodes", {}).get("episode_type_ref")
            allowed = {k for k in EPISODE_TYPES if all(P.satisfies(q, k, "varchar") for q in etype)} if etype else set()
            kind = lambda k: k in INPATIENT
            def typed(new):
                have = {r.get("episode_type_ref") for r in new.get("episodes", [])}
                if not etype or have & allowed:
                    return 2
                return 1 if {kind(k) for k in have} & {kind(k) for k in allowed} else 0
            best, best_s, need = None, (0, False, -1.0), self.need(prefs)  # -1: any candidate beats "nothing yet"
            for name in self.rng.sample(cands, len(cands)):  # every candidate, in a random order
                _check_deadline(deadline)
                p, all_rows = self.attempt(sim, name, t0, prefs, birth, death)
                if p is None:
                    continue
                # The candidate patients of one attempt: the module's patient and, for a delivery, the newborn (only the newborn
                # when a newborn is asked for). Only the rows of the patient finally chosen are kept: every written patient is
                # the counted one, checked and capped like any other.
                pids = [p.pid] + [r["patient_ref"] for r in all_rows.get("demographics", []) if r.get("patient_ref") != p.pid]
                for pid in (pids[1:] if newborn else pids):
                    new = {t: [r for r in rows if r.get("patient_ref") == pid] for t, rows in all_rows.items()}
                    if forbids and self.blocked(new, pid, forbids):
                        continue
                    s = self.score(new, pid, prefs)
                    rank = (typed(new), not (forbids and self.harmed(new, pid, forbids, prefs)), s)
                    if rank > best_s:
                        best, best_s = (pid, new), rank
                if best_s >= (2, True, need):  # a perfect candidate: nothing better can come
                    break
            if best is None:
                self.dropped["no module could make the patient"] += 1
                continue
            pid, new = best
            eps = [r for r in new.get("episodes", []) if r.get("patient_ref") == pid]
            epc = prefs.get("episodes")
            dur = lambda r: ((P._to_dt(r["end_date"]) - P._to_dt(r["start_date"])) if r.get("end_date") and r.get("start_date") else dt.timedelta(0))
            # the episode every other table's rows are tied to: the one that best satisfies the episode filters, then one of the
            # requested kind (when the type has to be forced), else the longest stay
            main = max(eps, key=lambda r: ((row_score(r, epc, self.ctypes["episodes"]) if epc else 0),
                                           any(kind(r.get("episode_type_ref")) == kind(k) for k in allowed), dur(r)), default=None)
            ep = main["episode_ref"] if main else None
            # the stay that blank rows, report dates and creation_date are drawn in; (t0, t0 + 3 days) when there is no episode
            win = (P._to_dt(main["start_date"]), P._to_dt(main.get("end_date") or main["start_date"])) if main and main.get("start_date") else (t0, t0 + D(3))
            required = self.force(new, pid, ep, win, prefs)
            demo = next((r for r in new.get("demographics", []) if r.get("patient_ref") == pid), None)
            required |= {id(r) for r in (main, demo) if r is not None}
            if TEXT_TABLE in self.columns:
                rep = self.reports(pool, pid, ep, win, demo, prefs.get(TEXT_TABLE, {}), text_ids, forbids)
                if rep is None:
                    self.dropped["no report of the requested type"] += 1
                    continue
                new[TEXT_TABLE] = rep
                if prefs.get(TEXT_TABLE):
                    required |= {id(r) for r in rep}
            if forbids and not self.enforce(new, pid, forbids, required):
                self.dropped["breaks a negation"] += 1
                continue
            self.cap_future(new, pid)
            why = self.incoherent(new, pid)
            if why:
                self.dropped[why] += 1
                continue
            for t, rows in new.items():
                out.setdefault(t, []).extend(rows)
            made += 1
        return out, made

    def rekey(self, out, batch):
        """Moves the simulator's own surrogate keys onto the batch's reserved values; applied to every table, so joins hold.

        Integer keys (INT_KEYS): the distinct values of each column, in increasing order, become KEY_BASE + batch * KEY_BLOCK + 1, + 2...
        (one map per column shared by every table, so care_levels and movements still join and the order of care levels is kept).
        The blocks of two batches never overlap and the last one ends below int32's limit for batch < MAX_BATCHES. Varchar keys
        (STR_KEYS) get the suffix "~g<batch>". NULL keys and columns a table does not have are skipped. Mutates `out`; raises GrowError
        if a column had KEY_BLOCK distinct values or more (a batch has a few hundred).
        """
        base, suffix = KEY_BASE + batch * KEY_BLOCK, "~g%d" % batch
        for c in INT_KEYS:
            vals = sorted({int(r[c]) for t, rows in out.items() if self.ctypes.get(t, {}).get(c, "varchar") != "varchar"
                           for r in rows if r.get(c) is not None})
            if len(vals) >= KEY_BLOCK:
                raise GrowError("too many %s values for one batch" % c)
            m = {v: base + i + 1 for i, v in enumerate(vals)}
            for t, rows in out.items():
                if self.ctypes.get(t, {}).get(c, "varchar") == "varchar":
                    continue
                for r in rows:
                    if r.get(c) is not None:
                        r[c] = m[int(r[c])]
        for t, rows in out.items():
            ct = self.ctypes.get(t, {})
            for r in rows:
                for c in STR_KEYS:
                    if r.get(c) is not None and c in ct:
                        r[c] = str(r[c]) + suffix

    def write(self, out, batch):
        """Writes the batch: one `<table>/grow_NNNN.parquet` per table with rows; returns {table: rows written}. All or nothing.

        Tables in NO_WRITE, without rows, or without a directory / Parquet data file in the warehouse are skipped; GrowError when the
        batch has no demographics rows to write (its file is what commits a batch). The Arrow schema is read from the table's first data
        file in name order (parquet_files: hidden names are never read), so the new file has exactly the types of the base file. Values go
        through `coerce` (except the text table, whose nested rows are passed as they are). Phase 1 writes every table under the hidden
        name `.tmp_grow_NNNN.parquet`; phase 2 renames them with os.replace (atomic per file on the same filesystem), demographics last.
        Any exception in either phase removes every file of this batch written so far, hidden or renamed, and propagates: the warehouse is
        left as it was. A file of the same name from an earlier, never committed attempt with this batch number is overwritten.
        """
        plan = []  # (table, rows, directory, schema source), demographics last
        for t, rows in out.items():
            d = self.wh / t
            if t in NO_WRITE or not rows or not d.is_dir():
                continue
            files = parquet_files(d)
            if files:
                plan.append((t, rows, d, files[0]))
        if not any(t == "demographics" for t, *_ in plan):
            raise GrowError("the batch has no demographics rows to commit it")
        plan.sort(key=lambda x: x[0] == "demographics")  # stable: demographics moves to the end, the rest keeps its order
        written, tmp, renamed = {}, [], []
        try:
            for t, rows, d, first in plan:
                schema = pq.read_schema(first)
                data = [{f.name: coerce(r.get(f.name), f.type) if t != TEXT_TABLE else r.get(f.name) for f in schema} for r in rows]
                table = pa.Table.from_pylist(data, schema=schema)
                part = d / (".tmp_grow_%04d.parquet" % batch)
                tmp.append((part, d / ("grow_%04d.parquet" % batch)))
                pq.write_table(table, part, compression="snappy")  # same compression as datanex_fake/trino_export.py
                written[t] = len(rows)
            for part, final in tmp:  # hidden names are ignored by Trino until the rename
                os.replace(part, final)
                renamed.append(final)
        except BaseException:
            for part, final in tmp:
                for f in (part, final) if final in renamed else (part,):
                    try:
                        f.unlink()
                    except OSError:
                        pass
            raise
        return written


def grow(client, columns, ctypes, preds, alts, n, seed, warehouse, log=print, deadline=None):
    """Appends `n` new patients satisfying the filters to the warehouse. Returns {"patients": made, "rows": {table: count},
    "dropped": {reason: patients}}.

    `client`: object with query(sql) -> (columns, rows); `columns` / `ctypes`: schema; `preds`: Preds from predicates.extract
    (positive and negated); `alts`: its OR alternatives; `n`: patients wanted (cohort.NEW_CASES); `seed`: integer for random.Random
    (cohort: from the canonical filters); `warehouse`: directory of the Parquet tables; `log`: message sink; `deadline`: a
    time.monotonic() value (cohort's budget) or None.
    "patients" counts the patients written, all of them built for the query (it may be below `n` when some were dropped; "dropped"
    says why). Raises, always with nothing written: GrowLimit (check_quota), GrowTimeout (deadline passed during the build or before
    the write), GrowError (no patient could be made). Any other exception from the simulation, the internal SQL, the solver or the
    Parquet writing propagates, also with nothing written (Grower.write removes a partial batch). Side effects: `cleanup` of leftovers,
    internal SELECTs through `client`, files under `warehouse`.
    """
    cleanup(warehouse, log)
    batch = check_quota(warehouse)
    rng = random.Random(seed)
    g = Grower(client, columns, ctypes, warehouse, rng, log)
    common = group(preds, g.keyer)
    forbids = forbid_groups(preds)
    # OR branches without their key / identity filters (a branch may become empty and then adds nothing)
    alts = [tuple(tuple(p for p in br if p.column not in KEEP_COLUMNS) for br in alt) for alt in alts]
    out, made = g.build(n, common, alts, batch, forbids, deadline)
    if not made:
        why = ", ".join("%s %d" % kv for kv in sorted(g.dropped.items()))
        raise GrowError("no patient could be generated" + (" (%s)" % why if why else ""))
    g.rekey(out, batch)
    _check_deadline(deadline, "about to write the batch")
    return {"patients": made, "rows": g.write(out, batch), "dropped": dict(g.dropped)}
