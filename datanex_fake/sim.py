"""Patient-timeline simulation producing rows for every DataNex tabular table.

Where it sits in the pipeline
-----------------------------
``cli.main`` -> ``generator.generate(cfg)`` -> ``generator.Sim(cfg).run()`` (``SimBase.run`` below) -> rows accumulate in
``sim.t`` (table name -> list of row dicts) -> ``writer.write_all`` writes one CSV per table of the context file ->
``validate.validate_dir`` checks them. ``runtime/grow.py`` reuses the same class (``GrowSim``) to add patients on demand:
it calls ``make_patient``, ``emit_patient``, ``process_am`` and ``InpatientMixin.process_acute`` directly, after moving
``cfg.start`` / ``cfg.end`` / ``start`` / ``end`` / ``load_cap`` to a short window around the date it wants.

What this module owns
---------------------
* ``Config``: run parameters (population size, period, seed, incidence multiplier, quirk switches).
* ``Patient``: the per-patient state carried along the timeline (slots only).
* ``SimBase``: the single RNG and the id helpers, patient creation (demographics, chronic conditions, body size,
  laboratory/vital baselines, background death), the per-year event sampler, the main event loop, the outpatient (AM)
  episode emitter and ``finish`` (exitus rows and the real ``dic_lab_loinc`` dictionary).
The admission pathway (ED, ward, ICU, surgery, delivery, newborn) is ``inpatient.InpatientMixin`` and the row emitters
for clinical tables (labs, rc, drugs, micro, forms, surgery, pathology) are ``clinical.ClinicalMixin``; ``generator.Sim``
combines the three. ``SimBase`` calls methods that only exist on those mixins (``process_acute``, ``provision``,
``diag_row``, ``emit_lab_set``, ``dynamic_anthro``), so it cannot run on its own.

Row dicts use the schema column names; a Python keyword gets a trailing underscore (``class_``), which
``writer.write_all`` strips. Values are Python objects (``datetime``, ``date``, ``int``, ``float``, ``str``, ``None``);
the writer formats them according to the column type parsed from the context file.

Side effect at import
---------------------
The two delivery modules (``birth_vaginal``, ``birth_cesarean``) are inserted into ``modules.MODULES`` when this module is
imported. Code that reads ``modules.MODULES`` without this module having been imported does not see them.

Invariants and assumptions
--------------------------
* Determinism: every random draw goes through ``self.r`` (one ``random.Random(cfg.seed)``); sets are only used for
  membership tests or iterated through ``sorted``; dicts iterate in insertion order. The same ``Config`` therefore gives
  the same rows in any process, whatever ``PYTHONHASHSEED`` is. The order of the draws is part of the output: adding or
  removing one draw anywhere changes every value produced after it (``data/expected_row_counts.json`` and the versioned
  text in ``data/text/`` depend on the exact sequence for ``--patients 2000 --seed 42``).
* Time: ``self.start`` is ``cfg.start`` at 00:00 and ``self.end`` is ``cfg.end`` at 23:59; no new event is processed after
  ``self.end - 45 days`` (room for a stay to finish inside the period); load dates never exceed
  ``self.load_cap = self.end + 2 days``. ``cfg.start <= cfg.end`` is assumed and not checked.
* Ages are measured at ``cfg.start`` when a patient is created and at the middle of each calendar year when events are
  sampled. The chronic set drawn at creation drives event rates for the whole period; conditions acquired later
  (``add_chronic``) only affect what is emitted afterwards (coding, home medication, outpatient specialty).
"""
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

# timedelta shorthands shared with inpatient.py / clinical.py (they import them from here); fractional values are allowed,
# e.g. D(2.5) is two and a half days.
H = lambda h: dt.timedelta(hours=h)
D = lambda d: dt.timedelta(days=d)
M = lambda m: dt.timedelta(minutes=m)

# birth modules (handled by the birth sampler, inc70 = 0 so the generic sampler ignores them)
# Each tuple: (module name, surgery key in catalogs.SURGERY or None, length of stay (mean, sd) in days for the lognormal,
#              primary diagnosis (ICD-10, description), DRG (drg_ref, base cost weight, mdc_ref)).
# DRG 560 / 540 with MDC 14 are the values of the context file's diagnostic_related_groups example rows.
# The dict fields have the meaning described in modules.py; for these two modules:
#   inc70=0, k=0   -> sample_events skips them in the generic per-module loop; deliveries come from its own birth draw.
#   age=(14, 50)   -> not read by sample_events (which uses 17-45); runtime/grow.py draws the mother's age from it.
#   mode="direct"  -> no ED episode before the admission; inpatient.process_acute then calls newborn(), and the
#                     admission motive is "ed_walkin" (start_key for mode "direct").
#   surgery        -> "cesarean" makes the stay HOSP_IQ with surgery/surgery_team/surgery_timestamps rows; vaginal births
#                     are HOSP. The vaginal module emits one ICD-10-PCS procedure at place_ref "6" (Bloque obstétrico);
#                     the caesarean module emits no `procedures` row (the operation only exists in the surgery tables).
#   los            -> inpatient.process_acute multiplies every module's lognormal LOS by (1 + 0.012 * (age - 70)), so for
#                     mothers aged 20-45 the stay is 0.40-0.70 times these means (a 1500-patient run gave medians of
#                     1.2 days vaginal and 1.8 days caesarean, and about a quarter of the stays shorter than 1 day, which
#                     build_levels labels SHORT).
#   icu / mort     -> base probabilities of ICU and in-hospital death, rescaled by age/comorbidity in process_acute.
#   dx_s           -> (ICD-10, description, probability, poa) secondary diagnoses; proc -> (ICD-10-PCS, description,
#                     place_ref, probability); labs_peak -> haemoglobin (g/dL) reached at full severity.
for _n, _surg, _los, _p, _drg in (("birth_vaginal", None, (2.4, 0.8), ("O80", "Parto único espontáneo"), (560, 0.33, "14")),
                                  ("birth_cesarean", "cesarean", (4.0, 1.0), ("O82", "Parto por cesárea sin otra indicación"), (540, 0.55, "14"))):
    MODULES[_n] = dict(inc70=0, k=0, age=(14, 50), season=None, mode="direct", admit=1.0, hah=0.0, spec="OBS", los=_los,
                       icu=0.004, mort=0.0003, shock=0.0, surgery=_surg, risk={}, dx_p=_p,
                       dx_s=[("Z3A.39", "39 semanas de gestación", 0.8, "Y"), ("O99.89", "Otras enfermedades que complican el embarazo", 0.1, "Y")],
                       proc=[("10E0XZZ", "Extracción de productos de la concepción, abordaje externo", "6", 1.0)] if not _surg else [],
                       drugs=["paracetamol", "oxitocina", "enoxaparina"] if _surg else ["paracetamol", "oxitocina"],
                       labs_peak={"hb": 10.6}, vit_peak={}, panel="basic", images=[], micro=[], labmicro=[], drg=_drg, tag=None)

# acute module -> catalogs.CHRONIC key added to the patient after a survived stay (inpatient.after_stay -> add_chronic).
# modules.py also carries a `new_chronic` field on ami / stroke / colorectal_ca with the same values; that field is not read
# anywhere, this dict is the one in use.
NEW_CHRONIC = {"heart_failure": "HF", "ami": "CAD", "stroke": "CVA", "colorectal_ca": "CANCER", "copd_exac": "COPD", "af": "AF"}
# acute module -> (SNOMED CT code, description) of the time-limited health_issues row written by inpatient.hospital_coding
# (start = admission day, end = 20-60 days after discharge, end_motive "03"). The stroke code 230690007 is also the code of
# catalogs.CHRONIC["CVA"] ("Ictus previo"), so a patient who survives a stroke has two health_issues rows with the same
# snomed_ref and two different snomed_descr.
ACUTE_SNOMED = {"pneumonia": (233604007, "Neumonía"), "urosepsis": (68566005, "Infección del tracto urinario"),
                "covid": (840539006, "COVID-19"), "hip_fracture": (5913000, "Fractura de cuello de fémur"),
                "appendicitis": (74400008, "Apendicitis"), "ami": (22298006, "Infarto de miocardio"),
                "stroke": (230690007, "Accidente cerebrovascular")}
# (natio_ref ISO 3166 alpha-3, natio_descr, relative weight) for demographics; the weights add up to 0.97 and are used
# as relative weights by random.choices (no "other" bucket).
NATIONS = [("ESP", "España", 0.86), ("MAR", "Marruecos", 0.03), ("ROU", "Rumanía", 0.015), ("COL", "Colombia", 0.015),
           ("ITA", "Italia", 0.01), ("PAK", "Pakistán", 0.01), ("PER", "Perú", 0.01), ("FRA", "Francia", 0.01),
           ("CHN", "China", 0.01), ("VEN", "Venezuela", 0.01)]
# demographics.health_area values, drawn uniformly.
HEALTH_AREAS = ["ASS1", "ASS2", "ASS3", "ASS4"]
# Relative weight of each hour 0..23 for the arrival time of an ED event (when(kind="ed")): low from 01:00 to 05:59,
# rising from 07:00, highest around 11-12 h and 17-19 h. Illustrative shape, no source given.
ED_HOUR_W = [2, 1.5, 1.2, 1, 1, 1, 1.5, 2.5, 4, 5.5, 6.5, 7, 7, 6.5, 6, 6.5, 7, 7.5, 7.5, 7, 6, 5, 4, 3]
# Centres of the COVID-19 module's arrival dates: sample_time picks one uniformly and adds N(0, 28 days).
COVID_WAVES = [dt.datetime(2020, 4, 5), dt.datetime(2020, 11, 10), dt.datetime(2021, 1, 20), dt.datetime(2021, 8, 1),
               dt.datetime(2022, 1, 15)]
# Period in which the covid module can fire (sample_events) and in which inpatient.pcr_positive uses the 12 % positivity.
# Both ends are datetimes at 00:00 compared inclusively, so 2022-06-30 itself (after midnight) is already outside.
COVID_WINDOW = (dt.datetime(2020, 3, 1), dt.datetime(2022, 6, 30))


@dataclass
class Config:
    """Parameters of one generation run (``cli.main`` builds it from the command line; tests and runtime/grow directly).

    n_patients: size of the initial population (int >= 0). Newborns of in-period deliveries are added on top, so
        ``demographics`` ends with more rows than this (``manifest.json`` calls it ``n_patients_initial``).
    start, end: first and last day of the simulated period (``dt.date``, both inclusive; ``end`` is taken up to 23:59).
        Ages at creation are measured at ``start``. ``start <= end`` is assumed, not checked: with them swapped the
        run produces only demographics, health_issues and dic_lab_loinc rows, with load dates earlier than the problem
        start dates.
    seed: seed of the single ``random.Random`` behind every draw.
    rate_scale: multiplies the yearly probability of every module with ``inc70 > 0`` (acute modules and the two elective
        surgery modules) and the delivery probability; not the outpatient follow-up rate. It is a plain multiplier only
        while the per-year probability stays below the 0.6 cap of ``sample_events``.
    mojibake: reproduce the double encoding of accented text in ``micro`` / ``lab_microbiologia`` (``SimBase.enc``).
    quirks: reproduce the data-quality quirks listed in the README (duplicated accession numbers, NULL surgery start,
        monitor artefacts, PES = 0, noradrenaline as 'N.D.' ...); read by the emitters in clinical.py.
    The dataclass is mutable on purpose: runtime/grow.py rewrites ``start``/``end`` per generated patient.
    """
    n_patients: int = 2000
    start: dt.date = dt.date(2018, 1, 1)
    end: dt.date = dt.date(2025, 12, 31)
    seed: int = 42
    rate_scale: float = 1.0
    mojibake: bool = True      # accent double-encoding documented for micro / lab_microbiologia
    quirks: bool = True        # documented data-quality quirks (dup accession numbers, NULL surgery start...)


class Patient:
    """Mutable state of one simulated patient (filled by ``SimBase.make_patient``; there is no ``__init__``).

    pid: patient_ref (int). birth: date of birth (``dt.date``). sex: demographics code, 1 male, 2 female, 3 other,
    -1 not reported. chronic: set of ``catalogs.CHRONIC`` keys (grows during the run through ``add_chronic``).
    height: cm (whole number stored as float); weight: kg (1 decimal); both fixed for the whole run.
    death: datetime of death or None; it may lie after ``cfg.end`` (then no exitus row is written). Set at creation by
    ``sample_death`` and moved earlier by in-hospital or post-discharge deaths (inpatient.py).
    busy: datetime until which the patient is occupied (end of the last stay or outpatient block); ``SimBase.run`` drops
    events that start before it. base: lab key -> baseline value in ``catalogs.LABS`` units. vbase: vital key -> baseline
    value (``catalogs.VITALS`` keys except FIO2). nation: natio_ref. seen_spec: specialties already visited (decides
    first visit "PV" vs follow-up "VS"). mdr: colonised by a multidrug-resistant organism (set by clinical.icu_screen;
    raises antibiogram resistance and the chance of meropenem). abo: (ABO group, Rh) strings reported as LAB1111/LAB1112.
    """
    __slots__ = ("pid", "birth", "sex", "chronic", "height", "weight", "death", "busy", "base", "vbase", "nation",
                 "seen_spec", "mdr", "abo")

    def age_at(self, t):
        """Age in years (float, 365.25-day years, whole days only) at ``t``; ``t`` must be a datetime, not a date."""
        return (t.date() - self.birth).days / 365.25


class SimBase:
    """Core of the simulator: RNG, ids, patients, event sampling, the event loop and outpatient episodes.

    Not instantiated directly: ``generator.Sim`` adds ``InpatientMixin`` and ``ClinicalMixin`` on top, and SimBase's
    methods call theirs through ``self``. All output goes to ``self.t`` via ``add``; nothing is written to disk here.
    """

    def __init__(self, cfg):
        """Set up the empty warehouse and the run-wide state for ``cfg`` (a ``Config``).

        State created here (the draws below are the first ones of the RNG stream, so their order matters):
        r: the only RNG. t: table -> list of row dicts. start / end: period bounds as datetimes (00:00 / 23:59).
        load_cap: upper bound of every load_date (end + 2 days). used: id kind -> ids already handed out by ``uid``
        ("p" patient_ref, "e" episode_ref, "tr" treatment_ref, "su" surgery_ref and antibiogram_ref (one shared set,
        disjoint ranges), "acc" accession numbers). cl_counter: last care_level_ref (``new_cl``). diag_refs: ICD code ->
        diag_ref. patients: the initial population (newborns are not appended). staff: role -> employee ids used by
        clinical.staff_id (14 surgeons, 8 anaesthetists, 16 nurses, 12 nursing technicians, 5 pathologists,
        30 physicians, 5-digit ids, duplicates possible). case_counter: last pathology case number.
        mod_count: module name -> times ``process_acute`` was entered (``manifest.json`` "module_counts").
        ``cur_heap`` / ``seq`` (the current patient's event queue) only exist once ``run`` has started.
        """
        self.cfg = cfg
        self.r = random.Random(cfg.seed)
        self.t = defaultdict(list)
        self.start = dt.datetime.combine(cfg.start, dt.time(0))
        self.end = dt.datetime.combine(cfg.end, dt.time(23, 59))
        self.load_cap = self.end + D(2)
        self.used = {"p": set(), "e": set(), "tr": set(), "su": set(), "acc": set()}
        self.cl_counter = self.r.randint(20000, 40000)  # care_level_ref values start at a random 5-digit number
        self.diag_refs = {}
        self.patients = []
        self.staff = {role: [self.r.randint(10000, 99999) for _ in range(n)]
                      for role, n in (("surgeon", 14), ("anest", 8), ("nurse", 16), ("tech", 12), ("path", 5), ("physician", 30))}
        self.case_counter = self.r.randint(1000, 9000)  # pathology case numbers (clinical.pathology adds 1-30 per case)
        self.mod_count = defaultdict(int)

    # ------------------------------------------------------------- random helpers
    def uid(self, kind, lo=1_000_000, hi=8_499_999):
        """Random integer id in [lo, hi] not yet handed out for ``kind`` (a key of ``self.used``); records it.

        Ids look random, not sequential. Each kind has its own set, so a patient_ref can numerically equal an
        episode_ref. The loop never ends if the range is exhausted (far beyond the sizes used). runtime/grow.py overrides
        this for "p"/"e" to hand out ids >= 1,000,000,000.
        """
        while True:
            v = self.r.randint(lo, hi)
            if v not in self.used[kind]:
                self.used[kind].add(v)
                return v

    def new_cl(self):
        """Next care_level_ref: strictly increasing, with random gaps of 1-4."""
        self.cl_counter += self.r.randint(1, 4)
        return self.cl_counter

    def lognorm(self, mean, sd):
        """Lognormal draw whose arithmetic mean and standard deviation are ``mean`` and ``sd`` (mean > 0).

        sigma^2 = ln(1 + (sd/mean)^2) and mu = ln(mean) - sigma^2/2 are the moments of the underlying normal.
        Used for lengths of stay, ED durations, lab turnaround and ICU stays.
        """
        s2 = math.log(1 + (sd / mean) ** 2)
        return self.r.lognormvariate(math.log(mean) - s2 / 2, math.sqrt(s2))

    def norm(self, m, s, lo=None, hi=None):
        """Gaussian draw N(m, s) clipped to [lo, hi] (either bound optional).

        Clipping, not truncation: out-of-range draws are set to the bound, so some mass sits exactly on lo/hi.
        """
        v = self.r.gauss(m, s)
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    def choice_w(self, items, weights):
        """One element of ``items`` drawn with relative ``weights`` (need not sum to 1)."""
        return self.r.choices(items, weights=weights)[0]

    def load(self, t):
        """load_date for a row whose event happened at ``t``: 0.3-14 hours later, never after ``load_cap``."""
        return min(t + H(self.r.uniform(0.3, 14)), self.load_cap)

    def add(self, table, **row):
        """Append one row (column -> value; trailing "_" on Python keywords) to ``self.t[table]``."""
        self.t[table].append(row)

    def enc(self, s):
        """Reproduce the documented UTF-8-read-as-cp1252 double encoding.

        Each UTF-8 byte of ``s`` is decoded on its own as cp1252, so 'ò' (C3 B2) becomes 'Ã²' and 'µ' (C2 B5) 'Âµ', as in
        the context file's lab_microbiologia examples. The five bytes cp1252 leaves undefined (0x81, 0x8D, 0x8F, 0x90,
        0x9D) are kept as the code point of the same number. Only one round of encoding: the triple-encoded variants the
        context mentions ('ÃÂ²') are not produced. None, pure-ASCII text and runs with ``cfg.mojibake`` off are returned
        unchanged. Applied by clinical.py to micro.method_descr / result_text and lab_microbiologia.method_descr /
        micro_descr / result (README "Rarezas documentadas").
        """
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
        """DataNex's own diagnosis reference number for an ICD code: 1, 2, 3... in order of first use in the run.

        runtime/grow.py preloads ``diag_refs`` with the base data's code -> diag_ref map so new codes continue the series.
        """
        if code not in self.diag_refs:
            self.diag_refs[code] = len(self.diag_refs) + 1
        return self.diag_refs[code]

    def when(self, day, kind="ed"):
        """Time of day for an event on `day` (datetime at 00:00).

        Adds an hour (kind "ed": weighted by ``ED_HOUR_W``; any other kind: uniform 8-16) plus 0-59 minutes and
        0-59 seconds to ``day``. It does not reset ``day`` to midnight: sample_time passes midnights, but sample_events
        passes datetimes with a random time of day for deliveries and outpatient visits, so for those the result can
        roll into the next day and the hour profile is not the ED_HOUR_W shape (delivery start hours come out roughly
        uniform over the day; outpatient visits are re-timed later by process_am anyway).
        """
        if kind == "ed":
            h = self.choice_w(list(range(24)), ED_HOUR_W)
        else:
            h = self.r.randint(8, 16)
        return day + H(h) + M(self.r.randint(0, 59)) + dt.timedelta(seconds=self.r.randint(0, 59))

    def weekday_day(self, day):
        """``day`` moved forward to the next Monday if it falls on a Saturday or Sunday (time of day unchanged)."""
        while day.weekday() >= 5:
            day += D(1)
        return day

    # ------------------------------------------------------------- patients
    def make_patient(self, age=None, birth=None, sex=None, pid=None):
        """Create one patient with demographics, chronic conditions, body size, baselines and a background death date.

        age: age in years at ``cfg.start`` (float); birth: date of birth (``dt.date``, takes precedence over ``age``);
        with neither, the age is drawn from the population pyramid below. sex: 1/2/3/-1, drawn when not given.
        pid: patient_ref to use (falsy -> a new ``uid("p")``; no caller passes it).
        Returns the ``Patient``; it is NOT appended to ``self.patients`` and no row is emitted (``emit_patient`` does
        that). Consumes RNG draws and one patient id. Callers: ``run`` (initial population), inpatient.newborn and
        runtime/grow.py, which both reset ``death`` afterwards.
        A given ``sex`` is still replaced by 3 or -1 with probability 1.2 % (the draw below runs for every patient), so
        ``make_patient(sex=2)`` returns sex 3 or -1 for about 1 in 90 calls (115 + 112 of 20,000 in a test run).
        """
        r = self.r
        p = Patient()
        p.pid = pid or self.uid("p")
        if birth is None:
            if age is None:
                # population pyramid at cfg.start: (age band in years, weight). Ages are uniform inside a band, and the
                # bands do not touch (uniform(0, 17) then uniform(18, 39)...), so nobody is 17-18, 39-40, 64-65 or 79-80
                # years old at cfg.start.
                band = self.choice_w([(0, 17), (18, 39), (40, 64), (65, 79), (80, 96)], [0.10, 0.22, 0.33, 0.21, 0.14])
                age = r.uniform(*band)
            # date - timedelta ignores the fractional day, so this floors to whole days
            birth = self.cfg.start - D(age * 365.25)
        p.birth = birth
        p.sex = sex or (1 if r.random() < 0.49 else 2)  # the draw only happens when no sex is given
        if r.random() < 0.012:  # 1.2 % "other" (3) or "not reported in SAP" (-1), half each; overrides a given sex
            p.sex = 3 if r.random() < 0.5 else -1
        a = (self.cfg.start - p.birth).days / 365.25  # age at cfg.start; negative for a newborn born later in the run
        p.nation = self.choice_w(NATIONS, [n[2] for n in NATIONS])[0]
        # chronic conditions
        # Iterates catalogs.CHRONIC in its insertion order; each condition is drawn once, independently except for the
        # two interactions below, which only see the conditions already drawn earlier in that order.
        p.chronic = set()
        for key, (_s, _d, _i, _id, base_age, prev80, male_bias, _sp) in C.CHRONIC.items():
            if a < base_age:
                continue
            # prevalence curve: 0 at base_age, prev80 at age 80, rising as ((a - base_age)/(80 - base_age))^1.2 and
            # capped at 1.4 * prev80 for the oldest ages
            pr = prev80 * min(1.4, ((a - base_age) / (80 - base_age)) ** 1.2)
            # sex bias split symmetrically: men x sqrt(bias), everyone else (women, sex 3 and -1) / sqrt(bias)
            pr *= math.sqrt(male_bias) if p.sex == 1 else 1 / math.sqrt(male_bias)
            if key == "CKD" and ({"DM2", "HTN"} & p.chronic):
                pr *= 1.6
            # CAD comes after HF in catalogs.CHRONIC, so when HF is drawn p.chronic cannot contain CAD yet: only HTN
            # triggers this multiplier.
            if key == "HF" and ({"HTN", "CAD"} & p.chronic):
                pr *= 1.8
            if key == "CANCER":
                pr *= 0.6
            if r.random() < min(pr, 0.9):  # no condition is drawn with more than 90 % probability
                p.chronic.add(key)
        self.set_body(p, a)  # may add OBES from the BMI
        self.set_baselines(p)
        p.death = self.sample_death(p)
        p.busy = self.start
        p.seen_spec = set()
        p.mdr = False
        # (ABO group, Rh) reported by clinical.emit_lab_set as LAB1111 / LAB1112. Same values and weights as
        # catalogs.CATEGORICAL_LABS, which keeps its own copy that the generator does not read.
        p.abo = (self.choice_w(["A", "B", "AB", "0"], [0.40, 0.10, 0.04, 0.46]), self.choice_w(["Positiu", "Negatiu"], [0.85, 0.15]))
        return p

    def set_body(self, p, a):
        """Set ``p.height`` (cm) and ``p.weight`` (kg) for age ``a`` (years at cfg.start); add OBES when adult BMI >= 30.

        Adults (a >= 18): height N(176 men / 163 everyone else, 7) clipped to 145-205 cm, independent of age; BMI
        N(27.5, 4.6) clipped to 16.5-52, then +3 for DM2 (added after the clip). Children: height = adult mean x a growth
        fraction interpolated on the age knots below, + N(0, 3) cm; BMI interpolated on the same knots + N(0, 1.5).
        A newborn (a < 0) is treated as age 0 (about 47-51 cm, 3.5-4.5 kg). Body size is never updated as the patient
        ages. The OBES chronic draw in make_patient is independent of this BMI, so a patient can carry OBES with a
        BMI below 30 (112 of 524 OBES patients in a 1500-patient run).
        """
        if a >= 18:
            h = self.norm(176 if p.sex == 1 else 163, 7, 145, 205)
            bmi = self.norm(27.5, 4.6, 16.5, 52) + (3 if "DM2" in p.chronic else 0)
        else:
            ages = [0, 1, 2, 5, 10, 14, 17, 18]  # interpolation knots (years) for the two curves below
            frac = float(np.interp(max(a, 0), ages, [0.29, 0.44, 0.52, 0.64, 0.80, 0.95, 0.99, 1.0]))  # share of adult height
            h = (176 if p.sex == 1 else 163) * frac + self.norm(0, 3)
            bmi = float(np.interp(max(a, 0), ages, [16.5, 17, 16, 15.5, 17, 20, 21.5, 22])) + self.norm(0, 1.5)
        p.height = round(h, 0)
        p.weight = round(bmi * (h / 100) ** 2, 1)  # from the unrounded height
        if bmi >= 30 and a >= 18:
            p.chronic.add("OBES")

    def set_baselines(self, p):
        """Set ``p.base`` (lab key -> baseline in catalogs.LABS units) and ``p.vbase`` (vital key -> baseline).

        Labs: N(mean, sd) clipped to [lo, hi] from catalogs.LABS, then shifted by condition:
        CKD creatinine N(1.7, 0.4) clipped 1.1-3.2 mg/dL, urea = 28 x creatinine + N(0, 6) mg/dL (unclipped),
        haemoglobin -1.2 g/dL; DM2 glucose N(150, 30) clipped 80-320 mg/dL and HbA1c in mmol/mol; HF NT-proBNP
        N(900, 600) clipped 150-5000 pg/mL; OBES CRP +3 mg/L; women (sex 2 only) haemoglobin -1.3 g/dL and creatinine
        x 0.82. The sex adjustment runs after the CKD draw, so a woman with CKD can have a baseline creatinine down to
        0.90 mg/dL, while her urea keeps the unscaled creatinine.
        Vitals: TAS (systolic, mmHg) N(125, +12 with HTN, 11) clipped 95-175; TAD N(76, 7) 50-105; FC (bpm) N(76, +4 with
        AF, 8) 52-105; TEMP N(36.5, 0.2) degrees C, unclipped; PULSIOX (%) N(97, -3 with COPD, 1) 88-100; FR (rpm)
        N(16, 1.5) 11-22. These are the "calm day" values: clinical.emit_lab_set / vitals_set move them towards a
        module's peak in proportion to severity and add measurement noise.
        """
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
        """Background (non-event) mortality: Gompertz hazard, inflated by comorbidity.

        Walks from ``self.start`` in 365-day steps while before ``self.end``. Yearly hazard at the age reached:
        1.2e-5 x exp(0.095 x min(age, 100)) x (1 + 0.18 x number of chronic conditions), doubled with CANCER; below age 40
        a flat 0.0002/year replaces it (comorbidity and cancer then play no part). The death happens in a step with
        probability 1 - exp(-hazard), on a uniform day 0-364 of that step, so it can fall after ``self.end`` (censored:
        ``finish`` writes no exitus row). Returns a datetime or None. Uses the chronic set at creation. For a patient born
        after ``self.start`` the walk still starts at ``self.start`` (age clamped to 0); both such callers
        (inpatient.newborn, runtime/grow.py) overwrite the result with None.
        """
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
        """Emit the patient's ``demographics`` row and one open ``health_issues`` row per chronic condition at creation.

        demographics: nationality from ``p.nation``; health_area uniform over HEALTH_AREAS; postcode 92 % Barcelona-style
        "08001".."08045", otherwise any 5-digit string "01000".."52999"; load_date = ``load_cap``.
        health_issues: no episode, no end; start date uniform between max(birth + base_age years, cfg.start - 25 years)
        and ``self.start`` (truncated to midnight), or exactly ``self.start`` when that earliest date is not before it
        (e.g. OBES added from the BMI to a patient younger than its base_age of 30); ou_med_ref from the condition's
        specialty. Conditions are emitted in sorted key order. Does not register the patient in ``self.patients``.
        """
        nat = next(n for n in NATIONS if n[0] == p.nation)
        self.add("demographics", patient_ref=p.pid, birth_date=p.birth, sex=p.sex, natio_ref=nat[0], natio_descr=nat[1],
                 health_area=self.r.choice(HEALTH_AREAS),
                 # the conditional is evaluated first (r.random()), then the chosen randint
                 postcode="08%03d" % self.r.randint(1, 45) if self.r.random() < 0.92 else "%05d" % self.r.randint(1000, 52999),
                 load_date=self.load_cap)
        for key in sorted(p.chronic):
            sn, sd = C.CHRONIC[key][0], C.CHRONIC[key][1]
            a0 = C.CHRONIC[key][4]  # base_age: the condition cannot start before this age
            # onset no earlier than base_age and no earlier than 25 years before the period starts
            earliest = dt.datetime.combine(max(p.birth + D(a0 * 365.25), self.cfg.start - D(25 * 365.25)), dt.time(0))
            st = earliest + (self.start - earliest) * self.r.random() if earliest < self.start else self.start
            self.add("health_issues", patient_ref=p.pid, episode_ref=None, snomed_ref=sn, snomed_descr=sd,
                     ou_med_ref=C.SPECIALTIES[C.CHRONIC[key][7]][0], start_date=st.replace(hour=0, minute=0, second=0, microsecond=0),
                     end_date=None, end_motive=None, load_date=self.load_cap)

    def add_chronic(self, p, key, ep, t):
        """Record a chronic condition acquired during the run (called by inpatient.after_stay via ``NEW_CHRONIC``).

        No-op if ``p`` already has ``key``. Otherwise adds it to ``p.chronic`` (later outpatient specialty choice, home
        medication and coding see it; the already-sampled event list does not) and appends an open ``health_issues``
        row linked to episode ``ep``, starting at midnight of ``t`` (the admission start).
        """
        if key in p.chronic:
            return
        p.chronic.add(key)
        sn, sd, *_ = C.CHRONIC[key]
        self.add("health_issues", patient_ref=p.pid, episode_ref=ep, snomed_ref=sn, snomed_descr=sd,
                 ou_med_ref=C.SPECIALTIES[C.CHRONIC[key][7]][0], start_date=t.replace(hour=0, minute=0, second=0, microsecond=0),
                 end_date=None, end_motive=None, load_date=self.load(t))

    # ------------------------------------------------------------- event sampling
    def sample_events(self, p):
        """All candidate events of patient ``p`` for the whole period: a list of (datetime, name) sorted by time.

        ``name`` is a key of ``MODULES`` (acute, elective surgery or delivery) or "am_visit" (an outpatient block).
        Sampled once per patient, up front, from the chronic set and sex at creation and the age at the middle of each
        calendar year. ``run`` later drops the events that fall after death or while the patient is busy.
        Per calendar year, inside the window [ys, ye] clipped to [start, end - 45 days]:
        * every module with inc70 > 0 whose age range contains the mid-year age: probability
          lam = inc70/1000 x exp(k x (min(age, 100) - 70)) x rate_scale x product of risk[c] over the chronic conditions
          x sex_w[sex] x (fraction of the year covered; for covid: of the year's overlap with COVID_WINDOW).
          Up to 3 events: draw with probability min(lam, 0.6), multiply lam by 0.6 after each success, stop at the first
          failure. lam is used as a probability, so the expected count is below a Poisson mean of lam.
        * a delivery for women (sex 2 only) aged 17-45: probability 0.055 x 2.2 x frac x exp(-((age - 32)/6)^2 / 2) x
          rate_scale (0.121 per full year at age 32), at most one per calendar year and with no spacing rule relative
          to the previous delivery (two deliveries 87 days apart occur in a 1500-patient run); 27 % caesarean.
        * outpatient blocks: repeated draws with probability min(lam_am, 0.8), lam_am starting at
          (0.25 + 0.55 x number of chronic conditions) x frac and multiplied by 0.78 after each success.
        Patients not yet born at mid-year are skipped. Consumes RNG draws in a fixed order (years, then modules in
        MODULES order, then delivery, then outpatient).
        """
        r = self.r
        ev = []
        y0, y1 = self.cfg.start.year, self.cfg.end.year
        for year in range(y0, y1 + 1):
            ys = max(self.start, dt.datetime(year, 1, 1))
            ye = min(self.end - D(45), dt.datetime(year, 12, 31, 23, 59))  # nothing starts in the last 45 days
            if ye <= ys:
                continue
            frac = (ye - ys).days / 365.25  # whole days only: a full year gives 364/365.25
            mid = ys + (ye - ys) / 2
            age = p.age_at(mid)
            if age < 0:
                continue
            for name, m in MODULES.items():
                lo, hi = m["age"]
                if m["inc70"] <= 0 or not (lo <= age <= hi):  # inc70 <= 0: the two birth modules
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
                    if t:  # None when sample_time rejected 60 candidates; the attempt still counts
                        ev.append((t, name))
                    n += 1
                    lam *= 0.6
            # births
            # Gaussian fertility bump centred at 32 years (sd 6). The base passed to when() has a random time of day.
            if p.sex == 2 and 17 <= age <= 45 and r.random() < 0.055 * frac * math.exp(-((age - 32) / 6) ** 2 / 2) * 2.2 * self.cfg.rate_scale:
                nm = "birth_cesarean" if r.random() < 0.27 else "birth_vaginal"
                ev.append((self.when(ys + D(r.uniform(0, (ye - ys).days)), "ed"), nm))
            # outpatient follow-up
            # The event time only orders the queue: process_am re-times the visit to 08:00-16:59 of that day.
            lam_am = (0.25 + 0.55 * len(p.chronic)) * frac
            while r.random() < min(lam_am, 0.8):
                ev.append((self.when(self.weekday_day(ys + D(r.uniform(0, (ye - ys).days))), "am"), "am_visit"))
                lam_am *= 0.78
        ev.sort(key=lambda x: x[0])  # stable: events at the same instant keep their sampling order
        return ev

    def sample_time(self, m, window):
        """Start datetime for one event of module ``m`` inside ``window`` = (a, b), or None after 60 rejected tries.

        covid: one of COVID_WAVES (uniform) + N(0, 28 days), kept only if inside the window; other modules: uniform in
        the window. winter seasonality: dates in December-March always kept, other months kept with probability
        0.55/1.7 (about 0.32), i.e. roughly 3x the monthly density in winter. The count of events was already decided by
        sample_events; this only places them. Time of day: elective modules 07:00-07:59 on a weekday (a weekend date
        moves to Monday, which can push it up to 2 days past the window); the rest the ED hour profile (``when``).
        """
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
        """Simulate the whole population and fill ``self.t``; the entry point used by ``generator.generate``.

        1. Create ``cfg.n_patients`` patients and emit their demographics/health_issues (all patients first, so these
           rows come before any episode).
        2. Patient by patient, process that patient's events in time order from a heap of (time, seq, name, payload);
           ``seq`` is unique, so ties never compare payloads, and follow-ups pushed during processing
           (``schedule_followup``) join the same heap. An event is dropped (not postponed) when it starts before
           ``p.busy`` (inside a previous stay or outpatient block), after ``end - 45 days`` or at/after the death; an
           acute event is also dropped when death falls within the next 36 hours. Because an outpatient block keeps
           ``p.busy`` up to its last visit (up to ~80 days), acute events in between are lost as well (136 acute events
           dropped this way against 2,884 processed in an 800-patient run).
           "am_visit" -> ``process_am`` (blocking); "followup" -> ``process_am`` with the given specialty/reason,
           single visit, non-blocking; anything else -> ``InpatientMixin.process_acute`` (counted in ``mod_count``).
        3. ``finish``.
        Newborns created during step 2 are emitted directly by inpatient.newborn and never get a timeline of their own.
        """
        for _ in range(self.cfg.n_patients):
            p = self.make_patient()
            self.patients.append(p)
            self.emit_patient(p)
        for p in list(self.patients):
            heap = [(t, i, name, None) for i, (t, name) in enumerate(self.sample_events(p))]
            heapq.heapify(heap)
            self.cur_heap, self.seq = heap, len(heap)  # seq continues after the initial indices for pushed follow-ups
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
        """Queue an outpatient follow-up visit at ``t`` for the patient being processed (inpatient.after_stay).

        spec: SPECIALTIES key (must be in OUTPATIENT_LOC), reason: (ICD-10, description) for the class A diagnosis.
        Pushes into ``self.cur_heap``, which only exists inside ``run`` (runtime/grow.py sets an empty one, so its
        follow-ups are never processed). A follow-up after ``end - 45 days`` is dropped by ``run``.
        """
        self.seq += 1
        heapq.heappush(self.cur_heap, (t, self.seq, "followup", (spec, reason)))

    def finish(self):
        """Emit the run-level rows: ``exitus`` and the ``dic_lab_loinc`` dictionary table.

        exitus: one row per initial patient whose death is on or before ``self.end`` (date only, load_date = load_cap).
        Deaths after the period are censored. Newborns are not in ``self.patients`` and never die in the simulation.
        dic_lab_loinc: the exported DataNex dictionary (``dicc/dic_lab_loinc/dic_lab_loinc_descr.csv``, cells
        whitespace-normalised by dictionaries._clean), in file order, without exact repeats of the 4 columns.
        """
        for p in self.patients:
            if p.death and p.death <= self.end:
                self.add("exitus", patient_ref=p.pid, exitus_date=p.death.date(), load_date=self.load_cap)
        # the dictionary table ships the real DataNex content, not a subset of the parameters used
        # (5,115 data rows in the export, 5,114 after dropping the verbatim repeat; some lab_sap_ref values legitimately
        # appear twice with different LOINC codes, which is why validate.py keys this table on (lab_sap_ref, loinc_code))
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
        """Emit one outpatient (AM) episode for patient ``p`` around the event time ``t`` (datetime).

        spec: SPECIALTIES key of the clinic; None -> 85 % the specialty of one of the patient's chronic conditions
        (uniform among them), otherwise uniform among MIN/CAR/NML/DIG/TRA/END. reason: (ICD-10, description) of the visit;
        when ``spec`` is None it defaults to the chosen condition's code, or R53.83 "Otros tipos de fatiga". When a
        ``spec`` is given a ``reason`` must be given too (all callers do).
        block: True (an "am_visit" event) -> 1 + Bernoulli(0.28) + Bernoulli(0.08) visits, each 3-40 days after the
        previous one, and ``p.busy`` is moved to the last visit; False (follow-ups, the elective pre-surgery
        registration visit) -> a single visit and ``p.busy`` untouched.
        Rows: ``episodes`` (type AM, start = first visit, end = last visit, as the context describes AM end_date);
        ``encounters`` per visit (PV the first time this patient sees this specialty, VS otherwise) with a matching
        visit_first / visit_next provision and, 15 % of the time, a nurse visit 30 min later; ``diagnostics`` class A,
        catalog 13 (CIE10 Outpatients), poa '-', dated at the last visit, plus each chronic condition of this specialty
        with probability 0.25; an oncology day-hospital encounter (HD/UAC/FIMP, the context's example) for cancer
        patients seen in ONC (40 %); an outpatient lab set 55 % of the time; ECG (CAR, 40 %), spirometry (NML, 30 %) and
        anthropometry (30 %).
        Timing: the first visit is re-timed to 08:00-16:59 of the event's calendar day (moved to Monday from a weekend).
        That can be earlier than ``t`` itself, so it is neither rechecked against ``p.busy`` nor against death; a visit can
        therefore start inside a stay that ended later the same day (4 of 14,474 AM episodes in a 1500-patient run).
        ``replace`` keeps the microseconds of ``t``; the writer drops them.
        Returns (episode_ref, datetime of the last visit), or None when the patient is already dead at ``t``.
        """
        r = self.r
        if p.death and t >= p.death:
            return None
        ch = sorted(p.chronic)
        if spec is None:
            key = r.choice(ch) if ch and r.random() < 0.85 else None  # the 0.85 draw only happens if there is a condition
            spec = C.CHRONIC[key][7] if key else r.choice(["MIN", "CAR", "NML", "DIG", "TRA", "END"])
            reason = reason or (key and (C.CHRONIC[key][2], C.CHRONIC[key][3])) or ("R53.83", "Otros tipos de fatiga")
        t = self.weekday_day(t.replace(hour=0, minute=0, second=0)) + H(r.randint(8, 16)) + M(r.randint(0, 59))
        # parsed as 1 + ((a + b) if block else 0): blocks get 1-3 visits, non-blocking calls exactly 1
        n_vis = 1 + ((r.random() < 0.28) + (r.random() < 0.08) if block else 0)
        times = [t]
        for _ in range(n_vis - 1):
            # next visit 3-40 days later, on a weekday, at a whole hour 08-16 (seconds/microseconds carried over)
            nxt = self.weekday_day((times[-1] + D(r.randint(3, 40))).replace(hour=0, minute=0)) + H(r.randint(8, 16))
            if p.death and nxt >= p.death:
                break
            times.append(nxt)
        n_vis = len(times)
        ep = self.uid("e")
        end = times[-1]
        self.add("episodes", patient_ref=p.pid, episode_ref=ep, episode_type_ref="AM", start_date=t, end_date=end, load_date=self.load(end))
        med, _d, _wl, _wd = C.SPECIALTIES[spec]
        loc = C.OUTPATIENT_LOC.get(spec, "CONS1")  # every specialty reaching here has an entry; "CONS1" is never used
        for i, tv in enumerate(times):
            first = spec not in p.seen_spec and i == 0
            p.seen_spec.add(spec)
            et = "PV" if first else "VS"  # encounter types "Primera vista" / "Vista sucesiva" of the context dictionary
            self.add("encounters", patient_ref=p.pid, episode_ref=ep, date=tv, load_date=self.load(tv), ou_med_ref=med, ou_loc_ref=loc,
                     encounter_type=et, agen_ref=None, act_type_ref=None)
            self.provision(p, ep, "visit_first" if first else "visit_next", tv, med, exec_unit=loc)
            if r.random() < 0.15:
                self.provision(p, ep, "visit_nurse", tv + M(30), med, exec_unit=loc)
        self.diag_row(p, ep, reason[0], reason[1], "A", "-", 13, end)
        for key in sorted(p.chronic):
            if r.random() < 0.25 and C.CHRONIC[key][7] == spec:  # the draw happens for every condition, matching or not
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
            # drawn 0-6 days and 0-3 hours before the first visit and attached to this episode, so extrac_date usually
            # precedes the episode start; it can fall before cfg.start or inside an earlier stay. Severity 0, no peaks:
            # the values are the patient's baselines plus noise, without care_level_ref.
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
