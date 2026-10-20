"""Entrypoint: refuses to start without a password, writes the Jupyter config and launches JupyterLab."""
import os
import shutil
import sys
from pathlib import Path

from jupyter_server.auth import passwd

password = os.environ.get("JUPYTER_PASSWORD", "")
if len(password) < 12:
    sys.exit("ERROR: set JUPYTER_PASSWORD (at least 12 characters). Refusing to start an open Jupyter.")

home = Path(os.environ.get("HOME", "/home/jovyan"))
work = home / "work"
work.mkdir(parents=True, exist_ok=True)
for nb in Path("/opt/notebooks").glob("*.ipynb"):  # copy-if-missing: survives an optional mounted volume
    if not (work / nb.name).exists():
        shutil.copy(nb, work / nb.name)

cfg_dir = home / ".jupyter"
cfg_dir.mkdir(parents=True, exist_ok=True)
(cfg_dir / "jupyter_server_config.py").write_text(
    "from jupyter_server.auth.identity import PasswordIdentityProvider\n"
    "c.ServerApp.identity_provider_class = PasswordIdentityProvider\n"
    "c.PasswordIdentityProvider.hashed_password = %r\n"
    "c.PasswordIdentityProvider.password_required = True\n"
    "c.IdentityProvider.token = ''\n"
    "c.ServerApp.ip = '0.0.0.0'\n"
    "c.ServerApp.port = %d\n"
    "c.ServerApp.open_browser = False\n"
    "c.ServerApp.allow_root = False\n"
    "c.ServerApp.terminals_enabled = False\n"
    "c.ServerApp.trust_xheaders = True\n"
    "c.ServerApp.root_dir = %r\n" % (passwd(password), int(os.environ.get("PORT", "8888")), str(work)),
    encoding="utf-8",
)
os.execvp("jupyter", ["jupyter", "lab"])
