"""Container entrypoint (PID 1).

Runs Trino (internal port 8081) behind Caddy (public port, default 8080). JupyterLab is started under /jupyter only when
DEBUG=true AND JUPYTER_PASSWORD is a strong value; otherwise only Trino is served and the container still starts.
Settings come from the environment first and then from a .env file, if one is present (local runs).
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

TRINO_PORT = 8081
SHIM_PORT = 8082
JUPYTER_PORT = 8888
BASE_URL = "/jupyter"
MIN_PASSWORD_LEN = 12
TRUE_VALUES = {"1", "true", "yes", "on"}
WORK = Path(os.environ.get("HOME", "/home/app")) / "work"
DOTENV_PATHS = (Path("/app/.env"), Path(".env"))


def read_dotenv(paths=DOTENV_PATHS):
    values = {}
    for p in paths:
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    values.setdefault(k.strip(), v.strip().strip("\"'"))
    return values


def setting(name, environ=None, dotenv=None):
    environ = os.environ if environ is None else environ
    if environ.get(name) not in (None, ""):
        return environ[name]
    return (read_dotenv() if dotenv is None else dotenv).get(name, "")


def jupyter_decision(debug, password):
    """Returns (enabled, reason). A weak password disables Jupyter instead of exposing code execution."""
    if str(debug).strip().lower() not in TRUE_VALUES:
        return False, "DEBUG is not true"
    if not password:
        return False, "JUPYTER_PASSWORD is not set"
    if len(password) < MIN_PASSWORD_LEN:
        return False, "JUPYTER_PASSWORD is shorter than %d characters" % MIN_PASSWORD_LEN
    if "password" in password.lower() or "12345" in password:
        return False, "JUPYTER_PASSWORD is too guessable"
    return True, "enabled"


LANDING = ("<!doctype html><meta charset=utf-8><title>FakeNex</title>"
           "<body style='font-family:sans-serif;max-width:42em;margin:3em auto;line-height:1.5'>"
           "<h1>FakeNex</h1><p>Trino con el dialecto de Athena sobre datos cl&iacute;nicos <b>sint&eacute;ticos</b> (solo lectura).</p>"
           "<ul><li>API: <code>POST /v1/statement</code> (cat&aacute;logo <code>awsdatacatalog</code>, esquema <code>datascope_gestor_prod</code>)</li>"
           "<li>Host <code>fakenex.sliplane.app</code>, puerto 443, https, cualquier usuario, sin contrase&ntilde;a</li>"
           "<li>Para un LLM: <a href='/guide'>/guide</a> (c&oacute;mo conectarse), <a href='/tool'>/tool</a> (cliente de Python) "
           "y <a href='/context'>/context</a> (diccionario de datos)</li></ul>"
           "<p>El Jupyter integrado est&aacute; desactivado en este despliegue (requiere <code>DEBUG=true</code> y una contrase&ntilde;a fuerte).</p>")

PUBLIC_DIR = "/opt/public"
# route -> file served from PUBLIC_DIR (all are plain text copies made at image build time)
PUBLIC_ROUTES = {"/tool": "tool.txt", "/context": "context.txt", "/guide": "guide.txt"}


def public_routes(public_dir=PUBLIC_DIR):
    out = ""
    for route, name in PUBLIC_ROUTES.items():
        out += ("\thandle %s {\n\t\theader Content-Type \"text/plain; charset=utf-8\"\n\t\theader Cache-Control \"public, max-age=300\"\n"
                "\t\theader X-Content-Type-Options nosniff\n\t\troot * %s\n\t\trewrite * /%s\n\t\tfile_server\n\t}\n" % (route, public_dir, name))
    return out


def caddyfile(port, jupyter, public_dir=PUBLIC_DIR):
    # POST /v1/statement goes through the SQL compatibility shim (sqlshim.py); every other request goes straight to Trino
    statement = ("\t@statement {\n\t\tmethod POST\n\t\tpath /v1/statement\n\t}\n\thandle @statement {\n"
                 "\t\treverse_proxy 127.0.0.1:%d {\n\t\t\trequest_buffers 1MB\n\t\t}\n\t}\n" % SHIM_PORT)
    if jupyter:
        root = "\thandle / {\n\t\tredir * %s/ 302\n\t}\n\thandle %s* {\n\t\treverse_proxy 127.0.0.1:%d\n\t}\n" % (BASE_URL, BASE_URL, JUPYTER_PORT)
    else:  # the Trino web UI is disabled, so give the root a useful page instead of "Web Interface is Disabled"
        root = "\thandle / {\n\t\theader Content-Type \"text/html; charset=utf-8\"\n\t\trespond `%s` 200\n\t}\n" % LANDING
    return ("{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n\tservers {\n\t\ttrusted_proxies static private_ranges\n\t}\n}\n"
            ":%s {\n%s%s%s\thandle {\n\t\treverse_proxy 127.0.0.1:%d\n\t}\n}\n" % (port, statement, public_routes(public_dir), root, TRINO_PORT))


def jupyter_config(password_hash):
    return (
        "from jupyter_server.auth.identity import PasswordIdentityProvider\n"
        "c.ServerApp.identity_provider_class = PasswordIdentityProvider\n"
        "c.PasswordIdentityProvider.hashed_password = %r\n"
        "c.PasswordIdentityProvider.password_required = True\n"
        "c.IdentityProvider.token = ''\n"
        "c.ServerApp.base_url = %r\n"
        "c.ServerApp.ip = '127.0.0.1'\n"
        "c.ServerApp.port = %d\n"
        "c.ServerApp.open_browser = False\n"
        "c.ServerApp.allow_root = False\n"
        "c.ServerApp.allow_remote_access = True\n"
        "c.ServerApp.terminals_enabled = False\n"
        "c.ServerApp.trust_xheaders = True\n"
        "c.ServerApp.root_dir = %r\n" % (password_hash, BASE_URL, JUPYTER_PORT, str(WORK))
    )


def trino_command():
    opts = os.environ.get("TRINO_JAVA_OPTS", "-Xms128m -Xmx768m -XX:MaxDirectMemorySize=256m -XX:MaxMetaspaceSize=256m").split()
    return (["/opt/jre/bin/java", "-server"] + opts + [
        "--add-modules=jdk.incubator.vector", "--enable-native-access=ALL-UNNAMED", "-XX:+ExitOnOutOfMemoryError",
        "-XX:-OmitStackTraceInFastThrow", "-XX:ReservedCodeCacheSize=128M", "-Djdk.attach.allowAttachSelf=true",
        "-Dnode.environment=awsathena", "-Dnode.id=trino-lite", "-Dnode.data-dir=/tmp/trino",
        "-Dconfig=/etc/trino/config.properties", "-Dlog.levels-file=/etc/trino/log.properties",
        "-cp", "/opt/trino/lib/*", "io.trino.server.TrinoServer"])


def start_jupyter(password, public_port):
    from jupyter_server.auth import passwd

    WORK.mkdir(parents=True, exist_ok=True)
    for nb in Path("/opt/notebooks").glob("*.ipynb"):
        if not (WORK / nb.name).exists():
            (WORK / nb.name).write_bytes(nb.read_bytes())
    cfg = Path.home() / ".jupyter"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "jupyter_server_config.py").write_text(jupyter_config(passwd(password)), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "JUPYTER_PASSWORD"}  # kernels must not see the password
    # notebooks query through the proxy (not Trino directly) so they get the same SQL compatibility as external clients
    env.update(TRINO_HOST="127.0.0.1", TRINO_PORT=str(public_port), TRINO_SCHEME="http")
    return subprocess.Popen(["jupyter", "lab"], env=env, cwd=str(WORK))


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sqlshim

    password = setting("JUPYTER_PASSWORD")
    enabled, reason = jupyter_decision(setting("DEBUG"), password)
    print("[launch] jupyter: %s (%s)" % ("ON at %s" % BASE_URL if enabled else "OFF", reason), flush=True)
    public_port = os.environ.get("PORT") or "8080"
    hook = None
    if str(setting("FAKENEX_COMPLETE") or "true").strip().lower() in TRUE_VALUES:
        try:
            import cohort  # needs sqlglot; without it queries simply run as written

            hook = cohort.Augmenter(("127.0.0.1", TRINO_PORT))
        except Exception as exc:
            print("[launch] cohort completion unavailable (%s)" % type(exc).__name__, flush=True)
    print("[launch] cohort completion: %s" % ("ON" if hook else "OFF"), flush=True)
    sqlshim.start(SHIM_PORT, ("127.0.0.1", TRINO_PORT), hook=hook)
    procs = {"trino": subprocess.Popen(trino_command())}
    if enabled:
        try:
            procs["jupyter"] = start_jupyter(password, public_port)
        except Exception as exc:  # Trino must keep serving even if Jupyter cannot start
            print("[launch] jupyter failed to start: %s" % type(exc).__name__, flush=True)
            enabled = False
    Path("/tmp/Caddyfile").write_text(caddyfile(public_port, enabled), encoding="utf-8")
    env = dict(os.environ, XDG_DATA_HOME="/tmp/caddy-data", XDG_CONFIG_HOME="/tmp/caddy-config")
    procs["caddy"] = subprocess.Popen(["caddy", "run", "--config", "/tmp/Caddyfile", "--adapter", "caddyfile"], env=env)

    def stop(*_):
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        deadline = time.time() + 10
        for p in procs.values():
            try:
                p.wait(max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()

    signal.signal(signal.SIGTERM, lambda *a: (stop(), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda *a: (stop(), sys.exit(0)))
    while True:
        for name, p in list(procs.items()):
            rc = p.poll()
            if rc is None:
                continue
            if name == "jupyter":
                print("[launch] jupyter exited (%s); Trino keeps running" % rc, flush=True)
                del procs["jupyter"]
            else:
                print("[launch] %s exited (%s); stopping container" % (name, rc), flush=True)
                stop()
                sys.exit(rc or 1)
        time.sleep(1)


if __name__ == "__main__":
    main()
