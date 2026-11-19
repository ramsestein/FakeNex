# Connecting to FakeNex from a local Jupyter, VSCode or an LLM

FakeNex exposes a Trino server with the same SQL dialect as Amazon Athena. It is queried through the **Trino HTTP API**, so you
can use your own Jupyter or VSCode (option A), an LLM agent such as Claude Code or Codex (option B) or the service's own
Jupyter (option C), without installing anything server-side. The data are **100 % synthetic** and access is **read-only**.

The examples use the public reference deployment `fakenex.sliplane.app`. For your own deployment, replace the host (a local
`docker compose up` serves `http://localhost:8080`: use `port=8080` and `http_scheme="http"`).

| Item | Value |
|---|---|
| Host | `fakenex.sliplane.app` (or your own deployment) |
| Port / protocol | `443` / **https** |
| Catalog | `awsdatacatalog` |
| Schema | `datascope_gestor_prod` |
| User | any name, but **your own** (for example `user-yourname`); **no password**. Anyone using the same name sees your queries and can cancel them |
| Permissions | read-only (`DROP`, `INSERT`, `CREATE`... return "Access Denied") |
| Limits | 384 MB per query, 10 min, 4 concurrent queries in total and 2 per user group (more are queued); `SET SESSION` and session properties are blocked |

Always prefix tables with `datascope_gestor_prod.` and limit results with `LIMIT`.

## Option A (recommended for humans): your local Jupyter or VSCode

The kernel runs on your computer; only the SQL and the results travel.

### 1. Install

```bash
pip install "trino[sqlalchemy]" pandas "sqlalchemy>=2" jupysql
```

(`jupysql` is only needed for the `%%sql` magic.)

### 2. Query with pandas

```python
import pandas as pd
import trino

conn = trino.dbapi.connect(host="fakenex.sliplane.app", port=443, http_scheme="https", user="user-yourname",
                           catalog="awsdatacatalog", schema="datascope_gestor_prod")

def q(sql):
    cur = conn.cursor()
    cur.execute(sql)
    return pd.DataFrame(cur.fetchall(), columns=[d[0] for d in cur.description])

q("SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC")
```

> `http_scheme="https"` is mandatory for the public deployment: without it the client tries `http` and fails.

### 3. With SQLAlchemy (`pandas.read_sql`)

```python
from sqlalchemy import create_engine, text

engine = create_engine("trino://user-yourname@fakenex.sliplane.app:443/awsdatacatalog/datascope_gestor_prod",
                       connect_args={"http_scheme": "https"})
with engine.connect() as c:
    df = pd.read_sql(text("SELECT count(*) AS n FROM datascope_gestor_prod.demographics"), c)
```

### 4. With the `%%sql` magic (jupysql)

```python
%load_ext sql
%sql engine
```
```sql
%%sql
SELECT count(*) AS n FROM datascope_gestor_prod.tags
```

(`engine` is the object from step 3.)

### 5. Directly through the REST API

Without Trino libraries: send the SQL with `POST` and follow the `nextUri` links until the query finishes.

```python
import time, requests

H = {"X-Trino-User": "user-yourname", "X-Trino-Catalog": "awsdatacatalog", "X-Trino-Schema": "datascope_gestor_prod"}
r = requests.post("https://fakenex.sliplane.app/v1/statement", data="SELECT 1 AS one", headers=H, timeout=60).json()
rows = []
while True:
    rows += r.get("data", [])
    if "error" in r:
        raise RuntimeError(r["error"]["message"])
    if "nextUri" not in r:
        break
    time.sleep(0.2)
    r = requests.get(r["nextUri"], headers=H, timeout=60).json()
print(rows)
```

### In VSCode

1. Install the **Python** and **Jupyter** extensions.
2. Create an `.ipynb` file (*Create: New Jupyter Notebook*) or a `.py` file with `# %%` cells.
3. Pick your Python interpreter in **Select Kernel** (the one with `trino` and `pandas` installed).
4. Paste the snippets above and run the cells.

Steps 2 to 5 were tested against the public deployment from a separate Python environment; their use inside VSCode was not
tested.

## Option B: with an LLM (Claude Code, Codex, Copilot...)

FakeNex describes itself: the service publishes **three plain-text endpoints, without authentication**, and with them an
agent can work on its own.

| Endpoint | Returns |
|---|---|
| `https://fakenex.sliplane.app/guide` | this guide |
| `https://fakenex.sliplane.app/tool` | the query client: **a single Python file, no dependencies** (`fakenex_query.py`) |
| `https://fakenex.sliplane.app/context` | the full data dictionary (the context document), preceded by an **environment note** |

The environment note warns that the volume and data-quality statements in the document describe the production warehouse,
not FakeNex, and confirms that the document's SQL patterns work **exactly as written**, including
`UNNEST(cr.sections) AS u(sec)` (with `sec.section_id` or plain `section_id`).

### The `fakenex_query.py` client

```bash
python fakenex_query.py "SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC"
python fakenex_query.py "SHOW TABLES"                                   # discover the schema
python fakenex_query.py "DESCRIBE datascope_gestor_prod.labs"
python fakenex_query.py -f query.sql --format csv                       # from a file; formats: table, csv, json
echo "SELECT 1" | python fakenex_query.py -                             # from stdin
```

Optional variables: `FAKENEX_URL` (default `https://fakenex.sliplane.app`) and `FAKENEX_USER` (default `user-` plus 8
random hexadecimal digits, different on every run; also `--user`). By default it prints 50 rows and 120 characters per cell,
so as not to flood the agent's context; when it truncates it says so (add `LIMIT` or aggregate). An SQL error goes to stderr
with exit code 1. Read-only access is enforced by the server, not by the client.

### Notes

- **Network (important):** the agent needs outbound HTTPS (443) to the host **and a shell with `curl` or Python**: a tool
  that only opens URLs (GET) can download `/tool`, `/context` and `/guide` but cannot run SQL, because Trino requires `POST`.
  Many environments isolate the network by default (the Codex sandbox, for example): in that case the agent must **ask you for
  permission** (allow that host, approve its `curl` and `python fakenex_query.py` commands, or run that session without the
  sandbox) and must not invent results. If you cannot give access, run the queries yourself and paste the output. The `/tool`
  client and `SKILL.md` already include this rule.
- **The database grows:** when fewer than 10 patients satisfy a filter, FakeNex adds up to 10 that do (with
  `patient_ref ≥ 1000000000`), and they stay until the next deployment (at most 30 growths per hour and 500 per deployment;
  beyond that the response carries the `X-FakeNex-Notice` header and the client prints `NOTICE from FakeNex: ...`). Counts
  change with use; to see only the original database add `AND patient_ref < 1000000000`.
- **Permissions:** many agents ask for confirmation before each command; you can allow `python fakenex_query.py` to avoid
  repeating it.
- **Without downloading the client:** the agent can use the snippets of option A (`pip install trino pandas`).
- **MCP:** community MCP servers for Trino exist.
- **Not tested:** the specific use from Claude Code or Codex. These instructions are the content the agents need; where they
  are pasted depends on each tool.

## Option C: the Jupyter hosted by the service itself (only if enabled)

The service can offer JupyterLab at `/jupyter`, already connected to Trino (with `q("SELECT ...")`, `%%sql` and an example
notebook, `00_getting_started.ipynb`). **It is only available when the service is started with `DEBUG=true` and a
`JUPYTER_PASSWORD` of 12 or more characters** chosen by whoever deploys it; otherwise that route returns 404 and only Trino is
served. When it is enabled, the root `/` redirects to it. Ask the operator of the deployment for the password; it is not
published.

- **Browser:** open the URL and enter the password (there is no user name).
- **VSCode with that server as the kernel:** *Select Kernel → Select Another Kernel → Existing Jupyter Server* → paste the
  `/jupyter` URL → enter the password when asked. **Not tested**; if your version of the extension does not accept a
  password, use option A.

## Common problems

| Symptom | Cause and fix |
|---|---|
| `Trino server is still initializing` | The service was just deployed or restarted; wait a minute or two and retry (the `fakenex_query.py` client retries by itself). |
| Connection or SSL error with `http` | `http_scheme="https"` and `port=443` are missing (public deployment). |
| `Access Denied` when creating, deleting or inserting | It is read-only, on purpose. |
| `Query exceeded per-node memory limit of 384MB` | The query is too large (for example a `CROSS JOIN`): filter earlier and use `LIMIT`. |
| `Column alias list has N entries but 'u' has 3 columns` | The document's patterns (`AS u(sec)` and `WITH ORDINALITY AS u(sec, section_pos)`) are rewritten by the server. With any other alias list, name the three fields: `AS u(section_id, section_index, section_text)`. |
| Patients with `patient_ref` ≥ 1000000000 appear | They are patients FakeNex added because fewer than 10 satisfied a filter (the database grows with use and is reset on redeployment). Add `AND patient_ref < 1000000000` to see only the original database. |
| `/jupyter` returns 404 | Jupyter is disabled (`DEBUG` is not `true` or the password is invalid). |
