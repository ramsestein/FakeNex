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
  ``self.load_cap = self.end + 2 days``. ``SimBase.__init__`` rejects ``cfg.start > cfg.end`` (ValueError).
* Ages are measured at ``cfg.start`` when a patient is created and at the middle of each calendar year when events are
  sampled. The chronic set drawn at creation drives event rates for the whole period; conditions acquired later
  (``add_chronic``) only affect what is emitted afterwards (coding, home medication, outpatient specialty).
* Children grow: ``run`` refreshes the height and weight of patients younger than 18 at creation before each of their
  events (``update_body``); adults keep the body size drawn at creation.
* Outpatient blocks never hide acute events: ``process_am`` looks at the patient's queued events and ends the block
  before the next acute one (``next_acute``), so ``p.busy`` set by a block can only make ``run`` drop other outpatient
  events, not acute ones; outpatient visits are also never placed inside a stay or after the death.
"""
import datetime as dt
import heapq
import math
import random
from collections import defaultdict
from dataclasses import dataclass
from statistics import NormalDist

import numpy as np

from . import catalogs as C
from .terminology import sctid
from . import dictionaries as DICT
from .modules import MODULES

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
#   inc70=0, k=0   -> sample_events skips them in the generic per-module loop; deliveries come from its own birth draw
#                     (women aged 17-45, at most one per calendar year and at least 365 days after the previous one).
#   age=(14, 50)   -> not read by sample_events (which uses 17-45); runtime/grow.py draws the mother's age from it.
#   mode="direct"  -> admitted straight to the obstetric ward, without an ED episode. inpatient.process_acute writes the
#                     ST row of the admission's adm_disch with ADM_MOTIVES["birth"] (13 "Nacimiento"; the END row is
#                     exitus / voluntary / transfer_out / home as for any stay), draws the birth time once (t_birth:
#                     10-35 min after the caesarean incision, or 3-9 h after a vaginal-delivery admission and no later
#                     than 30 min before its end) and then calls inpatient.newborn, whose HOSP_RN episode starts at
#                     t_birth with the same "birth" ST motive. The newborn is created whatever happens to the mother.
#   surgery        -> "cesarean" makes the stay HOSP_IQ with surgery/surgery_team/surgery_timestamps rows; vaginal births
#                     are HOSP (hah=0.0, so never HAH). The vaginal module emits one ICD-10-PCS procedure at place_ref
#                     "6" (Bloque obstétrico), dated at t_birth, the same instant as the newborn's birth; the caesarean
#                     module emits no `procedures` row (the operation only exists in the surgery tables). A caesarean
#                     that could not end before the stay does (background death or end of the window) is cancelled by
#                     process_acute: the stay is then HOSP and the newborn is coded as a vaginal birth (Z38.00).
#   los            -> (mean, sd) in days of the lognormal length of stay. inpatient.process_acute does not apply its age
#                     factor (1 + 0.012 x (age - 70)) to mode "direct", since it would be 0.40-0.70 for mothers aged
#                     20-45 and halve these stays: the drawn length is used as is, with the common 0.5-day floor and
#                     x0.75 for an in-hospital death; a caesarean stay also lasts at least 32 h after OR entry, and any
#                     stay is cut at a background death (no earlier than 6 h after admission) and at the window end.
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
# This dict is the only source of that mapping (the module dicts of modules.py carry no such field).
NEW_CHRONIC = {"heart_failure": "HF", "ami": "CAD", "stroke": "CVA", "colorectal_ca": "CANCER", "copd_exac": "COPD", "af": "AF"}
# acute module -> (simulated SNOMED CT code: terminology.sctid items 201-207, description) of the time-limited health_issues
# row that inpatient.acute_problem writes
# for an admitted stay of that module (an ED visit without admission writes none; modules not listed write none), after
# the in-hospital death and after_stay are known. start = midnight of the admission day, end_motive "03". The end is
# midnight 20-60 days after discharge, or midnight of the day of death when the patient dies before that (in hospital,
# after discharge, or in a later stay: inpatient.close_acute_problems re-closes the patient's earlier rows); a closure
# after the end of the simulated window is not known at extraction, so end_date stays NULL. load_date follows end_date
# (or the discharge for an open row). Every code differs from the chronic-condition codes of catalogs.CHRONIC, so a
# snomed_ref has a single snomed_descr in health_issues: the acute stroke "Accidente cerebrovascular" (item 207) differs from
# the history of stroke (CHRONIC["CVA"], item 111, added after a survived stroke).
ACUTE_SNOMED = {"pneumonia": (sctid(201), "Neumonía"), "urosepsis": (sctid(202), "Infección del tracto urinario"),
                "covid": (sctid(203), "COVID-19"), "hip_fracture": (sctid(204), "Fractura de cuello de fémur"),
                "appendicitis": (sctid(205), "Apendicitis"), "ami": (sctid(206), "Infarto de miocardio"),
                "stroke": (sctid(207), "Accidente cerebrovascular")}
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
# Period in which the covid module can fire (sample_events) and in which inpatient.pcr_positive uses the 12 % positivity:
# 2020-03-01 00:00 to the last instant of 2022-06-30, both compared inclusively, so both end days are inside. Outside it
# the COVID-19 PCR of another module (pneumonia, COPD exacerbation) is never positive (pcr_positive makes no draw there),
# and inpatient.ed_episode does not even request it before the window starts (no COVID-19 PCR rows before 2020-03-01);
# after the window it is still requested and always negative. The covid module's own PCR is always positive
# (force_positive).
COVID_WINDOW = (dt.datetime(2020, 3, 1), dt.datetime(2022, 6, 30, 23, 59, 59, 999999))
# Chronic conditions whose prevalence is boosted by other conditions: key -> (conditions that trigger the boost, factor).
# make_patient draws every other condition first and these afterwards, so a trigger is seen wherever it sits in
# catalogs.CHRONIC (CAD is listed after HF). Triggers must not themselves be keys of this dict.
CHRONIC_BOOST = {"CKD": ({"DM2", "HTN"}, 1.6), "HF": ({"HTN", "CAD"}, 1.8)}
# Population pyramid at cfg.start: (age band in years, weight). Ages are uniform inside a band; the bands touch, so every age
# from 0 to 96 can be drawn.
AGE_BANDS = [((0, 18), 0.10), ((18, 40), 0.22), ((40, 65), 0.33), ((65, 80), 0.21), ((80, 96), 0.14)]
# Growth curves for patients younger than 18 (set_body / update_body): age knots in years, share of the adult mean height
# (176 cm men, 163 cm everyone else) and BMI at each knot; values between knots are interpolated linearly, ages past 18 keep
# the last value.
GROWTH_AGES = [0, 1, 2, 5, 10, 14, 17, 18]
GROWTH_HEIGHT = [0.29, 0.44, 0.52, 0.64, 0.80, 0.95, 0.99, 1.0]
GROWTH_BMI = [16.5, 17, 16, 15.5, 17, 20, 21.5, 22]
# Adult BMI: N(27.5, 4.6) clipped to 16.5-52; for a patient who drew OBES it is the same normal truncated to [30.1, 52]
# (30.1 so that the BMI recomputed from the rounded height and weight stays >= 30).
ADULT_BMI = NormalDist(27.5, 4.6)
# Minimum time between two deliveries of the same woman (birth-to-birth intervals under a year are very rare).
MIN_BIRTH_GAP = dt.timedelta(days=365)


@dataclass
class Config:
    """Parameters of one generation run (``cli.main`` builds it from the command line; tests and runtime/grow directly).

    n_patients: size of the initial population (int >= 0). Newborns of in-period deliveries are added on top, so
        ``demographics`` ends with more rows than this (``manifest.json`` calls it ``n_patients_initial``).
    start, end: first and last day of the simulated period (``dt.date``, both inclusive; ``end`` is taken up to 23:59).
        Ages at creation are measured at ``start``. ``SimBase.__init__`` raises ValueError when ``start > end``. No event
        starts in the last 45 days, so a period of 46 days or less has demographics and problem lists but no episodes.
    seed: seed of the single ``random.Random`` behind every draw.
    rate_scale: (>= 0) multiplies the per-year probability ``lam`` of every module that ``sample_events`` samples
        (``inc70 > 0``: the ED modules, COVID-19 and the two elective-surgery modules) and the per-year delivery
        probability. It does not touch outpatient blocks, post-discharge follow-ups, chronic prevalence, background
        mortality or what happens during an event. ``lam`` is used as a probability with caps, so the number of events is
        proportional to ``rate_scale`` only while ``lam`` is small: per patient, module and calendar year at most 3
        events (each drawn with probability ``min(lam, 0.6)``, ``lam`` x 0.6 after each one), deliveries at most one per
        year and 365 days apart. Large values therefore saturate instead of multiplying the counts.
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
    height: cm (whole number stored as float); weight: kg (1 decimal); the current body size, read by the emitters
    (anthropometry forms, rc weight, perfusion doses). growth: None for a patient created as an adult (height and weight
    then stay fixed), else (height z-score, BMI offset) from which ``SimBase.update_body`` recomputes height and weight at
    each event of a child.
    death: datetime of death or None; it may lie after ``cfg.end`` (then no exitus row is written). Set at creation by
    ``sample_death`` and moved earlier by in-hospital or post-discharge deaths (inpatient.py).
    busy: datetime until which the patient is occupied (end of the last stay or outpatient block); ``SimBase.run`` drops
    events that start before it (an outpatient block is always cut before the next acute event, see ``process_am``).
    base: lab key -> baseline value in ``catalogs.LABS`` units. vbase: vital key -> baseline value (``catalogs.VITALS``
    keys except FIO2). nation: natio_ref. seen_spec: specialties already visited (decides first visit "PV" vs follow-up
    "VS"). mdr: colonised by a multidrug-resistant organism (set by clinical.icu_screen; raises antibiogram resistance and
    the chance of meropenem). abo: (ABO group, Rh) strings reported as LAB1111/LAB1112.
    """
    __slots__ = ("pid", "birth", "sex", "chronic", "height", "weight", "growth", "death", "busy", "base", "vbase", "nation",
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
        Raises ValueError, before any draw, when ``cfg.start > cfg.end``, ``cfg.n_patients < 0`` or ``cfg.rate_scale < 0``.
        """
        if cfg.start > cfg.end:
            raise ValueError("Config.start (%s) is after Config.end (%s)" % (cfg.start, cfg.end))
        if cfg.n_patients < 0 or cfg.rate_scale < 0:
            raise ValueError("Config.n_patients and Config.rate_scale must be >= 0 (got %r, %r)" % (cfg.n_patients, cfg.rate_scale))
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
        micro_descr / result (README "Documented quirks").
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
    def make_patient(self, age=None, birth=None, sex=None):
        """Create one patient with demographics, chronic conditions, body size, baselines and a background death date.

        age: age in years at ``cfg.start`` (float); birth: date of birth (``dt.date``, takes precedence over ``age``);
        with neither, the age is drawn from the population pyramid ``AGE_BANDS``. sex: demographics code (1/2/3/-1); a
        given sex is used as is. Only when it is None is it drawn: 1.2 % "other" (3) or "not reported in SAP" (-1), half
        each, otherwise 1 (49 %) or 2.
        Returns the ``Patient`` with a new ``uid("p")``; it is NOT appended to ``self.patients`` and no row is emitted
        (``emit_patient`` does that). Consumes RNG draws and one patient id. Callers: ``run`` (initial population),
        inpatient.newborn and runtime/grow.py, which both reset ``death`` afterwards.
        """
        r = self.r
        p = Patient()
        p.pid = self.uid("p")
        if birth is None:
            if age is None:
                band = self.choice_w([b for b, _w in AGE_BANDS], [w for _b, w in AGE_BANDS])
                age = r.uniform(*band)
            # date - timedelta ignores the fractional day, so this floors to whole days
            birth = self.cfg.start - D(age * 365.25)
        p.birth = birth
        if sex is None:
            if r.random() < 0.012:
                sex = 3 if r.random() < 0.5 else -1
            else:
                sex = 1 if r.random() < 0.49 else 2
        p.sex = sex
        a = (self.cfg.start - p.birth).days / 365.25  # age at cfg.start; negative for a newborn born later in the run
        p.nation = self.choice_w(NATIONS, [n[2] for n in NATIONS])[0]
        # chronic conditions: each drawn once, independently except for the boosts of CHRONIC_BOOST. Pass 1 draws the
        # conditions without a boost in catalogs.CHRONIC order, pass 2 the boosted ones (CKD, HF, in catalogs order),
        # so each boost sees all of its triggers whatever their position in the catalogue.
        p.chronic = set()
        for boosted in (False, True):
            for key, (_s, _d, _i, _id, base_age, prev80, male_bias, _sp) in C.CHRONIC.items():
                if (key in CHRONIC_BOOST) != boosted or a < base_age:
                    continue
                # prevalence curve: 0 at base_age, prev80 at age 80, rising as ((a - base_age)/(80 - base_age))^1.2 and
                # capped at 1.4 * prev80 for the oldest ages
                pr = prev80 * min(1.4, ((a - base_age) / (80 - base_age)) ** 1.2)
                # sex bias split symmetrically: men x sqrt(bias), everyone else (women, sex 3 and -1) / sqrt(bias)
                pr *= math.sqrt(male_bias) if p.sex == 1 else 1 / math.sqrt(male_bias)
                if boosted and (CHRONIC_BOOST[key][0] & p.chronic):
                    pr *= CHRONIC_BOOST[key][1]  # CKD x1.6 with DM2 or HTN, HF x1.8 with HTN or CAD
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
        # (ABO group, Rh) reported by clinical.emit_lab_set as LAB1111 / LAB1112, drawn with the values and weights of
        # catalogs.CATEGORICAL_LABS (group first, then Rh).
        p.abo = tuple(self.choice_w(vals, w) for _ref, _descr, _loinc, vals, w in C.CATEGORICAL_LABS)
        return p

    def set_body(self, p, a):
        """Set ``p.height`` (cm), ``p.weight`` (kg) and ``p.growth`` for age ``a`` (years at cfg.start).

        Adults (a >= 18, ``p.growth`` None, body size fixed for the run): height N(176 men / 163 everyone else, 7) clipped
        to 145-205 cm, independent of age; BMI N(27.5, 4.6) clipped to 16.5-52, or, when OBES was drawn in make_patient,
        the same normal truncated to [30.1, 52] (``ADULT_BMI``); then +3 for DM2. The weight is computed from the rounded
        height, and OBES is added when the BMI recomputed from the stored height and weight is >= 30. So for adults OBES
        and a stored BMI >= 30 always go together.
        Children (a < 18; a newborn, a < 0, is treated as age 0): two per-patient draws, a height z-score z ~ N(0, 1) and a
        BMI offset ~ N(0, 1.5), stored in ``p.growth``; ``child_body`` turns them into height and weight at any age, so
        ``update_body`` can make the child grow. No OBES is derived for children.
        """
        if a >= 18:
            p.growth = None
            h = self.norm(176 if p.sex == 1 else 163, 7, 145, 205)
            if "OBES" in p.chronic:
                lo, hi = ADULT_BMI.cdf(30.1), ADULT_BMI.cdf(52)
                bmi = ADULT_BMI.inv_cdf(lo + (hi - lo) * self.r.random())
            else:
                bmi = self.norm(27.5, 4.6, 16.5, 52)
            bmi += 3 if "DM2" in p.chronic else 0
            p.height = round(h, 0)
            p.weight = round(bmi * (p.height / 100) ** 2, 1)
            if p.weight / (p.height / 100) ** 2 >= 30:
                p.chronic.add("OBES")
        else:
            p.growth = (self.r.gauss(0, 1), self.norm(0, 1.5))
            self.child_body(p, a)

    def child_body(self, p, a):
        """Set the height and weight of a patient with ``p.growth`` for age ``a`` (years; < 0 is treated as 0).

        Height = adult mean (176 cm men, 163 cm everyone else) x ``GROWTH_HEIGHT`` share at that age x (1 + 0.04 z), i.e.
        the child keeps its height percentile and ends near N(adult mean, 7 cm) at 18; BMI = ``GROWTH_BMI`` at that age +
        the patient's offset; weight from the rounded height. After 18 both stay at their 18-year values. No draws.
        """
        z, bmi_dev = p.growth
        a = max(a, 0)
        h = (176 if p.sex == 1 else 163) * float(np.interp(a, GROWTH_AGES, GROWTH_HEIGHT)) * (1 + 0.04 * z)
        bmi = float(np.interp(a, GROWTH_AGES, GROWTH_BMI)) + bmi_dev
        p.height = round(h, 0)
        p.weight = round(bmi * (p.height / 100) ** 2, 1)

    def update_body(self, p, t):
        """Bring the body size of a growing patient up to datetime ``t`` (``run`` calls it before each event).

        Patients created as children (``p.growth`` set) get the height and weight of their age at ``t``; adults are left
        unchanged. No random draws, so it does not alter the RNG stream.
        """
        if p.growth is not None:
            self.child_body(p, p.age_at(t))

    def set_baselines(self, p):
        """Set ``p.base`` (lab key -> baseline in catalogs.LABS units) and ``p.vbase`` (vital key -> baseline).

        Labs: N(mean, sd) clipped to [lo, hi] from catalogs.LABS; women (sex 2 only) then get haemoglobin -1.3 g/dL and
        creatinine x 0.82. Then shifted by condition: CKD replaces creatinine with N(1.7 f, 0.4 f) clipped to
        [1.1, 3.2 f] mg/dL, with f = 0.82 for women and 1 otherwise (so a CKD creatinine is never below 1.1 mg/dL, whatever
        the sex), sets urea = 28 x that creatinine + N(0, 6) mg/dL (unclipped) and takes haemoglobin -1.2 g/dL; DM2
        glucose N(150, 30) clipped 80-320 mg/dL and HbA1c in mmol/mol; HF NT-proBNP N(900, 600) clipped 150-5000 pg/mL;
        OBES CRP +3 mg/L.
        Vitals: the population mean is catalogs.VITALS's ``mean`` field (TAS 125, TAD 76, FC 76, TEMP 36.5, PULSIOX 97,
        FR 16), shifted +12 mmHg TAS with HTN, +4 bpm FC with AF and -3 % PULSIOX with COPD; between-patient sd and clip:
        TAS 11, 95-175; TAD 7, 50-105; FC 8, 52-105; TEMP 0.2, unclipped; PULSIOX 1, 88-100; FR 1.5, 11-22. These are
        the "calm day" values: clinical.emit_lab_set / vitals_set move them towards a module's peak in proportion to
        severity and add measurement noise (the VITALS sd).
        """
        base = {}
        for key, (_ref, _d, _u, _l, mean, sd, lo, hi, _dec, _g) in C.LABS.items():
            base[key] = self.norm(mean, sd, lo, hi)
        f = 0.82 if p.sex == 2 else 1.0  # women's creatinine factor
        if p.sex == 2:
            base["hb"] -= 1.3
            base["crea"] *= f
        if "CKD" in p.chronic:
            base["crea"] = self.norm(1.7 * f, 0.4 * f, 1.1, 3.2 * f)
            base["urea"] = base["crea"] * 28 + self.norm(0, 6)
            base["hb"] -= 1.2
        if "DM2" in p.chronic:
            base["glu"] = self.norm(150, 30, 80, 320)
            base["hba1c"] = self.norm(56.3, 9.8, 36.8, 96.7)  # mmol/mol (IFCC): 7.3 % +/- 0.9 %, 5.5-11 %
        if "HF" in p.chronic:
            base["ntbnp"] = self.norm(900, 600, 150, 5000)
        if "OBES" in p.chronic:
            base["crp"] += 3
        p.base = base
        mean = {k: v[3] for k, v in C.VITALS.items()}  # (rc_sap_ref, descr, units, mean, sd, lo, hi, decimals)
        vb = {"TAS": self.norm(mean["TAS"] + (12 if "HTN" in p.chronic else 0), 11, 95, 175),
              "TAD": self.norm(mean["TAD"], 7, 50, 105),
              "FC": self.norm(mean["FC"] + (4 if "AF" in p.chronic else 0), 8, 52, 105), "TEMP": self.norm(mean["TEMP"], 0.2),
              "PULSIOX": self.norm(mean["PULSIOX"] - (3 if "COPD" in p.chronic else 0), 1, 88, 100),
              "FR": self.norm(mean["FR"], 1.5, 11, 22)}
        p.vbase = vb

    def sample_death(self, p):
        """Background (non-event) mortality: Gompertz hazard, inflated by comorbidity at every age.

        Walks in 365-day steps from ``self.start`` (or from the birth, for a patient born later) while before
        ``self.end``. Yearly hazard at the age reached: a base of 1.2e-5 x exp(0.095 x min(age, 100)) from age 40 and a
        flat 0.0002 below 40, multiplied by (1 + 0.18 x number of chronic conditions) and doubled with CANCER. The death
        happens in a step with probability 1 - exp(-hazard), on a uniform day 0-364 of that step, so it can fall after
        ``self.end`` (censored: ``finish`` writes no exitus row). Returns a datetime or None. Uses the chronic set at
        creation. inpatient.newborn and runtime/grow.py overwrite the result with None.
        """
        r = self.r
        t = max(self.start, dt.datetime.combine(p.birth, dt.time(0)))
        while t < self.end:
            age = max(0, (t.date() - p.birth).days / 365.25)
            h = 0.0002 if age < 40 else 1.2e-5 * math.exp(0.095 * min(age, 100))
            h *= 1 + 0.18 * len(p.chronic)
            if "CANCER" in p.chronic:
                h *= 2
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
          failure. lam is used as a probability, so the expected count is below a Poisson mean of lam and only
          proportional to rate_scale while lam is small (see ``Config.rate_scale``).
        * a delivery for women (sex 2 only) aged 17-45: probability 0.055 x 2.2 x frac x exp(-((age - 32)/6)^2 / 2) x
          rate_scale (0.121 per full year at age 32), at most one per calendar year; a delivery drawn less than
          ``MIN_BIRTH_GAP`` (365 days) after the woman's previous one is discarded; 27 % caesarean.
        * outpatient blocks: repeated draws with probability min(lam_am, 0.8), lam_am starting at
          (0.25 + 0.55 x number of chronic conditions) x frac and multiplied by 0.78 after each success.
        Patients not yet born at mid-year are skipped. Consumes RNG draws in a fixed order (years, then modules in
        MODULES order, then delivery, then outpatient).
        """
        r = self.r
        ev = []
        last_birth = None  # time of the woman's previous accepted delivery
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
            # A delivery too close to the previous one is discarded after its type and time have been drawn.
            if p.sex == 2 and 17 <= age <= 45 and r.random() < 0.055 * frac * math.exp(-((age - 32) / 6) ** 2 / 2) * 2.2 * self.cfg.rate_scale:
                nm = "birth_cesarean" if r.random() < 0.27 else "birth_vaginal"
                tb = self.when(ys + D(r.uniform(0, (ye - ys).days)), "ed")
                if last_birth is None or tb - last_birth >= MIN_BIRTH_GAP:
                    ev.append((tb, nm))
                    last_birth = tb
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
           acute event is also dropped when death falls within the next 36 hours (``next_acute`` applies the same
           tests). An outpatient block keeps ``p.busy`` up to its last visit, but ``process_am`` ends the block before
           the patient's next acute event, so outpatient blocks never swallow acute events; only stays (and the death)
           do. Before an event is processed, ``update_body`` brings a child's height and weight up to its date.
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
                self.update_body(p, t)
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
        Pushes into ``self.cur_heap``, which only exists inside ``run`` and in runtime/grow.py (which sets an empty one
        per generated patient and turns what was pushed into outpatient visits with ``grow.Grower.follow_ups``). A
        follow-up after ``end - 45 days`` is dropped by ``run``.
        """
        self.seq += 1
        heapq.heappush(self.cur_heap, (t, self.seq, "followup", (spec, reason)))

    def next_acute(self, p, after):
        """Start of the earliest queued acute event of ``p`` at or after ``after`` that ``run`` will process, or None.

        Looks at ``self.cur_heap`` (the queue of the patient being processed; absent outside ``run``, and holding only
        follow-ups, which it skips, in runtime/grow.py) and skips what ``run`` would drop anyway: outpatient events ("am_visit", "followup"), events
        after ``end - 45 days`` and events at or within 36 hours before the death. ``process_am`` stops an outpatient
        block before this time so that the acute event is not lost. Linear in the queue length; no random draws.
        """
        lim = self.end - D(45)
        best = None
        for t, _i, name, _payload in getattr(self, "cur_heap", None) or ():
            if name in ("am_visit", "followup") or t < after or t > lim or (p.death and p.death < t + H(36)):
                continue
            if best is None or t < best:
                best = t
        return best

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
        # the dictionary table ships the DataNex content, not a subset of the parameters used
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
        Timing: the first visit is re-timed to 08:00-16:59 of the event's calendar day (moved to Monday from a weekend),
        and the checks run on that re-timed visit: None is returned, and nothing is drawn after the re-timing, when it
        falls before ``p.busy`` (inside or before the end of a previous stay), at or after the death, or at or after the
        patient's next acute event (``next_acute``). Later visits of a block stop at the death and before that acute
        event, so a block ends early instead of hiding the acute event from ``run``. Visit times have no seconds.
        Returns (episode_ref, datetime of the last visit), or None when no visit was written.
        """
        r = self.r
        if p.death and t >= p.death:
            return None
        ch = sorted(p.chronic)
        if spec is None:
            key = r.choice(ch) if ch and r.random() < 0.85 else None  # the 0.85 draw only happens if there is a condition
            spec = C.CHRONIC[key][7] if key else r.choice(["MIN", "CAR", "NML", "DIG", "TRA", "END"])
            reason = reason or (key and (C.CHRONIC[key][2], C.CHRONIC[key][3])) or ("R53.83", "Otros tipos de fatiga")
        limit = self.next_acute(p, t)  # the block must end before this acute event (None: no acute event queued)
        t = self.weekday_day(t.replace(hour=0, minute=0, second=0, microsecond=0)) + H(r.randint(8, 16)) + M(r.randint(0, 59))
        if t < p.busy or (p.death and t >= p.death) or (limit and t >= limit):
            return None
        # parsed as 1 + ((a + b) if block else 0): blocks get 1-3 visits, non-blocking calls exactly 1
        n_vis = 1 + ((r.random() < 0.28) + (r.random() < 0.08) if block else 0)
        times = [t]
        for _ in range(n_vis - 1):
            # next visit 3-40 days later, on a weekday, at a whole hour 08:00-16:00
            nxt = self.weekday_day((times[-1] + D(r.randint(3, 40))).replace(hour=0, minute=0)) + H(r.randint(8, 16))
            if (p.death and nxt >= p.death) or (limit and nxt >= limit):
                break
            times.append(nxt)
        n_vis = len(times)
        ep = self.uid("e")
        end = times[-1]
        self.add("episodes", patient_ref=p.pid, episode_ref=ep, episode_type_ref="AM", start_date=t, end_date=end, load_date=self.load(end))
        med, _d, _wl, _wd = C.SPECIALTIES[spec]
        loc = C.OUTPATIENT_LOC[spec]  # every specialty that reaches here has an outpatient clinic (KeyError otherwise)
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
            # precedes the episode start. It is moved forward to at least 1 hour after the end of the previous stay or
            # block (p.busy) and to cfg.start, and never past the first visit, so it never falls inside an earlier stay
            # or before the period. Severity 0, no peaks: the values are the patient's baselines plus noise, without
            # care_level_ref.
            lt = t - D(r.randint(0, 6)) - H(r.randint(0, 3))
            lt = min(t, max(lt, p.busy + H(1), self.start))
            self.emit_lab_set(p, ep, keys, lt, {}, 0.0, med, groups=None)
        if spec == "CAR" and r.random() < 0.4:
            self.provision(p, ep, "ecg", t, med, exec_unit="CAR")
        if spec == "NML" and r.random() < 0.3:
            self.provision(p, ep, "spiro", t, med, exec_unit="NML")
        if r.random() < 0.3:
            self.dynamic_anthro(p, ep, t, med, loc)
        if block:
            p.busy = max(p.busy, end)
        return ep, end
