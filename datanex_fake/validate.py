"""Validator: schema conformance, keys, referential integrity, temporal and clinical coherence.

Where it sits: datanex_fake/cli.py runs validate_dir() right after writer.write_all() unless --skip-validate is given, prints
the report and exits with status 1 when there is at least one error. The Dockerfile runs that CLI (--patients 2000 --seed 42),
so a validation error fails the image build; tests/test_generator.py also requires a clean report on a small dataset.

Input: a directory with one CSV per tabular table, as written by writer.py (UTF-8, header = schema column names, NULL = empty
field, timestamps "YYYY-MM-DD HH:MM:SS", dates "YYYY-MM-DD"), and the tabular schema from schema.tabular_schema() (the 30
tables of the context file; clinical_reports_gestor is checked by trino_export.check_text_refs instead).
Output: a Report with errors (invariants broken: the data would mislead a query), warnings (allowed but worth seeing) and info
(documented quirks found, and a short clinical profile of the dataset).

Every value is read as a string (dtype=str, no NA conversion), so "" is the only NULL marker, exactly as in writer.py and as
trino_export.csv_to_parquet maps it. Section 1 (files/headers/formats, including calendar validity of dates and the range of
integer columns) returns early on any error, because the later checks assume that every file exists with the right columns and
that every date parses. The numbered sections below follow the order of the checks (there is no section 8). Errors from section 2
onwards do not stop the run: lookups by key (episode -> patient, care level, birth date...) use the first row of a duplicated
key, so a duplicate is reported once by section 2 instead of raising in a later join. A dataset without patients or without
surgeries validates like any other.

`cfg` (the generator Config, optional) says which documented quirks the run was allowed to produce: with quirks off, monitor
artefacts in rc and PES = 0 weights are errors instead of information; with mojibake off, double-encoded text in micro /
lab_microbiologia is an error. Without cfg the defaults of a normal run (quirks and mojibake on) are assumed.
"""
import re
from pathlib import Path

import pandas as pd

from . import catalogs as C
from .schema import base_type

# Accepted text formats per base type (schema.base_type: integer/bigint -> int, double/real -> float, timestamp(3) -> timestamp).
# They mirror writer.fmt(): str(int), format(float, ".10g") (plain or exponent notation, never "nan"/"inf"), second-precision
# timestamps and ISO dates, with ASCII digits only. Values of the right shape are then checked for what the Parquet export would
# reject: calendar validity of dates and times (DATE_FORMATS) and the range of the integer type (INT_RANGES). varchar content is
# not checked.
RX = {"int": re.compile(r"^-?[0-9]+\Z"), "float": re.compile(r"^-?[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?\Z"),
      "timestamp": re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\Z"), "date": re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")}
# strptime formats of the temporal base types: "2021-02-30" or "25:00:00" have the right shape but are not valid.
DATE_FORMATS = {"timestamp": "%Y-%m-%d %H:%M:%S", "date": "%Y-%m-%d"}
# Value range per context integer type: "integer" is stored as int32 and "bigint" as int64 (trino_export.arrow_type).
INT_RANGES = {"integer": (-2 ** 31, 2 ** 31 - 1), "bigint": (-2 ** 63, 2 ** 63 - 1)}
# Columns where datanex_fake.sim.SimBase.enc applies the documented double encoding (only when cfg.mojibake is on).
MOJIBAKE_COLUMNS = {"micro": ("method_descr", "result_text"), "lab_microbiologia": ("method_descr", "micro_descr", "result")}
# Episode types that are hospitalisations (conventional, surgical, newborn, hospital at home): each needs one P diagnosis.
HOSP_TYPES = {"HOSP", "HOSP_IQ", "HOSP_RN", "HAH"}
# Episode types that have care levels and movements: the hospitalisations plus emergency (EM); outpatient (AM) has none.
LEVEL_TYPES = HOSP_TYPES | {"EM"}


class Report:
    """Collects the validator's messages in three lists and renders them as text (see the module docstring for their meaning)."""

    def __init__(self):
        self.errors, self.warnings, self.info = [], [], []

    def err(self, msg):
        """Records a broken invariant; the CLI exits with status 1 when there is at least one."""
        self.errors.append(msg)

    def warn(self, msg):
        """Records something allowed but unusual; does not change the exit status."""
        self.warnings.append(msg)

    def note(self, msg):
        """Records an informational line (documented quirk counts, profile figures)."""
        self.info.append(msg)

    def render(self):
        """Returns the report as text: a banner with the error/warning counts, then each non-empty section as a bullet list."""
        out = ["", "=" * 70, "VALIDATION: %d errors, %d warnings" % (len(self.errors), len(self.warnings)), "=" * 70]
        for title, items in (("ERRORS", self.errors), ("WARNINGS", self.warnings), ("INFO", self.info)):
            if items:
                out.append(title)
                out += ["  - " + i for i in items]
        return "\n".join(out)


def _format_errors(df, cols):
    """Messages for the values of `df` that the Parquet export could not store as their schema type (section 1).

    Per numeric/temporal column, in this order (the first failing test is reported): the text shape (RX), then for dates and
    timestamps the calendar (DATE_FORMATS), and for integers the range of the type (INT_RANGES; only values of 10 or more digits
    can leave the int32 range, so only those are converted to Python ints). NULLs ("") are skipped."""
    out = []
    for name, typ, _k in cols:
        bt = base_type(typ)
        if bt not in RX:
            continue
        s = df[name]
        nn = s[s != ""]
        bad = nn[~nn.str.match(RX[bt])]
        if not len(bad) and bt in DATE_FORMATS:
            bad = nn[pd.to_datetime(nn, format=DATE_FORMATS[bt], errors="coerce").isna()]
        if len(bad):
            out.append("%s: %d values not valid %s (e.g. %r)" % (name, len(bad), typ, bad.iloc[0]))
            continue
        if bt == "int":
            lo, hi = INT_RANGES.get(typ.strip().lower(), INT_RANGES["bigint"])
            big = nn[nn.str.lstrip("-").str.len() >= 10].map(int)
            bad = big[(big < lo) | (big > hi)]
            if len(bad):
                out.append("%s: %d values outside the %s range (e.g. %r)" % (name, len(bad), typ, str(bad.iloc[0])))
    return out


def validate_dir(path, schema, cfg=None):
    """Validates the CSV files in `path` against `schema` and the cross-table invariants; returns a Report.

    Parameters: `path` directory with <table>.csv files; `schema` OrderedDict table -> [(column, type, key), ...] (normally
    schema.tabular_schema()); `cfg` the generator Config of the run (quirks / mojibake flags, see the module docstring) or None
    for the defaults.
    The data are read fully into memory (about 170 MB of CSV for the default 2000 patients). No file is modified. Malformed data
    are reported as errors; the function does not raise for them.
    """
    quirks = getattr(cfg, "quirks", True)
    mojibake = getattr(cfg, "mojibake", True)
    rep = Report()
    d = Path(path)
    # table name -> DataFrame of strings, filled by section 1 and used by every later check.
    T = {}
    # ---- 1. files, headers, formats
    for table, cols in schema.items():
        f = d / (table + ".csv")
        if not f.exists():
            rep.err("%s: file missing" % table)
            continue
        # dtype=str + keep_default_na=False: no value is turned into NaN or a number, so "" stays "" and "NA" stays "NA".
        df = pd.read_csv(f, dtype=str, keep_default_na=False, encoding="utf-8")
        names = [c[0] for c in cols]
        # The header must list exactly the schema's columns in the schema's order (writer.py writes them that way).
        if list(df.columns) != names:
            rep.err("%s: header differs from schema" % table)
            continue
        # Every non-NULL value of a numeric/temporal column must be storable as its type by the Parquet export.
        for msg in _format_errors(df, cols):
            rep.err("%s.%s" % (table, msg))
        T[table] = df
    if rep.errors:
        return rep

    def ts(table, col):
        """Column as datetimes; NULL and unparseable values become NaT, and comparisons with NaT are False (never flagged).

        format="ISO8601" parses both shapes the writer produces (YYYY-MM-DD and YYYY-MM-DD HH:MM:SS) in one vectorised pass;
        without it pandas guesses the format from the first value and, when the guess fails (a small table whose first value is
        a date while the others are timestamps), warns and falls back to slow element-wise parsing. The strict format check of
        each value already ran in section 1 (_format_errors), so nothing reaching here is malformed."""
        return pd.to_datetime(T[table][col].replace("", pd.NA), errors="coerce", format="ISO8601")

    def num(table, col):
        """Column as numbers with NULL/unparseable -> NaN. Defined for symmetry with ts(); not called by the checks below."""
        return pd.to_numeric(T[table][col].replace("", pd.NA), errors="coerce")

    def by_key(table, key):
        """`table` indexed by `key`, keeping the first row of a duplicated key (section 2 reports the duplicate), so that the
        .map() lookups below never fail on a non-unique index."""
        df = T[table]
        return df[~df[key].duplicated()].set_index(key)

    # ---- 2. primary keys
    # Single-column keys that other tables join on: an episode, a care level, a patient (one demographics row) and at most one
    # death per patient. A duplicate would multiply rows in every join on these keys. Other identifiers (surgery_ref,
    # antibiogram_ref, sample_ref...) are not checked for uniqueness; treatment_ref is checked below with its product number.
    for table, col in (("episodes", "episode_ref"), ("care_levels", "care_level_ref"), ("demographics", "patient_ref"),
                       ("exitus", "patient_ref")):
        dup = T[table][col].duplicated().sum()
        if dup:
            rep.err("%s.%s: %d duplicate primary keys" % (table, col, dup))
    # dic_lab_loinc is the laboratory vocabulary; in a full export some SAP parameters map to two LOINC codes,
    # so its key is (lab_sap_ref, loinc_code) and not lab_sap_ref alone
    dl = T["dic_lab_loinc"]
    dup = dl.duplicated(subset=["lab_sap_ref", "loinc_code"]).sum()
    if dup:
        rep.err("dic_lab_loinc: %d duplicate (lab_sap_ref, loinc_code) pairs" % dup)
    # Counted as information only: the 2-LOINC mapping comes from the dictionary, it is not a generator error.
    shared = int(dl.lab_sap_ref.duplicated(keep=False).sum())
    if shared:
        rep.note("dic_lab_loinc: %d rows share lab_sap_ref with another row (the production dictionary maps some "
                 "parameters to two LOINC codes)" % shared)
    # A treatment prescription has one prescriptions row per product (context: "as many rows as prescribed medical products";
    # enum 0 = the bag, 1 = the ampoule of a perfusion), so its key is (treatment_ref, enum), and all its rows belong to one
    # episode. A repeated pair would duplicate the joins prescriptions <-> administrations / perfusions.
    pr = T["prescriptions"]
    dup = pr.duplicated(subset=["treatment_ref", "enum"]).sum()
    if dup:
        rep.err("prescriptions: %d duplicate (treatment_ref, enum) pairs" % dup)
    spread = (pr.groupby("treatment_ref")[["patient_ref", "episode_ref"]].nunique() > 1).any(axis=1).sum()
    if spread:
        rep.err("prescriptions: %d treatment_ref used by more than one episode" % spread)

    # ---- 3/4. foreign keys
    # Comparisons are on the CSV strings, so "12" and "012" would be different keys (writer.py always writes str(int)).
    pats, eps = set(T["demographics"].patient_ref), set(T["episodes"].episode_ref)
    for table, df in T.items():
        # Every row of every table that has patient_ref must point at an existing patient; a NULL ("") also counts as unknown.
        if "patient_ref" in df and table != "demographics":
            miss = ~df.patient_ref.isin(pats)
            if miss.any():
                rep.err("%s: %d rows with unknown patient_ref" % (table, miss.sum()))
        if "episode_ref" in df:
            s = df.episode_ref
            nn = s[s != ""]
            # rc (vital signs) has no episode or care-level link in production (documented ETL gap): any value there would let
            # users join rc by episode_ref / care_level_ref, which does not work in the real DataNex.
            if table == "rc":
                if len(nn):
                    rep.err("rc: episode_ref must be NULL (documented ETL gap) but %d rows have it" % len(nn))
                ncl = (df.care_level_ref != "").sum()
                if ncl:
                    rep.err("rc: care_level_ref must be NULL (documented ETL gap) but %d rows have it" % ncl)
                continue
            # A non-NULL episode_ref must name an existing episode.
            miss = ~nn.isin(eps)
            if miss.any():
                rep.err("%s: %d rows with unknown episode_ref" % (table, miss.sum()))
            # NULL episode_ref is allowed but reported, except in health_issues where problems are patient-level by design.
            if table != "health_issues" and len(nn) != len(s):
                rep.warn("%s: %d rows with NULL episode_ref" % (table, len(s) - len(nn)))
    # episode_ref -> patient_ref of that episode (first row of a duplicated episode_ref, see by_key).
    ep_pat = by_key("episodes", "episode_ref").patient_ref
    for table, df in T.items():
        if table in ("rc", "episodes") or "episode_ref" not in df or "patient_ref" not in df:
            continue
        # Rows that name an episode must name an episode of the same patient: otherwise a join on episode_ref and a join on
        # patient_ref would disagree.
        sub = df[df.episode_ref != ""]
        mism = (sub.episode_ref.map(ep_pat) != sub.patient_ref).sum()
        if mism:
            rep.err("%s: %d rows whose episode_ref belongs to another patient" % (table, mism))

    # ---- 5. temporal order
    # For each (table, start column, end column): the end must not precede the start. NULLs and unparseable values (NaT) are
    # skipped, e.g. open episodes, or surgeries whose start_date is NULL on purpose (quirk).
    for table, a, b in (("episodes", "start_date", "end_date"), ("care_levels", "start_date", "end_date"),
                        ("movements", "start_date", "end_date"), ("surgery", "start_date", "end_date"),
                        ("prescriptions", "start_drug_date", "end_drug_date"), ("perfusions", "start_date", "end_date"),
                        ("labs", "extrac_date", "result_date"), ("micro", "extrac_date", "res_date"),
                        ("antibiograms", "extrac_date", "result_date"), ("lab_microbiologia", "extrac_date", "res_date"),
                        ("special_records", "start_date", "end_date"), ("provisions", "start_date", "end_date")):
        bad = (ts(table, b) < ts(table, a)).sum()
        if bad:
            rep.err("%s: %d rows with %s < %s" % (table, bad, b, a))
    # ---- 6. levels/movements only for EM/HAH/HOSP*
    # episode_ref -> episode_type_ref (AM, EM, HOSP, HOSP_IQ, HOSP_RN, HAH).
    ep_type = by_key("episodes", "episode_ref").episode_type_ref
    # Care levels and movements exist only for emergency and inpatient episodes, as in DataNex; a row on an outpatient (AM)
    # episode or on an unknown/NULL episode (map -> NaN) is an error.
    for table in ("care_levels", "movements"):
        bad = (~T[table].episode_ref.map(ep_type).isin(LEVEL_TYPES)).sum()
        if bad:
            rep.err("%s: %d rows on episodes without care levels (only EM/HAH/HOSP*)" % (table, bad))
    cl = by_key("care_levels", "care_level_ref")
    mv = T["movements"]
    # Every movement (bed/unit stay) hangs from an existing care level ...
    if (~mv.care_level_ref.isin(cl.index)).any():
        rep.err("movements: care_level_ref missing from care_levels")
    else:
        # ... of the same episode ...
        same = (mv.care_level_ref.map(cl.episode_ref) == mv.episode_ref).all()
        if not same:
            rep.err("movements: care_level_ref belongs to a different episode")
        # ... and lies inside that level's [start_date, end_date] (an open level, end NULL, has no upper bound).
        s0, s1 = ts("movements", "start_date"), ts("movements", "end_date")
        c0, c1 = mv.care_level_ref.map(cl.start_date).pipe(pd.to_datetime), mv.care_level_ref.map(cl.end_date).pipe(pd.to_datetime)
        out = ((s0 < c0) | (s1 > c1)).sum()
        if out:
            rep.err("movements: %d outside their care level interval" % out)
    # Movements also lie inside their episode (section 1 guarantees that every episode date parses; NULL end -> NaT).
    eps_by_ref = by_key("episodes", "episode_ref")
    e0, e1 = pd.to_datetime(eps_by_ref.start_date), pd.to_datetime(eps_by_ref.end_date)
    out = ((ts("movements", "start_date") < mv.episode_ref.map(e0)) | (ts("movements", "end_date") > mv.episode_ref.map(e1))).sum()
    if out:
        rep.err("movements: %d outside their episode" % out)
    # ---- 7. diagnoses
    dg = T["diagnostics"]
    ptype = dg.episode_ref.map(ep_type)
    # Number of principal (class P) diagnoses per episode.
    nP = dg[dg["class"] == "P"].groupby("episode_ref").size()
    hosp_eps = ep_type[ep_type.isin(HOSP_TYPES)].index
    # Every hospitalisation is coded with exactly one principal diagnosis (DRG coding rule): none is an error ...
    missingP = len(set(hosp_eps) - set(nP.index))
    if missingP:
        rep.err("diagnostics: %d hospitalisation episodes without a P diagnosis" % missingP)
    # ... and so is more than one, on any episode type.
    if (nP > 1).any():
        rep.err("diagnostics: %d episodes with more than one P diagnosis" % (nP > 1).sum())
    # Class E (emergency) diagnoses only on EM episodes and class A (outpatient) only on AM episodes.
    for cls, allowed in (("E", {"EM"}), ("A", {"AM"})):
        bad = (~ptype[dg["class"] == cls].isin(allowed)).sum()
        if bad:
            rep.err("diagnostics: %d class %s diagnoses on episodes of the wrong type" % (bad, cls))
    # ---- 9. links
    # Each administration / perfusion belongs to an existing prescription (treatment_ref), so drug joins never lose rows.
    treat = set(T["prescriptions"].treatment_ref)
    for table in ("administrations", "perfusions"):
        if (~T[table].treatment_ref.isin(treat)).any():
            rep.err("%s: treatment_ref missing from prescriptions" % table)
    # Surgical team members and surgical time stamps belong to an existing surgery.
    sref = set(T["surgery"].surgery_ref)
    for table in ("surgery_team", "surgery_timestamps"):
        if (~T[table].surgery_ref.isin(sref)).any():
            rep.err("%s: surgery_ref missing from surgery" % table)
    # A microbiology result that names an antibiogram must have it (NULL = no antibiogram, allowed).
    ab = set(T["antibiograms"].antibiogram_ref)
    mab = T["micro"].antibiogram_ref
    if (~mab[mab != ""].isin(ab)).any():
        rep.err("micro: antibiogram_ref without antibiogram")
    # Each pathology diagnosis refers to an existing pathology sample.
    if (~T["pathology_diagnostic"].sample_ref.isin(set(T["pathology_sample"].sample_ref))).any():
        rep.err("pathology_diagnostic: sample_ref missing from pathology_sample")
    # One row per surgery with one column per event label (first time stamp of each). Theatre entry < suture < theatre exit
    # must hold for every surgery; a surgery without one of the three events gives NaT (a label no surgery has becomes a column
    # of NaT through reindex), which also counts as a violation. A run without surgeries has nothing to check.
    if len(T["surgery_timestamps"]):
        ts_ = T["surgery_timestamps"].assign(t=ts("surgery_timestamps", "event_timestamp")).pivot_table(
            index="surgery_ref", columns="event_label", values="t", aggfunc="first").reindex(columns=["ENTRADAQ", "SUTURA", "SORTIDAQ"])
        if not ((ts_["ENTRADAQ"] < ts_["SUTURA"]) & (ts_["SUTURA"] < ts_["SORTIDAQ"])).all():
            rep.err("surgery_timestamps: ENTRADAQ < SUTURA < SORTIDAQ violated")
    # ---- clinical coherence
    dem = by_key("demographics", "patient_ref")
    sex = dg.patient_ref.map(dem.sex)
    # ICD-10 chapter O (pregnancy, childbirth) only for women: sex "2" (the simulator also emits 1 = male and, rarely, 3 and -1).
    if ((dg.code.str.startswith("O")) & (sex != "2")).any():
        rep.err("diagnostics: obstetric codes on non-female patients")
    # patient_ref -> birth date (every birth_date parses: section 1 checked the calendar).
    birth = pd.to_datetime(dem.birth_date)
    # No episode, lab extraction, vital sign or drug administration before the patient was born.
    for table, col in (("episodes", "start_date"), ("labs", "extrac_date"), ("rc", "result_date"), ("administrations", "administration_date")):
        if (ts(table, col) < T[table].patient_ref.map(birth).pipe(pd.to_datetime)).any():
            rep.err("%s: events before birth" % table)
    # no activity after death
    # patient_ref -> exitus_date; living patients map to NaT and are never flagged.
    dd = pd.to_datetime(by_key("exitus", "patient_ref").exitus_date)
    # Events more than one day after the death date (exitus_date is a date, events are timestamps; the margin covers events on the
    # day of death itself).
    for table, col in (("episodes", "start_date"), ("labs", "extrac_date"), ("rc", "result_date"), ("administrations", "administration_date"),
                       ("prescriptions", "start_drug_date"), ("provisions", "start_date"), ("encounters", "date")):
        t = ts(table, col)
        death = T[table].patient_ref.map(dd)
        late = (t > death + pd.Timedelta(days=1)).sum()
        if late:
            rep.err("%s: %d events after death" % (table, late))
    # exitus consistent with admission discharge
    # A discharge with reason "Exitus" implies an exitus row for the patient (the other direction, a death without an in-hospital
    # discharge, is normal: deaths at home).
    ad = T["adm_disch"]
    died_ep = ad[(ad.mot_type == "END") & (ad.mot_descr == "Exitus")]
    if len(died_ep):
        pe = died_ep.patient_ref
        if not pe.isin(set(T["exitus"].patient_ref)).all():
            rep.err("adm_disch: in-hospital deaths without exitus row")
    # ---- plausibility
    # lab_sap_ref -> (lo_clip, hi_clip) from catalogs.LABS (tuple layout: ref, descr, units, loinc, mean, sd, lo, hi, decimals,
    # group). The generator clips simulated values to the same bounds, so this guards against values that bypass the clipping.
    lab_rng = {v[0]: (v[6], v[7]) for v in C.LABS.values()}
    lb = T["labs"]
    ln = lb[lb.result_num != ""]
    v = pd.to_numeric(ln.result_num)
    # Parameters not modelled in catalogs.LABS get the effectively unlimited range (-1e9, 1e9).
    lo = ln.lab_sap_ref.map(lambda r: lab_rng.get(r, (-1e9, 1e9))[0])
    hi = ln.lab_sap_ref.map(lambda r: lab_rng.get(r, (-1e9, 1e9))[1])
    if ((v < lo) | (v > hi)).any():
        rep.err("labs: %d values outside plausible range" % ((v < lo) | (v > hi)).sum())
    # Vital signs outside catalogs.VITALS's lo/hi (spec[5], spec[6]) are the documented monitor artefacts (TAS=1, SpO2=4...):
    # counted as information, or an error when the run had quirks off (the simulator then clips every value to lo/hi).
    rc = T["rc"]
    rv = pd.to_numeric(rc.result_num, errors="coerce")
    for key, spec in C.VITALS.items():
        sel = rc.rc_sap_ref == spec[0]
        bad = ((rv[sel] < spec[5]) | (rv[sel] > spec[6])).sum()
        if bad and quirks:
            rep.note("rc.%s: %d monitor artefacts outside %s-%s (documented quirk)" % (key, bad, spec[5], spec[6]))
        elif bad:
            rep.err("rc.%s: %d monitor artefacts outside %s-%s although the run had quirks off" % (key, bad, spec[5], spec[6]))
    # Double encoding (UTF-8 read as cp1252, e.g. 'ò' -> 'Ã²') appears only in the MOJIBAKE_COLUMNS and only with mojibake on.
    if not mojibake:
        for table, cols_ in MOJIBAKE_COLUMNS.items():
            for col in cols_:
                if col in T[table]:
                    n = T[table][col].str.contains("[\u00c2\u00c3]", regex=True).sum()
                    if n:
                        rep.err("%s.%s: %d double-encoded values although the run had mojibake off" % (table, col, n))
    # Body weight (dynamic_forms question PES): adults (age >= 18 at the form date, by 365.25-day years) must weigh 30-300 kg;
    # 0 is the documented quirk (info, or an error with quirks off). A NULL weight is skipped. Children are not range-checked.
    pes_rows = T["dynamic_forms"].query("question_ref == 'PES'")
    pes = pd.to_numeric(pes_rows.value_num, errors="coerce")
    pes_age = (pd.to_datetime(pes_rows.form_date) - pes_rows.patient_ref.map(birth)).dt.days / 365.25
    adult_pes = pes[(pes_age >= 18) & (pes > 0)]
    if ((adult_pes < 30) | (adult_pes > 300)).any():
        rep.err("dynamic_forms.PES: %d adult weights outside 30-300 kg" % ((adult_pes < 30) | (adult_pes > 300)).sum())
    if (pes == 0).any() and quirks:
        rep.note("dynamic_forms.PES: %d zero weights (documented quirk)" % (pes == 0).sum())
    elif (pes == 0).any():
        rep.err("dynamic_forms.PES: %d zero weights although the run had quirks off" % (pes == 0).sum())
    # Nobody older than 110 at the start of an episode (a guard on the simulated age structure and background mortality).
    age = (pd.to_datetime(T["episodes"].start_date) - T["episodes"].patient_ref.map(birth)).dt.days / 365.25
    if age.max() > 110:
        rep.err("episodes: age above 110")
    # ---- profile (info)
    # Descriptive figures printed after every generation, to spot drifts in the simulation (no thresholds).
    ept = T["episodes"].episode_type_ref.value_counts().to_dict()
    rep.note("episodes by type: %s" % ept)
    hosp = T["episodes"][T["episodes"].episode_type_ref.isin({"HOSP", "HOSP_IQ"})]
    # Length of stay in days (fractional); open episodes (end NULL) are NaN and ignored by median/quantile.
    los = (pd.to_datetime(hosp.end_date) - pd.to_datetime(hosp.start_date)).dt.total_seconds() / 86400
    rep.note("HOSP/HOSP_IQ length of stay (days): median %.1f, p90 %.1f" % (los.median(), los.quantile(0.9)))
    # Share of HOSP/HOSP_IQ discharges whose reason is "Exitus".
    n_h = ad[(ad.mot_type == "END")]
    n_h = n_h[n_h.episode_ref.map(ep_type).isin({"HOSP", "HOSP_IQ"})]
    rep.note("in-hospital mortality HOSP/HOSP_IQ: %.1f%%" % (100 * (n_h.mot_descr == "Exitus").mean()))
    # Share of HOSP/HOSP_IQ episodes with at least one ICU care level.
    icu_eps = set(T["care_levels"].query("care_level_type_ref == 'ICU'").episode_ref)
    rep.note("ICU admission share of HOSP/HOSP_IQ: %.1f%%" % (100 * hosp.episode_ref.isin(icu_eps).mean()))
    # Eight most frequent principal diagnoses (all episode types).
    top = dg[dg["class"] == "P"].groupby(["code", "diag_descr"]).size().sort_values(ascending=False).head(8)
    rep.note("top primary diagnoses: " + "; ".join("%s (%d)" % (k[0], n) for k, n in top.items()))
    rep.note("patients: %d, deceased: %d" % (len(T["demographics"]), len(T["exitus"])))
    return rep
