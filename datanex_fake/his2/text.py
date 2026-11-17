"""``python -m datanex_fake.his2.text``: the documentation of every episode of the his2 dataset, written by an LLM.

Reuses FakeNex phase 2 (prompts, DeepSeek backend, style profile and the privacy/coherence audit) and adds:

* a **facts view** of the dataset in which open admissions end at the demo instant and requested-but-not-performed
  provisions are hidden, so that ``text.facts.Facts`` (written for closed episodes) can be used unchanged;
* full coverage instead of "5 documents per patient": IA_VAL_INI for every admission, IA_ALTA for every closed one,
  one NOTA_CLIN per stay of two days or more (and the latest day of every open admission), IQ for every surgery,
  IR_IMAGE for every episode with a performed imaging study and IA_INTR for every outpatient episode;
* a richer fact sheet for the LES and EPID programme visits (``cohort_facts``): immunology, PFR, active outpatient
  treatment, treatment started at the visit, vaccination, cardiovascular risk and screenings, plus the previous visit
  for comparison;
* ``his2_messages.jsonl``: short patient e-mails to the clinical teams (HIS operational data, not DataNex), used by the
  mockup's consultation tray.

Resumable: accepted reports are appended to ``clinical_reports_gestor.jsonl`` as they arrive and a second run skips
them.  Data sent to the LLM: synthetic facts only (the same boundary and audit as FakeNex phase 2).
"""
import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import random
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from ..cli import REPO_ROOT
from ..text import audit, prompts
from ..text.facts import SEX, Facts
from ..text.llm import DeepSeek, Mock
from ..text.pipeline import normalise_sections
from ..text.style import SeedIndex, load_profile, profile_hash
from . import catalog as K

HOSP = ("HOSP", "HOSP_IQ", "HAH", "HOSP_RN")
SPEC_ES = {"REU": "Reumatología", "NML": "Neumología"}
PROG_ES = {"LES": "Programa de seguimiento de lupus eritematoso sistémico",
           "NMOINT": "Unidad de enfermedades pulmonares intersticiales (agenda NMOINT)",
           "NMOCE": "Unidad de enfermedades pulmonares intersticiales (agenda NMOCE)",
           "NMOSAR": "Unidad de enfermedades pulmonares intersticiales, sarcoidosis (agenda NMOSAR)"}
SCREEN_REFS = {"OFT10": "revisión oftalmológica (cribado antipalúdicos)", "GIN20": "citología cervicovaginal",
               "DMO01": "densitometría ósea", "9618T": "TACAR"}
SECTIONS_OK = set(prompts.SECTIONS)


def sha(s):
    return hashlib.sha256((s or "").encode()).hexdigest()


def read(data, table, **kw):
    return pd.read_csv(Path(data) / ("%s.csv" % table), dtype=str, keep_default_na=False, **kw)


# ----------------------------------------------------------------------------------------------- facts view
def facts_view(data, now):
    """A temporary directory with the CSVs Facts reads, open intervals closed at ``now`` and pending provisions hidden."""
    tmp = Path(tempfile.mkdtemp(prefix="his2_facts_"))
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    for f in Path(data).glob("*.csv"):
        name = f.stem
        if name in ("episodes", "care_levels"):
            df = read(data, name)
            df.loc[df.end_date == "", "end_date"] = stamp
            df.to_csv(tmp / f.name, index=False)
        elif name == "provisions":
            df = read(data, name)
            df[df.start_date != ""].to_csv(tmp / f.name, index=False)
        else:
            os.symlink(f.resolve(), tmp / f.name)
    return tmp


# ----------------------------------------------------------------------------------------------- planning
def plan(data, now):
    """List of (kind, episode_ref, day, cohort) jobs covering every episode (see the module docstring)."""
    ep = read(data, "episodes")
    enc = read(data, "encounters")
    cohort_eps = set(enc[enc.agen_ref.isin([p["agenda"] for p in K.PROGRAMS.values()])].episode_ref)
    surg = set(read(data, "surgery").episode_ref)
    pv = read(data, "provisions")
    img = set(pv[(pv.category == "6") & (pv.start_date != "")].episode_ref)
    jobs = []
    for e in ep.itertuples():
        s = pd.Timestamp(e.start_date)
        if e.episode_type_ref in HOSP and e.episode_type_ref != "HOSP_RN":
            jobs.append(("IA_VAL_INI", e.episode_ref, None, False))
            if e.end_date:
                jobs.append(("IA_ALTA", e.episode_ref, None, False))
                los = (pd.Timestamp(e.end_date) - s).total_seconds() / 86400
                if los >= 2:
                    jobs.append(("NOTA_CLIN", e.episode_ref, int(los // 2), False))
            else:
                day = int((now - s).total_seconds() // 86400)
                if day >= 1:
                    jobs.append(("NOTA_CLIN", e.episode_ref, day, False))
        if e.episode_ref in surg:
            jobs.append(("IQ", e.episode_ref, None, False))
        if e.episode_ref in img:
            jobs.append(("IR_IMAGE", e.episode_ref, None, False))
        if e.episode_type_ref == "AM":
            jobs.append(("IA_INTR", e.episode_ref, None, e.episode_ref in cohort_eps))
    return jobs


# ----------------------------------------------------------------------------------------------- cohort facts
class CohortFacts:
    """Fact sheet of an LES / EPID programme visit (an AM episode whose encounter carries a programme agenda)."""

    def __init__(self, data):
        self.ep = read(data, "episodes").set_index("episode_ref")
        self.demo = read(data, "demographics").set_index("patient_ref")
        enc = read(data, "encounters")
        agendas = {p["agenda"]: k for k, p in K.PROGRAMS.items()}
        self.enc = enc[enc.agen_ref.isin(agendas)].copy()
        self.enc["prog"] = self.enc.agen_ref.map(agendas)
        self.enc["t"] = pd.to_datetime(self.enc.date)
        labs = read(data, "labs")
        labs = labs[labs.result_num != ""].copy()
        labs["v"] = pd.to_numeric(labs.result_num)
        self.labs = labs.groupby("episode_ref")
        allabs = read(data, "labs")
        sero_refs = [v[0] for v in K.SEROLOGY_LABS.values()]
        sero = allabs[allabs.lab_sap_ref.isin(sero_refs)].copy()
        sero["t"] = pd.to_datetime(sero.extrac_date)
        self.sero = sero.groupby("patient_ref")
        lm = read(data, "lab_microbiologia")
        lm = lm[lm.micro_ref == K.IGRA[3]].copy()
        lm["t"] = pd.to_datetime(lm.extrac_date)
        self.igra = lm.groupby("patient_ref")
        df = read(data, "dynamic_forms")
        df = df[df.form_ref.isin([K.FORM_PFR[2], K.FORM_VAC[2], K.FORM_RCV[2], K.FORM_RAM[2]])].copy()
        df["t"] = pd.to_datetime(df.form_date)
        self.forms = df.groupby("patient_ref")
        rx = read(data, "prescriptions")
        rx = rx[rx.prescr_env_ref == str(K.ENV_AMB)].copy()
        rx["s"], rx["e"] = pd.to_datetime(rx.start_drug_date), pd.to_datetime(rx.end_drug_date.replace("", None))
        self.rx = rx.groupby("patient_ref")
        pv = read(data, "provisions")
        pv = pv[pv.prov_ref.isin(SCREEN_REFS) & (pv.start_date != "")].copy()
        pv["t"] = pd.to_datetime(pv.start_date)
        self.pv = pv.groupby("patient_ref")
        hi = read(data, "health_issues")
        hi["s"], hi["e"] = pd.to_datetime(hi.start_date), pd.to_datetime(hi.end_date.replace("", None))
        self.hi = hi.groupby("patient_ref")

    def _labs(self, ep):
        if ep not in self.labs.groups:
            return []
        g = self.labs.get_group(ep).sort_values("lab_descr")
        return [{"parametro": r.lab_descr, "valor": round(r.v, 2), "unidad": r.units} for r in g.itertuples()]

    def build(self, ep):
        e = self.ep.loc[ep]
        pid = e.patient_ref
        d = self.demo.loc[pid]
        t = pd.Timestamp(e.start_date)
        enc = self.enc[self.enc.episode_ref == ep].iloc[0]
        prog = enc.prog
        age = int((t - pd.Timestamp(d.birth_date)).days // 365.25)
        ante = []
        if pid in self.hi.groups:
            h = self.hi.get_group(pid)
            ante = sorted(set(h[(h.s <= t) & (h.e.isna() | (h.e >= t))].snomed_descr))[:10]
        f = {"paciente": {"edad_anios": age, "sexo": SEX.get(d.sex, "no consta"), "antecedentes": ante},
             "fecha": str(t.date()), "servicio": SPEC_ES.get(enc.ou_med_ref, enc.ou_med_ref), "programa": PROG_ES[prog],
             "tipo_visita": "primera visita" if enc.encounter_type == "PV" else "visita de seguimiento"}
        prev = self.enc[(self.enc.patient_ref == pid) & (self.enc.prog == prog) & (self.enc.t < t)].sort_values("t")
        f["analitica_previa_a_la_visita"] = self._labs(ep)
        if len(prev):
            pe = prev.iloc[-1]
            f["visita_anterior"] = {"fecha": str(pe.t.date()), "analitica": self._labs(pe.episode_ref)}
        forms = self.forms.get_group(pid) if pid in self.forms.groups else None
        if forms is not None:
            pfr = forms[(forms.form_ref == K.FORM_PFR[2]) & (forms.episode_ref == ep)]
            if len(pfr):
                f["pfr_de_hoy"] = {r.question_descr: float(r.value_num) for r in pfr.itertuples()}
                older = forms[(forms.form_ref == K.FORM_PFR[2]) & (forms.t < pfr.t.min())]
                if len(older):
                    last_t = older.t.max()
                    f["pfr_anterior"] = {"fecha": str(last_t.date()),
                                         **{r.question_descr: float(r.value_num) for r in older[older.t == last_t].itertuples()}}
            vac = forms[(forms.form_ref == K.FORM_VAC[2]) & (forms.t <= t + pd.Timedelta(hours=2))]
            if len(vac):
                last = vac[vac.t == vac.t.max()]
                f["vacunacion"] = [{"vacuna": r.question_descr, "estado": r.value_descr,
                                    "fecha": r.value_date[:10] if r.value_date else None} for r in last.itertuples()]
            rcv = forms[(forms.form_ref == K.FORM_RCV[2]) & (forms.episode_ref == ep)]
            if len(rcv):
                f["riesgo_cardiovascular"] = {"escala": "SCORE2", "riesgo_10_anios_pct": float(rcv.value_num.iloc[0]),
                                              "categoria": rcv.value_descr.iloc[0]}
        sero = []
        if pid in self.sero.groups:
            g = self.sero.get_group(pid)
            sero += [{"prueba": r.lab_descr, "resultado": r.result_txt, "fecha": str(r.t.date())} for r in g[g.t <= t].itertuples()]
        if pid in self.igra.groups:
            g = self.igra.get_group(pid)
            sero += [{"prueba": "QuantiFERON-TB Gold Plus (IGRA)", "resultado": _fix(r.result), "fecha": str(r.t.date())}
                     for r in g[g.t <= t].itertuples()]
        if sero:
            f["serologias"] = sero
        if forms is not None:
            ram = forms[(forms.form_ref == K.FORM_RAM[2]) & (forms.t <= t + pd.Timedelta(hours=2))]
            if len(ram):
                f["reacciones_adversas_registradas"] = [
                    {r.question_ref.lower(): r.value_text for r in grp.itertuples()} for _ft, grp in ram.groupby("form_date")]
        if pid in self.rx.groups:
            rx = self.rx.get_group(pid)
            prev = rx[rx.e.notna() & (rx.e <= t)]
            if len(prev):
                f["tratamientos_previos"] = ["%s (%s a %s)" % (r.drug_descr, r.s.date(), r.e.date()) for r in prev.itertuples()]
            act = rx[(rx.s <= t + pd.Timedelta(hours=2)) & (rx.e.isna() | (rx.e > t))]
            f["tratamiento_actual"] = ["%s: %s %s %s" % (r.drug_descr, "%g" % float(r.dose), r.unit.lower(), r.freq_ref)
                                       for r in act.itertuples()]
            started = act[act.episode_ref == ep]
            if len(started):
                f["tratamiento_iniciado_en_esta_visita"] = sorted(set(started.drug_descr))
        if pid in self.pv.groups:
            pv = self.pv.get_group(pid)
            pv = pv[pv.t <= t + pd.Timedelta(hours=2)]
            last = pv.sort_values("t").groupby("prov_ref").t.max()
            f["pruebas_y_cribados_mas_recientes"] = [{"prueba": SCREEN_REFS[k], "fecha": str(v.date())} for k, v in last.items()]
        refs = {"episodes": [ep], "patient_ref": pid, "cohort": prog}
        meta = {"patient_ref": pid, "birth_date": d.birth_date, "sex": d.sex, "nation": d.natio_ref, "creation_date": str(t.date())}
        return f, refs, meta


def _fix(s):
    """Undo the documented double encoding of lab_microbiologia texts (for the fact sheet only)."""
    try:
        return s.encode("cp1252").decode("utf-8")
    except (UnicodeError, AttributeError):
        return s


# ----------------------------------------------------------------------------------------------- TACAR facts
PATTERN = {"FPI": ("patrón de neumonía intersticial usual (NIU) probable", "subpleural y de predominio basal", True),
           "NINE": ("patrón de neumonía intersticial no específica (NINE) fibrosante", "basal y peribroncovascular, con respeto subpleural", False),
           "EPID_MAS": ("patrón de neumonía intersticial no específica (NINE) fibrosante", "basal y peribroncovascular", False),
           "SARC": ("adenopatías hiliares y mediastínicas bilaterales con nódulos de distribución perilinfática", "campos medios y superiores", False)}
DX_KEY = {v[2]: k for k, v in K.DX.items()}


class TacarFacts:
    """Structured findings for the TACAR reports of the EPID cohort, derived from the simulated course (FakeNex gives the
    imaging report no findings: here the pattern comes from the diagnosis and the extent from the FVC closest before
    the study, compared with the previous TACAR).  Synthetic and internally consistent, not a radiological model."""

    def __init__(self, data):
        pv = read(data, "provisions")
        self.tacar = pv[(pv.prov_ref == K.PROVISIONS["tacar"][0]) & (pv.start_date != "")].copy()
        self.tacar["t"] = pd.to_datetime(self.tacar.start_date)
        self.eps = set(self.tacar.episode_ref)
        df = read(data, "dynamic_forms")
        f = df[df.question_ref == "FVC_PCT"].copy()
        f["t"], f["v"] = pd.to_datetime(f.form_date), pd.to_numeric(f.value_num)
        self.fvc = f.groupby("patient_ref")
        hi = read(data, "health_issues")
        self.dx = {r.patient_ref: DX_KEY[r.snomed_ref] for r in hi.itertuples() if r.snomed_ref in DX_KEY and DX_KEY[r.snomed_ref] != "LES"}
        self.demo = read(data, "demographics").set_index("patient_ref")

    def _extent(self, pid, t, dxkey, ep):
        rng = random.Random("ext:%s" % ep)
        fvc = 85.0
        if pid in self.fvc.groups:
            g = self.fvc.get_group(pid)
            g = g[g.t <= t + pd.Timedelta(days=1)]
            if len(g):
                fvc = float(g.sort_values("t").v.iloc[-1])
        if dxkey == "SARC":
            return max(3, min(15, round((100 - fvc) * 0.3 + rng.uniform(1, 4))))
        return max(5, min(60, round((100 - fvc) * 0.7 + rng.uniform(-2, 3))))

    def build(self, ep):
        row = self.tacar[self.tacar.episode_ref == ep].sort_values("t").iloc[0]
        pid, t = row.patient_ref, row.t
        dxkey = self.dx.get(pid, "NINE")
        pattern, distribution, honeycomb_possible = PATTERN[dxkey]
        ext = self._extent(pid, t, dxkey, ep)
        d = self.demo.loc[pid]
        h = {"patron": pattern, "distribucion": distribution, "extension_aproximada_pct": ext,
             "panalizacion": bool(honeycomb_possible and ext >= 25), "bronquiectasias_de_traccion": dxkey != "SARC" and ext >= 15,
             "vidrio_deslustrado": dxkey in ("NINE", "EPID_MAS")}
        prev = self.tacar[(self.tacar.patient_ref == pid) & (self.tacar.t < t - pd.Timedelta(days=60))].sort_values("t")
        comp = None
        if len(prev):
            p = prev.iloc[-1]
            pe = self._extent(pid, p.t, dxkey, p.episode_ref)
            change = ("aumento de la extensión de las alteraciones intersticiales" if ext - pe >= 5 else
                      "disminución de la extensión" if pe - ext >= 5 else "sin cambios significativos")
            comp = {"tacar_previo_fecha": str(p.t.date()), "extension_previa_aproximada_pct": pe, "cambio": change}
        f = {"paciente": {"edad_anios": int((t - pd.Timestamp(d.birth_date)).days // 365.25), "sexo": SEX.get(d.sex, "no consta")},
             "prueba": "TC de tórax de alta resolución (TACAR)", "fecha": str(t.date()),
             "diagnostico_clinico": {"codigo": K.DX[dxkey][0], "descripcion": K.DX[dxkey][3]}, "hallazgos": h, "comparacion_con_previo": comp, "episodio": {"tipo": "AM"}}
        meta = {"patient_ref": pid, "birth_date": d.birth_date, "sex": d.sex, "nation": d.natio_ref, "creation_date": str(t.date())}
        return f, {"episodes": [ep], "patient_ref": pid, "cohort": "TACAR"}, meta


# ----------------------------------------------------------------------------------------------- reports
def run_reports(a):
    now = dt.datetime.fromisoformat(a.now)
    data = Path(a.data)
    out_reports, out_audit = data / "clinical_reports_gestor.jsonl", data / "reports_audit.jsonl"
    done, max_id = set(), 10 ** 9 - 1
    if out_reports.exists():
        for line in out_reports.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                done.add((r["type"], str(r["episode_ref"]), r.get("his2_day")))
                max_id = max(max_id, int(r["id"]))
    jobs = [j for j in plan(data, now) if (j[0], j[1], j[2]) not in done]
    if a.limit:
        random.Random(1).shuffle(jobs)
        jobs = jobs[:a.limit]
    print("his2.text: %d jobs to run (%d already done)" % (len(jobs), len(done)), flush=True)
    view = facts_view(data, now)
    facts = Facts(view)
    cohort = CohortFacts(data)
    tacar = TacarFacts(data)
    profile = load_profile(REPO_ROOT / "data" / "style_profile.json")
    index = SeedIndex(None)
    ph = profile_hash(profile)
    th = prompts.template_hash()
    backend = Mock() if a.backend == "mock" else DeepSeek(model=a.model, env_path=str(REPO_ROOT / ".env"))
    lock = threading.Lock()
    stats = collections.Counter()
    next_id = [max_id + 1]  # never reuse an id, also after reports were dropped (--redo-tacar)
    t_start = time.time()

    def work(job):
        kind, ep, day, is_cohort = job
        try:
            if kind == "IR_IMAGE" and ep in tacar.eps and tacar.tacar[tacar.tacar.episode_ref == ep].patient_ref.iloc[0] in tacar.dx:
                f, refs, meta = tacar.build(ep)
            else:
                f, refs, meta = cohort.build(ep) if is_cohort else facts.build(kind, ep, day)
        except Exception as exc:  # a fact sheet that cannot be built is reported, never fatal
            return {"kind": kind, "episode_ref": ep, "status": "facts_error", "error": repr(exc)[:200]}, None
        messages, keys = prompts.build_messages(kind, f, profile)
        rec = {"kind": kind, "episode_ref": ep, "day": day, "cohort": is_cohort, "patient_ref": int(meta["patient_ref"]),
               "backend": backend.name, "model": backend.model, "prompt_version": prompts.PROMPT_VERSION,
               "template_hash": th, "style_profile_hash": ph, "prompt_sha256": sha(json.dumps(messages, ensure_ascii=False)),
               "source_refs": refs, "usage": {}}
        pf = audit.audit_prompt(messages, index, meta["birth_date"])
        if pf:
            rec.update(status="blocked_before_send", failures=pf)
            return rec, None
        fails = ["no_attempt"]
        for attempt in range(3):
            try:
                raw, usage = backend.complete(messages)
            except Exception as exc:
                rec.update(status="error", error=repr(exc)[:200])
                return rec, None
            for k, v in (usage or {}).items():
                if isinstance(v, (int, float)):
                    rec["usage"][k] = rec["usage"].get(k, 0) + v
            try:
                sections = normalise_sections(json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip()), keys)
            except (ValueError, AttributeError):
                sections = None
            if sections is None:
                fails = ["invalid_json_or_sections"]
                continue
            fails, warns = audit.audit_report(sections, f, meta, index)
            if not fails:
                rec.update(status="accepted", attempts=attempt + 1, warnings=warns, response_sha256=sha(raw))
                report = {"version": 1, "creation_date": meta["creation_date"], "type": kind,
                          "patient_ref": int(meta["patient_ref"]), "episode_ref": int(ep),
                          "demographic_data": {"birth_date": meta["birth_date"], "sex": meta["sex"], "nation": meta["nation"]},
                          "sections": [{"section_id": k, "section_index": i, "section_text": sections[k]} for i, k in enumerate(keys)],
                          "his2_day": day}
                return rec, report
        rec.update(status="rejected", failures=fails)
        return rec, None

    with open(out_reports, "a", encoding="utf-8") as fr, open(out_audit, "a", encoding="utf-8") as fa:
        with ThreadPoolExecutor(max_workers=a.workers) as pool:
            for i, (rec, report) in enumerate(pool.map(work, jobs), 1):
                with lock:
                    stats[rec["status"]] += 1
                    if report is not None:
                        report["id"] = next_id[0]
                        next_id[0] += 1
                        rec["report_id"] = report["id"]
                        fr.write(json.dumps(report, ensure_ascii=False) + "\n")
                        fr.flush()
                    fa.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
                    fa.flush()
                    if i % 50 == 0 or i == len(jobs):
                        print("  %d/%d %s %.0f s" % (i, len(jobs), dict(stats), time.time() - t_start), flush=True)
    print("his2.text: done %s" % dict(stats), flush=True)


# ----------------------------------------------------------------------------------------------- patient messages
TOPICS = [
    ("administrativa", "pide cambiar la fecha de su próxima visita porque coincide con un viaje de trabajo"),
    ("administrativa", "se le acaba la medicación crónica la semana que viene y pide la renovación de la receta"),
    ("infermeria", "pregunta si ya le toca la vacuna de la gripe de este año y dónde ponérsela"),
    ("infermeria", "pregunta cómo debe prepararse para la próxima analítica (ayunas, medicación de la mañana)"),
    ("medica", "comenta que desde hace unos días tiene más cansancio y dolor articular en las manos"),
    ("medica", "comenta que desde hace tres días se ahoga al subir un piso de escaleras, cosa que antes no le pasaba"),
    ("medica", "pregunta si el resultado de la última prueba es normal porque lo ha visto en el portal y no lo entiende"),
    ("administrativa", "pide un informe actualizado para su mutua o para el trabajo"),
    ("medica", "explica que ha tenido diarrea desde que empezó el tratamiento nuevo y pregunta si debe dejarlo"),
    ("infermeria", "pregunta qué hacer con la medicación si tiene fiebre o un catarro"),
]
MSG_SYSTEM = ("Escribes mensajes SINTÉTICOS para probar un software hospitalario. Todo es ficticio. "
              "Escribe en catalán coloquial, como un paciente que manda un correo a su equipo de seguimiento. "
              "Prohibido: nombres de personas, teléfonos, direcciones, correos, números de historia, fechas de nacimiento. "
              "Responde SOLO con un objeto JSON con las claves 'assumpte' (máx. 8 palabras) y 'text' (2 a 4 frases).")


def run_messages(a):
    now = dt.datetime.fromisoformat(a.now)
    data = Path(a.data)
    man = json.loads((data / "his2_manifest.json").read_text(encoding="utf-8"))
    demo = read(data, "demographics").set_index("patient_ref")
    rx = read(data, "prescriptions")
    rx = rx[(rx.prescr_env_ref == str(K.ENV_AMB)) & (rx.end_drug_date == "")]
    outp = [p for p in man["patients"] if p["group"] == "outpatient"]
    rng = random.Random(11)
    alarm = [p for p in outp if p["scenario"] == "consulta"]
    pool = [p for p in outp if p["program"] and p["scenario"] != "consulta"] + [p for p in outp if not p["program"]]
    rng.shuffle(pool)
    picks = alarm[:1] + pool[:len(TOPICS) - 1]
    topics = [TOPICS[5]] + [t for i, t in enumerate(TOPICS) if i != 5]
    backend = Mock() if a.backend == "mock" else DeepSeek(model=a.model, env_path=str(REPO_ROOT / ".env"))
    out = []
    for i, (p, (cat, topic)) in enumerate(zip(picks, topics)):
        pid = str(p["patient_ref"])
        d = demo.loc[pid]
        age = int((pd.Timestamp(now) - pd.Timestamp(d.birth_date)).days // 365.25)
        meds = sorted(set(rx[rx.patient_ref == pid].drug_descr))
        facts = {"edad": age, "sexo": SEX.get(d.sex, "no consta"), "programa": p["program"] or "consultas externas",
                 "tratamiento_cronico": meds, "tema_del_mensaje": topic}
        msgs = [{"role": "system", "content": MSG_SYSTEM},
                {"role": "user", "content": "Datos del paciente ficticio (JSON):\n" + json.dumps(facts, ensure_ascii=False)}]
        raw, _usage = backend.complete(msgs)
        try:
            obj = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
            subject, text = str(obj.get("assumpte", "")).strip(), str(obj.get("text", "")).strip()
        except (ValueError, AttributeError):
            continue
        if audit.scan_pii(subject + " " + text, d.birth_date):
            continue
        received = now - dt.timedelta(hours=rng.randint(2, 70), minutes=rng.randint(0, 59))
        out.append({"id": "msg_%03d" % (i + 1), "patient_ref": int(pid), "received_at": received.isoformat(timespec="minutes"),
                    "channel": "correu", "subject": subject, "text": text, "ground_truth_category": cat,
                    "generator": {"backend": backend.name, "model": backend.model}})
    path = data / "his2_messages.jsonl"
    path.write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in out), encoding="utf-8")
    print("his2.text: %d patient messages -> %s" % (len(out), path))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m datanex_fake.his2.text", description=__doc__.split("\n")[0])
    ap.add_argument("--data", default="out_his2")
    ap.add_argument("--now", default=K.DEMO_NOW.isoformat(timespec="minutes"))
    ap.add_argument("--backend", choices=["deepseek", "mock"], default="deepseek")
    ap.add_argument("--model", default=os.environ.get("HIS2_LLM_MODEL", "deepseek-flash"))
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0, help="run only N random jobs (smoke test)")
    ap.add_argument("--what", choices=["reports", "messages", "all"], default="all")
    ap.add_argument("--redo-tacar", action="store_true", help="drop the TACAR reports of the EPID cohort so that they are written again")
    a = ap.parse_args(argv)
    if a.redo_tacar:
        data = Path(a.data)
        tf = TacarFacts(data)
        eps = {e for e in tf.eps if tf.tacar[tf.tacar.episode_ref == e].patient_ref.iloc[0] in tf.dx}
        path = data / "clinical_reports_gestor.jsonl"
        keep = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not
                (json.loads(l)["type"] == "IR_IMAGE" and str(json.loads(l)["episode_ref"]) in eps)]
        path.write_text("".join(l + "\n" for l in keep), encoding="utf-8")
        print("his2.text: %d TACAR reports of the EPID cohort dropped, to be written again" % len(eps))
    if a.what in ("reports", "all"):
        run_reports(a)
    if a.what in ("messages", "all"):
        run_messages(a)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
