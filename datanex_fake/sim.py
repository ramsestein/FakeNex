"""Patient-timeline simulation producing rows for every DataNex tabular table."""
import datetime as dt
import heapq
import math
import random
from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from . import catalogs as C
from . import dictionaries as DICT
from .modules import ADM_MOTIVES, DRG_NAMES, HOME_MEDS, MODULES, TAGS

H = lambda h: dt.timedelta(hours=h)
D = lambda d: dt.timedelta(days=d)
M = lambda m: dt.timedelta(minutes=m)

# birth modules (handled by the birth sampler, inc70 = 0 so the generic sampler ignores them)
for _n, _surg, _los, _p, _drg in (("birth_vaginal", None, (2.4, 0.8), ("O80", "Parto único espontáneo"), (560, 0.33, "14")),
                                  ("birth_cesarean", "cesarean", (4.0, 1.0), ("O82", "Parto por cesárea sin otra indicación"), (540, 0.55, "14"))):
    MODULES[_n] = dict(inc70=0, k=0, age=(14, 50), season=None, mode="direct", admit=1.0, hah=0.0, spec="OBS", los=_los,
                       icu=0.004, mort=0.0003, shock=0.0, surgery=_surg, risk={}, dx_p=_p,
                       dx_s=[("Z3A.39", "39 semanas de gestación", 0.8, "Y"), ("O99.89", "Otras enfermedades que complican el embarazo", 0.1, "Y")],
                       proc=[("10E0XZZ", "Extracción de productos de la concepción, abordaje externo", "6", 1.0)] if not _surg else [],
                       drugs=["paracetamol", "oxitocina", "enoxaparina"] if _surg else ["paracetamol", "oxitocina"],
                       labs_peak={"hb": 10.6}, vit_peak={}, panel="basic", images=[], micro=[], labmicro=[], drg=_drg, tag=None)

NEW_CHRONIC = {"heart_failure": "HF", "ami": "CAD", "stroke": "CVA", "colorectal_ca": "CANCER", "copd_exac": "COPD", "af": "AF"}
ACUTE_SNOMED = {"pneumonia": (233604007, "Neumonía"), "urosepsis": (68566005, "Infección del tracto urinario"),
                "covid": (840539006, "COVID-19"), "hip_fracture": (5913000, "Fractura de cuello de fémur"),
                "appendicitis": (74400008, "Apendicitis"), "ami": (22298006, "Infarto de miocardio"),
                "stroke": (230690007, "Accidente cerebrovascular")}
NATIONS = [("ESP", "España", 0.86), ("MAR", "Marruecos", 0.03), ("ROU", "Rumanía", 0.015), ("COL", "Colombia", 0.015),
           ("ITA", "Italia", 0.01), ("PAK", "Pakistán", 0.01), ("PER", "Perú", 0.01), ("FRA", "Francia", 0.01),
           ("CHN", "China", 0.01), ("VEN", "Venezuela", 0.01)]
HEALTH_AREAS = ["ASS1", "ASS2", "ASS3", "ASS4"]
ED_HOUR_W = [2, 1.5, 1.2, 1, 1, 1, 1.5, 2.5, 4, 5.5, 6.5, 7, 7, 6.5, 6, 6.5, 7, 7.5, 7.5, 7, 6, 5, 4, 3]
COVID_WAVES = [dt.datetime(2020, 4, 5), dt.datetime(2020, 11, 10), dt.datetime(2021, 1, 20), dt.datetime(2021, 8, 1),
               dt.datetime(2022, 1, 15)]
COVID_WINDOW = (dt.datetime(2020, 3, 1), dt.datetime(2022, 6, 30))


@dataclass
class Config:
    n_patients: int = 2000
    start: dt.date = dt.date(2018, 1, 1)
    end: dt.date = dt.date(2025, 12, 31)
    seed: int = 42
    rate_scale: float = 1.0
    mojibake: bool = True      # accent double-encoding documented for micro / lab_microbiologia
    quirks: bool = True        # documented data-quality quirks (dup accession numbers, NULL surgery start...)


class Patient:
    __slots__ = ("pid", "birth", "sex", "chronic", "height", "weight", "death", "busy", "base", "vbase", "nation",
                 "seen_spec", "mdr", "abo")

    def age_at(self, t):
        return (t.date() - self.birth).days / 365.25


class SimBase:
    def __init__(self, cfg):
        self.cfg = cfg
        self.r = random.Random(cfg.seed)
        self.t = defaultdict(list)
        self.start = dt.datetime.combine(cfg.start, dt.time(0))
        self.end = dt.datetime.combine(cfg.end, dt.time(23, 59))
        self.load_cap = self.end + D(2)
        self.used = {"p": set(), "e": set(), "tr": set(), "su": set(), "acc": set()}
        self.cl_counter = self.r.randint(20000, 40000)
        self.diag_refs = {}
        self.patients = []
        self.staff = {role: [self.r.randint(10000, 99999) for _ in range(n)]
                      for role, n in (("surgeon", 14), ("anest", 8), ("nurse", 16), ("tech", 12), ("path", 5), ("physician", 30))}
        self.case_counter = self.r.randint(1000, 9000)
        self.mod_count = defaultdict(int)

    # ------------------------------------------------------------- random helpers
    def uid(self, kind, lo=1_000_000, hi=8_499_999):
        while True:
            v = self.r.randint(lo, hi)
            if v not in self.used[kind]:
                self.used[kind].add(v)
                return v

    def new_cl(self):
        self.cl_counter += self.r.randint(1, 4)
        return self.cl_counter

    def lognorm(self, mean, sd):
        s2 = math.log(1 + (sd / mean) ** 2)
        return self.r.lognormvariate(math.log(mean) - s2 / 2, math.sqrt(s2))

    def norm(self, m, s, lo=None, hi=None):
        v = self.r.gauss(m, s)
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    def choice_w(self, items, weights):
        return self.r.choices(items, weights=weights)[0]

    def load(self, t):
        return min(t + H(self.r.uniform(0.3, 14)), self.load_cap)

    def add(self, table, **row):
        self.t[table].append(row)

    def enc(self, s):
        """Reproduce the documented UTF-8-read-as-cp1252 double encoding."""
        if s is None or not self.cfg.mojibake or s.isascii():
            return s
        out = []
        for b in s.encode("utf-8"):
            try:
                out.append(bytes([b]).decode("cp1252"))
            except UnicodeDecodeError:
                out.append(chr(b))
        return "".join(out)

    def diag_ref(self, code):
        if code not in self.diag_refs:
            self.diag_refs[code] = len(self.diag_refs) + 1
        return self.diag_refs[code]

    def when(self, day, kind="ed"):
        """Time of day for an event on `day` (datetime at 00:00)."""
        if kind == "ed":
            h = self.choice_w(list(range(24)), ED_HOUR_W)
        else:
            h = self.r.randint(8, 16)
        return day + H(h) + M(self.r.randint(0, 59)) + dt.timedelta(seconds=self.r.randint(0, 59))

    def weekday_day(self, day):
        while day.weekday() >= 5:
            day += D(1)
        return day

    # ------------------------------------------------------------- patients
    def make_patient(self, age=None, birth=None, sex=None, pid=None):
        r = self.r
        p = Patient()
        p.pid = pid or self.uid("p")
        if birth is None:
            if age is None:
                band = self.choice_w([(0, 17), (18, 39), (40, 64), (65, 79), (80, 96)], [0.10, 0.22, 0.33, 0.21, 0.14])
                age = r.uniform(*band)
            birth = self.cfg.start - D(age * 365.25)
        p.birth = birth
        p.sex = sex or (1 if r.random() < 0.49 else 2)
        if r.random() < 0.012:
            p.sex = 3 if r.random() < 0.5 else -1
        a = (self.cfg.start - p.birth).days / 365.25
        p.nation = self.choice_w(NATIONS, [n[2] for n in NATIONS])[0]
        # chronic conditions
        p.chronic = set()
        for key, (_s, _d, _i, _id, base_age, prev80, male_bias, _sp) in C.CHRONIC.items():
            if a < base_age:
                continue
            pr = prev80 * min(1.4, ((a - base_age) / (80 - base_age)) ** 1.2)
            pr *= math.sqrt(male_bias) if p.sex == 1 else 1 / math.sqrt(male_bias)
            if key == "CKD" and ({"DM2", "HTN"} & p.chronic):
                pr *= 1.6
            if key == "HF" and ({"HTN", "CAD"} & p.chronic):
                pr *= 1.8
            if key == "CANCER":
                pr *= 0.6
            if r.random() < min(pr, 0.9):
                p.chronic.add(key)
        self.set_body(p, a)
        self.set_baselines(p)
        p.death = self.sample_death(p)
        p.busy = self.start
        p.seen_spec = set()
        p.mdr = False
        p.abo = (self.choice_w(["A", "B", "AB", "0"], [0.40, 0.10, 0.04, 0.46]), self.choice_w(["Positiu", "Negatiu"], [0.85, 0.15]))
        return p

    def set_body(self, p, a):
        if a >= 18:
            h = self.norm(176 if p.sex == 1 else 163, 7, 145, 205)
            bmi = self.norm(27.5, 4.6, 16.5, 52) + (3 if "DM2" in p.chronic else 0)
        else:
            ages = [0, 1, 2, 5, 10, 14, 17, 18]
            frac = float(np.interp(max(a, 0), ages, [0.29, 0.44, 0.52, 0.64, 0.80, 0.95, 0.99, 1.0]))
            h = (176 if p.sex == 1 else 163) * frac + self.norm(0, 3)
            bmi = float(np.interp(max(a, 0), ages, [16.5, 17, 16, 15.5, 17, 20, 21.5, 22])) + self.norm(0, 1.5)
        p.height = round(h, 0)
        p.weight = round(bmi * (h / 100) ** 2, 1)
        if bmi >= 30 and a >= 18:
            p.chronic.add("OBES")

    def set_baselines(self, p):
        base = {}
        for key, (_ref, _d, _u, _l, mean, sd, lo, hi, _dec, _g) in C.LABS.items():
            base[key] = self.norm(mean, sd, lo, hi)
        if "CKD" in p.chronic:
            base["crea"] = self.norm(1.7, 0.4, 1.1, 3.2)
            base["urea"] = base["crea"] * 28 + self.norm(0, 6)
            base["hb"] -= 1.2
        if "DM2" in p.chronic:
            base["glu"] = self.norm(150, 30, 80, 320)
            base["hba1c"] = self.norm(56.3, 9.8, 36.8, 96.7)  # mmol/mol (IFCC): 7.3 % +/- 0.9 %, 5.5-11 %
        if "HF" in p.chronic:
            base["ntbnp"] = self.norm(900, 600, 150, 5000)
        if "OBES" in p.chronic:
            base["crp"] += 3
        if p.sex == 2:
            base["hb"] -= 1.3
            base["crea"] *= 0.82
        p.base = base
        vb = {"TAS": self.norm(125 + (12 if "HTN" in p.chronic else 0), 11, 95, 175), "TAD": self.norm(76, 7, 50, 105),
              "FC": self.norm(76 + (4 if "AF" in p.chronic else 0), 8, 52, 105), "TEMP": self.norm(36.5, 0.2),
              "PULSIOX": self.norm(97 - (3 if "COPD" in p.chronic else 0), 1, 88, 100), "FR": self.norm(16, 1.5, 11, 22)}
        p.vbase = vb

    def sample_death(self, p):
        """Background (non-event) mortality: Gompertz hazard, inflated by comorbidity."""
        r = self.r
        t = self.start
        while t < self.end:
            age = max(0, (t.date() - p.birth).days / 365.25)
            h = 1.2e-5 * math.exp(0.095 * min(age, 100)) * (1 + 0.18 * len(p.chronic))
            if "CANCER" in p.chronic:
                h *= 2
            if age < 40:
                h = 0.0002
            if r.random() < 1 - math.exp(-h):
                return t + D(r.uniform(0, 364))
            t += D(365)
        return None

    # ------------------------------------------------------------- demographics & problem list
    def emit_patient(self, p):
        nat = next(n for n in NATIONS if n[0] == p.nation)
        self.add("demographics", patient_ref=p.pid, birth_date=p.birth, sex=p.sex, natio_ref=nat[0], natio_descr=nat[1],
                 health_area=self.r.choice(HEALTH_AREAS),
                 postcode="08%03d" % self.r.randint(1, 45) if self.r.random() < 0.92 else "%05d" % self.r.randint(1000, 52999),
                 load_date=self.load_cap)
        for key in sorted(p.chronic):
            sn, sd = C.CHRONIC[key][0], C.CHRONIC[key][1]
            a0 = C.CHRONIC[key][4]
            earliest = dt.datetime.combine(max(p.birth + D(a0 * 365.25), self.cfg.start - D(25 * 365.25)), dt.time(0))
            st = earliest + (self.start - earliest) * self.r.random() if earliest < self.start else self.start
            self.add("health_issues", patient_ref=p.pid, episode_ref=None, snomed_ref=sn, snomed_descr=sd,
                     ou_med_ref=C.SPECIALTIES[C.CHRONIC[key][7]][0], start_date=st.replace(hour=0, minute=0, second=0, microsecond=0),
                     end_date=None, end_motive=None, load_date=self.load_cap)

    def add_chronic(self, p, key, ep, t):
        if key in p.chronic:
            return
        p.chronic.add(key)
        sn, sd, *_ = C.CHRONIC[key]
        self.add("health_issues", patient_ref=p.pid, episode_ref=ep, snomed_ref=sn, snomed_descr=sd,
                 ou_med_ref=C.SPECIALTIES[C.CHRONIC[key][7]][0], start_date=t.replace(hour=0, minute=0, second=0, microsecond=0),
                 end_date=None, end_motive=None, load_date=self.load(t))

    # ------------------------------------------------------------- event sampling
    def sample_events(self, p):
        r = self.r
        ev = []
        y0, y1 = self.cfg.start.year, self.cfg.end.year
        for year in range(y0, y1 + 1):
            ys = max(self.start, dt.datetime(year, 1, 1))
            ye = min(self.end - D(45), dt.datetime(year, 12, 31, 23, 59))
            if ye <= ys:
                continue
            frac = (ye - ys).days / 365.25
            mid = ys + (ye - ys) / 2
            age = p.age_at(mid)
            if age < 0:
                continue
            for name, m in MODULES.items():
                lo, hi = m["age"]
                if m["inc70"] <= 0 or not (lo <= age <= hi):
                    continue
                lam = m["inc70"] / 1000 * math.exp(m["k"] * (min(age, 100) - 70)) * self.cfg.rate_scale
                for c in sorted(p.chronic):
                    lam *= m["risk"].get(c, 1.0)
                lam *= m.get("sex_w", {}).get(p.sex, 1.0)
                window = (ys, ye)
                if m["season"] == "covid":
                    a, b = max(ys, COVID_WINDOW[0]), min(ye, COVID_WINDOW[1])
                    if a >= b:
                        continue
                    window, lam = (a, b), lam * (b - a).days / 365.25
                else:
                    lam *= frac
                n = 0
                while n < 3 and r.random() < min(lam, 0.6):
                    t = self.sample_time(m, window)
                    if t:
                        ev.append((t, name))
                    n += 1
                    lam *= 0.6
            # births
            if p.sex == 2 and 17 <= age <= 45 and r.random() < 0.055 * frac * math.exp(-((age - 32) / 6) ** 2 / 2) * 2.2 * self.cfg.rate_scale:
                nm = "birth_cesarean" if r.random() < 0.27 else "birth_vaginal"
                ev.append((self.when(ys + D(r.uniform(0, (ye - ys).days)), "ed"), nm))
            # outpatient follow-up
            lam_am = (0.25 + 0.55 * len(p.chronic)) * frac
            while r.random() < min(lam_am, 0.8):
                ev.append((self.when(self.weekday_day(ys + D(r.uniform(0, (ye - ys).days))), "am"), "am_visit"))
                lam_am *= 0.78
        ev.sort(key=lambda x: x[0])
        return ev

    def sample_time(self, m, window):
        a, b = window
        span = (b - a).total_seconds()
        for _ in range(60):
            if m["season"] == "covid":
                c = self.r.choice(COVID_WAVES)
                day = c + D(self.r.gauss(0, 28))
                if not (a <= day <= b):
                    continue
            else:
                day = a + dt.timedelta(seconds=self.r.random() * span)
            if m["season"] == "winter":
                w = 1.7 if day.month in (12, 1, 2, 3) else 0.55
                if self.r.random() > w / 1.7:
                    continue
            day = day.replace(hour=0, minute=0, second=0, microsecond=0)
            if m["mode"] == "elective":
                return self.weekday_day(day) + H(7) + M(self.r.randint(0, 59))
            return self.when(day, "ed")
        return None

    # ------------------------------------------------------------- main loop
    def run(self):
        for _ in range(self.cfg.n_patients):
            p = self.make_patient()
            self.patients.append(p)
            self.emit_patient(p)
        for p in list(self.patients):
            heap = [(t, i, name, None) for i, (t, name) in enumerate(self.sample_events(p))]
            heapq.heapify(heap)
            self.cur_heap, self.seq = heap, len(heap)
            while heap:
                t, _i, name, payload = heapq.heappop(heap)
                if t < p.busy or t > self.end - D(45) or (p.death and t >= p.death):
                    continue
                if name == "am_visit":
                    self.process_am(p, t)
                elif name == "followup":
                    self.process_am(p, t, spec=payload[0], reason=payload[1], block=False)
                else:
                    if p.death and p.death < t + H(36):
                        continue
                    self.mod_count[name] += 1
                    self.process_acute(p, name, MODULES[name], t)
        self.finish()

    def schedule_followup(self, t, spec, reason):
        self.seq += 1
        heapq.heappush(self.cur_heap, (t, self.seq, "followup", (spec, reason)))

    def finish(self):
        for p in self.patients:
            if p.death and p.death <= self.end:
                self.add("exitus", patient_ref=p.pid, exitus_date=p.death.date(), load_date=self.load_cap)
        # the dictionary table ships the real DataNex content, not a subset of the parameters used
        seen = set()
        for row in DICT.rows("dic_lab_loinc_descr"):
            key = (row["lab_sap_ref"], row["lab_descr"], row["units"], row["loinc_code"])
            if key in seen:  # the export repeats one row verbatim (LABWILSF), which would break the key
                continue
            seen.add(key)
            self.add("dic_lab_loinc", lab_sap_ref=row["lab_sap_ref"], lab_descr=row["lab_descr"],
                     units=row["units"], loinc_code=row["loinc_code"])

    # ------------------------------------------------------------- outpatient episodes
    def process_am(self, p, t, spec=None, reason=None, block=True):
        r = self.r
        if p.death and t >= p.death:
            return None
        ch = sorted(p.chronic)
        if spec is None:
            key = r.choice(ch) if ch and r.random() < 0.85 else None
            spec = C.CHRONIC[key][7] if key else r.choice(["MIN", "CAR", "NML", "DIG", "TRA", "END"])
            reason = reason or (key and (C.CHRONIC[key][2], C.CHRONIC[key][3])) or ("R53.83", "Otros tipos de fatiga")
        t = self.weekday_day(t.replace(hour=0, minute=0, second=0)) + H(r.randint(8, 16)) + M(r.randint(0, 59))
        n_vis = 1 + ((r.random() < 0.28) + (r.random() < 0.08) if block else 0)
        times = [t]
        for _ in range(n_vis - 1):
            nxt = self.weekday_day((times[-1] + D(r.randint(3, 40))).replace(hour=0, minute=0)) + H(r.randint(8, 16))
            if p.death and nxt >= p.death:
                break
            times.append(nxt)
        n_vis = len(times)
        ep = self.uid("e")
        end = times[-1]
        self.add("episodes", patient_ref=p.pid, episode_ref=ep, episode_type_ref="AM", start_date=t, end_date=end, load_date=self.load(end))
        med, _d, _wl, _wd = C.SPECIALTIES[spec]
        loc = C.OUTPATIENT_LOC.get(spec, "CONS1")
        for i, tv in enumerate(times):
            first = spec not in p.seen_spec and i == 0
            p.seen_spec.add(spec)
            et = "PV" if first else "VS"
            self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=tv, load_date=self.load(tv), ou_med_ref=med, ou_loc_ref=loc,
                     encounter_type=et, agen_ref=None, act_type_ref=None)
            self.provision(p, ep, "visit_first" if first else "visit_next", tv, med, exec_unit=loc)
            if r.random() < 0.15:
                self.provision(p, ep, "visit_nurse", tv + M(30), med, exec_unit=loc)
        self.diag_row(p, ep, reason[0], reason[1], "A", "-", 13, end)
        for key in sorted(p.chronic):
            if r.random() < 0.25 and C.CHRONIC[key][7] == spec:
                self.diag_row(p, ep, C.CHRONIC[key][2], C.CHRONIC[key][3], "A", "-", 13, end)
        if "CANCER" in p.chronic and spec == "ONC" and r.random() < 0.4:
            self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=t + M(45), load_date=self.load(t), ou_med_ref="ONC", ou_loc_ref="ONCAC",
                     encounter_type="HD", agen_ref="UAC", act_type_ref="FIMP")
        # outpatient labs and tests
        keys = None
        if r.random() < 0.55:
            keys = ["crea", "na", "k", "hb", "wbc", "glu"]
            if "DM2" in p.chronic:
                keys += ["hba1c"]
            if "HF" in p.chronic:
                keys += ["ntbnp"]
            if "AF" in p.chronic and r.random() < 0.5:
                keys += ["inr"]
            lt = t - D(r.randint(0, 6)) - H(r.randint(0, 3))
            self.emit_lab_set(p, ep, keys, lt, None, {}, 0.0, med, groups=None)
        if spec == "CAR" and r.random() < 0.4:
            self.provision(p, ep, "ecg", t, med, exec_unit="CAR")
        if spec == "NML" and r.random() < 0.3:
            self.provision(p, ep, "spiro", t, med, exec_unit="NML")
        if r.random() < 0.3:
            self.dynamic_anthro(p, ep, t, med, loc)
        if block:
            p.busy = max(p.busy, end)
        return ep, end
