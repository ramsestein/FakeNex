# Conectarse a FakeNex desde un Jupyter local, VSCode o un LLM

FakeNex expone un Trino con el mismo dialecto SQL que Athena. Se consulta por la **API HTTP de Trino**, así que puedes usar tu propio Jupyter o VSCode (opción A), un agente LLM como Claude Code o Codex (opción B) o el Jupyter del propio servicio (opción C), sin instalar nada del servidor. Los datos son **100 % sintéticos** y el acceso es **solo lectura**.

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

## Opción A (recomendada para humanos): tu Jupyter o VSCode local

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

## Opción B: con un LLM (Claude Code, Codex, Copilot...)

FakeNex se describe a sí mismo: el servicio publica **tres direcciones de texto plano, sin autenticación**, y con ellas un
agente se las arregla solo.

| Dirección | Qué devuelve |
|---|---|
| `https://fakenex.sliplane.app/guide` | esta guía |
| `https://fakenex.sliplane.app/tool` | el cliente de consulta: **un solo fichero de Python, sin dependencias** (`fakenex_query.py`) |
| `https://fakenex.sliplane.app/context` | el diccionario de datos completo (el documento de contexto), con una **nota de entorno** al principio |

La nota de entorno avisa de que las cifras de volumen del documento son del hospital real y no de FakeNex, y
confirma que los patrones SQL del documento funcionan **tal cual están escritos**, incluido `UNNEST(cr.sections) AS u(sec)` (con `sec.section_id` o con `section_id` a secas). 

### Lo más rápido: dale al LLM esta instrucción

```text
Vas a consultar una base de datos clínica sintética (FakeNex: Trino con dialecto Athena, solo lectura).
REGLA Nº 1: ejecuta TODAS las consultas de verdad contra https://fakenex.sliplane.app. No inventes, estimes ni simules resultados y no los
sustituyas por otra base de datos. Si el sandbox bloquea la red, NO te rindas: pide al usuario que permita HTTPS (443) a fakenex.sliplane.app
o que apruebe tus comandos curl y python, y espera su respuesta. Si no es posible, marca el SQL como "NO EJECUTADO" y no des cifras.
0. Comprueba la conexión:           curl -sS -m 30 https://fakenex.sliplane.app/v1/info     (debe decir "state":"ACTIVE")
1. Descarga el cliente:             curl -s https://fakenex.sliplane.app/tool -o fakenex_query.py
2. Lee el diccionario de datos:     curl -s https://fakenex.sliplane.app/context -o fakenex_context.txt
   Empieza por la "NOTA DE ENTORNO" del principio.
3. Haz las consultas con:           python fakenex_query.py "SELECT ..."
Descubre el esquema con SHOW TABLES y DESCRIBE datascope_gestor_prod.<tabla>; usa siempre el prefijo datascope_gestor_prod.
y LIMIT o agregaciones para no devolver miles de filas.
```

(En PowerShell escribe `curl.exe`; `curl` es un alias de otra cosa.) O, todavía más corto: pásale solo la dirección
`https://fakenex.sliplane.app/guide` y pídele que la lea y siga.

**Tamaño:** `/context` ocupa unos 106 KB (del orden de 25 000 a 30 000 tokens). Si tu modelo tiene poco contexto, que lo guarde en fichero (`-o fakenex_context.txt`) y lo consulte por partes o con `grep` (por ejemplo, la sección de una tabla concreta).

### El cliente `fakenex_query.py`

```powershell
python fakenex_query.py "SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC"
python fakenex_query.py "SHOW TABLES"                                   # descubrir el esquema
python fakenex_query.py "DESCRIBE datascope_gestor_prod.labs"
python fakenex_query.py -f consulta.sql --format csv                    # desde fichero; formatos: table, csv, json
"SELECT 1" | python fakenex_query.py -                                  # desde stdin
```

Variables opcionales: `FAKENEX_URL` (por defecto `https://fakenex.sliplane.app`) y `FAKENEX_USER` (por defecto `alumno`).
Por defecto imprime 50 filas y 120 caracteres por celda, para no llenar el contexto del agente; si trunca, lo avisa (añade `LIMIT` o agrega). Un error SQL sale por stderr con código 1. La solo lectura la impone el servidor, no el cliente.

### Notas

- **Red (importante):** el agente necesita salida a `fakenex.sliplane.app` por HTTPS (443) **y una shell con `curl` o Python**: una herramienta que solo
  abre URLs (GET) descarga `/tool`, `/context` y `/guide` pero no puede ejecutar SQL, porque Trino exige `POST`. Muchos entornos aíslan la red por
  defecto (el sandbox de Codex, p. ej.): en ese caso el agente debe **pedirte permiso** (permitir ese host, aprobar sus comandos `curl` y
  `python fakenex_query.py`, o ejecutar sin sandbox esa sesión), y no debe inventar resultados. Si no puedes dar acceso, ejecuta tú las consultas y pega la salida.
  El cliente `/tool` y `SKILL.md` ya incluyen esta regla.
- **La base crece:** cuando un filtro lo cumplen menos de 5 pacientes, FakeNex añade 10 que lo cumplen (con `patient_ref ≥ 1000000000`) y se quedan hasta el
  próximo despliegue. Los recuentos cambian con el uso; para ver solo la base original añade `AND patient_ref < 1000000000`.
- **Permisos:** muchos agentes piden confirmación para cada comando; puedes autorizar `python fakenex_query.py` para no repetirla.
- **Sin descargar el cliente:** el agente puede usar los fragmentos de la Opción A (`pip install trino pandas`).
- **MCP:** existen servidores MCP de Trino de la comunidad.
- **Sin probar:** el uso concreto desde Claude Code o Codex. Las instrucciones son el contenido que necesitan; el fichero donde se pegan depende de cada herramienta.

## Opción C: el Jupyter alojado en el propio servicio (solo si está activado)

El servicio puede ofrecer JupyterLab en `https://fakenex.sliplane.app/jupyter`, ya conectado a Trino (con `q("SELECT ...")` y `%%sql`, y un notebook de ejemplo `00_empezar.ipynb`). **Solo está disponible si el servicio se arranca con `DEBUG=true` y una `JUPYTER_PASSWORD` de 12 o más caracteres**; si no, esa ruta devuelve 404 y solo se sirve Trino. Cuando está activo, la raíz `https://fakenex.sliplane.app/` redirige a él.

La contraseña por defecto es **pwd_fakenex_42**

- **Navegador:** abre la URL e introduce la contraseña (no hay usuario).
- **VSCode con ese servidor como kernel:** *Select Kernel → Select Another Kernel → Existing Jupyter Server* → pega `https://fakenex.sliplane.app/jupyter` → introduce la contraseña cuando la pida. **No lo he probado**; si tu versión de la extensión no acepta contraseña, usa la Opción A.

## Problemas frecuentes

| Síntoma | Causa y solución |
|---|---|
| `Trino server is still initializing` | Se acaba de desplegar o reiniciar; espera uno o dos minutos y reintenta (el cliente `fakenex_query.py` ya reintenta solo). |
| Error de conexión o SSL con `http` | Falta `http_scheme="https"` y `port=443`. |
| `Access Denied` al crear, borrar o insertar | Es solo lectura, a propósito. |
| `Query exceeded per-node memory limit of 384MB` | Consulta demasiado grande (por ejemplo un `CROSS JOIN`): filtra antes y usa `LIMIT`. |
| `Column alias list has N entries but 'u' has 3 columns` | Los patrones del documento (`AS u(sec)` y `WITH ORDINALITY AS u(sec, section_pos)`) los adapta el servidor. Con otra lista de alias, nombra los tres campos: `AS u(section_id, section_index, section_text)`. |
| Aparecen pacientes con `patient_ref` ≥ 1000000000 | Son pacientes que FakeNex añadió a la base porque un filtro lo cumplían menos de 5 (la base crece con el uso y se reinicia al redesplegar). Añade `AND patient_ref < 1000000000` para ver solo la base original. |
| `/jupyter` devuelve 404 | Jupyter está desactivado (`DEBUG` distinto de `true` o contraseña inválida). |
