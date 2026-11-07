---
name: fakenex
description: Consulta y prueba FakeNex, un warehouse clínico 100 % sintético (Trino con el dialecto SQL de AWS Athena, solo lectura) que replica el esquema de DataNex. Úsala cuando haya que escribir, ejecutar o evaluar SQL tipo Athena contra tablas clínicas (episodios, diagnósticos, analítica, microbiología, cirugía...) o contra texto clínico (clinical_reports_gestor), o probar un asistente text-to-SQL de DataNex sin datos reales. OBLIGATORIO ejecutar las consultas de verdad contra la API (https://fakenex.sliplane.app); si el sandbox bloquea la red, pide permiso al usuario en vez de simular o inventar resultados.
---

# FakeNex: cómo funciona y cómo probarlo

FakeNex es una réplica **sintética** de DataNex (el data warehouse clínico del hospital) para practicar y probar consultas SQL
sin datos reales. Los pacientes, episodios y textos son inventados: **no hay datos de personas reales**. Es un Trino 483 con el
mismo dialecto SQL que Athena, con el esquema `datascope_gestor_prod` y 31 tablas (30 tabulares y 1 de texto). Es **solo lectura**.

Servicio: `https://fakenex.sliplane.app`.

## 0. Regla nº 1: ejecuta las consultas de verdad contra la API (y pide permiso de red si hace falta)

FakeNex sirve para **comprobar consultas ejecutándolas**, no para razonar sobre ellas. Todo resultado que des («devuelve 12», «funciona»,
«da 0 filas») tiene que salir de haberlo ejecutado **en esta sesión** contra `https://fakenex.sliplane.app`.

1. **Ejecuta, no supongas.** Está prohibido inventar, estimar o «simular» resultados, contestar de memoria o sustituir FakeNex por SQLite,
   DuckDB, pandas u otros datos locales: eso no prueba nada y engaña al usuario. Tampoco escribas «saldría aproximadamente...».
2. **Comprueba la conexión al empezar:** `curl -sS -m 30 https://fakenex.sliplane.app/v1/info` debe devolver un JSON con `"state":"ACTIVE"`.
   Si dice `"starting":true`, el servicio acaba de arrancar: espera uno o dos minutos y repite.
3. **Casi todos los agentes corren en un sandbox con la red bloqueada o filtrada. Si no llegas al servicio, NO te rindas y NO improvises:
   pide acceso al usuario.** Síntomas típicos: `Could not resolve host`, `Network is unreachable`, `Connection refused`, un timeout, un `403` o
   `407` de un proxy, `CERTIFICATE_VERIFY_FAILED`, `Operation not permitted`, o que el propio agente rechace el comando por política.
   Detente y dile al usuario, con estas palabras o parecidas:

   > Necesito salida de red por HTTPS (puerto 443) a **fakenex.sliplane.app** para ejecutar las consultas; ahora mismo el sandbox la bloquea.
   > Por favor, permite ese host (o aprueba/autoriza los comandos `curl` y `python fakenex_query.py`, o ejecútalos fuera del sandbox en esta
   > sesión). Sin eso no puedo comprobar nada y no voy a inventar resultados.

   Pide _qué_ necesitas (host y puerto, o aprobar el comando), no un ajuste concreto: el nombre de la opción cambia de una herramienta y de una
   versión a otra (aprobación por comando, lista de dominios permitidos, activar el acceso a red del sandbox, ejecutar sin sandbox...). Si la
   herramienta pide confirmación por comando, **pídela**: autorizar `curl` y `python fakenex_query.py` para ese host evita repetirla.

4. **Hace falta una shell con red, no basta una herramienta de «abrir URL».** Trino solo acepta consultas por `POST` en `/v1/statement`; un
   navegador, un buscador o una herramienta de fetch que solo hace `GET` pueden descargar `/tool`, `/context` y `/guide`, pero **no pueden ejecutar SQL**.
   Usa `curl`, `python fakenex_query.py` o cualquiera de los clientes de la sección 2.
5. **Si el usuario no puede dar acceso:** que sea él quien ejecute las consultas (su Jupyter o VSCode, guía en `/guide`) y te pegue la salida; tú
   sigues sin inventar nada. Si no hay ninguna vía, entrega el SQL marcado **«NO EJECUTADO: sin acceso a FakeNex»** y no des ninguna cifra.
6. **Pide solo la red.** El acceso de lectura es anónimo: no necesitas ni debes pedir contraseñas, claves de API ni el _deploy hook_.
7. **Informa con lo que has ejecutado:** la consulta exacta y la salida o el recuento. Si la consulta disparó el crecimiento de la base
   (pacientes con `patient_ref ≥ 1000000000`, ver sección 3), dilo, porque cambia lo que verá quien repita la consulta.

## 1. Empezar en tres pasos

Necesitas Python 3 y salida a internet hacia `fakenex.sliplane.app` por HTTPS (si el sandbox la bloquea, lee antes la **sección 0**: hay que pedir permiso
al usuario, no saltarse la ejecución). No hace falta instalar nada más.

```bash
curl -s https://fakenex.sliplane.app/tool    -o fakenex_query.py      # cliente de un solo fichero, solo biblioteca estándar
curl -s https://fakenex.sliplane.app/context -o fakenex_context.txt   # diccionario de datos (unos 106 KB; empieza por una "NOTA DE ENTORNO")
python fakenex_query.py "SELECT count(*) FROM datascope_gestor_prod.episodes"
```

Si tu modelo tiene poco contexto, **no pegues el diccionario entero**: guárdalo en fichero y búscalo con `grep` (por ejemplo `grep -n "### labs" fakenex_context.txt`) o léelo por partes.
Hay también `https://fakenex.sliplane.app/guide`, la guía de conexión para humanos.

## 2. Datos de conexión

| Dato                      | Valor                                                                     |
| ------------------------- | ------------------------------------------------------------------------- |
| Host / puerto / protocolo | `fakenex.sliplane.app` / `443` / **https**                                |
| Catálogo / esquema        | `awsdatacatalog` / `datascope_gestor_prod`                                |
| Usuario                   | cualquiera (cabecera `X-Trino-User`), pero propio (p. ej. `alumno-tunombre`): quien use el mismo nombre ve y cancela tus consultas; **sin contraseña** |
| Permisos                  | solo lectura: `DROP`, `INSERT`, `CREATE`... → `Access Denied`             |
| Límites                   | 384 MB por consulta, 10 min, 4 consultas a la vez (2 por usuario); `SET SESSION` bloqueado |
| Interfaz web de Trino     | desactivada                                                               |

Usa **siempre el prefijo** `datascope_gestor_prod.<tabla>`.

### El cliente `fakenex_query.py`

```bash
python fakenex_query.py "SHOW TABLES"
python fakenex_query.py "DESCRIBE datascope_gestor_prod.labs"
python fakenex_query.py -f consulta.sql --format csv        # formatos: table (por defecto), csv, json
echo "SELECT 1" | python fakenex_query.py -                # SQL por stdin
```

Imprime 50 filas y 120 caracteres por celda (ajustable con `--max-rows` y `--width`) y avisa si trunca. Un error SQL sale por
stderr con código de salida 1. Variables opcionales: `FAKENEX_URL`, `FAKENEX_USER`. Tras un despliegue el servidor responde
«still initializing» durante uno o dos minutos; el cliente reintenta solo.

### Sin descargar el cliente: API REST

El SQL va en el cuerpo de `POST /v1/statement` y se siguen los `nextUri` hasta que no haya más:

```python
import json, time, urllib.request
H = {"X-Trino-User": "alumno-tunombre", "X-Trino-Catalog": "awsdatacatalog", "X-Trino-Schema": "datascope_gestor_prod"}
def call(req): return json.load(urllib.request.urlopen(req, timeout=120))
r = call(urllib.request.Request("https://fakenex.sliplane.app/v1/statement", b"SELECT 1 AS uno", H))
rows = []
while True:
    rows += r.get("data", [])
    if "error" in r: raise RuntimeError(r["error"]["message"])
    if "nextUri" not in r: break
    time.sleep(0.2); r = call(urllib.request.Request(r["nextUri"], headers=H))
print(rows)
```

También sirven `trino-python-client` (`trino.dbapi.connect(host="fakenex.sliplane.app", port=443, http_scheme="https", user="alumno-tunombre", catalog="awsdatacatalog", schema="datascope_gestor_prod")`),
SQLAlchemy (`trino://alumno-tunombre@fakenex.sliplane.app:443/awsdatacatalog/datascope_gestor_prod` con `connect_args={"http_scheme": "https"}`),
JDBC y `trino-cli`. Con cualquiera de ellos hay que indicar https y el puerto 443.

## 3. Qué hay dentro

Datos sintéticos generados con un simulador de trayectorias de pacientes (semilla fija 42), clínicamente plausibles pero **sin
imitar las proporciones de ningún hospital**. El **laboratorio habla el vocabulario real de DataNex**: los códigos SAP, sus
descripciones y su LOINC salen del diccionario `dic_lab_loinc` real, así que `labs` y `dic_lab_loinc` encajan entre sí. Los
demás códigos (CIE-10, ATC, SNOMED, GRD) son plausibles pero **no están validados** contra catálogos oficiales.

- **Cohorte:** 2.133 pacientes; episodios de 2018-01 a 2025-11; 481 fallecidos.
- **Episodios (`episodes.episode_type_ref`):** AM 19.310 (ambulatorio), EM 7.429 (urgencias), HOSP 2.664, HOSP_IQ 598 (ingreso
  quirúrgico), HOSP_RN 133 (recién nacido), HAH 134 (hospitalización a domicilio). Solo EM, HAH y HOSP\* tienen `care_levels` y `movements`.
- **Patologías simuladas:** insuficiencia cardiaca, neumonía, sepsis (urinaria), ictus, infarto, EPOC, fracturas de cadera,
  colecistitis, apendicitis, hemorragia digestiva, cetoacidosis, fallo renal, FA, COVID-19, cáncer colorrectal, prótesis de
  rodilla, partos... Diagnósticos principales más frecuentes: I50.9 (540), J18.9 (517), A41.9 (336), I63.9 (326), I21.4 (242).
- **Texto (`clinical_reports_gestor`):** 7.830 informes de **1.566 pacientes** (5 por paciente, y como máximo 1 de curso clínico),
  todos con `version = 1`, escritos por un LLM a partir de los datos del propio episodio y pasados por una auditoría de fugas y de
  coherencia. 35.902 secciones. `creation_date` va de 2018-01 a 2025-11.
  - Tipos (`cr.type`): `IA_INTR` 2.532, `IR_IMAGE` 1.348, `IA_VAL_INI` 1.224, `IA_ALTA` 1.215, `NOTA_CLIN` 1.100, `IQ` 411.
  - Secciones (`section_id`) por tipo: `IA_ALTA` → MOTIV_CONS, ANTEC, PROC_ACTL, EXP_COMPL, TXT_DIAGN, PLAN_TER, IND_ALTA, SEGUIMN ·
    `IQ` → ANTEC, MOTIV_CONS, OBSR, IN_FDRENAT, CONCL, PLAN_TER · `IR_IMAGE` → CLIN, RESL, CONCL · `IA_VAL_INI` → MOTIV_CONS, ANTEC,
    PROC_ACTL, ZEXPFIS, ORI_DIAG, PLAN_TERA · `NOTA_CLIN` → NOTA_CLN, PLAN_TER · `IA_INTR` → MOTIV_CON2, PROC_ACTL2, CONCL, PLAN_TERA.
    Compruébalo siempre con `SELECT DISTINCT` antes de filtrar: no des por hechos otros códigos.

Filas por tabla: `labs` 396.248 · `rc` 657.611 · `administrations` 161.841 · `diagnostics` 43.420 · `provisions` 40.618 ·
`encounters` 39.011 · `episodes` 30.268 · `dynamic_forms` 26.036 · `adm_disch` 21.916 · `prescriptions` 19.581 · `movements` 12.541 ·
`care_levels` 11.364 · `special_records` 8.482 · `health_issues` 5.616 · `antibiograms` 4.373 · `diagnostic_related_groups` 3.529 ·
`surgery_team` 3.394 · `lab_microbiologia` 2.673 · `micro` 2.254 · `demographics` 2.133 · `surgery_timestamps` 1.794 ·
`perfusions` 1.108 · `procedures` 1.209 · `tags` 840 · `surgery` 598 · `pathology_diagnostic` 520 · `exitus` 481 · `pathology_sample` 260 ·
`surgery_waiting_list` 195 · `dic_lab_loinc` 5.114 (el diccionario real completo) · y `clinical_reports_gestor` 7.830.

Estas cifras son las del despliegue recién arrancado; cambian si se regenera el generador (el servidor reconstruye siempre los mismos datos con la misma semilla) y **crecen en cuanto algún filtro dispara el crecimiento automático de la base** (ver abajo): para comparar con ellas excluye `patient_ref ≥ 1000000000`.

### Crecimiento automático de la base (completado de cohortes)

Cuando una consulta **selecciona una cohorte con filtros** (condiciones en `WHERE` o `JOIN ... ON` sobre columnas de las tablas) y la
**cumplen menos de 10 pacientes**, FakeNex **llama al generador de pacientes con esos filtros, crea 10 pacientes nuevos en todas las tablas y los
añade a la base**; después ejecuta tu consulta tal cual, sin modificarla. Así una consulta realista sobre una relación que esta base no tiene
(o tiene poca) devuelve resultados en vez de un vacío engañoso. Pensado para practicar y ensayar llamadas antes de lanzarlas en real, no para evaluar un asistente.

- **Qué filtros entiende:** igualdad, `IN`, `LIKE`, `regexp_like`, rangos numéricos y de fechas (`BETWEEN`, `>=`, `year(col) = 2030`,
  `date(col)`, `substr(col, 1, 7) = '2030-05'`, `current_date`/`date_add(...)`), `IS [NOT] NULL`, edades (`date_diff('year', birth_date, current_date) > 100`),
  duraciones entre dos columnas de la misma tabla (`date_diff('day', start_date, end_date) > 30`, p. ej. estancias largas en UCI) y `OR` (cada paciente cumple
  una de las ramas, alternándolas). Funciona con `JOIN`, CTE, subconsultas, `INTERSECT`/`UNION` de selects y autouniones (la misma tabla dos veces, p. ej.
  pacientes con pielonefritis **y** neumonía: cada instancia recibe su propia fila); la unión por `patient_ref`/`episode_ref` se mantiene entre las tablas.
  Una duración forzada alarga también el episodio que la contiene.
- **Negaciones:** `NOT EXISTS (...)`, `x NOT IN (SELECT ...)`, `LEFT JOIN ... WHERE b.col IS NULL` (anti-unión) y `NOT LIKE` / `NOT regexp_like`
  se respetan: lo que la subconsulta o el `ON` filtra es lo que el paciente generado **no** puede tener. Ejemplo: «neumonía sin antibiótico»
  (`NOT EXISTS (... atc_ref LIKE 'J01%')`) genera pacientes con neumonía y con sus demás tratamientos, pero sin ningún antibiótico; «pacientes vivos»
  (`NOT IN (SELECT patient_ref FROM exitus)`) genera pacientes sin fila de exitus. Se eliminan del paciente generado las filas que incumplirían la
  negación (nunca episodios ni demografía: si eso hiciera falta, ese paciente se descarta). La negación se respeta también a través de
  paréntesis (`NOT (EXISTS ...)`), CTE (`NOT IN (SELECT ... FROM mi_cte)`), subconsultas en `FROM`, `UNION` y `EXCEPT`. Cuando una negación
  depende de la consulta externa (casos incidentes: `NOT EXISTS (... d2.diag_date < d.diag_date)`) o abarca varias tablas, se aplica de forma
  parcial: se quita lo prohibido sin tocar las filas que exigen los filtros positivos. Si los filtros se contradicen (`code = 'A' AND code NOT LIKE 'A%'`, un rango de fechas vacío, «tiene X y no tiene X»)
  no se genera nada: la consulta devuelve su resultado real.
- **Cómo se generan:** con el mismo simulador que construyó la base (episodios, niveles de cuidado, laboratorio, constantes, administraciones,
  microbiología, cirugía, diagnósticos...). Para cada paciente se prueban los módulos clínicos (neumonía, sepsis, fractura de cadera, parto...) y se
  elige el que ya cumple más filtros; lo que aún falta (un fármaco, un valor de laboratorio, un código que ningún módulo emite) se fuerza sobre filas
  de ese mismo paciente. Ejemplo: «diagnóstico de neumonía y tratamiento con tazocel» genera ingresos por neumonía con su tratamiento. Si hay filas
  reales que cumplen los filtros categóricos, se copia su contenido para que el valor forzado sea coherente; si el valor no existe en la base (un código
  inventado), se fuerza tal cual. Un **nombre o código de laboratorio** (o de constantes, `rc`) forzado se completa siempre con el diccionario real
  (`dic_lab_loinc`, `dicc/rc/rc_sap.csv`): si el nombre existe, la fila toma su código, su unidad y su grupo; si no existe, la fila conserva el nombre
  pedido pero queda **sin código**; y un código inventado se marca como `Parámetro <código> (sintético)` / `Constante <código> (sintético)`. Así ninguna
  fila mezcla dos parámetros (el nombre de uno con el código de otro).
- **Texto:** cada paciente nuevo recibe **hasta cinco informes elegidos al azar, sin repetir,** de otros pacientes (un curso clínico y cuatro
  más; si filtras por `cr.type`, cinco del tipo pedido, y si ese tipo no existe no se genera nada), re-etiquetados con sus claves. Si la consulta filtra por el **contenido** del texto (`regexp_like`/`LIKE` sobre
  `section_text`), **no se genera nada** y devuelve su resultado real (un 0 ahí es legítimo: esa expresión no aparece en los informes).
- **Cómo reconocerlos:** los pacientes y episodios generados tienen `patient_ref` y `episode_ref` **≥ 1.000.000.000** (la base original usa menos de
  9.000.000) y la respuesta del `POST /v1/statement` que los disparó lleva la cabecera `X-FakeNex-Generated-Cases` con el número de pacientes
  añadidos (normalmente 10; menos si algún paciente no se pudo construir).
  Para ver solo la base original añade `AND <alias>.patient_ref < 1000000000`.
- **La base crece y es efímera:** los pacientes quedan en la base (los ven todos los usuarios y todas las consultas siguientes) hasta que el servicio
  se redespliega: entonces se reconstruye desde la imagen y desaparecen. Los usuarios siguen sin poder escribir; solo el propio sistema añade pacientes.
  Los mismos filtros (también con negaciones) generan siempre el mismo tipo de pacientes, pero no se repiten: una vez hay 10 o más, la
  consulta ya no genera más, y si los filtros no llegan a 10 pacientes ni generando, se recuerda y no se vuelve a intentar.
  **Límites:** como mucho 30 crecimientos por hora y 500 por despliegue; al superarlos la consulta devuelve su resultado real y la respuesta
  lleva la cabecera `X-FakeNex-Notice` con el motivo (el cliente lo muestra como `NOTICE from FakeNex: ...` en stderr). Un paciente que no
  puede quedar coherente se descarta, así que un crecimiento puede añadir menos de 10. Ninguna fila generada tiene fecha posterior a ahora.
- **Cuándo NO actúa (la consulta se ejecuta tal cual):** sin filtros (`SELECT count(*) FROM episodes`); filtros por `patient_ref`/`episode_ref`
  concretos; cuando la cohorte ya tiene 10 o más pacientes; filtros con **acento sobre las columnas doble-codificadas** (`micro.method_descr`,
  `micro.result_text`, `lab_microbiologia.method_descr/micro_descr/result`: ahí el cero es el comportamiento real documentado y se conserva);
  y condiciones que no se pueden construir (funciones no invertibles, comparaciones entre columnas, un `OR` sin ramas utilizables).
- **Valores absurdos, rechazados:** si los filtros piden algo que no puede existir —edad superior a 120 años o fecha de nacimiento futura
  (`date_diff('year', birth_date, current_date) > 30000`), **pacientes del futuro** (fechas posteriores a hoy en un `>=`, `>` o `=`; los generados nunca
  tienen fechas posteriores a hoy), fechas que ninguna fecha real cumple (`= DATE '3000-01-01'`; una cota lejana que todas cumplen, como `< DATE '9999-12-31'`, se ignora) o magnitudes no clínicas en valores numéricos
  (`result_num > 1e12`)— no se genera nada y la consulta devuelve su resultado real (normalmente vacío). También se rechazan las
  **combinaciones clínicamente imposibles**: diagnósticos de embarazo/parto o genitales femeninos en hombres, de próstata o genitales masculinos
  en mujeres, Alzheimer antes de los 30 años, partos fuera de 9–60 años; **valores fisiológicamente
  imposibles** de laboratorio y constantes cuando la consulta nombra el parámetro exacto (creatinina negativa, potasio > 15,
  temperatura > 47 ºC, TAS negativa, pH arterial > 9; un resultado negativo sin parámetro concreto) y
  **duraciones negativas** (`date_diff('day', start_date, end_date) < 0`). Los extremos raros pero reales (potasio 9, sodio 105, cáncer de mama en
  hombres) sí se generan. Una rama imposible de un `OR` se descarta
  y se generan las demás. Los filtros de edad con `date_diff('year', ...)` o `year(current_date) - year(birth_date)` sí se entienden
  (se traducen a `birth_date`), también la edad en el momento del evento (`date_diff('year', p.birth_date, d.diag_date) > 80`). Las condiciones sobre agregados (`HAVING count(*) > 40`) no se generan.
- **Efectos que debes tener en cuenta:** un vacío casi nunca aparece (cualquier filtro razonable con menos de 10 pacientes obtiene 10 más, aunque
  el valor no exista en la base real); los recuentos y agregados posteriores incluyen los pacientes generados (`patient_ref ≥ 1000000000`); y la
  consulta que genera tarda más (varios segundos) que las siguientes.

## 4. Reglas SQL que no puedes saltarte

El diccionario completo está en `/context`; esto es lo esencial (extraído de ese documento, que es la fuente de verdad):

- **Dialecto Athena (Trino/Presto):** `regexp_like`, `date_trunc`, `date_add`, `approx_percentile`, `count_if`, `row_number() OVER (...)`, `TRY(...)`.
  La columna `class` de `diagnostics` es palabra reservada: escríbela entre comillas dobles (`"class"`).
- **Texto clínico:** haz `UNNEST` de `sections` **una sola vez** y filtra después. Tal como pide el documento:

  ```sql
  FROM datascope_gestor_prod.clinical_reports_gestor cr
  CROSS JOIN UNNEST(cr.sections) AS u(sec)
  WHERE sec.section_id IN ('MOTIV_CONS', 'MOTIV_CON2')
    AND regexp_like(lower(coalesce(sec.section_text, '')), 'neumon|insuficiencia')
  ```

  Ese patrón (y `WITH ORDINALITY AS u(sec, section_pos)`) funciona tal cual en FakeNex, con `sec.section_id`/`sec.section_text` o con
  `section_id`/`section_text` a secas. **Nota técnica:** Trino puro rechaza esa lista de un solo alias, así que el servidor reescribe
  solo esas dos formas antes de ejecutarlas; no toca `AS sec`, la lista con los tres campos ni nada dentro de literales o comentarios.
  No sé si Athena real acepta el patrón tal cual: si algún día falla allí, el error está en el documento de contexto.

- **Fechas:** `clinical_reports_gestor.creation_date` es `varchar` `YYYY-MM-DD` (usa `date(cr.creation_date)` o `substr(creation_date, 1, 7)`);
  `demographic_data.birth_date` va como `dd.MM.yyyy` (`TRY(CAST(date_parse(..., '%d.%m.%Y') AS date))`). Sin hora del día en los informes.
- **Versiones:** deduplica con `row_number() OVER (PARTITION BY cr.id ORDER BY TRY_CAST(cr.version AS integer) DESC) = 1` (aquí todo es versión 1).
- **Cuentas:** `COUNT(DISTINCT cr.id)` informes, `cr.patient_ref` pacientes, `cr.episode_ref` episodios. Un texto que menciona algo no es un
  diagnóstico confirmado (puede ser sospecha, negación o antecedente); `regexp_like` con variantes en catalán y castellano.
- **Claves:** `patient_ref` y `episode_ref` unen casi todo. `care_level_ref` **no** es clave compartida entre tablas
  (`labs.care_level_ref` no une con `care_levels`): une por `episode_ref` más una ventana de fechas. `movements` no tiene clave
  propia; `surgery.mov_ref` es solo un índice dentro del episodio.
- **`rc` (constantes):** `episode_ref` y `care_level_ref` están **siempre a NULL**; une por `patient_ref` y la ventana de fechas del episodio.
  `FIO2` y `PULSIOX` están en porcentaje. Hay artefactos de monitor (TAS = 1, SpO2 = 4): filtra por plausibilidad antes de mínimos y máximos.
- **`lab_microbiologia` y `micro`:** los acentos del texto están **doble-codificados** (`ò` → `Ã²`). Una búsqueda con acento devuelve 0 filas:
  usa comodines (`LIKE '%Eritr%cits%'`). `lab_microbiologia` no tiene clave común con `micro`.
- **`provisions`:** `accession_number` se repite (~4 %): deduplica antes de contar; `prov_descr` puede acabar en salto de línea
  (`trim(replace(prov_descr, chr(10), ' '))`).
- **`diagnostics`:** un único diagnóstico `P` por hospitalización; `E` urgencias, `A` ambulatorio, `S`/`H` secundarios. `catalog` 12 = CIE-10.
- **`administrations`:** `given = 'X'` significa que **no** se administró. **`perfusions`:** una fila sin `end_date` sigue hasta el cambio siguiente.
- **Acota las fechas** por ambos extremos y comprueba el rango real con `min`/`max` antes de dar una serie por buena.

### Diferencias entre FakeNex y el DataNex real (no uses las cifras del documento)

- **No se replican** los huecos de carga reales (volumen de `administrations` decayendo en 2025, `care_levels` incompleto en 2025-Q1,
  fechas absurdas de los años 2200): aquí son datos completos.
- **Sí se replican** a propósito: `rc` sin `episode_ref`, artefactos de monitor, accesiones duplicadas, acentos doble-codificados en `micro`/`lab_microbiologia`, `PES = 0` ocasional, noradrenalina como `N.D.` sin ATC desde 2022-11-23, cirugías con `start_date` NULL y `mov_ref = 0`.
- No hay workgroups, límite de bytes escaneados (`Bytes scanned limit was exceeded`), Glue ni `OPTIMIZE`/`MSCK`.

## 5. Pruebas de humo (con resultado esperado)

Úsalas para comprobar que la conexión y el servicio funcionan. Los valores corresponden a la imagen construida con el código de
la revisión de noviembre de 2026 (semilla 42 y el texto regenerado entonces); hasta que se despliegue, producción da los anteriores.

```sql
-- T1 esperado: 30268
SELECT count(*) FROM datascope_gestor_prod.episodes;
-- T2 esperado: 2133
SELECT count(*) FROM datascope_gestor_prod.demographics;
-- T3 esperado: AM 19310, EM 7429, HOSP 2664, HOSP_IQ 598, HAH 134, HOSP_RN 133
SELECT episode_type_ref, count(*) AS n FROM datascope_gestor_prod.episodes GROUP BY 1 ORDER BY n DESC;
-- T4 esperado: I50.9 540
SELECT code, count(*) AS n FROM datascope_gestor_prod.diagnostics WHERE "class" = 'P' GROUP BY 1 ORDER BY n DESC LIMIT 1;
-- T5 esperado: 7830
SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor;
-- T6 esperado: 1566
SELECT count(DISTINCT patient_ref) FROM datascope_gestor_prod.clinical_reports_gestor;
-- T7 esperado: 35902 (patrón del documento: UNNEST ... AS u(sec))
SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) AS u(sec);
-- T8 esperado: 2439 (WITH ORDINALITY del documento)
SELECT count(*) FROM datascope_gestor_prod.clinical_reports_gestor cr CROSS JOIN UNNEST(cr.sections) WITH ORDINALITY AS u(sec, section_pos) WHERE sec.section_id = 'MOTIV_CONS' AND section_pos = 1;
-- T9 esperado: 657611 0 0 (rc sin episode_ref ni care_level_ref)
SELECT count(*), count(episode_ref), count(care_level_ref) FROM datascope_gestor_prod.rc;
-- T10 esperado: un número mayor que 0 (comodín) y 0 (acento exacto: la trampa documentada)
SELECT count_if(micro_descr LIKE '%Eritr%cits%'), count_if(micro_descr LIKE '%Eritròcits%') FROM datascope_gestor_prod.lab_microbiologia;
-- T11 esperado: Access Denied (solo lectura)
DROP TABLE datascope_gestor_prod.tags;
-- T12 esperado: 10 y true (completado de cohortes: código inventado + fecha reciente -> se añaden hasta 10 pacientes a la base; la consulta genera y se ejecuta)
SELECT count(DISTINCT patient_ref), min(patient_ref) >= 1000000000 FROM datascope_gestor_prod.diagnostics WHERE code = 'ZZZ99.9' AND diag_date >= timestamp '2026-02-01 00:00:00';
-- T13 esperado: 0 (la base original no tiene ese diagnóstico; los 10 pacientes añadidos tienen patient_ref >= 1000000000)
SELECT count(DISTINCT patient_ref) FROM datascope_gestor_prod.diagnostics WHERE code = 'ZZZ99.9' AND diag_date >= timestamp '2026-02-01 00:00:00' AND patient_ref < 1000000000;
```

Si T1 a T10 dan lo esperado, la conexión, los datos y el patrón de `UNNEST` del documento están bien. Si T11 **no** da `Access Denied`, avisa: no debería poder escribirse. T12 y T13 comprueban el completado de cohortes.

## 6. Qué puedes hacer con FakeNex

- **Practicar SQL de Athena** sobre datos clínicos con las trampas reales (claves que no unen, `rc` sin episodio, acentos rotos, duplicados).
- **Probar un asistente text-to-SQL de DataNex:** lanzarle preguntas en lenguaje natural, ejecutar el SQL que genera aquí y compararlo con una consulta de referencia. Ejemplos de preguntas con solución comprobable: «¿cuántos ingresos con paso por UCI hay por año?» (`episodes` + `care_levels` con `care_level_type_ref = 'ICU'`; ojo: en el DataNex real `care_levels` está incompleto y el documento de contexto advierte que no se use para construir cohortes de ingresos, mientras que FakeNex lo tiene completo, así que aquí esa consulta funciona aunque allí no), «mediana de creatinina en pacientes con insuficiencia cardiaca», «informes de alta que mencionan neumonía y sus otros diagnósticos» (texto + `diagnostics`), «ingresos con exitus» (`adm_disch`, `mot_descr = 'Exitus'`).
- **Probar la búsqueda en texto libre:** negaciones («sin diabetes»), variantes en catalán y castellano, sinónimos, secciones concretas.
- **Probar trampas del documento:** que no se invente columnas, que use el prefijo del esquema, que acote fechas, que deduplique `provisions`, que no
  filtre `procedures.catalog` ni use `labs.care_level_ref` como clave.

Al comparar resultados recuerda que **los números cambian respecto al hospital real**; compara siempre contra consultas ejecutadas en FakeNex.

## 7. Qué no hacer

- No trates los datos como reales ni mezcles conclusiones clínicas con ellos: son inventados.
- **No des ningún resultado que no hayas ejecutado** contra FakeNex ni lo sustituyas por otra base de datos (sección 0).
- **No te quedes en «el sandbox no deja»:** pide al usuario acceso a `fakenex.sliplane.app:443` (sección 0).
- No intentes escribir ni crear objetos (está bloqueado, y no hay usuario administrador).
- No lances consultas sin `LIMIT` ni agregación sobre `labs` o `rc` (396.248 y 657.611 filas) ni `CROSS JOIN` sin condición: el servidor corta a 384 MB.
- No uses ni pidas claves de API, contraseñas ni el _deploy hook_ del servicio: para consultar no hacen falta y no deben circular.
- No inventes columnas, códigos `cr.type` ni `section_id`: descúbrelos con `SHOW TABLES`, `DESCRIBE` y `SELECT DISTINCT`.

## 8. Problemas frecuentes

| Síntoma                                                                                              | Causa y solución                                                                                                                                                       |
| ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Trino server is still initializing`                                                                 | El servicio acaba de desplegarse; espera uno o dos minutos y reintenta.                                                                                                |
| Error de conexión o SSL                                                                              | Falta `https` y puerto `443` (con `trino-python-client`: `http_scheme="https"`).                                                                                       |
| `Could not resolve host`, `Network is unreachable`, timeout, `403`/`407` de proxy, comando rechazado | Sandbox sin red: **no inventes resultados**; pide al usuario permitir `fakenex.sliplane.app:443` o aprobar el comando (sección 0).                                     |
| `Access Denied`                                                                                      | Es solo lectura, a propósito.                                                                                                                                          |
| `Query exceeded per-node memory limit of 384MB`                                                      | Consulta demasiado grande: filtra antes, agrega y usa `LIMIT`.                                                                                                         |
| `Table ... does not exist`                                                                           | Falta el prefijo `datascope_gestor_prod.` o el nombre está mal: `SHOW TABLES`.                                                                                         |
| `Column alias list has N entries but 'u' has 3 columns`                                              | Alias de `UNNEST` fuera de los patrones del documento: nombra los tres campos (`AS u(section_id, section_index, section_text)`) o usa `AS sec`.                        |
| 0 filas buscando texto con acento en `micro`/`lab_microbiologia`                                     | Acentos doble-codificados: usa comodín (`'%Eritr%cits%'`). Con acento el cero es el comportamiento real y no se completa.                                              |
| Aparecen pacientes con `patient_ref` ≥ 1000000000                                                    | Son pacientes que FakeNex añadió a la base porque un filtro lo cumplían menos de 10 (desaparecen al redesplegar). Añade `AND patient_ref < 1000000000` para excluirlos. |
| La raíz del sitio redirige a `/jupyter/` o muestra una página de aterrizaje                          | Jupyter integrado activado o no; no afecta a la API.                                                                                                                   |

## 9. Jupyter (opcional)

El mismo servicio puede alojar JupyterLab en `/jupyter`, ya conectado a Trino, **solo si el propietario lo activa** con `DEBUG=true`
y una contraseña fuerte; si no está activo, `/jupyter` devuelve 404. Para trabajar desde tu propio Jupyter o VSCode no hace falta:
instala `trino[sqlalchemy]` y `pandas` y usa los datos de conexión de la sección 2. La guía con ejemplos está en `/guide`.

## 10. Lo que está comprobado y lo que no

- **Comprobado contra el servicio:** recuentos y tipos de las 31 tablas idénticos al documento de contexto (solo la base original; las generadas se
  excluyen con `patient_ref < 1000000000`); los patrones SQL del documento (líneas 150, 265, 272, 392-402 y 404) con resultados; solo lectura;
  límites de memoria; el cliente `fakenex_query.py`; las pruebas T1 a T13. **Crecimiento de la base** ejecutado en producción: filtros raros por
  diagnóstico, fármaco, laboratorio, constantes, edad, fechas y duraciones (estancia de más de 30 días en UCI); autouniones (pielonefritis **y** neumonía);
  `INTERSECT`; negaciones (`NOT EXISTS`, `NOT IN`, anti-unión con `LEFT JOIN ... IS NULL`, `NOT LIKE`) con verificación de que el paciente
  generado no tiene lo prohibido; rechazo de lo imposible (30000 años, año 9999, fechas futuras, creatinina negativa, parto en hombres, Alzheimer
  en niños); cuatro consultas idénticas a la vez generan una sola vez; y coherencia del vocabulario forzado: un nombre o código de laboratorio/constantes
  fuera de los diccionarios deja la fila sin código y uno real arrastra su descripción, unidad y grupo (`tests/test_grow.py`).
- **Revisión de noviembre de 2026:** sus arreglos (negaciones y crecimiento de la base, coherencia del simulador, texto, límites
  del servicio, usuario por defecto) están cubiertos por tests unitarios y por la CI, pero no se han comprobado aún contra el servicio
  desplegado; lo de arriba se verificó con la versión anterior. Detalle en `docs/REVISION_2026-11.md` del repositorio.
- **No se valida a propósito:** las **dosis** (p. ej. «paracetamol 100 g en una dosis» se genera): es contenido clínico y queda fuera de alcance.
- **Sin comprobar:** cómo se comporta el patrón `UNNEST ... AS u(sec)` en un Athena real; el uso desde Claude Code, Codex o la extensión de
  Jupyter de VSCode en concreto; la calidad clínica de los textos más allá de una auditoría automática de formato, fugas y coherencia con las tablas;
  que un agente con sandbox consiga el permiso de red (depende de cada herramienta: por eso la sección 0).
