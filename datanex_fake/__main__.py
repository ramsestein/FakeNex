"""``python -m datanex_fake``: runs ``cli.main`` with the command-line arguments and exits with its return code.

There is no ``if __name__ == "__main__"`` guard: importing ``datanex_fake.__main__`` runs the generator.
"""
from .cli import main
import sys

sys.exit(main())  # 0 = generated (and validated, unless --skip-validate) without validator errors, 1 otherwise
