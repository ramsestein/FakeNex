"""Command line of the tabular generator: ``python -m datanex_fake [options]`` (see README "Uso").

Steps: parse the schema from the context file -> build a ``sim.Config`` -> ``generator.generate`` -> ``writer.write_all``
(CSV per table + manifest.json in ``--out``) -> print the row counts -> unless ``--skip-validate``, run
``validate.validate_dir`` on the written files and print its report. The Dockerfile runs this with
``--patients 2000 --seed 42`` at image build time; tests call the library functions directly instead.
Exit code: 0 on success, 1 when the validator reports errors; an exception propagates (traceback, exit code 1).
Arguments are passed through without checks: a start after the end, a negative count or an unknown context path are
not rejected here (the context path is relative to the current directory, so run it from the repository root or pass
``--context``). The files are written before validation starts, so a validator crash leaves them in place.
"""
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
    """Run the generator with command-line arguments ``argv`` (None -> ``sys.argv[1:]``); return the exit code.

    Side effects: writes ``<out>/*.csv`` and ``<out>/manifest.json`` and prints to stdout. With very small populations
    (for instance ``--patients 3``) no surgery is generated and validate_dir raises KeyError('ENTRADAQ') while
    checking surgery timestamps, after the files have been written.
    """
    ap = argparse.ArgumentParser(prog="datanex_fake", description="Synthetic DataNex tabular data generator")
    ap.add_argument("--context", default="context_2026-09-09.txt")  # schema source of truth, relative to the cwd
    ap.add_argument("--out", default="out")
    ap.add_argument("--patients", type=int, default=2000)  # initial population; newborns are added on top
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--start", default="2018-01-01")  # ISO dates, both inclusive (Config.start / Config.end)
    ap.add_argument("--end", default="2025-12-31")
    # --rate-scale also scales the elective-surgery modules and deliveries, and saturates at sim.sample_events' 0.6 cap
    ap.add_argument("--rate-scale", type=float, default=1.0, help="multiplies acute-event incidence")
    ap.add_argument("--no-mojibake", action="store_true", help="store accents correctly in micro/lab_microbiologia")
    ap.add_argument("--no-quirks", action="store_true", help="disable documented data-quality quirks")
    ap.add_argument("--skip-validate", action="store_true")
    a = ap.parse_args(argv)

    schema = tabular_schema(a.context)  # read first, so a wrong --context fails before the (slow) simulation
    cfg = Config(n_patients=a.patients, start=dt.date.fromisoformat(a.start), end=dt.date.fromisoformat(a.end), seed=a.seed,
                 rate_scale=a.rate_scale, mojibake=not a.no_mojibake, quirks=not a.no_quirks)
    t0 = time.time()  # wall-clock timing for the message only; it does not reach any output file
    sim = generate(cfg)
    counts = write_all(sim, schema, a.out)
    print("generated %d tables in %.1fs -> %s" % (len(counts), time.time() - t0, Path(a.out).resolve()))
    for t, n in counts.items():
        print("  %-28s %9d" % (t, n))
    if a.skip_validate:
        return 0
    report = validate_dir(a.out, schema, cfg)  # re-reads the CSVs just written
    print(report.render())
    return 1 if report.errors else 0


if __name__ == "__main__":  # also runnable as ``python -m datanex_fake.cli``; ``python -m datanex_fake`` uses __main__.py
    sys.exit(main())
