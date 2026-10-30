"""Validator: schema conformance, keys, referential integrity, temporal and clinical coherence."""
import re
from pathlib import Path

import pandas as pd

from . import catalogs as C
from .schema import base_type

RX = {"int": re.compile(r"^-?\d+$"), "float": re.compile(r"^-?\d+(\.\d+)?([eE][-+]?\d+)?$"),
      "timestamp": re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"), "date": re.compile(r"^\d{4}-\d{2}-\d{2}$")}
HOSP_TYPES = {"HOSP", "HOSP_IQ", "HOSP_RN", "HAH"}
LEVEL_TYPES = HOSP_TYPES | {"EM"}


class Report:
    def __init__(self):
        self.errors, self.warnings, self.info = [], [], []

    def err(self, msg):
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)

    def note(self, msg):
        self.info.append(msg)

    def render(self):
        out = ["", "=" * 70, "VALIDATION: %d errors, %d warnings" % (len(self.errors), len(self.warnings)), "=" * 70]
        for title, items in (("ERRORS", self.errors), ("WARNINGS", self.warnings), ("INFO", self.info)):
            if items:
                out.append(title)
                out += ["  - " + i for i in items]
        return "\n".join(out)


def validate_dir(path, schema, cfg=None):
    rep = Report()
    d = Path(path)
    T = {}
    # ---- 1. files, headers, formats
    for table, cols in schema.items():
        f = d / (table + ".csv")
        if not f.exists():
            rep.err("%s: file missing" % table)
            continue
        df = pd.read_csv(f, dtype=str, keep_default_na=False, encoding="utf-8")
        names = [c[0] for c in cols]
        if list(df.columns) != names:
            rep.err("%s: header differs from schema" % table)
            continue
        for name, typ, _k in cols:
            bt = base_type(typ)
            if bt in RX:
                s = df[name]
                bad = s[(s != "") & ~s.str.match(RX[bt])]
                if len(bad):
                    rep.err("%s.%s: %d values not valid %s (e.g. %r)" % (table, name, len(bad), typ, bad.iloc[0]))
        T[table] = df
    if rep.errors:
        return rep

    def ts(table, col):
        return pd.to_datetime(T[table][col].replace("", pd.NA), errors="coerce")

    def num(table, col):
        return pd.to_numeric(T[table][col].replace("", pd.NA), errors="coerce")

    # ---- 2. primary keys
    for table, col in (("episodes", "episode_ref"), ("care_levels", "care_level_ref"), ("demographics", "patient_ref"),
                       ("exitus", "patient_ref")):
        dup = T[table][col].duplicated().sum()
        if dup:
            rep.err("%s.%s: %d duplicate primary keys" % (table, col, dup))
    # dic_lab_loinc is the real DataNex dictionary; some SAP parameters map to two LOINC codes,
    # so its key is (lab_sap_ref, loinc_code) and not lab_sap_ref alone
    dl = T["dic_lab_loinc"]
    dup = dl.duplicated(subset=["lab_sap_ref", "loinc_code"]).sum()
    if dup:
        rep.err("dic_lab_loinc: %d duplicate (lab_sap_ref, loinc_code) pairs" % dup)
    shared = int(dl.lab_sap_ref.duplicated(keep=False).sum())
    if shared:
        rep.note("dic_lab_loinc: %d rows share lab_sap_ref with another row (the production dictionary maps some "
                 "parameters to two LOINC codes)" % shared)

    # ---- 3/4. foreign keys
    pats, eps = set(T["demographics"].patient_ref), set(T["episodes"].episode_ref)
    for table, df in T.items():
        if "patient_ref" in df and table != "demographics":
            miss = ~df.patient_ref.isin(pats)
            if miss.any():
                rep.err("%s: %d rows with unknown patient_ref" % (table, miss.sum()))
        if "episode_ref" in df:
            s = df.episode_ref
            nn = s[s != ""]
            if table == "rc":
                if len(nn):
                    rep.err("rc: episode_ref must be NULL (documented ETL gap) but %d rows have it" % len(nn))
                continue
            miss = ~nn.isin(eps)
            if miss.any():
                rep.err("%s: %d rows with unknown episode_ref" % (table, miss.sum()))
            if table != "health_issues" and len(nn) != len(s):
                rep.warn("%s: %d rows with NULL episode_ref" % (table, len(s) - len(nn)))
    ep_pat = T["episodes"].set_index("episode_ref").patient_ref
    for table, df in T.items():
        if table in ("rc", "episodes") or "episode_ref" not in df or "patient_ref" not in df:
            continue
        sub = df[df.episode_ref != ""]
        mism = (sub.episode_ref.map(ep_pat) != sub.patient_ref).sum()
        if mism:
            rep.err("%s: %d rows whose episode_ref belongs to another patient" % (table, mism))

    # ---- 5. temporal order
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
    ep_type = T["episodes"].set_index("episode_ref").episode_type_ref
    for table in ("care_levels", "movements"):
        bad = (~T[table].episode_ref.map(ep_type).isin(LEVEL_TYPES)).sum()
        if bad:
            rep.err("%s: %d rows on episodes without care levels (only EM/HAH/HOSP*)" % (table, bad))
    cl = T["care_levels"].set_index("care_level_ref")
    mv = T["movements"]
    if (~mv.care_level_ref.isin(cl.index)).any():
        rep.err("movements: care_level_ref missing from care_levels")
    else:
        same = (mv.care_level_ref.map(cl.episode_ref) == mv.episode_ref).all()
        if not same:
            rep.err("movements: care_level_ref belongs to a different episode")
        s0, s1 = ts("movements", "start_date"), ts("movements", "end_date")
        c0, c1 = mv.care_level_ref.map(cl.start_date).pipe(pd.to_datetime), mv.care_level_ref.map(cl.end_date).pipe(pd.to_datetime)
        out = ((s0 < c0) | (s1 > c1)).sum()
        if out:
            rep.err("movements: %d outside their care level interval" % out)
    e0, e1 = pd.to_datetime(T["episodes"].set_index("episode_ref").start_date), pd.to_datetime(T["episodes"].set_index("episode_ref").end_date)
    out = ((ts("movements", "start_date") < mv.episode_ref.map(e0)) | (ts("movements", "end_date") > mv.episode_ref.map(e1))).sum()
    if out:
        rep.err("movements: %d outside their episode" % out)
    # ---- 7. diagnoses
    dg = T["diagnostics"]
    ptype = dg.episode_ref.map(ep_type)
    nP = dg[dg["class"] == "P"].groupby("episode_ref").size()
    hosp_eps = ep_type[ep_type.isin(HOSP_TYPES)].index
    missingP = len(set(hosp_eps) - set(nP.index))
    if missingP:
        rep.err("diagnostics: %d hospitalisation episodes without a P diagnosis" % missingP)
    if (nP > 1).any():
        rep.err("diagnostics: %d episodes with more than one P diagnosis" % (nP > 1).sum())
    for cls, allowed in (("E", {"EM"}), ("A", {"AM"})):
        bad = (~ptype[dg["class"] == cls].isin(allowed)).sum()
        if bad:
            rep.err("diagnostics: %d class %s diagnoses on episodes of the wrong type" % (bad, cls))
    # ---- 9. links
    treat = set(T["prescriptions"].treatment_ref)
    for table in ("administrations", "perfusions"):
        if (~T[table].treatment_ref.isin(treat)).any():
            rep.err("%s: treatment_ref missing from prescriptions" % table)
    sref = set(T["surgery"].surgery_ref)
    for table in ("surgery_team", "surgery_timestamps"):
        if (~T[table].surgery_ref.isin(sref)).any():
            rep.err("%s: surgery_ref missing from surgery" % table)
    ab = set(T["antibiograms"].antibiogram_ref)
    mab = T["micro"].antibiogram_ref
    if (~mab[mab != ""].isin(ab)).any():
        rep.err("micro: antibiogram_ref without antibiogram")
    if (~T["pathology_diagnostic"].sample_ref.isin(set(T["pathology_sample"].sample_ref))).any():
        rep.err("pathology_diagnostic: sample_ref missing from pathology_sample")
    ts_ = T["surgery_timestamps"].assign(t=ts("surgery_timestamps", "event_timestamp")).pivot_table(
        index="surgery_ref", columns="event_label", values="t", aggfunc="first")
    if not ((ts_["ENTRADAQ"] < ts_["SUTURA"]) & (ts_["SUTURA"] < ts_["SORTIDAQ"])).all():
        rep.err("surgery_timestamps: ENTRADAQ < SUTURA < SORTIDAQ violated")
    # ---- clinical coherence
    dem = T["demographics"].set_index("patient_ref")
    sex = dg.patient_ref.map(dem.sex)
    if ((dg.code.str.startswith("O")) & (sex != "2")).any():
        rep.err("diagnostics: obstetric codes on non-female patients")
    birth = pd.to_datetime(dem.birth_date)
    for table, col in (("episodes", "start_date"), ("labs", "extrac_date"), ("rc", "result_date"), ("administrations", "administration_date")):
        if (ts(table, col) < T[table].patient_ref.map(birth).pipe(pd.to_datetime)).any():
            rep.err("%s: events before birth" % table)
    # no activity after death
    dd = pd.to_datetime(T["exitus"].set_index("patient_ref").exitus_date)
    for table, col in (("episodes", "start_date"), ("labs", "extrac_date"), ("rc", "result_date"), ("administrations", "administration_date"),
                       ("prescriptions", "start_drug_date"), ("provisions", "start_date"), ("encounters", "date")):
        t = ts(table, col)
        death = T[table].patient_ref.map(dd)
        late = (t > death + pd.Timedelta(days=1)).sum()
        if late:
            rep.err("%s: %d events after death" % (table, late))
    # exitus consistent with admission discharge
    ad = T["adm_disch"]
    died_ep = ad[(ad.mot_type == "END") & (ad.mot_descr == "Exitus")]
    if len(died_ep):
        pe = died_ep.patient_ref
        if not pe.isin(set(T["exitus"].patient_ref)).all():
            rep.err("adm_disch: in-hospital deaths without exitus row")
    # ---- plausibility
    lab_rng = {v[0]: (v[6], v[7]) for v in C.LABS.values()}
    lb = T["labs"]
    ln = lb[lb.result_num != ""]
    v = pd.to_numeric(ln.result_num)
    lo = ln.lab_sap_ref.map(lambda r: lab_rng.get(r, (-1e9, 1e9))[0])
    hi = ln.lab_sap_ref.map(lambda r: lab_rng.get(r, (-1e9, 1e9))[1])
    if ((v < lo) | (v > hi)).any():
        rep.err("labs: %d values outside plausible range" % ((v < lo) | (v > hi)).sum())
    rc = T["rc"]
    rv = pd.to_numeric(rc.result_num, errors="coerce")
    for key, spec in C.VITALS.items():
        sel = rc.rc_sap_ref == spec[0]
        bad = ((rv[sel] < spec[5]) | (rv[sel] > spec[6])).sum()
        if bad:
            rep.note("rc.%s: %d monitor artefacts outside %s-%s (documented quirk)" % (key, bad, spec[5], spec[6]))
    pes_rows = T["dynamic_forms"].query("question_ref == 'PES'")
    pes = pd.to_numeric(pes_rows.value_num)
    pes_age = (pd.to_datetime(pes_rows.form_date) - pes_rows.patient_ref.map(birth)).dt.days / 365.25
    adult_pes = pes[(pes_age >= 18) & (pes > 0)]
    if ((adult_pes < 30) | (adult_pes > 300)).any():
        rep.err("dynamic_forms.PES: %d adult weights outside 30-300 kg" % ((adult_pes < 30) | (adult_pes > 300)).sum())
    if (pes == 0).any():
        rep.note("dynamic_forms.PES: %d zero weights (documented quirk)" % (pes == 0).sum())
    age = (pd.to_datetime(T["episodes"].start_date) - T["episodes"].patient_ref.map(birth)).dt.days / 365.25
    if age.max() > 110:
        rep.err("episodes: age above 110")
    # ---- profile (info)
    ept = T["episodes"].episode_type_ref.value_counts().to_dict()
    rep.note("episodes by type: %s" % ept)
    hosp = T["episodes"][T["episodes"].episode_type_ref.isin({"HOSP", "HOSP_IQ"})]
    los = (pd.to_datetime(hosp.end_date) - pd.to_datetime(hosp.start_date)).dt.total_seconds() / 86400
    rep.note("HOSP/HOSP_IQ length of stay (days): median %.1f, p90 %.1f" % (los.median(), los.quantile(0.9)))
    n_h = ad[(ad.mot_type == "END")]
    n_h = n_h[n_h.episode_ref.map(ep_type).isin({"HOSP", "HOSP_IQ"})]
    rep.note("in-hospital mortality HOSP/HOSP_IQ: %.1f%%" % (100 * (n_h.mot_descr == "Exitus").mean()))
    icu_eps = set(T["care_levels"].query("care_level_type_ref == 'ICU'").episode_ref)
    rep.note("ICU admission share of HOSP/HOSP_IQ: %.1f%%" % (100 * hosp.episode_ref.isin(icu_eps).mean()))
    top = dg[dg["class"] == "P"].groupby(["code", "diag_descr"]).size().sort_values(ascending=False).head(8)
    rep.note("top primary diagnoses: " + "; ".join("%s (%d)" % (k[0], n) for k, n in top.items()))
    rep.note("patients: %d, deceased: %d" % (len(T["demographics"]), len(T["exitus"])))
    return rep
