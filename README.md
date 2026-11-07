# FakeNex – datos sintéticos para probar DataNex (fase tabular)

Generador **100 % sintético** de las 30 tablas tabulares de `datascope_gestor_prod`, con columnas, tipos y
formatos leídos directamente de `context_2026-09-09.txt` (el esquema no está copiado: se parsea en cada ejecución,
así que si regeneras el contexto basta con volver a ejecutar).

> Enfoque tipo Synthea, pero en Python: Synthea real necesita Java (no instalado aquí) y produce FHIR/CSV con otro
> modelo, que habría que transformar igualmente. Aquí se simulan líneas temporales de pacientes con módulos de
> enfermedad (`datanex_fake/modules.py`) y se emite directamente el modelo DataNex.

## Uso

```powershell
python -m datanex_fake --patients 2000 --seed 42 --out out
python -m datanex_fake --help
python -m unittest discover -s tests
```

Opciones útiles: `--start/--end` (por defecto 2018-01-01 → 2025-12-31), `--rate-scale` (multiplica la incidencia
aguda), `--no-mojibake`, `--no-quirks`, `--skip-validate`. Misma semilla ⇒ mismos ficheros (verificado entre procesos).

Salida: un CSV por tabla (UTF-8, cabecera = nombres del esquema, `NULL` = celda vacía, timestamps
`YYYY-MM-DD HH:MM:SS`, fechas `YYYY-MM-DD`) + `manifest.json` (semilla, filas por tabla, casos por módulo).

## Qué se simula

- **Pacientes**: pirámide de edad envejecida, comorbilidades crónicas dependientes de edad/sexo
  (HTA, DM2, FA, IC, EPOC, ERC, cáncer…), antropometría, mortalidad de fondo (Gompertz) y posterior al alta.
- **Módulos agudos** (urgencias → ingreso/HAH/alta): neumonía, IC, IAM, ictus, EPOC, urosepsis, apendicitis,
  colecistitis, fractura de cadera, hemorragia digestiva alta, cetoacidosis, IRA, FA, COVID-19 (solo 2020-03→2022-06),
  urgencias menores; **cirugía programada** (colon, prótesis de rodilla, lista de espera, preanestesia);
  **partos** (con recién nacido `HOSP_RN` como paciente nuevo). Estacionalidad invernal y olas COVID.
- **Gravedad dinámica**: cada ingreso tiene una trayectoria de gravedad que modula analítica, constantes, UCI,
  noradrenalina/insulina en perfusión y desenlace.
- Se rellenan las 30 tablas con coherencia entre ellas (ver validador).

## Rarezas documentadas que se reproducen a propósito (desactivables con `--no-quirks` / `--no-mojibake`)

`rc.episode_ref` y `rc.care_level_ref` siempre NULL; artefactos de monitor (TAS=1, SpO2=4); `FIO2`/`PULSIOX` en %;
`PES=0.0` ocasional; `provisions.accession_number` duplicado (~4 %), `prov_descr` con salto de línea final y
`level_1_ref` con `_inferido`; texto doble-codificado en `micro` y `lab_microbiologia`; noradrenalina como
`'N.D.'` sin ATC desde 2022-11-23; perfusión filed bajo el ATC del diluyente; cirugías con `start_date` NULL y
`mov_ref = 0`.
**No** se reproducen los huecos de carga reales (administrations decayendo en 2025, care_levels incompleto 2025-Q1,
cortes distintos por tabla): son artefactos del hospital, no de la clínica.

## Validador (`datanex_fake/validate.py`, se ejecuta tras generar)

Cabeceras y tipos contra el esquema; PK únicas; FK `patient_ref`/`episode_ref`; episodio ↔ paciente; orden temporal;
movimientos dentro de su nivel y de su episodio; niveles/movimientos solo en EM/HAH/HOSP*; un único diagnóstico `P`
por hospitalización; vínculos `treatment_ref`, `surgery_ref`, `antibiogram_ref`, patología; sin actividad tras el
fallecimiento ni antes del nacimiento; rangos plausibles de laboratorio y peso; y un perfil (estancia, mortalidad, UCI).

## Decisiones y límites (leer antes de confiar en un resultado)

- **Diccionarios de DataNex (`dicc/`)**: los `*_ref`/`*_descr` de laboratorio **no son inventados**. `dicc/` contiene
  47 exportaciones de los diccionarios reales y `datanex_fake/dictionaries.py` las lee; en concreto, la tabla
  `dic_lab_loinc` es el diccionario real completo (5.114 filas, no la treintena de parámetros que usa el generador) y
  cada fila de `labs` referencia un `lab_sap_ref` que existe en ella, con su `lab_descr` y su `loinc_code` reales.
  El código de laboratorio y su descripción no se escriben a mano: `catalogs.py` los resuelve del diccionario, así que
  no pueden desviarse (`tests/test_dictionaries.py` lo comprueba).
- **Unidad informada vs unidad canónica**: `dic_lab_loinc.units` es la unidad canónica del parámetro (lo que dice el
  contexto) y `labs.units` la que informa el laboratorio. Coinciden salvo en PCR (`mg/L` en `labs`, `mg/dL` canónico) y
  lactato (`mmol/L` en `labs`, `mg/dL` canónico): el diccionario real no ofrece esos parámetros en la unidad que se
  informa, y convertirla contradeciría el texto ya versionado en `data/text/`.
- **Códigos ilustrativos (resto)**: ICD-10, ICD-10-PCS, ATC, SNOMED, DRG y los códigos locales (`MIC*`, `Q*`, unidades
  `ou_*`, `prov_ref`) siguen siendo plausibles pero **no validados** contra catálogos oficiales; solo se respetan los
  citados en el contexto (p. ej. `Q01972`).
- `adm_disch.mot_type`: el contexto dice `ST`/`END` pero sus filas de ejemplo muestran `START`; se usa `ST`/`END`.
- `movements` no tiene `mov_ref`; `surgery.mov_ref` se rellena con el índice (1-based) del movimiento de quirófano dentro del episodio.
- `labs.care_level_ref` se informa mientras el episodio está activo pero, como en el contexto, no es clave de `care_levels` de forma fiable.
- Las proporciones **no** imitan a ningún hospital; sirven para probar consultas, no para estimar prevalencias.
- `clinical_reports_gestor` (texto) queda para la fase 2.
- Sobre `.env`: no se usa ni se lee.

## Estructura

`schema.py` (parser) · `catalogs.py` (unidades, analítica, fármacos, micro…) · `dictionaries.py` (lector de `dicc/`) ·
`modules.py` (enfermedades) · `sim.py` (pacientes, eventos, ambulatorio) · `inpatient.py` (urgencias→ingreso→cirugía→
codificación) · `clinical.py` (emisores de filas) · `writer.py` · `validate.py` · `cli.py` · `tests/`.

Cómo funciona cada pieza y cómo se encadenan (generador, validación, imagen, proxy SQL, crecimiento de la base, texto):
[docs/ARQUITECTURA.md](docs/ARQUITECTURA.md). Problemas conocidos de la revisión de noviembre de 2026, por prioridad:
[docs/REVISION_2026-11.md](docs/REVISION_2026-11.md).

## Fase 2 – informes de texto (`clinical_reports_gestor`)

```powershell
python -m datanex_fake.text --limit 20 --out out_text            # DeepSeek (deepseek-flash), clave de .env
python -m datanex_fake.text --backend mock --limit 5 --out x     # sin red
```

Genera informes `IA_ALTA` (alta), `IQ` (quirúrgico) e `IR_IMAGE` (prueba de imagen) a partir de los episodios de `out/`,
con `section_id` del diccionario del contexto. Salida: `clinical_reports_gestor.jsonl` (campos del esquema, con
`demographic_data` y `sections` anidados), `reports_audit.jsonl` y `run_manifest.json`.

**Política de datos de `docs_seed/`**: el texto semilla **no sale de la máquina**. Al LLM solo van (a) un perfil de estilo
agregado (longitud, frase media, abreviaturas y encabezados presentes en ≥5 documentos; con <5 documentos no se
publica ni eso) y (b) los hechos sintéticos del episodio. Las semillas se usan localmente solo para auditar fugas.

**Auditoría** (prompt antes de enviar, respuesta antes de guardar): PII (email, teléfono, DNI/NIE, números largos, URL,
firmas, «Dr./Dra. Nombre», nombre del centro real, fecha de nacimiento del paciente), solapamiento literal con las
semillas (n-gramas de 6; ≥3 ⇒ rechazo), tokens raros de las semillas, y coherencia con las tablas (sexo, exitus,
diagnóstico principal, fechas ajenas a los hechos = aviso). Los informes rechazados **no se guardan** (solo hash y motivo;
`--debug-keep-rejected` es un opt-in explícito).

**Trazabilidad**: cada informe tiene en `reports_audit.jsonl` su prompt (solo hechos sintéticos), hash del prompt y de la
respuesta, modelo, versión y hash de la plantilla, hash del perfil de estilo, ids (sha256) de las semillas, tablas y
filas de origen, tokens y resultado de la auditoría. `run_manifest.json` resume la ejecución.

**Cobertura por paciente** (`--per-patient 5 --patients N --max-course 1`): reparte hasta 5 documentos de tipos distintos
por paciente (`IA_VAL_INI`, `IA_ALTA`, `IQ`, `IR_IMAGE`, `IA_INTR`, y `NOTA_CLIN` = curso clínico, como máximo 1 por
paciente). Solo entran pacientes que llegan a 5 (`--allow-short` para incluir al resto). `--resume` conserva lo aceptado
y reintenta solo lo rechazado (los intentos previos quedan en `reports_audit_attempts.jsonl`).

Límites: con `docs_seed/` vacía no hay perfil de estilo ni auditoría contra semillas (se aplican las demás); la
auditoría de fugas es heurística y no sustituye una revisión de privacidad del centro.

## Trino estilo Athena (imagen autocontenida)

Un solo `Dockerfile` en la raíz construye todo: (1) genera los datos tabulares con semilla fija (`--patients 2000 --seed 42`),
(2) crea el metastore Hive de Trino sobre Parquet con los tipos exactos del contexto y (3) deja una imagen mínima
(~340 MB; la oficial de Trino pesa 2,4 GB): JRE recortado con `jlink`, solo el conector Hive, base distroless, usuario sin root.
El texto (`clinical_reports_gestor`) no se regenera en el build (cuesta llamadas al LLM): va versionado en `data/text/`, y el
build **falla** si no corresponde con los datos generados (`check_text_refs`). Catálogo `awsdatacatalog`, esquema
`datascope_gestor_prod`, 31 tablas, Trino 483 (misma familia que el motor v3 de Athena).

```powershell
docker compose up -d --build                         # local: http://localhost:8080
python -m datanex_fake.trino_check                   # recuentos, tipos, consultas Athena y solo lectura
```

Conexión (sin contraseña): JDBC `jdbc:trino://localhost:8080/awsdatacatalog/datascope_gestor_prod`, o CLI:
`docker exec -it datanex-trino-lite /opt/jre/bin/java --enable-native-access=ALL-UNNAMED -jar /opt/trino-cli.jar --catalog awsdatacatalog --schema datascope_gestor_prod`.
Las consultas con prefijo `datascope_gestor_prod.` funcionan igual que en Athena.

**Seguridad (pensada para exponerlo)**: todos los usuarios son de solo lectura (no hay `admin`: sin autenticación sería
suplantable con una cabecera), la UI web está desactivada (mostraría las consultas de todos), cada usuario solo ve sus
consultas, y hay límites: 384 MB por consulta, 10 min, 4 consultas concurrentes y 30 en cola. Una consulta abusiva
(`CROSS JOIN` de `labs`) se corta a los pocos segundos. **No hay autenticación**: limita el acceso con el control de IPs de
Sliplane o un proxy si no quieres que cualquiera lo consulte.

### Despliegue en Sliplane

Sliplane despliega desde GitHub usando el `Dockerfile` (no soporta docker-compose; `docker-compose.yml` es solo para local).
1. Sube el repo a GitHub y conéctalo en Sliplane (**Deploy Service → GitHub**); ruta del Dockerfile `/Dockerfile`, contexto `/`.
2. **Expose Service**: activado, protocolo **TCP/HTTP**, puerto `8080` (se detecta por el `EXPOSE`; si hiciera falta, `PORT=8080`).
3. **Health check**: ruta `/v1/info` (devuelve 200 sin autenticación; la raíz `/` redirige).
4. Sin volúmenes: los datos van dentro de la imagen (redeploy = datos nuevos, sin riesgo de corrupción). Sin variables de entorno obligatorias.
5. Servidor con **≥ 2 GB de RAM** sin Jupyter (Trino usa ~1 GB; se ajusta con `TRINO_JAVA_OPTS`, por defecto `-Xmx768m`) y **≥ 4 GB** si activas Jupyter.

#### Despliegues manuales (en vez de uno por commit)

Cada despliegue reconstruye la imagen y descarta los pacientes que el crecimiento de la base añadió desde el anterior, así que conviene desplegar de vez
en cuando (por ejemplo, una vez al mes) a mano. Configuración, una sola vez:
1. En Sliplane, en el servicio → **Deploy rules**: desactiva **Autodeploy** («Automatically deploy new commits»). A partir de ahí un `git push` ya no despliega.
2. Cuando quieras desplegar: **Deploy** en el panel del servicio, o la **Deploy Hook** desde donde te venga bien (un `GET`/`POST` a esa URL). No guardes el hook
   en el repositorio ni lo pegues en un chat; si se filtra, rótalo en Sliplane (invalida la URL anterior).
3. Comprueba que ha arrancado una instancia nueva: `curl -sS https://fakenex.sliplane.app/v1/info` debe devolver `"starting":false` y un `coordinatorId`
   distinto del anterior, y luego pasa una consulta de humo con `tools/fakenex_query.py` (por ejemplo `SELECT count(*) FROM datascope_gestor_prod.episodes`,
   que en una imagen recién desplegada da 29837).

Avisos: lo que se suba a `main` no estará en producción hasta que despliegues; cambiar variables de entorno o los ajustes del servicio en
Sliplane también redespliega (*«Updating configuration triggers a redeploy»*).

Los clientes se conectan por HTTPS al dominio de Sliplane (guía en [docs/CONECTAR.md](docs/CONECTAR.md)). Un proxy Caddy escucha en
el puerto 8080 y reenvía a Trino (puerto interno 8081) y, si está activado, a Jupyter (`/jupyter`); Trino interpreta las cabeceras
`X-Forwarded-*` (`http-server.process-forwarded=true`). El build en Sliplane descarga `trinodb/trino:483` (~1 GB, solo como fuente
de jars) y tarda varios minutos.

### Jupyter en el mismo servicio (`DEBUG=true`)

No es un servicio aparte: va en la misma imagen y en el mismo puerto público, en `https://<servicio>.sliplane.app/jupyter`.
**Solo arranca si `DEBUG=true` y `JUPYTER_PASSWORD` es fuerte** (12+ caracteres, sin `password` ni `12345`); si no, `/jupyter`
devuelve 404, Trino sigue funcionando y el motivo queda en el log (`[launch] jupyter: OFF (...)`). Trae el cliente de Trino, pandas,
matplotlib y jupysql, ya conectado a `awsdatacatalog.datascope_gestor_prod`, y el notebook `00_empezar.ipynb`. Dentro de cualquier
notebook: `q("SELECT ...")` devuelve un DataFrame y `%%sql` funciona si jupysql está disponible.

- **Dónde se definen:** el contenedor lee las variables de entorno y, si no están, un `.env` (si existe). En **Sliplane**
  defínelas en las variables del servicio (la contraseña como *secret*): el `.env` no se sube ni entra en la imagen. En local,
  `docker compose` las toma del `.env` de la raíz (solo esas dos llegan al contenedor).
- **Seguridad:** Jupyter ejecuta código arbitrario; todo el que tenga la contraseña puede usar el servidor (salida a internet
  incluida). Es una única contraseña compartida y sin límite de intentos. Los terminales están desactivados y el proceso no es root.
  No dejes `DEBUG=true` en producción si no lo necesitas.
- **Estado:** el lanzador tiene tests unitarios (`tests/test_launch.py`); el build de la imagen con Python, Caddy y Jupyter no he
  podido probarlo en local (Docker no respondía), se comprueba en producción.
- Cómo conectar tu propio Jupyter, VSCode o un agente LLM (Claude Code, Codex...) a la API: [docs/CONECTAR.md](docs/CONECTAR.md).
- **Documento para agentes** ([docs/SKILL.md](docs/SKILL.md), para compartir; no se publica en `/guide`): explica cómo funciona todo y empieza con la
  **regla nº 1: ejecutar de verdad contra la API**. Los agentes suelen tener el sandbox sin red, así que el documento les obliga a pedir al usuario
  acceso a `fakenex.sliplane.app:443` (o aprobar sus comandos) en lugar de simular o inventar resultados; la misma regla va en la nota de `/context` y
  en el mensaje de error de `/tool` cuando no hay red. Una herramienta que solo hace GET no sirve: Trino exige POST.
- **Endpoints públicos sin autenticación** (texto plano, servidos por Caddy desde la imagen): `/tool` (cliente `tools/fakenex_query.py`),
  `/context` (el documento de contexto **completo**, con una nota de entorno delante) y `/guide`
  (`docs/CONECTAR.md`). Así un LLM solo necesita la URL del servicio. **`/context` publica el documento original**, que procede del
  hospital (volúmenes y notas operativas): es una decisión del propietario; para retirarlo, quita su entrada de `PUBLIC_ROUTES` en
  `runtime/launch.py`. Ojo: con el autodeploy activado, cualquier cambio en `docs/`, `tools/` o `runtime/context_header.txt` reconstruye y redespliega el servicio
  (con los despliegues manuales, ver arriba, llega a producción en el siguiente).

### Publicar en GitHub: qué entra y qué no

- **Fuera** (`.gitignore`/`.dockerignore`): `.env` (claves de API), `docs_seed/` (documentos clínicos reales anonimizados), `out*/`.
- **Dentro**: código, `context_2026-09-09.txt` (necesario para el esquema; **revisa si puede ser público**: procede de fuentes del
  hospital y contiene notas operativas), `data/text/` (texto sintético + auditoría: prompts con hechos sintéticos, hashes e ids
  sha256 de las semillas, nunca su texto) y `data/expected_row_counts.json`.
- CI (`.github/workflows/ci.yml`): tests + reproducibilidad de los datos + build de la imagen + checks Athena contra el contenedor.
- Si cambias el generador o la semilla, regenera `data/text/` (`python -m datanex_fake.text ...`) y `data/expected_row_counts.json`.

### Crecimiento automático de la base (`runtime/cohort.py`, `runtime/grow.py`, `runtime/predicates.py`)

Para practicar y ensayar llamadas antes de lanzarlas en real, **una consulta con filtros que seleccione menos de 5 pacientes no devuelve
un vacío por limitaciones de la base de pruebas**: FakeNex **añade 10 pacientes nuevos a la base** que cumplen esos filtros (en todas las
tablas, con el generador de pacientes) y luego ejecuta la consulta **sin modificarla**. Va en el mismo proxy de `runtime/sqlshim.py`
(solo `POST /v1/statement`, después de la reescritura del `UNNEST`). La base crece mientras el servicio vive; al redesplegar se
reconstruye desde la imagen. Los usuarios siguen sin poder escribir: solo escribe el propio sistema.

1. **Análisis** (con `sqlglot`, dialecto Trino): se extraen los filtros de `WHERE` y `JOIN ... ON` de cada ámbito (consulta, CTE, subconsultas)
   y se asocian a las tablas base: `=`, `<>`, `IN`, `NOT IN`, `LIKE`, `regexp_like`, `<`/`>`, `BETWEEN`, `IS [NOT] NULL`, con envoltorios
   (`lower`, `upper`, `trim`, `coalesce`, `cast`, `year()`, `date()`, `substr(col,1,n)`) y constantes (`current_date`, `date_add`, intervalos).
   Un `OR` de primer nivel aporta una rama por paciente. Lo que no se puede construir (funciones no invertibles, comparaciones entre
   columnas, contenido de las secciones de texto) se ignora.
2. **Sonda**: se ejecuta `SELECT count(DISTINCT patient_ref)` sobre el `FROM/JOIN/WHERE` real de la consulta (sin `GROUP BY`, `ORDER BY` ni
   `LIMIT`). Si hay 5 o más, la consulta pasa sin tocar.
3. **Generación** (`runtime/grow.py`, que usa `datanex_fake`, el simulador de la base): el generador acepta restricciones por columna. Para cada
   paciente se ancla la fecha de la línea temporal en los filtros temporales y se prueban los módulos clínicos (neumonía, sepsis, fractura de
   cadera, parto, visita ambulatoria...); gana el que de forma natural cumple más filtros. Lo que falta (un fármaco, un valor de laboratorio,
   un código que ningún módulo emite) se fuerza sobre filas de ese mismo paciente: se parchean las mejores filas existentes o, si la tabla no
   tiene ninguna, se crea una. Si hay filas reales que cumplen los filtros categóricos, se copia su contenido (código, unidad,
   descripción...) para que el valor forzado sea coherente. El resto de características (episodios, niveles de cuidado, laboratorio,
   microbiología, cirugía...) las genera el simulador. Texto: un curso clínico y cuatro informes al azar de otros pacientes, re-etiquetados
   (cinco del tipo pedido si se filtra por `cr.type`).
4. **Escritura**: `patient_ref`/`episode_ref` ≥ 1.000.000.000; `care_level_ref`, `treatment_ref`, `surgery_ref` y las claves de texto se
   desplazan por lote para no chocar con la base original. Cada tabla recibe un fichero Parquet adicional `grow_NNNN.parquet` junto a los
   existentes (se escribe con nombre oculto y se renombra al final); Trino lo lee en la siguiente consulta. Después se ejecuta la
   consulta del usuario, tal cual.

- **Marcas:** los pacientes añadidos se reconocen por `patient_ref ≥ 1000000000`; la respuesta de la consulta que los disparó lleva la
  cabecera `X-FakeNex-Generated-Cases`. Los recuentos de la base crecen con el uso.
- **Concurrencia:** un único crecimiento a la vez (candado) y se vuelve a sondear dentro del candado, para que dos consultas idénticas
  simultáneas no añadan los pacientes dos veces.
- **Se conserva el cero cuando es el comportamiento real documentado:** un filtro con acento sobre las columnas doble-codificadas
  (`micro.method_descr`, `micro.result_text`, `lab_microbiologia.method_descr/micro_descr/result`) no se completa. Tampoco actúa con filtros
  por `patient_ref`/`episode_ref`, sin filtros o con la cohorte ya ≥ 5.
- **Nunca rompe una consulta:** cualquier fallo interno (tiempo máximo de 150 s, Trino ocupado, SQL no analizable) deja la base como estaba y
  ejecuta la consulta original.
- **Negaciones** (`Pred.neg`, `predicates._negation`, `grow.forbid_groups` / `Grower.enforce`): los filtros dentro de un `NOT EXISTS`, un `NOT IN
  (subconsulta)` o el `ON` de una anti-unión (`LEFT JOIN ... WHERE b.col IS NULL`) no son condiciones positivas sino **grupos prohibidos**: tras
  generar cada paciente se borran las filas suyas que satisfagan todos los filtros de un grupo (en cualquier tabla salvo `episodes` y
  `demographics`; si ahí se incumple, el paciente se descarta). Un grupo sin filtros (`NOT IN (SELECT patient_ref FROM exitus)`) prohíbe todas las filas
  de esa tabla (`op = "any"`). `NOT LIKE` / `NOT regexp_like` son los operadores `nlike` / `nregex` (sqlglot parsea `NOT LIKE` como `Like(negate=True)`).
  Los filtros negados no pasan el control de plausibilidad (prohibir algo imposible se cumple siempre).   Una negación sobre una CTE se trata como positiva. Filtros que se contradicen (`code = 'A' AND code NOT LIKE 'A%'`, un rango de fechas vacío, «tiene X y no tiene X»)
  se rechazan sin generar (`_check_contradictions`).
- **Instancias y duraciones:** cada alias de una misma tabla (autounión, subconsulta, rama de `INTERSECT`) es una instancia con sus propias filas
  (`Pred.alias`, `grow.Keyer`); un filtro `date_diff(unit, col_inicio, col_fin) op N` es un filtro "span" que se fuerza sobre la fila y alarga el
  episodio. La sonda de `INTERSECT`/`UNION` combina los conjuntos de pacientes de cada rama.
- **Valores absurdos, rechazados:** edad superior a 120 años o fecha de nacimiento futura, fechas posteriores a hoy en un `>=`/`>`/`=` (no se aceptan
  pacientes del futuro: los generados terminan siempre antes de hoy), fechas fuera de 1880–2100 y magnitudes no
  clínicas (|valor| > 1e7 en columnas `double`/`real`) lanzan `Implausible` (`predicates.check_plausible`): no se genera nada y la consulta se
  ejecuta tal cual. Los filtros de edad (`date_diff('year', birth_date, ...)`, `year(current_date) - year(birth_date)`) se traducen a
  filtros sobre `birth_date`; una rama imposible de un `OR` se descarta (se evalúa junto con los filtros comunes).
- **Coherencia clínica** (`predicates._check_sex_age`, `_check_measures`): `DX_RULES` asocia prefijos CIE-10 a sexo y edad posibles (embarazo y
  genital femenino solo en mujeres, próstata y genital masculino solo en hombres, Alzheimer ≥ 30, perinatal ≤ 1 año, parto 9–60; la edad en el
  diagnóstico se acota con la ventana de datos de 9 años); `LAB_LIMITS`/`RC_LIMITS` fijan límites fisiológicos absolutos por código o
  descripción y cualquier resultado negativo se rechaza; una duración `date_diff` negativa también. Sin `HAVING`/`QUALIFY`: no se genera.
  Tampoco si un `WHERE`/`ON` mira el contenido de las secciones (`section_text`, `cohort.has_text_filter`): los informes generados son al azar
  y no lo cumplirían (decisión del propietario).
- **Desactivar:** variable de entorno `FAKENEX_COMPLETE=false` en el servicio.
- **Decisión tomada (propietario):** se genera siempre que haya menos de 5 resultados, **incluso con 0 y aunque el valor no exista en la
  base real**. Por eso un vacío casi nunca llega al usuario, y un test que espere cero resultados dejará de verlos (salvo en los casos de
  arriba). Se aparta de lo que ocurriría en el DataNex real: para ver solo la base original, añade `AND <alias>.patient_ref < 1000000000`.
- **Límites conocidos:** las dosis no se validan (decisión del propietario: es contenido clínico); no valida la coherencia clínica de los valores forzados más allá de copiar contenido de filas reales (un código
  inventado puede llevar una descripción que no le corresponde); las condiciones sobre funciones no invertibles o entre columnas no se
  satisfacen; la consulta que dispara el crecimiento tarda varios segundos; el almacenamiento es efímero (disco del contenedor).

Diferencias con Athena real: sin workgroups, sin límite de bytes escaneados, sin Glue (metastore en fichero), sin `OPTIMIZE`/`MSCK`,
y la versión exacta de Trino de Athena no es pública.

### Alineación con el documento de contexto (capa de compatibilidad SQL)

El documento de contexto es la fuente de verdad: sus patrones SQL deben funcionar tal cual. Trino 483 por sí solo rechaza
`UNNEST(cr.sections) AS u(sec)` y `WITH ORDINALITY AS u(sec, section_pos)` (un `UNNEST` de `array(row)` devuelve una columna por
campo), así que `runtime/sqlshim.py` reescribe **solo esas formas** antes de que lleguen a Trino:
`UNNEST(X) AS u(sec)` → `UNNEST(transform(X, e -> ROW(e, e.section_id, e.section_index, e.section_text))) AS u(sec, section_id, section_index, section_text)`.
Así valen `sec.section_id`, `sec.section_text` y también `section_id`/`section_text` a secas (línea 404 del documento). Las demás
formas (`AS sec`, la lista con los tres campos) pasan sin tocar, y no se toca nada dentro de literales, identificadores entre
comillas ni comentarios. Caddy envía a esa capa únicamente `POST /v1/statement` (el resto va directo a Trino).

- **Alcance:** cualquier cliente que use la API HTTP (el cliente de Python, JDBC, `trino-cli`...) y el Jupyter integrado.
- **Se aparta de Trino a propósito:** FakeNex acepta una sintaxis que Trino puro no acepta. Si Athena real la rechazara, los
  alumnos aprenderían algo que allí no vale; es una decisión tomada por tratarse el documento de la fuente de verdad.
- **Comprobado:** 13 tests de la reescritura y del proxy, y los patrones del documento (líneas 150, 265, 272, 392-402 y 404)
  ejecutados contra el Trino de producción tras la reescritura; `trino_check` los incluye como pruebas obligatorias.

