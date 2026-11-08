"""``python -m datanex_fake``: runs ``cli.main`` with the command-line arguments and exits with its return code.

Guarded by ``if __name__ == "__main__"``, so importing ``datanex_fake.__main__`` (e.g. by a test runner or a tool that
scans modules) does not run the generator.
"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())  # 0 = generated (and validated, unless --skip-validate) without validator errors, 1 otherwise
