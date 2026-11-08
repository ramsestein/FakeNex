"""IPython startup: connects every notebook to the DataNex Trino. Never fails the kernel if an optional piece is missing.

Where it sits: the Dockerfile copies this file to /home/app/.ipython/profile_default/startup/00-datanex.py, so IPython runs it
at the start of every kernel of the built-in JupyterLab (only started when DEBUG=true and JUPYTER_PASSWORD is strong; see
runtime/launch.py). Names defined here (q, pd, trino, CATALOG, SCHEMA, USER...) end up in the notebook's namespace.

Inputs: TRINO_HOST / TRINO_PORT / TRINO_SCHEME and FAKENEX_USER from the kernel environment. launch.jupyter_env() sets the first
three to 127.0.0.1, the public port (Caddy, default 8080) and http, so notebook queries take the same path as external clients:
Caddy -> SQL shim (UNNEST rewrite + cohort growth) -> Trino. The fallback port 8081 used when TRINO_PORT is missing is Trino
itself, which would skip the shim. FAKENEX_USER is the X-Trino-User of every query: launch.py sets it to the configured value or
to a random "alumno-xxxxxxxx" per container start; without it each kernel picks its own random name. Trino shows and lets cancel
the queries of the same user name, so the notebooks never use the shared name "alumno".

Outputs: q(sql) -> pandas.DataFrame, and (when jupysql is importable) the %sql / %%sql magics bound to the same Trino and user.
pandas and trino are imported unconditionally (both are installed in the image); only the magic setup is guarded.
"""
import os
import secrets
import urllib.parse

import pandas as pd
import trino

# Connection target, normally provided by launch.jupyter_env(); see the module docstring for the 8081 fallback.
TRINO_HOST = os.environ.get("TRINO_HOST", "127.0.0.1")
TRINO_PORT = int(os.environ.get("TRINO_PORT", "8081"))
TRINO_SCHEME = os.environ.get("TRINO_SCHEME", "http")
# Athena-style names: queries can use datascope_gestor_prod.<table> or the bare table name.
CATALOG, SCHEMA = "awsdatacatalog", "datascope_gestor_prod"
# X-Trino-User of q() and %sql (no password: the name only separates your queries from other people's).
USER = os.environ.get("FAKENEX_USER") or "alumno-" + secrets.token_hex(4)

# Notebook display: show up to 200 rows / 50 columns and 200 characters per cell (long report text is still cut there).
pd.set_option("display.max_rows", 200)
pd.set_option("display.max_columns", 50)
pd.set_option("display.max_colwidth", 200)


def q(sql, user=None):
    """Runs a query on Trino and returns a pandas DataFrame (same SQL dialect as Athena).

    Parameters: `sql` is the statement text (one statement, no trailing semicolon needed); `user` is sent as X-Trino-User (default
    USER). There is no authentication: any name is accepted and the server's rules make every user read-only.
    Returns: a DataFrame with one column per result column (empty, without columns, for statements that return none).
    Side effects: opens a new HTTP connection per call and closes it afterwards; all rows are fetched into memory, so an
    unrestricted SELECT on labs or rc (hundreds of thousands of rows) loads them all into the kernel.
    """
    conn = trino.dbapi.connect(host=TRINO_HOST, port=TRINO_PORT, user=user or USER, catalog=CATALOG, schema=SCHEMA,
                               http_scheme=TRINO_SCHEME)
    try:
        cur = conn.cursor()
        # The trino client POSTs the statement and follows nextUri until the query finishes (errors raise trino.exceptions).
        cur.execute(sql)
        rows = cur.fetchall()
        # cursor.description is None for statements without a result set.
        cols = [d[0] for d in cur.description] if cur.description else []
        return pd.DataFrame(rows, columns=cols)
    finally:
        conn.close()


try:  # optional: %sql / %%sql magics
    # get_ipython() is a builtin that exists only inside IPython (linters do not know it), hence the noqa.
    ip = get_ipython()  # noqa: F821
    # jupysql registers the %sql / %%sql magics; it fails here if jupysql is not installed.
    ip.run_line_magic("load_ext", "sql")
    # Results come back as pandas DataFrames, and at most 100 rows are rendered in the cell output.
    ip.run_line_magic("config", "SqlMagic.autopandas = True")
    ip.run_line_magic("config", "SqlMagic.displaylimit = 100")
    # SQLAlchemy URL trino://user@host:port/catalog/schema (needs the trino[sqlalchemy] dialect), with the same USER as q()
    # (percent-encoded, so any FAKENEX_USER value is a valid URL user part).
    ip.run_line_magic("sql", "trino://%s@%s:%d/%s/%s" % (urllib.parse.quote(USER, safe=""), TRINO_HOST, TRINO_PORT, CATALOG, SCHEMA))
except Exception as exc:  # the q() helper above does not depend on this
    # One line in the first cell output (Spanish, for the students); "%%sql" renders as "%sql" after the % formatting.
    print("aviso: la magia %%sql no está disponible (%s); usa q(\"SELECT ...\")" % type(exc).__name__)
