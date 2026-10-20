# Conectarse a FakeNex desde tu Jupyter o VSCode

FakeNex expone un Trino con el mismo dialecto SQL que Athena. Se consulta por la **API HTTP de Trino**, así que puedes usar
tu propio Jupyter o VSCode, sin instalar nada del servidor. Los datos son **100 % sintéticos** y el acceso es **solo lectura**.

| Dato | Valor |
|---|---|
| Host | `fakenex.sliplane.app` |
| Puerto / protocolo | `443` / **https** |
| Catálogo | `awsdatacatalog` |
| Esquema | `datascope_gestor_prod` |
| Usuario | cualquiera (por ejemplo `alumno`); **sin contraseña** |
| Permisos | solo lectura (`DROP`, `INSERT`, `CREATE`... dan «Access Denied») |
| Límites | 384 MB por consulta, 10 min, 4 consultas a la vez |

Usa siempre el prefijo `datascope_gestor_prod.` en las tablas y limita los resultados con `LIMIT`.

## Opción A (recomendada): tu Jupyter o VSCode local

El kernel corre en tu ordenador y solo viaja el SQL y los resultados.

### 1. Instalar

```powershell
pip install "trino[sqlalchemy]" pandas "sqlalchemy>=2" jupysql
```

(`jupysql` solo hace falta si quieres la magia `%%sql`.)

### 2. Consultar con pandas

```python
import pandas as pd
import trino

conn = trino.dbapi.connect(host="fakenex.sliplane.app", port=443, http_scheme="https", user="alumno",
                           catalog="awsdatacatalog", schema="datascope_gestor_prod")

def q(sql):
    cur = conn.cursor()
    cur.execute(sql)
    return pd.DataFrame(cur.fetchall(), columns=[d[0] for d in cur.description])

q("SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC")
```

> `http_scheme="https"` es obligatorio: sin él el cliente intenta `http` y falla.

### 3. Con SQLAlchemy (`pandas.read_sql`)

```python
from sqlalchemy import create_engine, text

engine = create_engine("trino://alumno@fakenex.sliplane.app:443/awsdatacatalog/datascope_gestor_prod",
                       connect_args={"http_scheme": "https"})
with engine.connect() as c:
    df = pd.read_sql(text("SELECT count(*) AS n FROM datascope_gestor_prod.demographics"), c)
```

### 4. Con la magia `%%sql` (jupysql)

```python
%load_ext sql
%sql engine
```
```sql
%%sql
SELECT count(*) AS n FROM datascope_gestor_prod.tags
```

(`engine` es el objeto del paso 3.)

### 5. Directamente por la API REST

Sin librerías de Trino: se envía el SQL con `POST` y se siguen los `nextUri` hasta terminar.

```python
import time, requests

H = {"X-Trino-User": "alumno", "X-Trino-Catalog": "awsdatacatalog", "X-Trino-Schema": "datascope_gestor_prod"}
r = requests.post("https://fakenex.sliplane.app/v1/statement", data="SELECT 1 AS uno", headers=H, timeout=60).json()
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

### En VSCode

1. Instala las extensiones **Python** y **Jupyter**.
2. Crea un fichero `.ipynb` (*Create: New Jupyter Notebook*) o un `.py` con celdas `# %%`.
3. Elige tu intérprete de Python en **Select Kernel** (el que tiene instalados `trino` y `pandas`).
4. Pega los fragmentos de arriba y ejecuta las celdas.

Los pasos 2 a 5 están probados contra producción desde un entorno Python aparte; el uso dentro de VSCode no lo he ejecutado yo.

## Opción B: el Jupyter alojado en el propio servicio (solo si está activado)

El servicio puede ofrecer JupyterLab en `https://fakenex.sliplane.app/jupyter`, ya conectado a Trino (con `q("SELECT ...")` y
`%%sql`, y un notebook de ejemplo `00_empezar.ipynb`). **Solo está disponible si el servicio se arranca con `DEBUG=true` y una
`JUPYTER_PASSWORD` de 12 o más caracteres**; si no, esa ruta devuelve 404 y solo se sirve Trino.

- **Navegador:** abre la URL e introduce la contraseña (no hay usuario).
- **VSCode con ese servidor como kernel:** *Select Kernel → Select Another Kernel → Existing Jupyter Server* → pega
  `https://fakenex.sliplane.app/jupyter` → introduce la contraseña cuando la pida. **No lo he probado**; si tu versión de la
  extensión no acepta contraseña, usa la Opción A.

Ten en cuenta que quien tenga la contraseña ejecuta código en el servidor. No actives `DEBUG=true` en producción salvo que lo necesites.

## Dónde se configuran `DEBUG` y `JUPYTER_PASSWORD`

El contenedor lee primero las variables de entorno y, si no están, un fichero `.env` (si existe).

- **Local (`docker compose`):** ponlas en el `.env` de la raíz (copia de `.env.example`); Compose solo pasa estas dos al
  contenedor, no el resto de claves. Después `docker compose up -d --build` y abre `http://localhost:8080/jupyter`.
- **Sliplane:** el `.env` **no** se sube a GitHub ni entra en la imagen. Define `DEBUG` y `JUPYTER_PASSWORD` en las *Environment
  Variables* del servicio (marca la contraseña como *secret*) y redespliega.
- **Una contraseña débil desactiva Jupyter** en lugar de exponerlo: se rechazan las de menos de 12 caracteres y las que contienen
  `password` o `12345`. El motivo aparece en el log al arrancar (`[launch] jupyter: OFF (...)`) y Trino sigue funcionando.

## Problemas frecuentes

| Síntoma | Causa y solución |
|---|---|
| `Trino server is still initializing` | Se acaba de desplegar o reiniciar; espera uno o dos minutos y reintenta. |
| Error de conexión o SSL con `http` | Falta `http_scheme="https"` y `port=443`. |
| `Access Denied` al crear, borrar o insertar | Es solo lectura, a propósito. |
| `Query exceeded per-node memory limit of 384MB` | Consulta demasiado grande (por ejemplo un `CROSS JOIN`): filtra antes y usa `LIMIT`. |
| `Column alias list has 1 entries but 'u' has 3 columns` | Sintaxis de `UNNEST`: usa `CROSS JOIN UNNEST(cr.sections) AS sec` o `AS u(section_id, section_index, section_text)`, no `AS u(sec)`. |
| `/jupyter` devuelve 404 | Jupyter está desactivado (`DEBUG` distinto de `true` o contraseña inválida). |
