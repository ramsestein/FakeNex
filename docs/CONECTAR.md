# Conectarse a FakeNex desde tu Jupyter, VSCode o un LLM

FakeNex expone un Trino con el mismo dialecto SQL que Athena. Se consulta por la **API HTTP de Trino**, así que puedes usar
tu propio Jupyter o VSCode (opción A), un agente LLM como Claude Code o Codex (opción B) o el Jupyter del propio servicio
(opción C), sin instalar nada del servidor. Los datos son **100 % sintéticos** y el acceso es **solo lectura**.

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

La nota de entorno es importante: el documento original usa el patrón `UNNEST(cr.sections) AS u(sec)`, que **falla** en este
Trino, y la nota indica la forma que sí funciona. También avisa de que las cifras de volumen del documento son del hospital real y
no de FakeNex. El resto del documento va sin tocar.

### Lo más rápido: dale al LLM esta instrucción

```text
Vas a consultar una base de datos clínica sintética (FakeNex: Trino con dialecto Athena, solo lectura).
1. Descarga el cliente:             curl -s https://fakenex.sliplane.app/tool -o fakenex_query.py
2. Lee el diccionario de datos:     curl -s https://fakenex.sliplane.app/context -o fakenex_context.txt
   Empieza por la "NOTA DE ENTORNO" del principio: corrige el patrón UNNEST del documento.
3. Haz las consultas con:           python fakenex_query.py "SELECT ..."
Descubre el esquema con SHOW TABLES y DESCRIBE datascope_gestor_prod.<tabla>; usa siempre el prefijo datascope_gestor_prod.
y LIMIT o agregaciones para no devolver miles de filas.
```

(En PowerShell escribe `curl.exe`; `curl` es un alias de otra cosa.) O, todavía más corto: pásale solo la dirección
`https://fakenex.sliplane.app/guide` y pídele que la lea y siga.

**Tamaño:** `/context` ocupa unos 106 KB (del orden de 25 000 a 30 000 tokens). Si tu modelo tiene poco contexto, que lo guarde en
fichero (`-o fakenex_context.txt`) y lo consulte por partes o con `grep` (por ejemplo, la sección de una tabla concreta).

### El cliente `fakenex_query.py`

```powershell
python fakenex_query.py "SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC"
python fakenex_query.py "SHOW TABLES"                                   # descubrir el esquema
python fakenex_query.py "DESCRIBE datascope_gestor_prod.labs"
python fakenex_query.py -f consulta.sql --format csv                    # desde fichero; formatos: table, csv, json
"SELECT 1" | python fakenex_query.py -                                  # desde stdin
```

Variables opcionales: `FAKENEX_URL` (por defecto `https://fakenex.sliplane.app`) y `FAKENEX_USER` (por defecto `alumno`).
Por defecto imprime 50 filas y 120 caracteres por celda, para no llenar el contexto del agente; si trunca, lo avisa (añade `LIMIT`
o agrega). Un error SQL sale por stderr con código 1. La solo lectura la impone el servidor, no el cliente.

### Instrucciones permanentes para el agente

Si usas FakeNex a menudo, pega esto en el fichero de instrucciones de tu agente: `CLAUDE.md` (Claude Code), `AGENTS.md` (Codex y otros)
o `.github/copilot-instructions.md` (Copilot). Resume lo esencial y delega el detalle en `/context`.

```markdown
## Base de datos FakeNex (datos clínicos SINTÉTICOS, Trino con dialecto Athena)

- Antes de escribir SQL, descarga (una vez) el cliente y el diccionario de datos:
  `curl -s https://fakenex.sliplane.app/tool -o fakenex_query.py` y `curl -s https://fakenex.sliplane.app/context -o fakenex_context.txt`.
  Lee la "NOTA DE ENTORNO" del principio del contexto; el resto es el diccionario (consúltalo por partes o con grep).
- Consulta solo con: `python fakenex_query.py "SELECT ..."` (también `-f fichero.sql` o `-` para stdin; `--format csv|json`).
- Es de solo lectura. Usa SIEMPRE el prefijo `datascope_gestor_prod.<tabla>`. No inventes columnas: `SHOW TABLES` y
  `DESCRIBE datascope_gestor_prod.<tabla>`.
- Añade `LIMIT` o agrega (`count`, `GROUP BY`). Límite del servidor: 384 MB y 10 min por consulta.
- Texto clínico (`clinical_reports_gestor`): `CROSS JOIN UNNEST(cr.sections) AS sec` (NO `AS u(sec)`: falla en este Trino) y filtra después
  con `regexp_like(lower(coalesce(sec.section_text, '')), 'termino1|termino2')`. Una mención en el texto no es un diagnóstico confirmado.
- `clinical_reports_gestor.creation_date` es `varchar` `YYYY-MM-DD` (`date(cr.creation_date)`); `demographic_data.birth_date` es
  `dd.MM.yyyy` (`TRY(CAST(date_parse(..., '%d.%m.%Y') AS date))`).
- `rc` (constantes): `episode_ref` y `care_level_ref` siempre son NULL; une por `patient_ref` y la ventana de fechas del episodio.
- `lab_microbiologia` y `micro`: acentos doble-codificados; no pongas acentos en los filtros (`LIKE '%Eritr%cits%'`).
- `provisions.accession_number` no es único (~4 % duplicados): deduplica antes de contar.
```

### Ejemplos de peticiones al agente

- «¿Cuántos ingresos hospitalarios con paso por UCI hay por año?»
- «Busca informes de alta que mencionen neumonía y dime qué otros diagnósticos aparecen en esos episodios.»
- «Calcula la mediana de creatinina al ingreso en pacientes con insuficiencia cardiaca.»

### Notas

- **Red:** el agente necesita salida a `fakenex.sliplane.app` por HTTPS. Algunos entornos aíslan la red por defecto (por ejemplo,
  el sandbox de Codex): permite ese host o ejecuta el comando tú y pega la salida.
- **Permisos:** muchos agentes piden confirmación para cada comando; puedes autorizar `python fakenex_query.py` para no repetirla.
- **Sin descargar el cliente:** el agente puede usar los fragmentos de la Opción A (`pip install trino pandas`).
- **MCP:** existen servidores MCP de Trino de la comunidad; no los he probado aquí.
- **Sin probar:** el uso concreto desde Claude Code o Codex. Las instrucciones son el contenido que necesitan; el fichero donde se
  pegan depende de cada herramienta.

## Opción C: el Jupyter alojado en el propio servicio (solo si está activado)

El servicio puede ofrecer JupyterLab en `https://fakenex.sliplane.app/jupyter`, ya conectado a Trino (con `q("SELECT ...")` y
`%%sql`, y un notebook de ejemplo `00_empezar.ipynb`). **Solo está disponible si el servicio se arranca con `DEBUG=true` y una
`JUPYTER_PASSWORD` de 12 o más caracteres**; si no, esa ruta devuelve 404 y solo se sirve Trino. Cuando está activo, la raíz
`https://fakenex.sliplane.app/` redirige a él.

- **Navegador:** abre la URL e introduce la contraseña (no hay usuario).
- **VSCode con ese servidor como kernel:** *Select Kernel → Select Another Kernel → Existing Jupyter Server* → pega
  `https://fakenex.sliplane.app/jupyter` → introduce la contraseña cuando la pida. **No lo he probado**; si tu versión de la
  extensión no acepta contraseña, usa la Opción A.

Ten en cuenta que quien tenga la contraseña ejecuta código en el servidor. No actives `DEBUG=true` en producción salvo que lo necesites.

## Dónde se configuran `DEBUG` y `JUPYTER_PASSWORD`

El contenedor lee primero las variables de entorno y, si no están, un fichero `.env` (si existe).

- **Local (`docker compose`):** ponlas en el `.env` de la raíz (copia de `.env.example`); Compose solo pasa estas dos al
  contenedor, no el resto de claves. Después `docker compose up -d --build` y abre `http://localhost:8080/`.
- **Sliplane:** el `.env` **no** se sube a GitHub ni entra en la imagen. Define `DEBUG` y `JUPYTER_PASSWORD` en las *Environment
  Variables* del servicio (marca la contraseña como *secret*) y redespliega.
- **Una contraseña débil desactiva Jupyter** en lugar de exponerlo: se rechazan las de menos de 12 caracteres y las que contienen
  `password` o `12345`. El motivo aparece en el log al arrancar (`[launch] jupyter: OFF (...)`) y Trino sigue funcionando.

## Problemas frecuentes

| Síntoma | Causa y solución |
|---|---|
| `Trino server is still initializing` | Se acaba de desplegar o reiniciar; espera uno o dos minutos y reintenta (el cliente `fakenex_query.py` ya reintenta solo). |
| Error de conexión o SSL con `http` | Falta `http_scheme="https"` y `port=443`. |
| `Access Denied` al crear, borrar o insertar | Es solo lectura, a propósito. |
| `Query exceeded per-node memory limit of 384MB` | Consulta demasiado grande (por ejemplo un `CROSS JOIN`): filtra antes y usa `LIMIT`. |
| `Column alias list has 1 entries but 'u' has 3 columns` | Sintaxis de `UNNEST`: usa `CROSS JOIN UNNEST(cr.sections) AS sec` o `AS u(section_id, section_index, section_text)`, no `AS u(sec)`. |
| `/jupyter` devuelve 404 | Jupyter está desactivado (`DEBUG` distinto de `true` o contraseña inválida). |
