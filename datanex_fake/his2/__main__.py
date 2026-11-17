"""``python -m datanex_fake.his2``: build the HIS 2.0 mockup dataset (see the package docstring)."""
import argparse
import datetime as dt
import sys
import time

from .. import schema, validate, writer
from ..cli import REPO_ROOT
from ..sim import Config
from . import build, catalog

# Validator messages that are expected because the census is cut at the demo instant: admissions still open have no
# principal diagnosis yet (coding happens at discharge).
EXPECTED = ("hospitalisation episodes without a P diagnosis",)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m datanex_fake.his2", description=__doc__)
    ap.add_argument("--out", default="out_his2")
    ap.add_argument("--pool", type=int, default=600, help="size of the simulated pool the 100 patients are chosen from")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--now", default=catalog.DEMO_NOW.isoformat(timespec="minutes"), help="demo instant (census cut)")
    ap.add_argument("--skip-validate", action="store_true")
    a = ap.parse_args(argv)
    now = dt.datetime.fromisoformat(a.now)
    cfg = Config(n_patients=a.pool, start=dt.date.fromisoformat(a.start), end=now.date() + dt.timedelta(days=45), seed=a.seed)
    t0 = time.time()
    sim = build.His2Sim(cfg, now).build()
    sch = schema.tabular_schema(REPO_ROOT / "context_2026-09-09.txt")
    counts = writer.write_all(sim, sch, a.out)
    build.write_manifest(sim, a.out)
    print("his2: %d patients, %d episodes (%d open), %.0f s" % (counts.get("demographics", 0), counts.get("episodes", 0),
                                                              len(sim.open_episodes), time.time() - t0))
    for table, n in sorted(counts.items()):
        print("  %-28s %d" % (table, n))
    if a.skip_validate:
        return 0
    rep = validate.validate_dir(a.out, sch, cfg)
    unexpected = [e for e in rep.errors if not any(x in e for x in EXPECTED)]
    for e in rep.errors:
        print(("  expected: " if e not in unexpected else "  ERROR: ") + e)
    for w in getattr(rep, "warnings", []):
        print("  warning: " + w)
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
