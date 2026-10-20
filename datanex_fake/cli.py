import argparse
import datetime as dt
import sys
import time
from pathlib import Path

from .generator import generate
from .schema import tabular_schema
from .sim import Config
from .validate import validate_dir
from .writer import write_all


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datanex_fake", description="Synthetic DataNex tabular data generator")
    ap.add_argument("--context", default="context_2026-09-09.txt")
    ap.add_argument("--out", default="out")
    ap.add_argument("--patients", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--start", default="2018-01-01")
    ap.add_argument("--end", default="2025-12-31")
    ap.add_argument("--rate-scale", type=float, default=1.0, help="multiplies acute-event incidence")
    ap.add_argument("--no-mojibake", action="store_true", help="store accents correctly in micro/lab_microbiologia")
    ap.add_argument("--no-quirks", action="store_true", help="disable documented data-quality quirks")
    ap.add_argument("--skip-validate", action="store_true")
    a = ap.parse_args(argv)

    schema = tabular_schema(a.context)
    cfg = Config(n_patients=a.patients, start=dt.date.fromisoformat(a.start), end=dt.date.fromisoformat(a.end), seed=a.seed,
                 rate_scale=a.rate_scale, mojibake=not a.no_mojibake, quirks=not a.no_quirks)
    t0 = time.time()
    sim = generate(cfg)
    counts = write_all(sim, schema, a.out)
    print("generated %d tables in %.1fs -> %s" % (len(counts), time.time() - t0, Path(a.out).resolve()))
    for t, n in counts.items():
        print("  %-28s %9d" % (t, n))
    if a.skip_validate:
        return 0
    report = validate_dir(a.out, schema, cfg)
    print(report.render())
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
