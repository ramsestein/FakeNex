"""Concrete simulator = base + clinical emitters + admission pathway."""
from .clinical import ClinicalMixin
from .inpatient import InpatientMixin
from .sim import Config, SimBase


class Sim(InpatientMixin, ClinicalMixin, SimBase):
    pass


def generate(cfg: Config):
    sim = Sim(cfg)
    sim.run()
    return sim
