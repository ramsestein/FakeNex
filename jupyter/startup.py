"""IPython startup: connects every notebook to the DataNex Trino. Never fails the kernel if an optional piece is missing."""
import os

import pandas as pd
import trino

TRINO_HOST = os.environ.get("TRINO_HOST", "fakenex.internal")
TRINO_PORT = int(os.environ.get("TRINO_PORT", "8080"))
TRINO_SCHEME = os.environ.get("TRINO_SCHEME", "http")
CATALOG, SCHEMA = "awsdatacatalog", "datascope_gestor_prod"

pd.set_option("display.max_rows", 200)
pd.set_option("display.max_columns", 50)
pd.set_option("display.max_colwidth", 200)


def q(sql, user="alumno"):
    """Runs a query on Trino and returns a pandas DataFrame (same SQL dialect as Athena)."""
    conn = trino.dbapi.connect(host=TRINO_HOST, port=TRINO_PORT, user=user, catalog=CATALOG, schema=SCHEMA, http_scheme=TRINO_SCHEME)
    try:
        cur = conn.cursor()
        cur.execute(sql)
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
        return pd.DataFrame(rows, columns=cols)
    finally:
        conn.close()


try:  # optional: %sql / %%sql magics
    ip = get_ipython()  # noqa: F821
    ip.run_line_magic("load_ext", "sql")
    ip.run_line_magic("config", "SqlMagic.autopandas = True")
    ip.run_line_magic("config", "SqlMagic.displaylimit = 100")
    ip.run_line_magic("sql", "trino://alumno@%s:%d/%s/%s" % (TRINO_HOST, TRINO_PORT, CATALOG, SCHEMA))
except Exception as exc:  # the q() helper above does not depend on this
    print("aviso: la magia %%sql no está disponible (%s); usa q(\"SELECT ...\")" % type(exc).__name__)
