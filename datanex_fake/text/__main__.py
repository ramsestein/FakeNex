"""Entry point for ``python -m datanex_fake.text``.

Delegates everything to pipeline.main(): argument parsing, the run itself and the automatic extra --resume passes
(``--passes``).  The return value of main() becomes the process exit code:

  0  the last pass finished (rejected reports and per-job errors do not change the code);
  2  the last pass had at least one prompt blocked by the pre-send audit (status "blocked_before_send"), or argparse
     rejected the command line (for instance an unknown ``--types`` value).

A ``--seeds`` folder that does not exist stops the run with a message and exit code 1 (``--no-seeds`` runs without
seeds).  Other exceptions raised outside the per-job wrapper (for instance missing --data CSV files or a
DEEPSEEK_API_KEY that cannot be found) are not caught here: Python prints the traceback and exits with code 1.
"""
import sys

from .pipeline import main

# Executed at import time: this module is only meant to be run with ``-m``, never imported.
sys.exit(main())
