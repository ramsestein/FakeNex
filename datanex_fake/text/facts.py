"""Builds the per-episode fact sheet from the synthetic tables. Only synthetic data enters a prompt."""
import pandas as pd

from .. import catalogs as C

SPEC_DESCR = {v[0]: v[1].title() for v in C.SPECIALTIES.values()}
KEY_LABS = ["Creatinina", "Hemoglobina", "Leucocitos recuento", "Proteína C reactiva", "Plaquetas recuento", "Sodio", "Potasio",
            "Glucosa", "Lactato", "Troponina T ultrasensible", "NT-proBNP", "Procalcitonina", "pH arterial"]
SEX = {"1": "varón", "2": "mujer", "3": "otro", "-1": "no consta"}
TABLES = ["episodes", "demographics", "diagnostics", "procedures", "surgery", "labs", "prescriptions", "micro", "health_issues",
          "care_levels", "adm_disch", "provisions", "exitus", "surgery_timestamps"]
VITALS = {"TEMP", "PULSIOX", "TAS", "FC", "FR"}


class Facts:
    def __init__(self, data_dir):
        rd = lambda t: pd.read_csv("%s/%s.csv" % (data_dir, t), dtype=str, keep_default_na=False)
        self.T = {t: rd(t) for t in TABLES}
        T = self.T
        self.demo = T["demographics"].set_index("patient_ref")
        self.ep = T["episodes"].set_index("episode_ref")
        self.by_ep = {t: g for t in ("diagnostics", "procedures", "surgery", "prescriptions", "micro", "care_levels", "adm_disch",
                                      "provisions") for g in [T[t].groupby("episode_ref")]}
        labs = T["labs"][T["labs"].result_num != ""].copy()
        labs["v"] = pd.to_numeric(labs.result_num)
        self.labs = labs[labs.lab_descr.isin(KEY_LABS)].groupby("episode_ref")
        self.hi = T["health_issues"][T["health_issues"].end_date == ""].groupby("patient_ref")
        self.exitus = set(T["exitus"].patient_ref)
        rc = pd.read_csv("%s/rc.csv" % data_dir, dtype=str, keep_default_na=False,
                         usecols=["patient_ref", "result_date", "rc_sap_ref", "result_num"])
        rc = rc[rc.rc_sap_ref.isin(VITALS) & (rc.result_num != "")].copy()
        rc["v"] = pd.to_numeric(rc.result_num)
        rc["t"] = pd.to_datetime(rc.result_date)
        # monitor artefacts (documented): drop implausible values before summarising
        ok = ~((rc.rc_sap_ref == "TAS") & (rc.v < 40)) & ~((rc.rc_sap_ref == "PULSIOX") & (rc.v < 50))
        self.rc = rc[ok].groupby("patient_ref")

    def vit(self, pid, a, b):
        """Vital-sign summary for patient between a and b (None if no records)."""
        if pid not in self.rc.groups:
            return None
        g = self.rc.get_group(pid)
        g = g[(g.t >= a) & (g.t <= b)]
        if g.empty:
            return None
        pick = lambda code, fn: round(float(fn(g[g.rc_sap_ref == code].v)), 1) if (g.rc_sap_ref == code).any() else None
        out = {"temperatura_max_C": pick("TEMP", pd.Series.max), "saturacion_O2_min_pct": pick("PULSIOX", pd.Series.min),
               "TAS_min_mmHg": pick("TAS", pd.Series.min), "FC_max_lpm": pick("FC", pd.Series.max),
               "FR_max_rpm": pick("FR", pd.Series.max)}
        return {k: v for k, v in out.items() if v is not None}

    def _get(self, table, ep):
        g = self.by_ep[table]
        return g.get_group(ep) if ep in g.groups else self.T[table].iloc[0:0]

    def candidates(self, kind):
        ep = self.T["episodes"]
        if kind in ("IA_ALTA", "IQ"):
            ids = ep[ep.episode_type_ref.isin(["HOSP", "HOSP_IQ", "HAH"])].episode_ref
            if kind == "IQ":
                ids = ids[ids.isin(set(self.T["surgery"].episode_ref))]
            return list(ids)
        if kind == "IR_IMAGE":
            return list(self.T["provisions"].query("category == '6'").drop_duplicates("episode_ref").episode_ref)
        raise ValueError(kind)

    def build(self, kind, ep, day=None):
        e = self.ep.loc[ep]
        pid = e.patient_ref
        d = self.demo.loc[pid]
        t0, t1 = pd.Timestamp(e.start_date), pd.Timestamp(e.end_date)
        age = int((t0 - pd.Timestamp(d.birth_date)).days // 365.25)
        f = {"paciente": {"edad_anios": age, "sexo": SEX.get(d.sex, "no consta"),
                          "antecedentes": sorted(set(self.hi.get_group(pid).snomed_descr))[:10] if pid in self.hi.groups else []},
             "episodio": {"tipo": e.episode_type_ref, "ingreso": str(t0.date()), "alta": str(t1.date()),
                          "estancia_dias": round((t1 - t0).total_seconds() / 86400, 1)}}
        ad = self._get("adm_disch", ep)
        end = ad[ad.mot_type == "END"]
        f["episodio"]["motivo_fin"] = end.mot_descr.iloc[0] if len(end) else None
        f["episodio"]["exitus"] = bool(len(end) and end.mot_descr.iloc[0] == "Exitus")
        cl = self._get("care_levels", ep)
        icu = cl[cl.care_level_type_ref == "ICU"]
        f["episodio"]["uci_dias"] = round(sum((pd.Timestamp(r.end_date) - pd.Timestamp(r.start_date)).total_seconds() for r in icu.itertuples()) / 86400, 1)
        dg = self._get("diagnostics", ep)
        p = dg[dg["class"] == "P"]
        f["diagnostico_principal"] = {"codigo": p.code.iloc[0], "descripcion": p.diag_descr.iloc[0]} if len(p) else None
        f["diagnosticos_secundarios"] = [{"codigo": r.code, "descripcion": r.diag_descr, "presente_al_ingreso": r.poa == "Y"}
                                         for r in dg[dg["class"].isin(["S", "H"])].itertuples()][:8]
        pr = self._get("procedures", ep)
        f["procedimientos"] = sorted(set(pr.descr))[:6]
        sg = self._get("surgery", ep)
        f["cirugia"] = []
        for r in sg.itertuples():
            ts = self.T["surgery_timestamps"]
            ts = ts[ts.surgery_ref == r.surgery_ref].set_index("event_label").event_timestamp
            dur = None
            if "ENTRADAQ" in ts.index and "SORTIDAQ" in ts.index:
                dur = int((pd.Timestamp(ts["SORTIDAQ"]) - pd.Timestamp(ts["ENTRADAQ"])).total_seconds() // 60)
            f["cirugia"].append({"intervencion": r.surgery_code_descr, "fecha": str(pd.Timestamp(r.start_date).date()) if r.start_date else None,
                                 "minutos_en_quirofano": dur})
        f["analitica"] = []
        if ep in self.labs.groups:
            g = self.labs.get_group(ep).sort_values("extrac_date")
            if kind == "NOTA_CLIN":  # a course note cannot know later results
                g = g[pd.to_datetime(g.extrac_date) <= t0 + pd.Timedelta(days=day or 1)]
            for name, s in g.groupby("lab_descr"):
                f["analitica"].append({"parametro": name, "unidad": s.units.iloc[0], "primera": round(s.v.iloc[0], 2),
                                       "minima": round(s.v.min(), 2), "maxima": round(s.v.max(), 2), "ultima": round(s.v.iloc[-1], 2)})
        f["tratamiento"] = sorted(set(self._get("prescriptions", ep).drug_descr))[:10]
        mi = self._get("micro", ep)
        f["microbiologia"] = [{"muestra": r.mue_descr, "microorganismo": r.micro_descr} for r in mi[mi.positive == "X"].itertuples()][:4]
        if kind == "IR_IMAGE":
            pv = self._get("provisions", ep).query("category == '6'").iloc[0]
            f = {"paciente": f["paciente"], "prueba": pv.prov_descr.strip(), "fecha": str(pd.Timestamp(pv.start_date).date()),
                 "diagnostico_clinico": f["diagnostico_principal"], "episodio": {"tipo": e.episode_type_ref}}
            created = f["fecha"]
        elif kind == "IA_VAL_INI":
            em = f["diagnostico_principal"]
            f = {"paciente": f["paciente"], "episodio": {"tipo": e.episode_type_ref, "ingreso": f["episodio"]["ingreso"]},
                 "diagnostico_orientacion": em, "constantes_ingreso": self.vit(pid, t0, t0 + pd.Timedelta(hours=6)),
                 "analitica_ingreso": [{k: v for k, v in a.items() if k in ("parametro", "unidad", "primera")} for a in f["analitica"]]}
            created = f["episodio"]["ingreso"]
        elif kind == "NOTA_CLIN":
            day = day or 1
            now = t0 + pd.Timedelta(days=day)
            f = {"paciente": f["paciente"], "episodio": {"tipo": e.episode_type_ref, "ingreso": f["episodio"]["ingreso"],
                                                         "dia_actual_del_ingreso": day + 1},
                 "diagnostico_principal": f["diagnostico_principal"], "diagnosticos_secundarios": f["diagnosticos_secundarios"][:4],
                 "constantes_ultimas_24h": self.vit(pid, now - pd.Timedelta(hours=24), now),
                 "analitica": f["analitica"], "tratamiento": f["tratamiento"], "uci_dias": f["episodio"]["uci_dias"]}
            created = str(now.date())
        elif kind == "IA_INTR":
            pv = self._get("provisions", ep)
            spec = pv.ou_med_ref_order.iloc[0] if len(pv) else None
            a_dx = dg.iloc[0] if len(dg) else None
            f = {"paciente": f["paciente"], "fecha": str(t0.date()), "servicio": SPEC_DESCR.get(spec, spec),
                 "diagnostico_clinico": {"codigo": a_dx.code, "descripcion": a_dx.diag_descr} if a_dx is not None else None,
                 "episodio": {"tipo": e.episode_type_ref}, "analitica": [{k: v for k, v in a.items() if k in ("parametro", "unidad", "primera")} for a in f["analitica"]]}
            created = f["fecha"]
        else:
            if kind == "IA_ALTA":
                f["constantes_estancia"] = self.vit(pid, t0, t1)
                f["constantes_ultimas_24h"] = self.vit(pid, t1 - pd.Timedelta(hours=24), t1)
            created = str(t1.date())
        refs = {"episodes": [ep], "patient_ref": pid, "tables": {k: len(self._get(k, ep)) for k in
                                                               ("diagnostics", "procedures", "surgery", "prescriptions", "micro", "care_levels", "adm_disch")},
                "labs_rows": int(len(self.labs.get_group(ep))) if ep in self.labs.groups else 0}
        meta = {"patient_ref": pid, "birth_date": d.birth_date, "sex": d.sex, "nation": d.natio_ref, "creation_date": created}
        return f, refs, meta

    # ------------------------------------------------------------- per-patient planning
    def pools(self):
        ep, T = self.T["episodes"], self.T
        hosp = ep[ep.episode_type_ref.isin(["HOSP", "HOSP_IQ", "HAH"])]
        los = (pd.to_datetime(hosp.end_date) - pd.to_datetime(hosp.start_date)).dt.total_seconds() / 86400
        pool = {}
        for r in hosp.assign(los=los).itertuples():
            p = pool.setdefault(r.patient_ref, {})
            p.setdefault("IA_VAL_INI", []).append(r.episode_ref)
            p.setdefault("IA_ALTA", []).append(r.episode_ref)
            if r.los >= 2:
                p.setdefault("NOTA_CLIN", []).append((r.episode_ref, int(r.los)))
        for r in T["surgery"].drop_duplicates("episode_ref").itertuples():
            pool.setdefault(r.patient_ref, {}).setdefault("IQ", []).append(r.episode_ref)
        for r in T["provisions"].query("category == '6'").drop_duplicates("episode_ref").itertuples():
            pool.setdefault(r.patient_ref, {}).setdefault("IR_IMAGE", []).append(r.episode_ref)
        for r in ep[ep.episode_type_ref == "AM"].itertuples():
            pool.setdefault(r.patient_ref, {}).setdefault("IA_INTR", []).append(r.episode_ref)
        return pool

    def plan_patient(self, pool, n, rng, max_course=1):
        """Up to n documents for one patient, spreading across types; NOTA_CLIN limited to max_course."""
        avail = {k: list(v) for k, v in pool.items()}
        for v in avail.values():
            rng.shuffle(v)
        avail["NOTA_CLIN"] = avail.get("NOTA_CLIN", [])[:max_course]
        jobs, used = [], set()
        kinds = list(avail)
        while len(jobs) < n and any(avail[k] for k in kinds):
            rng.shuffle(kinds)
            for k in kinds:
                if len(jobs) >= n:
                    break
                while avail[k]:
                    item = avail[k].pop()
                    ep, day = (item if k == "NOTA_CLIN" else (item, None))
                    if k == "NOTA_CLIN":
                        day = rng.randint(1, max(1, day))
                    jobs.append((k, ep, day))
                    break
        return jobs
