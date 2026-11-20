"""Container entrypoint (PID 1).

Runs Trino (internal port 8081) behind Caddy (public port, default 8080). JupyterLab is started under /jupyter only when
DEBUG=true AND JUPYTER_PASSWORD is a strong value; otherwise only Trino is served and the container still starts.
Settings come from the environment first and then from a .env file, if one is present (local runs).

Process and port layout inside the container (everything runs as uid 65532, cwd /opt/trino):

    client --https--> Sliplane proxy --http--> Caddy :$PORT (default 8080)
        POST /v1/statement[/]       -> SQL shim 127.0.0.1:8082 (thread of this process; sqlshim.py + cohort.py) -> Trino :8081
        GET  /tool /context /guide  -> static text files in /opt/public (built by the Dockerfile)
        /                           -> landing page (Jupyter off) or a 302 redirect to /jupyter/ (Jupyter on)
        /jupyter*                   -> JupyterLab 127.0.0.1:8888 (only when Jupyter is on)
        anything else               -> Trino 127.0.0.1:8081 (nextUri polling, DELETE cancel, /v1/info health check, ...)

Settings read here: DEBUG, JUPYTER_PASSWORD, FAKENEX_COMPLETE, FAKENEX_USER (environment first, then /app/.env or ./.env), PORT
and TRINO_JAVA_OPTS (environment only). In the image there is no /app directory and no .env in /opt/trino, so only the environment
counts unless a .env file is mounted.

Lifecycle: start the shim thread, then Trino, then (optionally) Jupyter, then write /tmp/Caddyfile and start Caddy; then poll the
children once a second. If Trino or Caddy exits, everything is stopped and the container exits (what follows depends on the
platform's restart policy; a redeploy starts from the image, without the patients added by the cohort growth). If Jupyter
exits, Trino keeps serving. The shim thread is not monitored.
tests/test_launch.py covers the password gate, the settings lookup, the generated Caddyfile / Jupyter config and the kernels'
environment.
"""
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

# Trino's HTTP port inside the container; must equal http-server.http.port in trino/etc/config.properties.
TRINO_PORT = 8081
# Port of the SQL shim (runtime/sqlshim.py) on 127.0.0.1; Caddy sends POST /v1/statement there.
SHIM_PORT = 8082
# JupyterLab's port on 127.0.0.1 (reachable only through Caddy under BASE_URL).
JUPYTER_PORT = 8888
# Public path prefix of JupyterLab; also Jupyter's own base_url, so Caddy forwards the path unchanged.
BASE_URL = "/jupyter"
# Shortest JUPYTER_PASSWORD accepted (README / .env.example: "12+ caracteres").
MIN_PASSWORD_LEN = 12
# Values of DEBUG / FAKENEX_COMPLETE treated as "on" (compared after strip() and lower()).
TRUE_VALUES = {"1", "true", "yes", "on"}
# Jupyter's root directory; the example notebooks are copied here (Dockerfile sets HOME=/home/app).
WORK = Path(os.environ.get("HOME", "/home/app")) / "work"
# Optional .env files read after the environment: /app/.env, then .env in the current directory (/opt/trino in the image).
DOTENV_PATHS = (Path("/app/.env"), Path(".env"))


# "export" (followed by blanks) in front of a key, as in a shell script; docker compose accepts it too.
_EXPORT = re.compile(r"^export\s+")
# In an unquoted value, "#" preceded by whitespace starts a comment (docker compose's rule); "a#b" keeps its "#".
_INLINE_COMMENT = re.compile(r"\s+#.*$")


def _dotenv_value(raw):
    """Value part of one .env line: '"x # y" # c' -> 'x # y', "'y'" -> 'y', 'abc # c' -> 'abc', 'p#q' -> 'p#q'.

    A value that starts with a quote ends at the next identical quote (what follows is ignored; an unterminated quote runs to the
    end of the line); there are no escape sequences. An unquoted value loses a trailing comment and surrounding whitespace."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        return raw[1:end] if end > 0 else raw[1:]
    return _INLINE_COMMENT.sub("", raw).strip()


def read_dotenv(paths=DOTENV_PATHS):
    """Parses KEY=VALUE lines from the given .env files into a dict (the first file that defines a key wins).

    Blank lines and lines starting with "#" are skipped. The key is the text before the first "=", without an "export " prefix;
    the value is read by _dotenv_value (quotes removed, a trailing " # comment" of an unquoted value removed), the same way
    docker compose reads the .env next to docker-compose.yml. Missing files are ignored; unreadable bytes are replaced.
    Returns: {name: value}. Only the names that setting() is asked for are ever used, so other keys in the file (API keys)
    are read into this dict but not used or printed.
    """
    values = {}
    for p in paths:
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    values.setdefault(_EXPORT.sub("", k.strip()), _dotenv_value(v))
    return values


def setting(name, environ=None, dotenv=None):
    """Value of one setting: the environment variable if it is set and non-empty, else the .env value, else "".

    `environ` and `dotenv` replace os.environ and read_dotenv() (the tests pass plain dicts). An empty environment variable
    counts as unset, so it does not hide a value from the .env file. The .env files are re-read on every call.
    """
    environ = os.environ if environ is None else environ
    if environ.get(name) not in (None, ""):
        return environ[name]
    return (read_dotenv() if dotenv is None else dotenv).get(name, "")


def jupyter_decision(debug, password):
    """Returns (enabled, reason). A weak password disables Jupyter instead of exposing code execution.

    Rules, in order: DEBUG must be one of TRUE_VALUES; the password must be set, at least MIN_PASSWORD_LEN characters long, and
    must not contain "password" (any case) or "12345". Nothing else is checked: repetitive strings such as twelve "a" or a
    password published elsewhere (for example in a document served on a public route) pass these rules.
    `reason` is printed in the container log and never contains the password itself.
    """
    if str(debug).strip().lower() not in TRUE_VALUES:
        return False, "DEBUG is not true"
    if not password:
        return False, "JUPYTER_PASSWORD is not set"
    if len(password) < MIN_PASSWORD_LEN:
        return False, "JUPYTER_PASSWORD is shorter than %d characters" % MIN_PASSWORD_LEN
    if "password" in password.lower() or "12345" in password:
        return False, "JUPYTER_PASSWORD is too guessable"
    return True, "enabled"


# HTML served at "/" when Jupyter is off (Caddy "respond" inside a backtick-quoted token, so it must not contain a backtick;
# tests/test_launch.py checks that). Static: it always states that Jupyter is off because it is only used in that case.
LANDING = ("<!doctype html><meta charset=utf-8><title>FakeNex</title>"
           "<body style='font-family:sans-serif;max-width:42em;margin:3em auto;line-height:1.5'>"
           "<h1>FakeNex</h1><p>Trino with the Athena SQL dialect over <b>synthetic</b> clinical data (read-only).</p>"
           "<ul><li>API: <code>POST /v1/statement</code> (catalog <code>awsdatacatalog</code>, schema <code>datascope_gestor_prod</code>)</li>"
           "<li>This host, https, any user name, no password</li>"
           "<li>For an LLM: <a href='/guide'>/guide</a> (how to connect), <a href='/tool'>/tool</a> (Python client) "
           "and <a href='/context'>/context</a> (data dictionary)</li></ul>"
           "<p>The built-in Jupyter is disabled in this deployment (it requires <code>DEBUG=true</code> and a strong password).</p>")

# Directory filled by the Dockerfile (stage "gen") and copied into the runtime image owned by root.
PUBLIC_DIR = "/opt/public"
# route -> file served from PUBLIC_DIR (all are plain text copies made at image build time)
# tool.txt = tools/fakenex_query.py, context.txt = runtime/context_header.txt + context_2026-09-09.txt, guide.txt = docs/CONNECT.md.
# They are served to anyone, without authentication; removing an entry here removes its route.
SPEC_FILE = "/data/spec.json"
CONTEXT_FILE = "/opt/context.txt"  # the context document the image was built from (Dockerfile), read by gengrow


def warehouse_is_native(path=SPEC_FILE):
    """True unless ``path`` exists and says ``{"native": false}`` (images built before spec.json existed are DataNex)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return bool(json.load(fh).get("native", True))
    except (OSError, ValueError, AttributeError):
        return True


PUBLIC_ROUTES = {"/tool": "tool.txt", "/context": "context.txt", "/guide": "guide.txt"}


def public_routes(public_dir=PUBLIC_DIR):
    """Caddyfile fragment with one "handle <route>" block per PUBLIC_ROUTES entry.

    Each block matches exactly that path (not sub-paths), rewrites it to the fixed file name and serves it with file_server from
    `public_dir`, so no other file can be reached through these routes. Headers: text/plain UTF-8 (so the Python client and the
    Markdown guide are shown as text, never executed or rendered), 5-minute public caching, and nosniff so browsers keep that
    content type. Returns the fragment as a string (tab-indented, one level inside the site block).
    """
    out = ""
    for route, name in PUBLIC_ROUTES.items():
        out += ("\thandle %s {\n\t\theader Content-Type \"text/plain; charset=utf-8\"\n\t\theader Cache-Control \"public, max-age=300\"\n"
                "\t\theader X-Content-Type-Options nosniff\n\t\troot * %s\n\t\trewrite * /%s\n\t\tfile_server\n\t}\n" % (route, public_dir, name))
    return out


def caddyfile(port, jupyter, public_dir=PUBLIC_DIR):
    """Complete Caddyfile text for the public listener on `port` (a string or int), with or without the Jupyter routes.

    Global options: no admin API (nothing listens on Caddy's admin port 2019, so the config cannot be changed at runtime),
    no automatic HTTPS (TLS ends at the platform proxy), no saved config, and X-Forwarded-* headers trusted only when the TCP
    peer is in a private range (the platform proxy), so Trino builds https:// nextUri links; from other peers Caddy replaces
    those headers with its own view of the request.
    Site routes (Caddy's "handle" blocks are mutually exclusive; the one without a matcher is the fallback):
      @statement  POST with path exactly /v1/statement or /v1/statement/ (Trino serves both) -> shim on SHIM_PORT, body buffered
                  up to 1 MB first;
      /tool, /context, /guide -> static files (public_routes);
      /  -> 302 to /jupyter/ (Jupyter on) or the LANDING page (Jupyter off); /jupyter* -> JupyterLab (Jupyter on only);
      everything else -> Trino on TRINO_PORT. That includes the nextUri GET/DELETE requests and every other Trino REST resource
      (/v1/info, /v1/query, /v1/node, /v1/task, ...), which Trino then authorizes itself.
    Returns: the Caddyfile as a string; main() writes it to /tmp/Caddyfile.
    """
    # POST /v1/statement goes through the SQL compatibility shim (sqlshim.py); every other request goes straight to Trino
    # request_buffers 1MB: Caddy reads up to 1 MB of the body before forwarding, so chunked uploads usually reach the shim with a
    # known length; the shim itself rejects bodies above 1 MB (MAX_BODY) with 413.
    statement = ("\t@statement {\n\t\tmethod POST\n\t\tpath /v1/statement /v1/statement/\n\t}\n\thandle @statement {\n"
                 "\t\treverse_proxy 127.0.0.1:%d {\n\t\t\trequest_buffers 1MB\n\t\t}\n\t}\n" % SHIM_PORT)
    if jupyter:
        # "redir *" needs the explicit "*" matcher: a first argument starting with "/" would be read as a path matcher.
        # "handle /jupyter*" is a prefix match (it also matches e.g. /jupyterx); Jupyter's base_url is /jupyter, so the path is kept.
        root = "\thandle / {\n\t\tredir * %s/ 302\n\t}\n\thandle %s* {\n\t\treverse_proxy 127.0.0.1:%d\n\t}\n" % (BASE_URL, BASE_URL, JUPYTER_PORT)
    else:  # the Trino web UI is disabled, so give the root a useful page instead of "Web Interface is Disabled"
        # Without Jupyter there is no /jupyter route: such requests fall through to Trino, which answers 404.
        root = "\thandle / {\n\t\theader Content-Type \"text/html; charset=utf-8\"\n\t\trespond `%s` 200\n\t}\n" % LANDING
    return ("{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n\tservers {\n\t\ttrusted_proxies static private_ranges\n\t}\n}\n"
            ":%s {\n%s%s%s\thandle {\n\t\treverse_proxy 127.0.0.1:%d\n\t}\n}\n" % (port, statement, public_routes(public_dir), root, TRINO_PORT))


def jupyter_config(password_hash):
    """Text of ~/.jupyter/jupyter_server_config.py for JupyterLab behind Caddy.

    `password_hash` is the output of jupyter_server.auth.passwd() (argon2 by default); the clear password never appears in the
    file (tests/test_launch.py checks it). Settings: password login required and token login disabled; served under BASE_URL on
    127.0.0.1:JUPYTER_PORT only (reachable from outside only through Caddy); never as root; remote access allowed because the
    browser's Host header is the public host name, not localhost; web terminals disabled (notebook code can still run any command:
    kernels execute arbitrary code); client IP and scheme taken from the X-Forwarded-* / X-Real-IP headers set by Caddy;
    file browser rooted at WORK. Returns the Python source as a string.
    """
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
    """argv list that starts the Trino server with the jlinked JRE (no shell, no launcher script).

    JVM sizing comes from TRINO_JAVA_OPTS (split on whitespace; the Dockerfile sets the same value as the fallback here):
    heap 128 MB initial / 768 MB max, at most 256 MB of direct (off-heap) buffers and 256 MB of class metadata. Fixed flags, as in
    Trino's recommended jvm.config (with a smaller code cache): the vector API module and native access, exit the JVM on the first
    OutOfMemoryError (Trino must not keep running in an unknown state; launch.py then stops the container), full stack traces,
    a 128 MB JIT code cache, and self-attach allowed. System properties: node.environment "awsathena" (reported by /v1/info),
    node id, data directory /tmp/trino (writable by the app user), the config file and the log-level file under /etc/trino.
    The class path is every jar in /opt/trino/lib (the plugins are found by Trino in /opt/trino/plugin, relative to the cwd).
    """
    opts = os.environ.get("TRINO_JAVA_OPTS", "-Xms128m -Xmx768m -XX:MaxDirectMemorySize=256m -XX:MaxMetaspaceSize=256m").split()
    return (["/opt/jre/bin/java", "-server"] + opts + [
        "--add-modules=jdk.incubator.vector", "--enable-native-access=ALL-UNNAMED", "-XX:+ExitOnOutOfMemoryError",
        "-XX:-OmitStackTraceInFastThrow", "-XX:ReservedCodeCacheSize=128M", "-Djdk.attach.allowAttachSelf=true",
        "-Dnode.environment=awsathena", "-Dnode.id=trino-lite", "-Dnode.data-dir=/tmp/trino",
        "-Dconfig=/etc/trino/config.properties", "-Dlog.levels-file=/etc/trino/log.properties",
        "-cp", "/opt/trino/lib/*", "io.trino.server.TrinoServer"])


def jupyter_env(public_port, environ=None, dotenv=None):
    """Environment of JupyterLab and its kernels: this process's environment without JUPYTER_PASSWORD, plus the connection
    settings read by jupyter/startup.py.

    TRINO_HOST/TRINO_PORT/TRINO_SCHEME point at Caddy's public port (127.0.0.1:<public_port>, http), so notebook queries go through
    the SQL shim like external ones. FAKENEX_USER (the X-Trino-User of q() and %sql) is the configured setting, or else a random
    "user-" + 8 hex digits chosen once per container start: Trino lets every user list and cancel the queries sent under the
    same name, so the kernels must not share a fixed name with the outside clients. `environ` / `dotenv` replace os.environ and
    the .env lookup (tests).
    """
    environ = os.environ if environ is None else environ
    # The variable is removed from the environment given to Jupyter and its kernels. The kernels run as the same uid as this
    # process (PID 1), whose own environment still contains it when it was set as an environment variable.
    env = {k: v for k, v in environ.items() if k != "JUPYTER_PASSWORD"}  # kernels must not see the password
    env.update(TRINO_HOST="127.0.0.1", TRINO_PORT=str(public_port), TRINO_SCHEME="http",
               FAKENEX_USER=setting("FAKENEX_USER", environ, dotenv) or "user-" + secrets.token_hex(4))
    return env


def start_jupyter(password, public_port):
    """Prepares the work directory and the config, then starts "jupyter lab"; returns its Popen.

    Parameters: `password` the clear JUPYTER_PASSWORD (already accepted by jupyter_decision); `public_port` Caddy's port, which
    the kernels use to reach Trino through the shim.
    Side effects: creates WORK and copies the example notebooks from /opt/notebooks into it (an existing file with the same name
    is kept, so user edits survive a Jupyter restart within the container); writes the hashed password into
    ~/.jupyter/jupyter_server_config.py (overwritten on every start); logs the kernels' X-Trino-User (jupyter_env). Exceptions
    (for example jupyter_server missing) propagate to main(), which then keeps Jupyter off. The import is local so the module
    stays importable without Jupyter (tests).
    """
    from jupyter_server.auth import passwd

    WORK.mkdir(parents=True, exist_ok=True)
    for nb in Path("/opt/notebooks").glob("*.ipynb"):
        if not (WORK / nb.name).exists():
            (WORK / nb.name).write_bytes(nb.read_bytes())
    cfg = Path.home() / ".jupyter"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "jupyter_server_config.py").write_text(jupyter_config(passwd(password)), encoding="utf-8")
    env = jupyter_env(public_port)
    print("[launch] jupyter kernels query as user %s" % env["FAKENEX_USER"], flush=True)
    return subprocess.Popen(["jupyter", "lab"], env=env, cwd=str(WORK))


def main():
    """Starts every component, writes the Caddyfile and supervises the child processes until one of them stops.

    Never returns normally: exits 0 on SIGTERM/SIGINT (after stopping the children) and with the child's exit status (or 1)
    when Trino or Caddy stops on its own. Log lines start with "[launch]" and never include the password.
    """
    # runtime/*.py are copied flat into /opt next to this file; make sqlshim, cohort, grow and predicates importable.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sqlshim

    password = setting("JUPYTER_PASSWORD")
    enabled, reason = jupyter_decision(setting("DEBUG"), password)
    print("[launch] jupyter: %s (%s)" % ("ON at %s" % BASE_URL if enabled else "OFF", reason), flush=True)
    # Public port: PORT from the platform if set (Sliplane can set it), else 8080 (the Dockerfile's EXPOSE). Environment only.
    public_port = os.environ.get("PORT") or "8080"
    hook = None
    # Cohort completion (growth of the base for queries that select fewer than 10 patients, cohort.MIN_RESULTS) is on unless
    # FAKENEX_COMPLETE is set to something outside TRUE_VALUES (for example "false"). Any import or construction error leaves it off.
    # A warehouse built from another context document (/data/spec.json says native false, written by
    # datanex_fake.trino_export) grows with the document's rules instead of the clinical simulator (runtime/gengrow.py,
    # reading CONTEXT_FILE); a document without a root table (rows=patients) leaves it off.
    if str(setting("FAKENEX_COMPLETE") or "true").strip().lower() in TRUE_VALUES:
        try:
            import cohort  # needs sqlglot; without it queries simply run as written

            generic = None
            if not warehouse_is_native():
                import gengrow

                generic = gengrow.GenericGrower(CONTEXT_FILE)
                if not generic.usable:
                    raise RuntimeError("no root table")
                print("[launch] cohort completion: rule-based (root table %s)" % generic.root, flush=True)
            # The Augmenter runs its probe and lookup queries directly against Trino (not through Caddy/the shim).
            hook = cohort.Augmenter(("127.0.0.1", TRINO_PORT), generic=generic)
        except Exception as exc:
            print("[launch] cohort completion unavailable (%s)" % type(exc).__name__, flush=True)
    print("[launch] cohort completion: %s" % ("ON" if hook else "OFF"), flush=True)
    # Shim first, in a daemon thread of this process: it binds 127.0.0.1:8082 (raises, and so stops the container, if it cannot).
    # Until Trino listens on 8081 the shim answers 502 "upstream unavailable".
    sqlshim.start(SHIM_PORT, ("127.0.0.1", TRINO_PORT), hook=hook)
    # Trino inherits this process's stdout/stderr (the container log) and its working directory /opt/trino.
    procs = {"trino": subprocess.Popen(trino_command())}
    if enabled:
        try:
            procs["jupyter"] = start_jupyter(password, public_port)
        except Exception as exc:  # Trino must keep serving even if Jupyter cannot start
            print("[launch] jupyter failed to start: %s" % type(exc).__name__, flush=True)
            enabled = False
    # The Caddyfile reflects whether Jupyter really started (a failed start falls back to the landing page); it is regenerated in
    # /tmp on every container start, so nothing of it is baked into the image.
    Path("/tmp/Caddyfile").write_text(caddyfile(public_port, enabled), encoding="utf-8")
    # Caddy's data/config directories (certificates, autosave) default to $HOME/.local/...; point them at /tmp.
    env = dict(os.environ, XDG_DATA_HOME="/tmp/caddy-data", XDG_CONFIG_HOME="/tmp/caddy-config")
    procs["caddy"] = subprocess.Popen(["caddy", "run", "--config", "/tmp/Caddyfile", "--adapter", "caddyfile"], env=env)

    def stop(*_):
        """Sends SIGTERM to every running child, waits up to 10 s in total, then SIGKILLs the ones still running."""
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        deadline = time.time() + 10
        for p in procs.values():
            try:
                p.wait(max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()

    # Container stop (docker stop / redeploy sends SIGTERM to PID 1) and Ctrl-C: stop the children, then exit 0.
    signal.signal(signal.SIGTERM, lambda *a: (stop(), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda *a: (stop(), sys.exit(0)))
    # Supervision loop, once per second. Jupyter is optional: its exit is logged and it is not restarted (its Caddy routes stay,
    # so /jupyter then answers 502). Trino or Caddy exiting ends the container with that child's status (1 if it was 0).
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
