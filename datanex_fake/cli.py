"""Command line of the tabular generator: ``python -m datanex_fake [options]`` (see README "Usage").

Steps: check the arguments -> parse the spec from the context file (``spec.parse_spec``) -> build a ``sim.Config`` ->
``generator.generate`` (and, when the document is not exactly the simulator's DataNex model or ``--engine generic``,
``compose.compose`` with the document's Synthetic rules) -> ``writer.write_all`` (CSV per table + manifest.json in ``--out``) -> print the row counts -> unless
``--skip-validate``, run ``validate.validate_dir`` on the written files and print its report. The Dockerfile runs this
with ``--patients 2000 --seed 42`` at image build time; tests call the library functions directly instead.
Exit code: 0 on success, 1 when the validator reports errors; an exception propagates (traceback, exit code 1); invalid
arguments end with argparse's usage message and exit code 2 before anything is generated.
Argument checks: ISO dates, ``--start`` not after ``--end``, ``--patients`` and ``--rate-scale`` not negative, and a
context file that exists. A relative ``--context`` is looked up in the current directory first and then in the
repository root (the directory that holds the ``datanex_fake`` package), so the default works from any directory of a
checkout. A period of 46 days or less is accepted with a warning: no event starts in the last 45 days of the period.
The files are written before validation starts, so a validator crash leaves them in place.
"""
import argparse
import datetime as dt
import sys
import time
from pathlib import Path

from .compose import check_generic, compose, needs_simulator, spec_is_native, spec_schema, SimTables
from .generator import generate
from .schema import tabular_schema
from .sim import Config
from .spec import parse_spec
from .validate import validate_dir
from .writer import write_all

REPO_ROOT = Path(__file__).resolve().parent.parent  # the checkout: context_2026-09-09.txt and dicc/ live here
EVENT_MARGIN_DAYS = 45  # sim.SimBase.sample_events / run start no event in the last 45 days of the period


def _iso_date(text):
    """argparse type: ``YYYY-MM-DD`` -> ``dt.date`` (ArgumentTypeError with the offending text otherwise)."""
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not an ISO date (YYYY-MM-DD): %r" % text) from None


def _non_negative(kind):
    """argparse type factory: ``kind`` (int or float) of the text, rejecting negative values."""
    def parse(text):
        try:
            v = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError("not a number: %r" % text) from None
        if v < 0:
            raise argparse.ArgumentTypeError("must be >= 0: %r" % text)
        return v
    return parse


def resolve_context(path):
    """Path of the context file named by ``--context``, or None when it cannot be found.

    An existing path (absolute, or relative to the current directory) is returned as given; otherwise a relative path
    is tried against ``REPO_ROOT``.
    """
    p = Path(path)
    if p.is_file():
        return p
    if not p.is_absolute() and (REPO_ROOT / p).is_file():
        return REPO_ROOT / p
    return None


def main(argv=None):
    """Run the generator with command-line arguments ``argv`` (None -> ``sys.argv[1:]``); return the exit code.

    Side effects: writes ``<out>/*.csv`` and ``<out>/manifest.json`` and prints to stdout (warnings to stderr). Invalid
    arguments raise SystemExit(2) through argparse before anything is generated or written. An exception from
    ``validate_dir`` propagates after the files have been written.
    """
    ap = argparse.ArgumentParser(prog="datanex_fake", description="Synthetic DataNex tabular data generator")
    ap.add_argument("--context", default="context_2026-09-09.txt",
                    help="schema source of truth; a relative path is looked up in the current directory, then in the "
                         "repository root (default: %(default)s)")
    ap.add_argument("--out", default="out", help="output directory, created if missing (default: %(default)s)")
    ap.add_argument("--patients", type=_non_negative(int), default=2000,
                    help="initial population; newborns are added on top (default: %(default)s)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--start", type=_iso_date, default=dt.date(2018, 1, 1),
                    help="first day of the period, ISO date, inclusive (default: 2018-01-01)")
    ap.add_argument("--end", type=_iso_date, default=dt.date(2025, 12, 31),
                    help="last day of the period, ISO date, inclusive; no event starts in its last 45 days "
                         "(default: 2025-12-31)")
    ap.add_argument("--rate-scale", type=_non_negative(float), default=1.0,
                    help="multiplies the per-year probability of every sampled module (ED modules, COVID-19, the two "
                         "elective-surgery modules) and of deliveries; outpatient visits, follow-ups, chronic "
                         "prevalence and background deaths are not scaled. Counts grow proportionally only while that "
                         "probability is small: at most 3 events per patient, module and year (each with probability "
                         "min(p, 0.6), p x 0.6 after each) and at most one delivery per year, 365 days apart, so large "
                         "values saturate (default: %(default)s)")
    ap.add_argument("--no-mojibake", action="store_true", help="store accents correctly in micro/lab_microbiologia")
    ap.add_argument("--no-quirks", action="store_true", help="disable documented data-quality quirks")
    ap.add_argument("--engine", choices=("auto", "generic"), default="auto",
                    help="auto: the clinical simulator fills the tables and columns it knows and the document's "
                         "Synthetic rules fill the rest; generic: every table comes from the rules (default: %(default)s)")
    ap.add_argument("--skip-validate", action="store_true")
    a = ap.parse_args(argv)
    if a.start > a.end:
        ap.error("--start %s is after --end %s" % (a.start, a.end))
    context = resolve_context(a.context)
    if context is None:
        ap.error("context file not found: %s (looked in %s and %s)" % (a.context, Path.cwd(), REPO_ROOT))
    if (a.end - a.start).days <= EVENT_MARGIN_DAYS:  # sample_events then has no day left to place an event in
        print("warning: the period %s..%s is %d days long; no event starts in the last %d days, so it will have no "
              "episodes" % (a.start, a.end, (a.end - a.start).days + 1, EVENT_MARGIN_DAYS), file=sys.stderr)

    spec = parse_spec(context)  # read first, so a malformed context fails before the (slow) simulation
    native = a.engine == "auto" and spec_is_native(spec)
    cfg = Config(n_patients=a.patients, start=a.start, end=a.end, seed=a.seed,
                 rate_scale=a.rate_scale, mojibake=not a.no_mojibake, quirks=not a.no_quirks)
    t0 = time.time()  # wall-clock timing for the message only; it does not reach any output file
    if native:  # the document describes exactly the simulator's DataNex tables: release 1.0.0 path, same bytes
        schema = tabular_schema(context)
        sim = generate(cfg)
    else:
        schema = spec_schema(spec)
        base = generate(cfg) if needs_simulator(spec, a.engine) else None
        tables = compose(spec, base.t if base else None, a.seed, a.patients, engine=a.engine)
        sim = SimTables(tables, cfg, base.mod_count if base else {})
        print("engine %s: %s" % (a.engine, "simulator + rules" if base else "rules only"))
    counts = write_all(sim, schema, a.out)
    print("generated %d tables in %.1fs -> %s" % (len(counts), time.time() - t0, Path(a.out).resolve()))
    for t, n in counts.items():
        print("  %-28s %9d" % (t, n))
    if a.skip_validate:
        return 0
    if not native:  # another schema: structural checks (types, keys, references) instead of the DataNex validator
        report = check_generic(a.out, spec)
        print(report.render())
        return 1 if report.errors else 0
    report = validate_dir(a.out, schema, cfg)  # re-reads the CSVs just written
    print(report.render())
    return 1 if report.errors else 0


if __name__ == "__main__":  # also runnable as ``python -m datanex_fake.cli``; ``python -m datanex_fake`` uses __main__.py
    sys.exit(main())
