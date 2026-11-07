"""Concrete simulator = base + clinical emitters + admission pathway.

``Sim`` is the class every caller uses: ``cli.main`` and the tests through ``generate``, ``runtime/grow.py`` by
subclassing it (``GrowSim``, which only changes how patient/episode ids are handed out). The three parts are split by
responsibility, not by state: all state lives on the single instance created by ``SimBase.__init__``, and the mixins
reach it (``self.r``, ``self.t``, ``self.cfg`` ...) and each other's methods through ``self``.
"""
from .clinical import ClinicalMixin
from .inpatient import InpatientMixin
from .sim import Config, SimBase


class Sim(InpatientMixin, ClinicalMixin, SimBase):
    """The runnable simulator. Method resolution order: InpatientMixin -> ClinicalMixin -> SimBase.

    InpatientMixin supplies the admission pathway (``process_acute`` and its helpers, ``newborn``), ClinicalMixin the
    row emitters (``emit_lab_set``, ``provision``, ``diag_row``, ``prescribe``, ``culture`` ...), SimBase the RNG, ids,
    patients, event loop and outpatient episodes. No method name is defined in more than one of them, so the order
    does not change behaviour.
    """
    pass


def generate(cfg: Config):
    """Build a ``Sim`` for ``cfg`` and run the whole simulation; return it with every table filled in ``sim.t``.

    Nothing is written to disk (``writer.write_all`` does that). Deterministic for a given ``cfg``.
    """
    sim = Sim(cfg)
    sim.run()
    return sim
