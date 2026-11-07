# FakeNex por dentro: arquitectura y funcionamiento

Documento técnico de referencia: qué hace cada pieza, cómo se encadenan y qué invariantes hay que respetar al tocarlas.
El [README](../README.md) explica el *porqué* de las decisiones y cómo usar el sistema; [SKILL.md](SKILL.md) y
[CONECTAR.md](CONECTAR.md) son para quien consulta el servicio. La revisión de código de noviembre de 2026 y el estado de cada
hallazgo (corregido, parcial, sin verificar o descartado por el propietario) están en [REVISION_2026-11.md](REVISION_2026-11.md).
Cada fichero de código lleva además un docstring de módulo y comentarios detallados; este documento es el mapa para orientarse
entre ellos y describe el código **después** de las correcciones de esa revisión.

## Índice

1. [Qué es y mapa del repositorio](#1-qué-es-y-mapa-del-repositorio)
2. [Recorrido de extremo a extremo](#2-recorrido-de-extremo-a-extremo)
3. [El generador tabular](#3-el-generador-tabular-datanex_fake)
4. [Validación](#4-validación-validatepy)
5. [Exportación a Trino y construcción de la imagen](#5-exportación-a-trino-y-construcción-de-la-imagen)
6. [El servicio en ejecución](#6-el-servicio-en-ejecución)
7. [Fase 2: informes de texto](#7-fase-2-informes-de-texto-datanex_faketext)
8. [Cliente y Jupyter](#8-cliente-y-jupyter)
9. [Tests y CI](#9-tests-y-ci)
10. [Cómo cambiar el código sin romper nada](#10-cómo-cambiar-el-código-sin-romper-nada)
11. [Glosario de códigos](#11-glosario-de-códigos)

## 1. Qué es y mapa del repositorio

FakeNex es una réplica **100 % sintética** de DataNex, el data warehouse clínico consultado con AWS Athena (esquema
`datascope_gestor_prod`). Tiene tres partes:

- un **simulador de pacientes** que rellena las 30 tablas tabulares con coherencia clínica y temporal;
- un **generador de informes de texto** (tabla `clinical_reports_gestor`) que usa un LLM con una auditoría de privacidad;
- un **servicio Trino** con el dialecto de Athena, de solo lectura, que además **crece** (genera pacientes nuevos) cuando
  una consulta filtrada devuelve menos de 10 pacientes.

| Ruta | Qué contiene |
|---|---|
| `context_2026-09-09.txt` | El documento de contexto de DataNex: **fuente de verdad del esquema** (columnas y tipos se leen de aquí en cada ejecución) y de los patrones SQL que deben funcionar |
| `dicc/` | 47 exportaciones de diccionarios reales de DataNex (laboratorio, constantes, fármacos...) |
| `datanex_fake/` | El simulador tabular (fase 1), el validador, la exportación a Parquet y la verificación del servicio |
| `datanex_fake/text/` | El generador de informes de texto (fase 2) |
| `runtime/` | Lo que corre dentro del contenedor: lanzador, proxy SQL, crecimiento de la base |
| `trino/` | Configuración de Trino y el script que crea el metastore en el build |
| `tools/fakenex_query.py` | Cliente de un solo fichero (solo biblioteca estándar) que se publica en `/tool` |
| `jupyter/` | Arranque de IPython y notebook de ejemplo del Jupyter integrado |
| `data/text/` | Texto sintético versionado (informes, auditoría, manifiesto) |
| `data/expected_row_counts.json` | Recuentos esperados con `--patients 2000 --seed 42` (regenerados tras las correcciones: 2.133 pacientes, 30.268 episodios, 481 exitus) |
| `docs/` | Guías de uso (CONECTAR, SKILL), esta arquitectura y la revisión |
| `tests/` | Tests unitarios (`python -m unittest discover -s tests`; `FULL=1` añade la reproducibilidad completa) |
| `requirements.txt` | Versiones exactas de numpy, pandas, pyarrow y sqlglot (las mismas en la CI, en el build y en el crecimiento) |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | Imagen, ejecución local y CI |

Fuera del repositorio (`.gitignore`): `.env` (claves), `docs_seed/` (documentos clínicos reales anonimizados, que nunca salen
de la máquina) y `out*/` (salidas locales).

## 2. Recorrido de extremo a extremo

```
                         ┌───────────────── build de la imagen (Dockerfile) ──────────────────┐
context_2026-09-09.txt ─►│ etapa gen:    python -m datanex_fake --patients 2000 --seed 42      │
dicc/  ─────────────────►│               → CSV → validate.py (falla el build si hay errores)  │
data/text/ ─────────────►│               trino_export → Parquet + ddl.sql (+ check_text_refs) │
                         │ etapa build:  jlink JRE, Trino recortado, build-metastore.sh       │
                         │               → /data/warehouse + /data/metastore                   │
                         │ etapa runtime: Python + Caddy + JRE + Trino + datos + runtime/     │
                         └────────────────────────────────────────────────────────────────────┘

petición del cliente ── HTTPS 443 ──► proxy de Sliplane (termina TLS) ── HTTP ──► Caddy :8080
   POST /v1/statement[/] ──────► sqlshim :8082 ─┬─ reescribe UNNEST ... AS u(sec)
                                                ├─ cohort.Augmenter: sonda; si < 10 pacientes,
                                                │  grow genera hasta 10 y escribe grow_NNNN.parquet
                                                │  (como mucho 30 crecimientos por hora y 500 en total)
                                                └─► Trino :8081 (rules.json, grupos de recursos)
   GET/DELETE nextUri, /v1/info, resto ─────────────► Trino :8081
   /tool  /context  /guide ─────────────────────────► ficheros de /opt/public
   /jupyter* (solo con DEBUG=true y contraseña fuerte) ► JupyterLab :8888
```

La respuesta al `POST` lleva `X-FakeNex-Generated-Cases` cuando se generaron pacientes y `X-FakeNex-Notice` cuando hacía falta
crecer pero un límite lo impidió. La fase de texto no se ejecuta en el build (cuesta llamadas al LLM): se ejecuta en local y su
salida se versiona en `data/text/`; el build solo comprueba que sigue encajando con las tablas regeneradas (y falla si no).

## 3. El generador tabular (`datanex_fake/`)

### 3.1 Flujo general

```
cli.main(argv)
  ├─ comprobación de argumentos                         # fechas ISO, inicio ≤ fin, no negativos, --context (código 2)
  ├─ schema.tabular_schema(context_2026-09-09.txt)     # 30 tablas tabulares, columnas y tipos
  ├─ generator.generate(Config)                        # Sim(InpatientMixin, ClinicalMixin, SimBase).run()
  │     ├─ make_patient / emit_patient                 # demographics, health_issues
  │     ├─ sample_events                               # eventos por año civil (agudos, partos, ambulatorio)
  │     ├─ run(): heap de eventos por paciente         # update_body antes de cada evento de un niño
  │     │     ├─ process_am      → episodios AM, encounters, labs, provisions... (el bloque acaba antes del siguiente agudo)
  │     │     └─ process_acute   → urgencias → ingreso/HAH/cirugía → codificación (inpatient.py)
  │     └─ finish()                                    # exitus y la tabla dic_lab_loinc
  ├─ writer.write_all(sim, schema, out)                # un CSV por tabla + manifest.json (todo comprobado antes de escribir)
  └─ validate.validate_dir(out, schema, cfg)           # salvo --skip-validate
```

Todo el estado vive en **una única instancia** de `Sim`: los mixins acceden a `self.r` (el único generador aleatorio),
`self.t` (las filas, `{tabla: [dict, ...]}`) y `self.cfg`, y se llaman entre sí a través de `self`. No hay nombres de
método repetidos entre las tres clases, así que el orden del MRO no altera el resultado. `runtime/grow.py` hereda de
`Sim` (`GrowSim`) solo para que `patient_ref` y `episode_ref` salgan del bloque reservado a cada lote
(`ID_BASE + lote × ID_BLOCK`, siempre ≥ 1.000.000.000).

**Determinismo.** Con el mismo `Config` la salida es idéntica byte a byte, también entre procesos con distinto
`PYTHONHASHSEED` (comprobado en la revisión, 31 ficheros con el mismo md5, y de nuevo tras las correcciones con 1, 2, 3, 777,
999, 4242 y aleatorio). Para conservarlo: un solo RNG, los `set` solo se recorren ordenados, los `dict` por orden de inserción,
y el orden de las entradas de `catalogs.py` forma parte de la generación (reordenar un catálogo cambia los datos).

### 3.2 Módulos

**`cli.py`** — línea de comandos. Comprueba los argumentos antes de generar nada (`ap.error`, código 2): `--start/--end` en
ISO e inclusivas, `--start` no posterior a `--end`, `--patients` y `--rate-scale` no negativos y un `--context` que exista
(una ruta relativa se busca en el directorio actual y después en la raíz del repositorio, `REPO_ROOT`, así que el valor por
defecto funciona desde cualquier directorio). Un periodo de 46 días o menos se acepta con un aviso: no empieza ningún evento en
los últimos 45 días (`EVENT_MARGIN_DAYS`). Después parsea el esquema, construye `Config` (`--patients`, `--seed`, `--start/--end`,
`--rate-scale`, `--no-mojibake`, `--no-quirks`), genera, escribe en `--out`, imprime los recuentos y valida pasando el `Config`.
Los CSV se escriben **antes** de validar. `--rate-scale` multiplica la probabilidad anual de cada módulo muestreado (urgencias,
COVID-19, las dos cirugías programadas) y de los partos; no escala los bloques ambulatorios, los seguimientos, la prevalencia
crónica ni la mortalidad de fondo, y deja de ser lineal al saturarse (como mucho 3 eventos por paciente, módulo y año, con
probabilidad `min(λ, 0,6)`, y un parto por año con 365 días de separación). Está documentado así; no se hizo lineal.

**`__main__.py`** — `python -m datanex_fake` → `cli.main()`, protegido con `if __name__ == "__main__"` (importarlo no genera
nada). Código 0 si genera y valida sin errores, 1 si hay errores de validación o una excepción, 2 si los argumentos no son
válidos. El Dockerfile lo llama con `--patients 2000 --seed 42`.

**`generator.py`** — define `Sim` (la clase ejecutable) y `generate(cfg)`, que la crea, ejecuta `run()` y la devuelve.

**`schema.py`** — lee el esquema del documento de contexto; no hay nada escrito a mano por tabla.
- `parse_schema(path)`: desde `## Tables` hasta el siguiente encabezado de nivel 2 (`## `), cada sección `### tabla` aporta su
  primera tabla markdown con cabecera `| Column` (las tablas «Example rows» se ignoran). Devuelve `OrderedDict` tabla →
  `[(columna, tipo, clave), ...]`; hoy 31 tablas.
- `TEXT_TABLES = {clinical_reports_gestor}`; `tabular_schema` las excluye (quedan las 30 que se escriben en CSV).
- `base_type(tipo)`: `timestamp(3)` → `timestamp`, `integer`/`bigint` → `int`, `double`/`real` → `float`; `date`, `varchar`,
  `row(...)` y `array(...)` → su nombre. Cualquier otro tipo (p. ej. `boolean`) lanza `ValueError` (familias en `FAMILIES`), así
  que un tipo nuevo del contexto detiene el escritor y el validador en lugar de escribirse con `str` sin comprobar.

**`writer.py`** — un CSV por tabla del esquema y `manifest.json`.
- `fmt(valor, familia)`: `None` → celda vacía (NULL; no se distingue de la cadena vacía), timestamp → `YYYY-MM-DD HH:MM:SS`
  (trunca microsegundos), date → ISO, int → `str(int(v))`, float → `.10g`, varchar/row/array → `str`; una familia desconocida
  lanza `ValueError`.
- `write_all`: nombres y orden de columnas del esquema; quita el `_` final de claves que son palabras reservadas
  (`class_` → `class`); columna ausente → NULL; tabla vacía → CSV con solo cabecera. **Todas** las filas se comprueban contra el
  esquema (un plan por cada tupla de claves distinta) y, antes de escribir nada, lanza `ValueError` ante una columna fuera del
  esquema, una columna dada dos veces (`class` y `class_`) o filas de una tabla que el esquema no lista. Dialecto CSV por defecto
  (coma, comillas mínimas, `\r\n`).
- El manifiesto no lleva marcas de tiempo (es reproducible): semilla, pacientes iniciales, periodo, `rate_scale`,
  `mojibake`, `quirks`, filas por tabla y casos por módulo.

**`dictionaries.py`** — lee las 47 exportaciones de diccionarios reales en `dicc/<sección>/<sección>_<entidad>.csv`
(clave = nombre del fichero sin extensión; carpeta alternativa con `DATANEX_DICC`).
- `_read(clave)` (cacheado) normaliza cada celda con `_clean`: colapsa todo el espacio en blanco (saltos de línea y NBSP
  incluidos) y quita una barra invertida final. Por eso `dic_lab_loinc` tiene las mismas filas y en el mismo orden que la
  exportación, pero no es copia byte a byte (57 celdas cambian); el docstring lo dice así.
- `rows(clave)` devuelve **una lista nueva de dicts nuevos** en cada llamada (la caché queda interna).
- `lab(ref)` → (descripción, unidad canónica, LOINC); si un `lab_sap_ref` está repetido se queda con la **primera** fila (la misma
  regla que el test); un código inexistente da `KeyError` y hace fallar el import de `catalogs`.
- Lo usan `catalogs` (al importar), `sim.finish` (tabla `dic_lab_loinc`), `runtime/grow` (vocabulario de laboratorio y
  constantes) y los tests.

**`catalogs.py`** — catálogos clínicos, solo datos. Las tuplas se desempaquetan por posición: **el orden de los campos es
parte de la interfaz**, y el orden de inserción de los dicts afecta a la generación con semilla.
- `SPECIALTIES` (especialidad → `ou_med_ref`, descr, `ou_loc_ref` de planta, descr), `OUTPATIENT_LOC` (sin valor por defecto:
  cada especialidad ambulatoria tiene su consulta), `FACILITY`, `OPERATING_ROOMS`.
- `CHRONIC` (SNOMED, descr, CIE-10, descr, edad base, prevalencia a los 80 años, sesgo masculino, especialidad). Sus SNOMED son
  distintos de los de `sim.ACUTE_SNOMED`: el «Ictus previo» es 275526006 (el ictus agudo, 230690007).
- `_LAB_MODEL`/`LABS` (código SAP, unidad informada, media y desviación del basal, límites de recorte y rango plausible
  del validador, decimales, grupo); descripción y LOINC se resuelven del diccionario real al importar.
- `CATEGORICAL_LABS` (ABO/Rh: sus valores y pesos son los que usa `make_patient` para el grupo del paciente), `PANELS` (`basic`,
  `full`, `icu`, `preop`), `VITALS` (8 campos; la media es la del basal que sortea `set_baselines`), `ROUTES`, `PHFORMS`, `FREQ`
  (horas de dosis del día), `DRUGS` (10 campos), `PERFUSIONS` (9 campos; la bolsa se registra con el ATC de su diluyente:
  B05BA91 «Suero glucosado» para la noradrenalina en SG5 %, B05BB91 suero fisiológico para la insulina), `SAMPLES` (`blood`,
  `urine`, `resp`, `stool`), `ORGANISMS`, `ANTIBIOTIC_PANELS` (probabilidad de resistencia, CMI S/R), `MICRO_DETERMINATIONS`,
  `PROVISIONS` (la categoría 6, imagen, genera además un encuentro `PR`), `SURGERY` (código `Q` local y descripción: 2 campos),
  `SURGERY_TASKS`.

**`sim.py`** — núcleo del simulador.
- `Config`: `n_patients`, `start`/`end` (inclusivos; el fin es a las 23:59), `seed`, `rate_scale`, `mojibake`, `quirks`.
  `SimBase.__init__` lanza `ValueError` si `start > end` o si `n_patients` o `rate_scale` son negativos.
- `Patient` (con `__slots__`): `pid`, nacimiento, sexo (1/2/3/−1), crónicas, talla y peso actuales, `growth` (None en adultos;
  en menores de 18 años, la puntuación z de talla y el desvío de IMC con los que se recalcula su tamaño), `death`, `busy` (hasta
  cuándo está ocupado: un evento anterior se descarta), basales de laboratorio y constantes, nación, especialidades vistas, `mdr`,
  grupo ABO.
- `SimBase`: el RNG `self.r`; `uid` (ids aleatorios sin repetición por tipo) y `new_cl`; `lognorm` (media y desviación
  aritméticas) y `norm` (recortada); `load()` (`load_date` = evento + 0,3–14 h, con tope en fin + 2 días); `enc()`
  (mojibake UTF-8 → cp1252); `diag_ref`, `when` y `weekday_day`.
- `make_patient`: edad en `cfg.start` sorteada de la pirámide `AGE_BANDS` (franjas contiguas 0–18, 18–40, 40–65, 65–80 y 80–96,
  así que cualquier edad es posible); el sexo dado se respeta tal cual y solo cuando es `None` se sortea (1,2 % «otro»/«no
  consta», 3/−1); crónicas con prevalencia por edad y sexo en **dos pasadas**: primero las que no tienen refuerzo y después las de
  `CHRONIC_BOOST` (ERC ×1,6 con DM2 o HTA, insuficiencia cardiaca ×1,8 con HTA o cardiopatía isquémica), para que cada refuerzo vea
  todos sus desencadenantes; antropometría (`set_body`), basales y muerte de fondo. `emit_patient` escribe `demographics` y
  `health_issues`.
- `set_body`: adultos con talla fija y IMC N(27,5; 4,6) (`ADULT_BMI`); si salió OBES, el IMC se trunca a [30,1; 52] y un IMC
  ≥ 30 añade OBES, así que en adultos OBES e IMC ≥ 30 van siempre juntos. Niños: dos sorteos por paciente guardados en
  `p.growth`; `child_body` y `update_body` (sin sorteos) recalculan talla y peso con las curvas `GROWTH_*` antes de cada evento.
- `set_baselines`: la creatinina aplica el factor de sexo antes de la ERC, que se sortea en [1,1; 3,2·f] (una mujer con ERC
  nunca baja de 1,1 mg/dL); la urea sale de la creatinina final.
- `sample_death`: hazard de Gompertz desde los 40 años y 0,0002/año por debajo, multiplicado siempre por (1 + 0,18·n.º de
  crónicas) y ×2 con cáncer; para los nacidos durante el periodo el recorrido empieza en el nacimiento.
- `sample_events`: por año civil, hasta 3 eventos por módulo con probabilidad `min(λ, 0,6)`, partos (mujeres de 17–45 años;
  uno descartado si cae a menos de `MIN_BIRTH_GAP` = 365 días del anterior) y bloques ambulatorios; **no se muestrea nada en los
  últimos 45 días** del periodo (por eso los datos terminan hacia el 16-11-2025 con el fin por defecto 31-12-2025).
  `sample_time` aplica la estacionalidad invernal y las olas COVID.
- `run()`: por paciente, un heap de eventos; se descartan los que caen con el paciente ocupado, después de fin − 45 días o
  con el paciente fallecido (un agudo también si la muerte llega en menos de 36 h); antes de cada evento, `update_body`. Cada
  evento va a `process_am` (episodios AM) o a `process_acute` (`inpatient.py`). `finish()` emite `exitus` y `dic_lab_loinc`.
- `process_am` frente a los agudos: un bloque ambulatorio mantiene `p.busy` hasta su última visita, pero `next_acute` mira la cola
  del paciente y el bloque termina antes del siguiente evento agudo que `run` vaya a procesar (si la primera visita reajustada ya
  cae en él o después, el bloque no se escribe). Las comprobaciones (ocupado, fallecido, agudo siguiente) se hacen sobre la hora
  reajustada de la visita (08:00–16:59 de un día laborable), y la analítica ambulatoria queda entre `max(p.busy + 1 h,
  cfg.start)` y la primera visita. Así un bloque solo puede tapar otros eventos ambulatorios, nunca un agudo.
- `schedule_followup` empuja una visita de seguimiento en la cola del paciente; `run` la convierte en un episodio AM.
- Al importarse, **inyecta en `modules.MODULES`** los módulos de parto (`birth_vaginal`, `birth_cesarean`).
- Los recién nacidos no entran en `self.patients`: no tienen cronología propia.
- Constantes: `NEW_CHRONIC` (crónica nueva tras el alta; única fuente de esa relación), `ACUTE_SNOMED`, `NATIONS`, `ED_HOUR_W`
  (perfil horario de urgencias), `COVID_WAVES`, `COVID_WINDOW` (del 01-03-2020 al último instante del 30-06-2022, ambos días
  dentro), `CHRONIC_BOOST`, `AGE_BANDS`, `GROWTH_AGES`/`GROWTH_HEIGHT`/`GROWTH_BMI`, `ADULT_BMI`, `MIN_BIRTH_GAP`.

### 3.3 Módulos de enfermedad (`modules.py`)

Fichero de datos puro: no tiene lógica ni escribe filas. `MODULES` (nombre → dict) lo usan `sim.sample_events`/`sample_time`
para decidir **cuándo** ocurre un evento, `inpatient.process_acute` para decidir **qué pasa** en él y `runtime/grow.py` para
ejecutar un módulo a demanda. `sim.py` añade al importarse `birth_vaginal` y `birth_cesarean` (`inc70=0`, `mode="direct"`), que
tienen su propio muestreador de partos. Hoy hay 17 módulos con `inc70 > 0` más esos dos.

Claves de **muestreo**:

| Clave | Significado |
|---|---|
| `inc70`, `k` | incidencia a los 70 años (casos / 1000 pacientes-año) y pendiente por edad: tasa = inc70/1000 · e^(k·(edad−70)) |
| `risk` | crónica → factor multiplicativo de la tasa |
| `sex_w` | peso por sexo |
| `age` | ventana de edad en la que el módulo puede ocurrir |
| `season` | `None`, `"winter"` (dic–mar con peso 1,7 frente a 0,55) o `"covid"` (solo dentro de `COVID_WINDOW`) |
| `mode` | `"ed"` (llega por urgencias), `"elective"` (programado) o `"direct"` (parto); fija también el motivo de inicio del ingreso en `adm_disch` (`ed_admit`, `elective` o `birth`) |

Claves de la **estancia**: `admit` (probabilidad de ingreso desde urgencias), `hah` (hospitalización a domicilio), `spec`
(especialidad), `los` (media y desviación de la estancia en días, lognormal; `process_acute` aplica el factor de edad a todos
los modos salvo `"direct"`), `icu`, `mort`, `shock` (probabilidad de noradrenalina si hay UCI), `surgery`/`surg_p`, `dx_p`
(diagnóstico principal), `dx_s` (secundarios: código, descripción, probabilidad, POA), `ed_dx`/`ed_dx_pool`, `proc` (código PCS,
descripción, `place_ref`, probabilidad: el lugar «1» solo se codifica si hubo operación, el «6» a la hora del nacimiento, un
código de `inpatient.PROC_REQUIRES` solo tras su requisito, y el primer procedimiento realmente codificado es el de clase P),
`drugs` (el plan se hace coherente en `hospital_drugs`), `perf`, `labs_peak`/`vit_peak` (valor que alcanza un parámetro con
gravedad = 1), `panel` (solo urgencias), `images`, `micro` (muestra, probabilidad de extracción, de positivo y gérmenes),
`labmicro` (la PCR de COVID-19 nunca antes de `COVID_WINDOW` y positiva solo dentro de ella), `force_positive`, `drg` (código,
peso, MDC), `tag`, `path`/`path_endo` (anatomía patológica), `form_ira`. La crónica nueva tras el alta no es una clave del módulo:
viene de `sim.NEW_CHRONIC`.

Otras tablas: `DRG_NAMES` (nivel 1–4 → Minor/Moderate/Major/Extreme), `HOME_MEDS` (crónica → medicación domiciliaria; el 75 %
se continúa en el ingreso, deduplicado por clave y luego coherente con `EXCLUSIVE_DRUGS` e `IV_TO_ORAL`), `TAGS` (clave →
tag_ref, grupo, subgrupo, descripción: UGO, COVID, QX, PAL, CRON; CRON solo por el tag del módulo de insuficiencia cardiaca, sin
otra regla; el tag_ref 2 no se usa), `ADM_MOTIVES` (clave → `mot_ref`, descripción; 1x = motivos de inicio, 2x = de fin; 13
«Nacimiento» lo usan el ingreso del parto y el episodio del recién nacido; 14 y 26 no se usan).

**El orden de `MODULES` fija el orden de las extracciones aleatorias**: reordenarlo cambia la salida con la misma semilla.

### 3.4 El itinerario hospitalario (`inpatient.py`)

`InpatientMixin.process_acute(p, name, m, t0)` (lo llaman `SimBase.run` y `grow.py`):

1. **Entrada.**
   - Urgencias (`mode="ed"`): `ed_episode` crea un episodio `EM` con su nivel y movimiento `URG`, `adm_disch` (inicio
     `ed_walkin`), encuentro `UR`, diagnóstico `E`, analítica, constantes, imagen, cultivos y PCR. Los desfases de las pruebas se
     multiplican por k = min(1, (minutos en urgencias − 40)/200): en una visita corta el estudio se comprime y toda prueba empieza
     al menos 40 min antes del alta (los resultados pueden llegar después). No se pide PCR de COVID-19 antes de `COVID_WINDOW`. Si
     no ingresa: `p.busy` = fin de urgencias y termina.
   - Programado: `elective_prelude` (lista de espera 30–150 días antes, visita de decisión, preanestesia `AM` 6–15 días antes con
     analítica preoperatoria 1–4 h antes de la visita pero nunca antes de `p.busy` + 1 h ni del inicio del periodo, ECG, Rx,
     antropometría; el TC o la colonoscopia de estadificación en la visita de decisión, o en la de preanestesia si no la hubo).
   - Parto: directo, con motivo de inicio 13 «Nacimiento».
2. **Decisiones**: ámbito (`HOSP`, `HOSP_IQ` si hay cirugía, `HAH`), estancia, UCI y muerte.
   - Estancia = lognormal(`los`) × (1 + 0,012·(edad − 70)), sin ese factor en los partos, mínimo 0,5 días; HAH × 1,4 (mínimo
     3 días); × 0,75 si muere.
   - Probabilidad de muerte = `mort` · e^(0,035·(edad − 70)) · (1,7 con UCI / 0,5 sin) · (1 + 0,1·n.º de crónicas), máximo 0,6;
     el 40 % de las muertes fuera de UCI pasan a tener UCI.
   - Quirófano a las 2–14 h (desde urgencias) o 2,5–4,5 h tras el ingreso (programado y cesárea); la estancia dura al menos 8 h
     (apendicectomía) o 32 h tras la entrada en quirófano. Una muerte de fondo dentro de la estancia la termina (no antes de 6 h)
     y la estancia nunca pasa del fin del periodo. Si la operación más larga posible (entrada + 40 min + 2 × duración nominal) no
     cabe antes del fin de la estancia, se cancela y el ingreso es médico (`HOSP`).
3. **Niveles y movimientos**: el episodio y las filas de cirugía se escriben primero; después `build_levels` crea los niveles
   (`WARD`, `SHORT` < 24 h, `ICU`, `HAH`): la UCI posoperatoria empieza al salir del quirófano, los supervivientes pasan 12–48 h en
   planta tras la UCI (como mucho la mitad del tiempo restante) y los tramos de planta de 20 min o menos se absorben, así que los
   niveles son contiguos y cubren la estancia; `insert_or` añade el movimiento de quirófano (`CIR`/`BQUIR`); `emit_levels`
   escribe `care_levels` y `movements` y devuelve el índice (desde 1) del movimiento de quirófano dentro del episodio, que es lo
   que guarda `surgery.mov_ref`.
4. **Contenido clínico** (todo dentro de su nivel o de la estancia, así que nada queda después del alta o de la muerte):
   - `hospital_monitoring`: peso al ingreso; UCI: analítica cada 8 h desde 1 h tras la entrada, monitor cada hora las primeras 48
     tomas y cada 2 h después, constantes manuales con las unidades de UCI (ANE/ICU); HAH: analítica básica a las 09:xx en días
     alternos y constantes de ingreso 2 h tras el inicio (o la mañana siguiente) y luego a diario a las 10:00–10:40, siempre entre
     el inicio y el fin; planta/`SHORT`: analítica matinal (0,9 los primeros 7 días, 0,6 después) y constantes cada 8 h (6 h en
     `SHORT`) con ±25 min. La HbA1c (`SLOW_LABS`) se mide una vez por estancia.
   - `hospital_drugs`: plan (fármacos del módulo con 0,9 y medicación domiciliaria con 0,75) → coherencia (`EXCLUSIVE_DRUGS`:
     nunca apixabán y enoxaparina a la vez; `IV_TO_ORAL`: furosemida y metilprednisolona IV pasan a oral a los 2–4 días;
     `AFTER_INSULIN_DRIP`: glargina desde 2 h antes de retirar la perfusión de insulina, aspart solo después) → prescripciones,
     noradrenalina de la UCI y perfusiones del módulo.
   - `hospital_extras`: formularios, escalas, cribado de UCI (antes de la mitad de la estancia en UCI), balance hídrico en toda
     estancia en UCI, LET dentro de la UCI, úlceras, imagen del ingreso (2 h – min(36 h, 80 % de la estancia)), procedimientos
     (reglas de `proc` arriba), anatomía patológica, hemocultivo de control y *C. difficile* (solo estancias de más de 2 días, entre
     el día 2 y el alta).
   - `hospital_coding`: diagnósticos P/S/H y GRD con la estancia real (`h_end − h_start`), y tags.
5. **Después**: supervivientes → `after_stay` (crónica nueva, muerte a 3–30 días, seguimiento a 14–60 días); para todos,
   `acute_problem` (el problema agudo en `health_issues`, ver abajo); partos → `newborn` (paciente nuevo, episodio `HOSP_RN` desde
   el nacimiento hasta el alta de la madre o nacimiento + 36 h, lo que sea más tarde, en neonatología, motivo de inicio 13
   «Nacimiento», Z38.0x, GRD 626, peso al nacer). La hora del nacimiento (`t_birth`: 10–35 min tras la incisión de la cesárea, o
   3–9 h tras el ingreso del parto vaginal) se sortea una vez y la comparten el procedimiento de parto y el recién nacido.

**Problema agudo** (`acute_problem`, `close_acute_problems`): empieza a medianoche del día del ingreso y se cierra (motivo «03»)
20–60 días después del alta, o a medianoche del día de la muerte si el paciente muere antes (en el ingreso, después o en otra
estancia posterior: se recierran sus problemas anteriores); un cierre posterior al fin del periodo deja `end_date` NULL. El
`load_date` sigue al cierre.

**Trayectoria de gravedad** (`sev_factory`): sev0 = N(0,62; 0,18) acotada a [0,2; 1], +0,08 si > 80 años, +0,04 por crónica.
Si sobrevive, sev(t) = sev0 · e^(−d/τ) (≈ 11 % al alta); si muere, crece hasta sev0 · 1,35 (máximo 1,3). Modula analítica,
constantes, UCI, perfusiones y desenlace.

Estado del paciente que se modifica: `p.busy`, `p.death`, `p.chronic`, `p.mdr`, `p.seen_spec`.

### 3.5 Emisores de filas (`clinical.py`)

`ClinicalMixin` no tiene estado propio: el llamador decide qué ocurre y cuándo; estos métodos escriben las filas con la forma de
DataNex y los códigos de `catalogs.py`.

| Método | Tablas | Detalles |
|---|---|---|
| `diag_row` | diagnostics | |
| `provision` | provisions (+ encounters `PR` si es imagen) | rarezas: accesión duplicada 4 %, `\n` final 50 %, `_inferido` 3 % |
| `emit_lab_set` | labs | basal + (pico − basal)·U(0,85; 1,15)·sev + ruido N(0; 0,3·sd), recortado (el ±15 % escala la distancia al pico, así que el pH nunca cambia de sentido); `SLOW_LABS` toman el pico entero; resultado a 25 min–8 h; ABO/Rh de `p.abo` |
| `vitals_set`, `rc_weight` | rc | `episode_ref` y `care_level_ref` siempre NULL; FIO2 en UCI o con SpO2 < 92; artefactos TAS = 1 / SpO2 = 4 (0,15 %); el peso es el actual del paciente |
| `prescribe` | prescriptions, administrations | dosis según `FREQ` dentro de [inicio, fin] durante toda la prescripción (sin tope de días); PRN la mitad de los días; 3,5 % no administradas (`given = 'X'`) |
| `perfuse` | prescriptions (bolsa + ampolla), perfusions, administrations | noradrenalina en mL/h (µg/kg/min · kg · 60 / 80 µg/mL), retirada en la 2.ª mitad; insulina ≈ 0,1 U/kg/h; bolsa con el ATC de su diluyente; desde el 23-11-2022 (`NORAD_QUIRK_DATE`), la noradrenalina va como `'N.D.'` sin ATC en la prescripción de la bolsa, en la de la ampolla y en las administraciones de la bolsa (solo `drug_ref` y `perfusions` la identifican) |
| `culture`, `antibiogram`, `micro_for_module`, `icu_screen` | micro, antibiograms | BLEE en gramnegativos; segundo germen de una muestra distinto del primero; `load_date` del antibiograma tras su resultado; cribado UCI positivo marca `p.mdr` |
| `lab_micro` | lab_microbiologia | textos catalán/castellano, 3 % NULL, «No procedeix»; mojibake |
| `dyn`, `dynamic_anthro`, `scales`, `let_form` | dynamic_forms | PES/TALLA con el tamaño actual (PES = 0 al 0,5 %), Glasgow, Barthel, Braden |
| `special_wound`, `special_balance` | special_records | úlcera: un solo sorteo de estadio para `value_text` y `value_descr`; balance: turnos 07/15/23 h cortados a la estancia en UCI y prorrateados (un trozo de menos de 30 min no se registra) |
| `surgery` | surgery, surgery_team, surgery_timestamps | incisión 20 min tras la entrada; duración N(nominal, 22 %) en [25 min, 2 × nominal] (`SURGERY_MINUTES`); ENTRADAQ < SUTURA < SORTIDAQ; nadie ocupa dos papeles en el equipo (`staff_id(..., exclude=)`); 2 % con fechas NULL y `mov_ref = 0` |
| `pathology` | pathology_sample, pathology_diagnostic | filas L y M en SNOMED |
| `cl_at` | — | `care_level_ref` del nivel que contiene el instante t (límites inclusivos; NULL fuera) |

Con `--no-quirks` desaparecen también las extracciones aleatorias de las rarezas, así que cambia **todo** el flujo aleatorio
posterior (no es «los mismos datos sin rarezas»).

## 4. Validación (`validate.py`)

La llama `cli.py` tras escribir los CSV (salvo `--skip-validate`), con el `Config` de la ejecución; si hay errores el CLI sale
con código 1, lo que **rompe el build de Docker**. Lee todo como texto (`""` es el único NULL) y produce errores (bloquean), avisos
e información. Un error nunca es una excepción: las búsquedas por clave usan la primera fila de una clave duplicada (`by_key`), así
que el duplicado se informa una vez en la sección 2 en lugar de romper un cruce posterior, y un conjunto sin pacientes o sin
cirugías valida como cualquier otro.

| Sección | Qué comprueba |
|---|---|
| 1. Ficheros y formatos | existen todos, la cabecera es idéntica al esquema, forma de int/float/timestamp/date con dígitos ASCII, **validez de calendario** de fechas y horas (`2021-02-30` o `25:00:00` son errores de formato) y **rango** de `integer` (int32) y `bigint` (int64). Si falla, el informe termina aquí |
| 2. Claves | primarias de `episodes`, `care_levels`, `demographics`, `exitus` y `(lab_sap_ref, loinc_code)` en `dic_lab_loinc`; `(treatment_ref, enum)` en `prescriptions` (la bolsa y la ampolla de una perfusión comparten `treatment_ref`) y cada `treatment_ref` en un solo episodio |
| 3–4. Claves foráneas | `patient_ref`/`episode_ref` existen; el episodio es del mismo paciente; `rc.episode_ref` y `rc.care_level_ref` siempre NULL |
| 5. Orden temporal | en 12 pares inicio/fin, el fin no precede al inicio |
| 6. Niveles y movimientos | solo en EM/HAH/HOSP\*; cada movimiento dentro de su nivel y de su episodio |
| 7. Diagnósticos | exactamente un `P` por hospitalización (y nunca más de uno en ningún episodio); `E` solo en EM, `A` solo en AM |
| 9. Vínculos | `treatment_ref`, `surgery_ref`, `antibiogram_ref`, `sample_ref`; ENTRADAQ < SUTURA < SORTIDAQ (se omite si no hay cirugías; una etiqueta que falta cuenta como violación) |
| Coherencia clínica | códigos O solo en mujeres; nada antes del nacimiento ni más de un día después de la muerte; alta por exitus ⇒ fila en `exitus` |
| Plausibilidad | rangos de laboratorio de `catalogs.LABS`; constantes fuera de `VITALS` (información, o error si la ejecución tenía `quirks` desactivado); doble codificación en `micro`/`lab_microbiologia` (error si `mojibake` estaba desactivado); peso adulto 30–300 kg, PES = 0 (información o error según `quirks`), PES NULL ignorado; edad ≤ 110 |
| Perfil (información) | episodios por tipo, estancia, mortalidad, UCI, diagnósticos principales más frecuentes |

`cfg` es opcional: sin él se suponen los valores de una ejecución normal (rarezas y mojibake activados). Las fechas de los cruces
se leen con `pd.to_datetime(..., format="ISO8601")` (la forma estricta ya se comprobó en la sección 1). El conjunto por defecto
(`--patients 2000 --seed 42`) valida hoy con 0 errores y 0 avisos.

## 5. Exportación a Trino y construcción de la imagen

### 5.1 `trino_export.py`

`python -m datanex_fake.trino_export --data <csv> --text data/text --out <dir>` (`--text` vale `data/text` por defecto):
1. `check_text_refs`: cada línea no vacía del texto versionado debe apuntar a un paciente que existe y a un episodio de ese
   paciente, con la misma fecha de nacimiento (ISO, como en el JSONL), el mismo sexo y la misma nación que `demographics.csv`, y una
   `creation_date` exactamente `YYYY-MM-DD` dentro de los días del episodio (sin cota superior si está abierto); un `IR_IMAGE`
   debe tener en cambio la fecha de inicio de una de las prestaciones de imagen (categoría 6) de su episodio. Si algo no encaja,
   **aborta** (`SystemExit` 1) con el número de informes, el recuento por motivo y el primer id: el texto se generó contra otros
   datos.
2. CSV → Parquet (snappy, *row groups* de 500.000 filas) con este mapeo de tipos:

   | Contexto | Arrow/Parquet |
   |---|---|
   | `integer` / `bigint` | int32 / int64 |
   | `double` / `real` | float64 / float32 |
   | `varchar` | string |
   | `date` | date32 |
   | `timestamp(3)` | timestamp[ms], sin zona horaria |
   | `row(...)` / `array(...)` | struct / list |

   Una celda vacía (con o sin comillas) es NULL en cualquier tipo; se admiten saltos de línea dentro de un valor
   (`prov_descr`). En el texto se saltan las líneas vacías y `demographic_data.birth_date` se reescribe a `dd.MM.yyyy` (es la
   única conversión: el JSONL sigue en ISO).
3. Salida: `warehouse/datascope_gestor_prod/<tabla>/<tabla>.parquet`, `ddl.sql` (CREATE SCHEMA + 31 CREATE TABLE externas con
   `external_location = 'file:///data/warehouse/...'`) y `row_counts.json`.

**Invariante**: las rutas del DDL coinciden con donde el Dockerfile copia los datos y donde `runtime/grow.py` añade sus
`grow_NNNN.parquet` (que reutilizan el esquema Arrow de estos ficheros).

### 5.2 `trino/build-metastore.sh`

Solo se usa en el build. Copia la configuración, le quita las reglas de solo lectura y los grupos de recursos (para poder
ejecutar el DDL), arranca un Trino temporal (1 GB, puerto 8081) y espera a que responda a `SELECT 1` (hasta 90 intentos cada
2 s; para antes si el proceso de la JVM muere). Si nunca responde, imprime las últimas 80 líneas de su log y **falla el build**.
Después ejecuta `ddl.sql` (si falla, falla el build) y comprueba que el esquema tiene exactamente tantas tablas como `CREATE
TABLE` hay en el DDL (31); si no, falla. Para el servidor (el `|| true` del `wait` solo cubre el código 143 de la JVM parada con
SIGTERM) y deja legible `/data`. Resultado: el metastore en fichero `/data/metastore`. (No verificado en un build tras las
correcciones: ver la revisión.)

### 5.3 `Dockerfile` (tres etapas)

| Etapa | Base | Qué hace |
|---|---|---|
| `gen` | `python:3.11-slim` | instala `requirements.txt` (versiones exactas); genera 2000 pacientes con semilla 42 y valida; exporta a Parquet + DDL (con `check_text_refs`); prepara `/gen/public`: `context.txt` = `runtime/context_header.txt` + contexto, `tool.txt` = el cliente, `guide.txt` = `docs/CONECTAR.md` **tal cual** |
| `build` | `trinodb/trino:483` | quita los CR de la configuración; crea con `jlink` un JRE con solo los módulos necesarios (el `jlink` se busca en `$JAVA_HOME` o en `/usr/lib/jvm/*/bin/jlink`, con un mensaje claro si no está); copia solo `lib`, el plugin Hive y los gestores de grupos de recursos (sin sus drivers JDBC); borra binarios de otras plataformas y los sistemas de ficheros S3/GCS/Azure; ejecuta `build-metastore.sh` |
| runtime | `python:3.11-slim-trixie` | `pip` de `requirements.txt` (el mismo sqlglot y pyarrow que la etapa 1 y la CI, para el crecimiento) más JupyterLab `>=4.2,<5`, `trino[sqlalchemy]` `>=0.330,<0.400`, sqlalchemy 2.0.44, matplotlib 3.10.7 y jupysql `>=0.10,<0.12`; `jupyter labextension disable` sin `|| true` (un fallo rompe el build); usuario `app` (uid 65532); binario de Caddy; JRE + Trino + CLI; `/etc/trino` de root; `resource-groups.properties` también en `/opt/trino/etc` (ruta relativa que lee Trino); `/data` propiedad de 65532 (para el crecimiento); `/opt/public`; `runtime/*.py`, `datanex_fake`, `dicc`, arranque de IPython y notebooks. `WORKDIR /opt/trino`, `USER 65532`, `EXPOSE 8080`, `ENTRYPOINT launch.py` |

Solo la última etapa llega a la imagen publicada. Cada `COPY` nombra rutas explícitas y `.dockerignore` excluye `.env`, `.env.*`
(también anidados, `**/.env`) y `docs_seed/`, así que ni las claves ni las semillas pueden entrar. Las imágenes base siguen por
etiqueta (no por *digest*: fijarlas necesita red), así que dos builds del mismo commit pueden diferir en paquetes del sistema o en
la versión 2.x de Caddy; los paquetes Python del generador y del crecimiento ya no (y los datos tampoco, porque el simulador usa
`random` de la biblioteca estándar). `docker-compose.yml` publica el puerto solo en `127.0.0.1:8080`.

Si el generador cambia y el texto versionado no se regenera, la etapa `gen` falla en `check_text_refs`. Así pasó tras las
correcciones de noviembre de 2026, hasta que se regeneró el texto (ver [REVISION_2026-11.md](REVISION_2026-11.md#estado)).

## 6. El servicio en ejecución

### 6.1 `runtime/launch.py`: arranque y rutas

Es el PID 1 del contenedor (uid 65532, directorio `/opt/trino`).

- **Configuración**: `DEBUG`, `JUPYTER_PASSWORD`, `FAKENEX_COMPLETE` y `FAKENEX_USER` del entorno o, si faltan, de `/app/.env`
  o `./.env`; `PORT` y `TRINO_JAVA_OPTS` solo del entorno. El lector de `.env` sigue la sintaxis de docker compose: acepta el
  prefijo `export `, quita un ` # comentario` de un valor sin comillas (`a#b` conserva el `#`) y un valor entre comillas termina en
  la comilla de cierre (un `#` dentro se conserva).
- **Decisión de Jupyter** (`jupyter_decision`): `DEBUG` verdadero y contraseña de 12 o más caracteres que no contenga
  `password` ni `12345`. Si no se cumple, `/jupyter` da 404 y el motivo queda en el log (`[launch] jupyter: OFF (...)`).
- **Orden de arranque**:
  1. hilo del proxy SQL en `127.0.0.1:8082`, con `cohort.Augmenter` si `FAKENEX_COMPLETE` (activo por defecto) y sqlglot
     está disponible (crearlo limpia los restos de un crecimiento interrumpido, §6.3);
  2. Trino (JRE recortado, heap por defecto `-Xmx768m`, `ExitOnOutOfMemoryError`, `/etc/trino/config.properties`);
  3. Jupyter opcional en `127.0.0.1:8888`, `base_url=/jupyter`, contraseña argon2, sin token y sin terminales. Su entorno
     (`jupyter_env`) no lleva `JUPYTER_PASSWORD` y fija `TRINO_HOST/PORT/SCHEME` al puerto público (los notebooks pasan por el
     proxy) y `FAKENEX_USER` al valor configurado o a un `alumno-` + 8 hex aleatorio por arranque del contenedor, que se escribe
     en el log (`[launch] jupyter kernels query as user ...`);
  4. se escribe `/tmp/Caddyfile` y arranca Caddy en `$PORT` (8080).
- **Rutas de Caddy**:

  | Ruta | Destino |
  |---|---|
  | `@statement`: `POST` con ruta exactamente `/v1/statement` o `/v1/statement/` | proxy SQL (8082), con `request_buffers 1MB` |
  | `/tool`, `/context`, `/guide` | ficheros de `/opt/public` (texto plano, sin autenticación) |
  | `/` | página de aterrizaje, o redirección a `/jupyter/` si Jupyter está activo |
  | `/jupyter*` | JupyterLab (8888), si está activo |
  | cualquier otra | Trino (8081): `nextUri`, `/v1/info` (health check), `/v1/query`, `/v1/node`, `/v1/task`... (decisión del propietario: estas rutas siguen abiertas) |

  Caddy funciona sin API de administración ni HTTPS propio y solo acepta `X-Forwarded-*` de rangos privados.
- **Supervisión**: cada segundo; si cae Trino o Caddy, para todo y sale; si cae Jupyter, Trino sigue sirviendo. `SIGTERM`
  para los hijos (10 s de gracia) y sale con 0.

**Configuración de Trino** (`trino/etc/`; los `.properties` solo admiten comentarios de línea completa):
- `config.properties`: nodo único (coordinador y worker), puerto interno 8081, `process-forwarded=true` (los `nextUri` usan el
  host y el esquema públicos), catálogos estáticos, control de acceso por fichero, UI web desactivada; 384 MB por consulta
  (en total y por nodo), 160 MB de margen de heap (≈ 608 MB de pool con 768 MB de heap), 10 min de tiempo de ejecución. No hay
  autenticador ni `internal-communication.shared-secret`.
- `catalog/awsdatacatalog.properties`: conector Hive con metastore en fichero (`file:///data/metastore`), sistema de ficheros
  Hadoop para `file://`, Parquet por defecto y `non-managed-table-writes-enabled=false` (segunda barrera contra `INSERT`).
- `access-control.properties` + `rules.json` (las reglas se explican en los comentarios del `.properties`, porque el JSON no
  admite comentarios): catálogos `awsdatacatalog` y `system` en solo lectura; nadie es propietario de un esquema; sección `tables`:
  `awsdatacatalog` con `SELECT` y `OWNERSHIP` (solo para que funcione `SHOW CREATE TABLE`), de `system` solo `jdbc`, `metadata` e
  `information_schema` (lo que leen DBeaver/JDBC y SQLAlchemy) y nada más, así que `system.runtime.*` está denegado; ninguna
  propiedad de sesión de sistema ni de catálogo (`SET SESSION` o `X-Trino-Session`); cada usuario solo ejecuta consultas (no ve ni
  mata las de otros nombres de usuario); sin acceso a información del sistema.
- `resource-groups.properties` + `resource-groups.json`: grupo raíz `global` con 4 consultas concurrentes, 30 en cola, límite
  blando de memoria del 80 % y planificación `fair`, y un subgrupo por **cubo de usuario** `u_<último carácter del nombre>` (los
  selectores toman ese carácter con una expresión regular; los nombres que acaban en otro carácter van a `u_`) con 2 en ejecución y
  10 en cola: un solo usuario ocupa como mucho la mitad de los huecos. Cubos y no un subgrupo por nombre exacto porque Trino no
  borra los subgrupos creados por plantilla y los clientes usan nombres aleatorios por ejecución. Las sondas del crecimiento caen
  en un cubo como cualquier otro usuario. (No verificado contra Trino: ver la revisión.)
- `log.properties`: `io.trino=WARN`.

### 6.2 `runtime/sqlshim.py`: la capa de compatibilidad SQL

Proxy HTTP en `127.0.0.1:8082`. Caddy le envía **solo** `POST /v1/statement[/]`; todo lo demás (las páginas `nextUri`,
`/v1/info`...) va directo a Trino.

**Reescritura del `UNNEST`** (las formas del documento de contexto):
1. `_mask` crea una copia del SQL de la misma longitud con los literales `'…'` y los comentarios (`--`, `/* */`) en blanco y los
   identificadores `"…"` reducidos a sus dos comillas, conservando los saltos de línea. Así nada dentro de ellos puede coincidir.
2. Cada `UNNEST(<nombre>)` o `UNNEST(<calificador>.<nombre>)` se busca en esa copia y su cola se analiza por pasos: `WITH
   ORDINALITY` opcional, `AS` opcional, un alias de relación opcional (nunca una palabra reservada como `ON` o `AS`, `RESERVED`) y
   una lista de alias de columna opcional. Los nombres, con o sin comillas, se leen del texto **original** y se comparan sin
   distinguir mayúsculas; solo cuentan los arrays llamados `sections`. Así `UNNEST("cr"."sections") AS "u"("sec")` se reescribe
   como la forma sin comillas, conservando la grafía original.
3. Se reescribe si la lista tiene un nombre (dos con `WITH ORDINALITY`) que no choca con `section_id`, `section_index`
   o `section_text`:
   `UNNEST(X) AS u(sec)` → `UNNEST(transform(X, fnx_e -> ROW(fnx_e, fnx_e.section_id, fnx_e.section_index, fnx_e.section_text))) AS u(sec, section_id, section_index, section_text)`.
   Los nombres sueltos se añaden **una sola vez por cláusula FROM**: si dos `UNNEST` de `sections` comparten FROM (mismo grupo de
   paréntesis y mismo SELECT), el primero expone `section_id`/`section_index`/`section_text` y los demás pasan a
   `UNNEST(transform(X, e -> ROW(e))) AS v(nombre)` (solo el alias de fila, así los nombres sueltos no son ambiguos; se llega a
   sus campos por el alias, `b.section_id`). Una forma que ya expone esos nombres (`AS s`, sin alias o con la lista completa)
   cuenta como esa primera. El resultado se monta con trozos del texto original.
4. Sin coincidencias devuelve el mismo objeto; la operación es idempotente.

**Proxy:** servidor con un hilo por conexión y keep-alive HTTP/1.1. Lee el cuerpo completo, como mucho 1 MiB:
`Content-Length` solo con dígitos ASCII (hasta 12) y, si se repite, con el mismo valor; `chunked` con tamaños solo hexadecimales,
líneas terminadas en LF y trozos completos seguidos de CRLF. Un cuerpo sin longitud da 411, uno demasiado grande 413 y uno mal
formado o incompleto 400; esas tres respuestas llevan `Connection: close`, y el proxy cierra a medias el socket y drena lo que
quede del cuerpo (como mucho 2 MiB durante 2 s) antes de cerrar, para que el cliente reciba el error. Si no hay
`Content-Encoding` y el texto es UTF-8 válido, reescribe y llama a `hook.augment` (el crecimiento de la base) cuando la ruta, sin
la cadena de consulta ni la barra final, es exactamente `/v1/statement`; si no, reenvía tal cual.

Reenvía a Trino (conexión nueva, timeout de 300 s, misma ruta con su cadena de consulta) las cabeceras **línea a línea en su orden
original** (`putheader`), así que las repetidas (una línea `X-Trino-Session` o `X-Trino-Prepared-Statement` por valor, como las
envía JDBC) llegan todas. Quita las de salto, `Content-Length` (se recalcula) y `Expect` (el proxy ya respondió el `100
Continue`); conserva `Host` para que Trino construya `nextUri` públicos a partir de `X-Forwarded-*` (y solo añade uno si la
petición no lo traía); y elimina de `X-Trino-Session` `query_max_run_time` y `query_max_execution_time`
(`DROPPED_SESSION_PROPERTIES`), que el driver JDBC envía por su cuenta con `Statement.setQueryTimeout()` y que `rules.json`
rechazaría: así esos clientes funcionan y se aplica el límite de 10 min del servidor. Devuelve estado, motivo y cabeceras de Trino
(las repetidas se conservan; su `Date` y su `Server`, sin una segunda copia del proxy, que solo añade `Date` si Trino no la envió)
y además:
- `X-FakeNex-Generated-Cases` cuando el hook generó pacientes;
- `X-FakeNex-Notice` cuando el hook devolvió un aviso (`cohort.Result.notice`: hacía falta crecer pero un límite lo impidió),
  en una sola línea ASCII (saltos de línea plegados, caracteres no ASCII sustituidos).

Si no puede hablar con Trino o su respuesta no es HTTP responde 502; una cabecera que `http.client` no puede enviar da 400. No
reescribe `nextUri`.

### 6.3 `runtime/cohort.py`: cuándo crecer

Es el *hook* que `launch.py` instala en el proxy: un único `Augmenter` por proceso si `FAKENEX_COMPLETE` es `true` (por
defecto) y `sqlglot` se puede importar. Al crearse llama a `grow.cleanup`, que borra los restos de un crecimiento interrumpido
(ficheros ocultos y lotes sin fichero de `demographics`).

1. **Puerta**: solo examina sentencias que empiezan por `WITH` o `SELECT` una vez saltados espacios, comentarios (`--`, `/* */`)
   y paréntesis de apertura (`is_query`); los paréntesis alrededor de toda la sentencia también se saltan al parsear.
2. Carga el esquema de `information_schema` (en caché) y parsea con sqlglot (dialecto Trino).
3. **No genera** si hay `HAVING`/`QUALIFY`, si un `WHERE`/`ON` mira `section_text` directamente o a través de un alias definido
   en una CTE o subconsulta (también las listas de columnas de CTE y tablas derivadas, transitivamente), si `predicates.extract`
   lanza `Implausible`, si no hay filtros, si se filtra por `patient_ref`/`episode_ref`, si hay un acento sobre las columnas
   doble-codificadas (`ENCODING_TRAP`) o si ninguna fuente expone `patient_ref`.
4. **Sonda**: `SELECT count(DISTINCT fnx_p)` sobre el `FROM/JOIN/WHERE` real (sin `GROUP BY`, `ORDER BY` ni `LIMIT`). El paciente
   se toma de una fuente que ningún join externo extiende con NULL (con `d RIGHT JOIN episodes e`, de `e`); en `INTERSECT`/`UNION`
   cada rama conserva, si se puede, las columnas que selecciona el usuario además de su paciente, así que un `INTERSECT` de
   listas de episodios cuenta los pacientes de los episodios comunes.
5. Con **`MIN_RESULTS` = 10** pacientes o más no hace nada. Con menos, espera el candado como mucho hasta que queden
   `MIN_GROW_SECONDS` = 45 s del plazo (si no, nota «busy» y la consulta se ejecuta sin crecer) y vuelve a sondear (dos consultas
   idénticas simultáneas no generan dos veces). Si este proceso ya intentó esos filtros (`_unsatisfied`, ahora un dict forma
   canónica → motivo), para con nota «already tried». Si no: semilla = 48 bits del sha256 de la forma canónica de los filtros
   (estable entre peticiones: los alias y los ids de grupo se numeran por orden de recorrido) y `grow.grow(NEW_CASES = 10,
   deadline)`.
   - `GrowLimit` (límite de crecimientos): nada escrito, no se recuerda, `Result` con aviso para el usuario.
   - `GrowTimeout` (se acabó el plazo): nada escrito, no se recuerda.
   - `GrowError` (ningún paciente posible): se recuerda la forma canónica con el motivo.
   - Si `grow` volvió, el lote está escrito y se informa como generado pase lo que pase: una sonda final con su propio cliente y
     plazo (`FINAL_PROBE_SECONDS` = 30 s) decide si los filtros se recuerdan como insatisfacibles (siguen por debajo de 10); si esa
     sonda falla, no se recuerda nada.
6. Devuelve `Result(sql sin cambios, generados, nota, aviso)`. Cualquier excepción se captura y da nota `"error"`: la consulta
   del usuario se ejecuta igual, y ningún camino informa `"error"` después de escribir un lote.

`TrinoClient`: `POST /v1/statement` y `GET` de cada `nextUri` por la misma conexión, como usuario `INTERNAL_USER`
(`fakenex-internal-` + 24 hex aleatorios por proceso, para que nadie pueda hacerse pasar por él). Solo reintenta cuando Trino
responde «initializing» (`INIT_ATTEMPTS` = 40 intentos cada `INIT_PAUSE` = 1,5 s); un timeout de socket es un error (no se
reintenta) y cancela la consulta con `DELETE` de su `nextUri` si ya lo conoce (`CANCEL_TIMEOUT` = 5 s). El timeout de socket es de
120 s pero nunca más que lo que queda del plazo; el plazo (`BUDGET` = 150 s desde el inicio de la petición, espera del candado
incluida) se comprueba antes de cada petición y de cada página, y una consulta abandonada al vencer se cancela.

**El plazo se aplica también dentro de `grow`** (antes de cada paciente, de cada módulo y justo antes de escribir): una petición
o escribe un lote completo y lo informa, o deja la base como estaba.

Concurrencia: un `threading.Lock` por `Augmenter` (un crecimiento a la vez), mantenido durante todo el crecimiento. No hay
coordinación entre procesos. Variable `FAKENEX_WAREHOUSE` (por defecto `/data/warehouse/datascope_gestor_prod`).

### 6.4 `runtime/grow.py`: cómo se generan los pacientes

No abre conexiones (todo el SQL interno pasa por el `client` que recibe); sus únicos efectos son escribir Parquet en
`<almacén>/<tabla>/` y borrar los restos de sus propios crecimientos interrumpidos. Pasos de `grow` → `Grower.build` →
`Grower.rekey` → `Grower.write`:

0. **Limpieza y límites** (`cleanup`, `check_quota`): se borran los restos de un crecimiento interrumpido y se rechaza el
   crecimiento con `GrowLimit` (nada escrito; el mensaje es para el usuario) si la base ya tiene `MAX_GROWTHS_TOTAL` = 500 lotes,
   si se escribieron `MAX_GROWTHS_PER_HOUR` = 30 en la última hora (por la fecha de modificación de los ficheros de
   `demographics`, así que sobrevive a un reinicio) o si el número de lote no cabría en int32 (`MAX_BATCHES` = 1147).
1. **Agrupar filtros**: `group` agrupa los filtros positivos por instancia de tabla (`Keyer`: cada alias numerado por
   `predicates.py` es una instancia con filas propias) y columna; los `date_diff` van en la pseudocolumna `@span`; los negados
   forman los grupos prohibidos (`forbid_groups`, por (id de grupo, tabla)). Cada `OR` aporta una rama por paciente, alternando
   (`case_preds`).
2. **Por cada paciente** (comprobando el plazo antes de cada paciente y de cada módulo):
   1. *Nacimiento y ancla*: `birth_date` resuelve una vez la fecha de nacimiento de los filtros de `demographics`. `anchor` elige
      t0 con el primer filtro temporal resoluble (primero `episodes`, `exitus` el último), nunca antes de nacimiento +
      `BIRTH_MARGIN` (7 días), fuera de las ventanas de fechas que prohíbe una negación completa sobre una tabla con instancia
      positiva (`windows`: «sin E11 fuera de 2020–2024» deja t0 dentro de 2020–2024; hasta `ANCHOR_TRIES` = 12 sorteos) y como
      tarde ahora − (3 días + la duración más larga pedida); sin filtro temporal, un día de `DEFAULT_RANGE` (2018-03 – 2025-06)
      posterior al nacimiento. `window` mueve el calendario del simulador alrededor de t0. Si los filtros piden una fila de
      `exitus`, `death_time` fija la muerte (una fecha que los cumple, posterior a t0) y el simulador termina la estancia en ella.
   2. *Elegir módulo*: `attempt` prueba en orden aleatorio los 20 candidatos (los módulos con incidencia > 0, los dos de parto y
      `am_visit`; con nacimiento fijado, solo los que admiten esa edad, más `am_visit`), cada uno con un paciente nuevo con el
      nacimiento y el sexo de los filtros, convierte en episodios AM las visitas de seguimiento que programó el módulo
      (`follow_ups`) y deshace las filas tras cada intento. Un parto da dos candidatos, la madre y el recién nacido; con filtros
      que piden un recién nacido (`needs_newborn`: solo `HOSP_RN`, o un código que acepta Z38.00/Z38.01 y ninguno de otros
      pacientes) solo corren los módulos de parto, el bebé es el paciente y no se fija nacimiento ni muerte a la madre. Solo se
      guardan las filas del paciente elegido, así que todo paciente escrito es el contado. Se saltan los candidatos cuyos
      episodios, `demographics` o `exitus` romperían una negación (`blocked`). `score` suma, por instancia, la mejor fracción de
      columnas cumplidas; gana el mejor, por delante los intentos con un episodio del tipo pedido (o al menos del mismo tipo:
      ingreso o no) y por detrás aquellos cuyo diagnóstico principal quitaría una negación (`harmed`).
   3. *Episodio principal*: el que mejor cumple los filtros de `episodes` (desempate: del tipo pedido, luego el más largo).
   4. *Forzar*: `force` deja, por instancia, una fila que ya cumpla todo; si no, parchea las mejores filas libres del episodio
      principal (`PATCH_ROWS` = 3 en las tablas de serie, `SERIES`: labs, rc, administraciones...; una sola en las demás; la fila P
      de diagnósticos o procedimientos solo se recodifica si el filtro de clase acepta 'P') o crea filas en blanco (`blank`: fechas
      dentro de la estancia, fin posterior al inicio en los pares de `PAIRS`, claves propias del simulador). Copia el contenido de
      una fila real que cumpla los filtros (semilla: `SELECT … ORDER BY xxhash64 LIMIT 40`, con todos los literales entre comillas
      y escapados, `pred_sql`) salvo las columnas de contexto de codificación (`CONTEXT_COLUMNS`: class, poa, catalog, diag_ref;
      `diag_ref` se recalcula del código forzado), y resuelve cada columna con `predicates.solve` en el tipo de la columna. Además
      pone a NULL los campos hermanos del fármaco, marca las descripciones inventadas con «(sintético)», alarga el episodio cuando
      se fuerza una duración (una cota superior se fuerza a la mitad, más o menos: «< 30 días» da 14) y completa laboratorio y
      constantes con el diccionario real (`sync_measure`). Devuelve las filas que exigen los filtros positivos.
   5. *Texto*: hasta cinco informes de otros pacientes, sin repetición, copiados y re-etiquetados (`reports`): sin filtro de tipo,
      un curso clínico (`NOTA_CLIN`) y otros; con filtro de tipo, de ese tipo; si ningún informe del almacén tiene el tipo pedido,
      el paciente se descarta. Se saltan las copias que romperían una negación completa sobre el texto.
   6. *Negaciones*: `enforce` borra las filas del paciente que cumplen un grupo prohibido (texto incluido) con las que dependen de
      ellas (`CASCADE`: prescripciones → administraciones/perfusiones, niveles → movimientos, cirugía → equipo/tiempos, micro →
      antibiogramas, muestra → diagnóstico de anatomía patológica; `care_level_ref` y `antibiogram_ref` a NULL en las demás). Si la
      fila es de una tabla `UNREMOVABLE` (`episodes`, `demographics`, `exitus`) o es una fila que exigen los filtros positivos (grupo
      completo), descarta al paciente. Un grupo parcial (`Pred.partial`) nunca toca las filas exigidas.
   7. *Coherencia*: `cap_future` acota a «ahora» toda fecha futura (un `health_issues.end_date` futuro pasa a NULL con su motivo).
      `incoherent` descarta al paciente con actividad antes del nacimiento o después del día de la muerte, niveles asistenciales en
      un tipo de episodio que no los tiene (`LEVEL_TYPES`), una hospitalización (`INPATIENT`) sin exactamente un diagnóstico P (u
      otro episodio con uno), un hecho propio de recién nacido (`HOSP_RN`, un código Z38) en un episodio que no empieza en el día
      siguiente al nacimiento del paciente, o el motivo de inicio «Nacimiento» en un episodio que no es ni de un recién nacido ni un
      parto (diagnóstico principal del capítulo O). Los descartes se cuentan en el log; un lote puede tener menos de 10.
3. **Claves**: `rekey` lleva las claves enteras del simulador (`INT_KEYS`: `care_level_ref`, `treatment_ref`, `surgery_ref`) al
   bloque del lote, `KEY_BASE` (10⁸) + lote × `KEY_BLOCK` (10⁶) + rango, con un mapa común a todas las tablas que conserva el
   orden, y añade `~g<lote>` a las claves de texto (`STR_KEYS`: `case_ref`, `sample_ref`, `antibiogram_ref`,
   `accession_number`). `patient_ref`/`episode_ref` ya salen del bloque del lote (`ID_BASE` = 10⁹ + lote × `ID_BLOCK` (10⁶) + k, un
   contador para los dos) y los ids de informe de `TEXT_ID_BASE` = 10¹⁰ + lote × 10⁶ + k. Ningún par de lotes comparte un id o una
   clave, y todo cabe en int32 para los lotes por debajo de `MAX_BATCHES`.
4. **Escribir**: se comprueba el plazo una vez más y `write` crea `.tmp_grow_NNNN.parquet` (oculto para Trino) por tabla y lo
   renombra a `grow_NNNN.parquet`, **`demographics` el último**. Es todo o nada: cualquier excepción al escribir o renombrar
   borra todos los ficheros del lote ya escritos. El número de lote es el mayor `demographics/grow_NNNN.parquet` + 1
   (`next_batch`), así que un hueco nunca hace que un lote nuevo pise uno viejo; un proceso muerto a mitad de los renombrados deja
   un lote sin `demographics`, que no cuenta y que `cleanup` borra. Una consulta simultánea a los renombrados puede ver un
   instante parte del lote (un fichero por tabla; no hay renombrado atómico de varios ficheros). Los nombres que empiezan por «.»
   o «_» nunca se leen como datos (`parquet_files`).

El resultado depende de la semilla, de la fecha actual (ancla y topes de «ahora») y del contenido del almacén en ese momento
(filas semilla, informes, mapa de `diag_ref`).

Constantes: `PATCH_ROWS`, `SERIES`, `DEFAULT_RANGE`, `BIRTH_MARGIN`, `ANCHOR_TRIES`, `UNIT_SECONDS` (minute, hour, day, week,
month = 30,44 días, year = 365,25 días; debe coincidir con `predicates.SPAN_UNITS`), `ID_BASE`, `ID_BLOCK`, `KEY_BASE`,
`KEY_BLOCK`, `TEXT_ID_BASE`, `MAX_BATCHES`, `MAX_GROWTHS_PER_HOUR`, `MAX_GROWTHS_TOTAL`, `INT_KEYS`/`STR_KEYS` (deben coincidir
con `predicates.PATIENT_KEYS`), `KEEP_COLUMNS`, `CONTEXT_COLUMNS`, `CASCADE`, `UNREMOVABLE`, `NO_WRITE` (`dic_lab_loinc`),
`NULL_EPISODE` (`rc`), `PATIENT_LEVEL`, `LEVEL_TYPES`, `INPATIENT`, `NEWBORN_TYPES`/`NEWBORN_CODES`/`OTHER_CODES`.
Excepciones: `GrowError` (ningún paciente posible), `GrowTimeout` (plazo vencido) y `GrowLimit` (límite); las tres antes de
escribir nada.

### 6.5 `runtime/predicates.py`: de SQL a filtros

Traduce los filtros de una consulta Trino/Athena a objetos `Pred` sobre tablas base, decide si describen datos posibles y da a
`grow.py` las funciones que fabrican valores que los cumplen (`satisfies`, `candidates`, `solve`, `regex_example`). Funciones
puras, sin E/S.

**El modelo `Pred`** (dataclass congelada; `extract` deduplica con `dict.fromkeys`):

| Campo | Contenido |
|---|---|
| `table`, `column` | tabla base y columna (en un `span`, la columna de fin; en `any`, siempre `patient_ref`) |
| `op` | `eq`, `ne`, `in`, `nin`, `ge`, `gt`, `le`, `lt`, `like`, `nlike`, `regex`, `nregex`, `isnull`, `notnull`, `span` (duración `date_diff` dentro de una fila) y `any` (ninguna fila de esa tabla) |
| `value` | escalar, tupla, o `(columna_inicio, unidad, op, n)` en un `span` |
| `ci` | envoltorio `lower`/`upper` (comparación sin mayúsculas) |
| `alias` | la instancia de la tabla: `""` para la primera que aparece al recorrer la consulta, `"#1"`, `"#2"`... para las siguientes (autouniones, subconsultas sobre la misma tabla, ramas de `INTERSECT`/`UNION`, una CTE referenciada dos veces). `demographics` y `exitus` (`PER_PATIENT`) son siempre `""`. La instancia es la fuente a la que se resuelve la columna, no el calificador escrito |
| `neg` | id del grupo prohibido; vacío si el filtro es positivo. Se numera por orden de recorrido: `n<k>` (`NOT EXISTS` / `NOT IN` subconsulta), `a<k>` (antiunión), `x<k>` (rama derecha de `EXCEPT`), con `.<j>` cuando los `OR`/`UNION` de la negación la dividen |
| `partial` | último campo (`grow.py` lo lee con `getattr`): el grupo prohibido es **más amplio** que la negación de la consulta, porque se perdió alguna condición (una correlación como `d2.diag_date < d.diag_date`, una condición del lado preservado de una antiunión, una negación anidada, una edad en un evento...) o abarca varias tablas. Siempre `False` en los positivos |

`Pred.key()` = `"tabla.columna op valor[ ci][ alias][ !neg][ partial]"`: es la forma canónica que usa `cohort` para la semilla y
la memoria de intentos, y es la misma en cada parseo del mismo SQL.

**Recorrido de la consulta** (`extract` → `_Walker`, sobre los ámbitos de `build_scope`), empezando en el ámbito raíz con el
destino positivo y siguiendo solo los ámbitos que restringen la cohorte:
1. Las fuentes `FROM`/`JOIN` que son CTE, tablas derivadas o subconsultas `LATERAL` se leen en el mismo destino que el ámbito que
   las usa; una CTE se lee **una vez por referencia** (una CTE que nadie usa no se lee; una recursiva no se sigue dentro de sí).
2. Las subconsultas solo se leen cuando son una conjunción de un `WHERE` o del `ON` de un join interno (con sus `NOT` y
   paréntesis), o de una rama de un `OR` de esos (en esa alternativa): `EXISTS (...)` con una correlación por igualdad entre dos
   columnas de `PATIENT_KEYS`, y `<clave> IN (SELECT ...)` con una columna de `PATIENT_KEYS` a la izquierda. Las de la lista
   `SELECT`, de un `CASE` o de una comparación, nunca; un `EXISTS` sin correlación o un `d.code NOT IN (SELECT code ...)` se
   ignoran.
3. Se cuentan los `NOT` alrededor de una conjunción a través de cualquier número de paréntesis: un número impar la niega (`NOT NOT
   EXISTS` es positivo). Una subconsulta negada leída desde el destino positivo es un grupo prohibido nuevo, y **la negación se
   propaga** a sus CTE, tablas derivadas, subconsultas anidadas y `LATERAL`; dentro de un grupo prohibido (doble negación) o de una
   alternativa de un `OR`/`UNION` no se puede expresar y se descarta (el grupo que la contiene pasa a parcial).
4. Las ramas de `UNION` son alternativas (como un `OR`); las de `INTERSECT`, todas obligatorias; en `EXCEPT` se lee la izquierda y
   la derecha es un grupo prohibido si selecciona una columna de `PATIENT_KEYS`. Dentro de un grupo prohibido, un `UNION` lo divide
   (NOT (A OR B) = NOT A AND NOT B) e `INTERSECT`/`EXCEPT` conservan solo la rama izquierda (parcial).
5. Joins: los internos y cruzados aportan sus `ON`. `LEFT JOIN b … WHERE b.col IS NULL` (conjunción de primer nivel) es una
   antiunión cuando su `ON` correlaciona `b` con otra fuente por `PATIENT_KEYS`: las condiciones del `ON` solo sobre `b` van al
   grupo y las del lado preservado se descartan (parcial); si la columna no es clave, el grupo recibe además `notnull` sobre ella.
   Un join externo cuyo lado externo tiene en el `WHERE` una conjunción que rechaza nulos (`l.result_num > 3`, `x.patient_ref IS
   NOT NULL`...) es en realidad interno y su `ON` se lee; el `ON` de cualquier otro `LEFT/RIGHT/FULL JOIN` solo decide qué filas
   casan y no se lee. `IS NULL` sobre una columna de una fuente externa significa «no hay fila» y no da filtro; `IS NOT NULL` sobre
   `patient_ref`/`episode_ref` de una fuente unida es siempre cierto y tampoco.
6. Columnas: una calificada debe nombrar una tabla base del ámbito; una sin calificar debe existir en exactamente una tabla base
   del ámbito y en ninguna CTE, tabla derivada o `UNNEST` de él (también en consultas con `WITH`). Las columnas de CTE, tablas
   derivadas, `UNNEST` y ámbitos externos no se resuelven.
7. Cada conjunción pasa por `_preds_raw`:
   - comparaciones, `BETWEEN`, `IN`/`NOT IN` de literales (convertidos al tipo de la columna), `LIKE`, `regexp_like`, `IS [NOT]
     NULL`, y el `NOT` de cualquiera de ellas, de una comparación, de un `AND` o de un `OR`, que se empuja hacia dentro;
   - envoltorios: `lower`, `upper` (un literal que el envoltorio no puede producir, como `upper(code) LIKE 'i21%'`, es
     `Implausible`, o se ignora si es `<>`/`NOT LIKE`), `trim`, `coalesce`, `cast`, `date()`, `year()`, `substr(col, 1, n)` (un
     literal con `%` o `_` pasa a una regex escapada);
   - sobre una columna temporal convertida a texto, un prefijo con forma de fecha (`substr(CAST(ts AS varchar), 1, 7) =
     '2024-05'`, `CAST(ts AS varchar) LIKE '2024-05%'`) es un rango [inicio, fin);
   - constantes: `current_date`, `current_timestamp`/`now()`, `date_add`, intervalos;
   - las edades se convierten en límites sobre `birth_date` con aritmética de calendario exacta para cada forma (`date_diff('year',
     ...)` y `year() - year()`); en la edad en un evento, las fechas del evento salen de las cotas que el mismo ámbito pone a esa
     columna (si no, los últimos `DATA_YEARS` = 9 años);
   - un `date_diff` entre dos columnas de la misma instancia se convierte en un `span`, solo para las unidades de `SPAN_UNITS`
     (minute, hour, day, week, month, year: las de `grow.UNIT_SECONDS`); las cotas superiores de más de 10 años se ignoran.
8. Los `OR` (a cualquier profundidad) y las `UNION` dan alternativas: en el destino positivo, cada una es una entrada de `alts`
   (una tupla de ramas; como mucho `MAX_BRANCHES` = 256) y cada paciente generado recibe una rama, alternando; las ramas sin nada
   extraíble se omiten y las negaciones dentro de una rama se descartan. Dentro de un grupo prohibido los `OR` se distribuyen:
   `NOT EXISTS (A AND (X OR Y))` da los grupos A∧X y A∧Y.
9. Los grupos prohibidos se materializan: `op = "any"` solo cuando un grupo no tiene ningún filtro, y sobre la instancia que lleva
   la clave de paciente (la tabla de la antiunión, la proyección del `NOT IN` o el lado interno de la correlación del `EXISTS`);
   cada antiunión es su propio grupo; se marca `partial`. Una conjunción imposible dentro de una negación anula el grupo (no
   prohíbe nada).
10. Deduplicación y `check_plausible`; cada rama de `OR` se valida junto con los filtros comunes y las imposibles se descartan: la
    consulta solo es `Implausible` cuando todas las ramas de un `OR` lo son, y si las posibles no tienen nada extraíble el `OR` se
    omite.

**Se ignora** (no se intenta construir): comparaciones entre columnas que no son correlaciones por `PATIENT_KEYS`, funciones no
invertibles (`length`, `month`, `date_trunc`, aritmética...), `date()`/`year()`/`substr()` bajo `IN`/`LIKE`/`regexp_like`/`IS
NULL`, `NOT BETWEEN`, `LIKE … ESCAPE`, timestamps sin segundos o con zona, `date_diff` en `second`/`millisecond`/`quarter`,
subconsultas no ligadas a una clave de paciente y columnas que no se resuelven. En un grupo prohibido, una condición ignorada lo
hace parcial.

**Plausibilidad** (`check_plausible` lanza `Implausible`): duración negativa, contradictoria, con argumentos de `date_diff`
invertidos o de más de 10 años; fecha posterior a hoy en `>=`, `>` o `=` (también `> current_timestamp` y, en columnas `date`, a
precisión de día); `YEAR_RANGE` (1880–2100) **por sentido**: una cota que toda fecha real cumple (`< 9999-12-31`, `>= 1800-01-01`) se
ignora y una que ninguna cumple (`>= 9999-01-01`, `year() = 30000`) es imposible; literales infinitos (`1e400`) igual; |valor| >
`MAX_FLOAT` (1e7) en columnas `double`/`real`; la ventana de nacimiento (edad ≤ `MAX_AGE` = 120 hoy, nacimiento no futuro, a precisión
de día); `LAB_LIMITS`/`RC_LIMITS` (límites fisiológicos en las unidades del almacén) **solo cuando un `=`/`IN` nombra el parámetro**
por código o por la descripción exacta del almacén (un patrón `LIKE` no se comprueba; un parámetro nombrado sin límites, como el
exceso de base o la PVC, tampoco), y la regla de signo solo cuando no se nombra ningún parámetro; `DX_RULES` (sexo y edad posibles
por prefijo CIE-10 en `diagnostics.code` y `pathology_diagnostic.diag_code`, con un margen de `DATA_YEARS`; el capítulo P ya no
tiene regla de edad, Z38 sigue en 0–1 año); y contradicciones dentro de una instancia y entre los positivos y los grupos no
parciales («tiene y no tiene», `isnull` con otro operador, un patrón obligatorio frente a un prefijo prohibido).

**Excepciones:** `NotConst` (interna: la condición se ignora); `Implausible` (cohort la captura, no genera nada y ejecuta la
consulta tal cual); cualquier otra la captura el *catch-all* de cohort (nota `"error"`). Las cadenas `AND`/`OR` se recorren de
forma iterativa (miles de términos no agotan la recursión).

**Resolver** (lo usa `grow.py`): `candidates` propone valores siempre en el tipo de la columna (enteros en columnas enteras,
`datetime` en temporales, `'YYYY-MM-DD'` en un `varchar` comparado como fecha, últimos recursos tipados en lugar de `"N/A"`);
`solve` devuelve el primero que cumple todos los filtros de la columna; `regex_example` construye un ejemplo de una regex simple
(una alternativa al azar). La comprobación de `DX_RULES` usa en cambio `_regex_examples`, que enumera de forma determinista hasta
64 ejemplos por patrón (todas las alternativas y todos los caracteres de las clases listadas).

**Quién usa qué:** `cohort` usa `IDENTITY_COLUMNS`, `Pred.key()` y las alternativas; `grow` usa `alias` (instancias, `Keyer`),
`neg` y `partial` (`forbid_groups`/`enforce`), `span` (`span_ok`/`force_span`) y `satisfies`/`solve`/`candidates`/`_to_dt`.

### 6.6 Modelo de seguridad del servicio público

El servicio no tiene autenticación: el nombre de usuario es el que el cliente pone en `X-Trino-User`. La protección se basa en:

| Capa | Qué impide |
|---|---|
| `rules.json` (control de acceso por fichero) | escribir, crear o borrar objetos, `CALL`; fijar propiedades de sesión (`SET SESSION` o `X-Trino-Session`), que levantarían los límites de 384 MB y 10 min; leer `system.runtime.*` (consultas, tareas, nodos) e información del sistema; ver o matar consultas de **otro nombre de usuario** |
| `hive.non-managed-table-writes-enabled=false` | `INSERT` en las tablas (todas son externas), aunque fallaran las reglas |
| Proxy SQL | quita las dos propiedades de tiempo que JDBC envía con `setQueryTimeout` (el límite del servidor se aplica) |
| Grupos de recursos + límites de consulta | más de 4 consultas a la vez y 30 en cola en total, más de 2 en ejecución y 10 en cola por cubo de usuario, más de 384 MB o 10 min por consulta |
| Límites del crecimiento | más de 30 crecimientos por hora o 500 en total (disco y listado de ficheros acotados); usuario interno de las sondas aleatorio por proceso |
| Nombres de usuario por defecto aleatorios | el cliente usa `alumno-` + 8 hex nuevo en cada ejecución y el Jupyter uno por arranque del contenedor, así que nadie comparte nombre (y consultas visibles) sin quererlo |
| UI web desactivada | ver las consultas de todos desde el navegador |
| Jupyter apagado por defecto | ejecución de código: solo arranca con `DEBUG=true` y una contraseña de 12+ caracteres |
| Usuario sin privilegios (uid 65532) | acceso de root dentro del contenedor |
| Datos en la imagen, sin volúmenes | corrupción persistente: un redespliegue reconstruye la base desde cero |

Lo único que escribe en disco es el propio sistema (`runtime/grow.py`, como el mismo uid 65532 que ejecuta Trino, Caddy y,
si está activo, Jupyter). Puntos que quedan, detallados en [REVISION_2026-11.md](REVISION_2026-11.md#seguridad): la contraseña de
Jupyter publicada en `/guide` (S1) y las rutas internas de Trino accesibles a través de la ruta comodín de Caddy, sin secreto
interno (S2), se quedan **por decisión del propietario**; quien use a propósito el mismo nombre de usuario que otro sigue viendo y
cancelando sus consultas por `/v1/query` (S4); y las reglas, los grupos de recursos y el rechazo de `CALL` **no se han verificado
contra Trino** (lo hace `trino_check` en la CI de imagen).

## 7. Fase 2: informes de texto (`datanex_fake/text/`)

Genera la tabla `clinical_reports_gestor` (informes clínicos en texto libre) a partir de los episodios sintéticos de la
fase 1, con un LLM (DeepSeek por defecto; `--backend mock` funciona sin red). El texto resultante se versiona en
`data/text/` y el build de la imagen comprueba que sigue encajando con las tablas regeneradas (`check_text_refs`). El texto
versionado hoy es anterior a las correcciones de noviembre de 2026 y debe regenerarse (ver la revisión).

### 7.1 Flujo de extremo a extremo

`python -m datanex_fake.text [flags]`

1. **Flags**: datos de entrada (`--data`, los CSV de la fase 1), semillas (`--seeds`, por defecto `docs_seed/`; una carpeta que
   no existe es un error y `--no-seeds` ejecuta sin semillas), salida (`--out`), modo de planificación (`--limit`/`--types` o
   `--per-patient`/`--patients`/`--max-course`/`--allow-short`; `--types` admite los seis tipos en los dos modos), backend,
   semilla aleatoria, hilos, `--resume`/`--passes` y depuración (`--debug-keep-rejected`).
2. **Salidas previas**: se borra el `run_manifest.json` anterior; una ejecución nueva borra además
   `reports_audit_attempts.jsonl` y `rejected_debug.jsonl`; con `--resume` se leen las salidas anteriores (si faltan, no hay nada
   que reanudar; las líneas ilegibles, como una truncada por un `kill`, se saltan y se cuentan), se conserva lo aceptado y el resto
   de registros pasa a `reports_audit_attempts.jsonl`.
3. **Semillas, solo en local** (`style.py`): con ≥ 5 documentos se calcula un perfil de estilo agregado y un índice de
   huellas (6-gramas y tokens raros) para auditar fugas. Con menos de 5 no se publica nada del perfil (y se avisa).
   `--style-profile FICHERO` sustituye el perfil por uno precalculado (`style.load_profile`, que lo vuelve a filtrar con las
   reglas actuales); `--seeds-synthetic` calcula el perfil de semillas sintéticas pero deja vacío el índice, porque no hay texto
   real que proteger. El texto versionado de noviembre de 2026 se generó con `--no-seeds --style-profile data/style_profile.json`
   (el perfil de las 15 semillas reales de octubre, ya filtrado: `docs_seed/` está vacía en esta máquina).
4. **Hechos y plan** (`facts.py`, `make_jobs`): se leen los CSV sintéticos y se planifican los trabajos `(tipo, episodio, día)`;
   cada uno recibe un id reproducible (mismo generador aleatorio con `--seed`). Un trabajo se identifica por (tipo, episodio),
   que es único en un plan: con `--resume` no se repite uno ya aceptado y uno nuevo nunca reutiliza el id de un informe conservado.
5. **Prompt** (`prompts.py`): mensaje de sistema fijo + mensaje de usuario con la descripción del tipo, las secciones
   esperadas, la frase de estilo y la ficha de hechos en JSON. `audit_prompt` lo revisa **antes de enviarlo**.
6. **Frontera de privacidad**: el único dato que sale de la máquina es ese prompt, enviado a DeepSeek (`llm.py`).
7. **Respuesta**: se parsea el JSON (una respuesta que no es texto, como un `content` nulo, cuenta como imposible de parsear y
   se reintenta), se normaliza a las secciones esperadas (hasta 3 llamadas) y `audit_report` la revisa **antes de guardarla**.
8. **Escritura** (`pipeline.py`, en el hilo principal y en el orden de los trabajos): lo aceptado va a
   `clinical_reports_gestor.jsonl`; cada trabajo deja un registro en `reports_audit.jsonl`; el resumen, en `run_manifest.json`. El
   texto rechazado solo se guarda con `--debug-keep-rejected`.
9. **Pasadas**: `--passes` (por defecto 3) es el número **total** de pasadas; tras la primera solo se lanza otra (en modo
   `--resume`) si quedó algún trabajo rechazado o con error y el backend no es determinista (con `mock` hay una sola). Los prompts
   bloqueados nunca provocan otra pasada y en las automáticas se arrastran tal cual.

### 7.2 Módulos

**`pipeline.py`** — orquestador y único módulo que escribe ficheros.
- `main()` define los flags y repite `_run()` según `--passes`; `make_backend(a)` construye el backend.
- `_run()`: salidas previas (paso 2), perfil, `SeedIndex`, `Facts` y backend; planifica con `make_jobs`; asigna ids de 10–11
  dígitos; ejecuta en un `ThreadPoolExecutor`. Calcula `template_hash` una vez por pasada.
- `_work()`: hechos → mensajes → `audit_prompt` → **llamada al LLM** → parseo y `normalise_sections` → `audit_report` →
  fila de salida (o nada). `usage` se suma sobre todas las llamadas del trabajo.
- Salidas: `clinical_reports_gestor.jsonl` (id, `version=1`, `creation_date` `YYYY-MM-DD`, type, patient_ref,
  episode_ref, `demographic_data{birth_date (ISO), sex, nation}`, `sections[{section_id, section_index, section_text}]`);
  `reports_audit.jsonl` (estado, fallos, avisos, `day` de la nota de curso, prompt de usuario, sha256 de prompt y de la última
  respuesta, `response_sha256_all`, `llm_calls`, modelo, versión y hash de plantilla, hash del perfil, `source_refs`, tokens; un
  registro de error conserva esa procedencia); `run_manifest.json` (parámetros con los tipos efectivos, `resume` y `passes`; id del
  conjunto de semillas, perfil, recuentos, cobertura, reglas de auditoría y, con `--resume`, un bloque `resume`).

**`facts.py`** — ficha de hechos, la única fuente de datos clínicos del prompt (todos sintéticos).
- `Facts.__init__` carga 13 tablas (ya no `exitus`: la muerte sale de `adm_disch`) y 4 columnas de `rc.csv`, agrupa por episodio
  y paciente y descarta artefactos de constantes (TAS < 40, SpO2 < 50).
- `build(kind, ep, day)` devuelve `facts` (va al LLM), `refs` (trazabilidad; `REF_TABLES` incluye `provisions`) y `meta`
  (nacimiento, sexo, nación, `creation_date`; se queda en local para la fila y la auditoría).
- Ventanas por tipo (cada ficha solo contiene lo que se sabía en ese momento):
  - `IA_ALTA`: episodio completo + constantes de la estancia y de las últimas 24 h; `creation_date` = alta.
  - `IQ`: hasta el final de la primera operación del episodio (SORTIDAQ): diagnósticos presentes al ingreso, procedimientos,
    analítica y fármacos hasta ese corte, cultivos informados antes y solo esa operación; sin alta, estancia, desenlace ni días de
    UCI; `creation_date` = fecha de la cirugía.
  - `IR_IMAGE`: la primera prestación de imagen; `creation_date` = su inicio.
  - `IA_VAL_INI`: constantes de las primeras 6 h (`VAL_INI_VITALS_HOURS`) y, por parámetro, el primer valor extraído en las
    primeras 24 h (`VAL_INI_LABS_HOURS`).
  - `NOTA_CLIN`: «ahora» = ingreso + `day` días: analítica y constantes hasta ahora, fármacos iniciados hasta ahora, tiempo de UCI
    hasta ahora, secundarios presentes al ingreso.
  - `IA_INTR`: episodio ambulatorio.
  - En todos, «antecedentes» son los problemas **activos al ingreso** (empezados antes o sin inicio, y no terminados antes).
- `candidates(kind)` alimenta el modo `--limit` para los seis tipos (en `NOTA_CLIN`, `make_jobs` sortea el día); `pools(kinds)` y
  `plan_patient()` el modo por paciente (rondas en orden aleatorio repartidas entre tipos, que se repiten si el paciente tiene
  menos tipos que documentos; un par (tipo, episodio) como mucho una vez; `NOTA_CLIN` limitado por `--max-course`, día aleatorio
  en [1, estancia]).
- Constantes: `SEX` (1 varón, 2 mujer, 3 otro, −1 no consta), `KEY_LABS` (13 parámetros), `VITALS`, `TABLES`, `REF_TABLES`.

**`style.py`** — tratamiento estrictamente local de `docs_seed/` (`.txt` y `.md`, recursivo).
- `CLINICAL_ABBR`: lista blanca curada de 169 abreviaturas clínicas de 2–6 mayúsculas. Incluye «CLÍNIC» por decisión del
  propietario y deja fuera a propósito las que también son nombres (ANA, EVA, MIR, BAS, MAS, ARA, SALA).
- `build_profile()`: con ≥ `K_MIN` = 5 documentos publica longitud en palabras (p10 y p50, cada una la media de los k documentos
  alrededor del cuantil, redondeada a 10 palabras: ningún valor publicado es la longitud de un documento), frase media y las
  abreviaturas que están en la lista blanca **y** en ≥ 5 documentos. Todo lo que publica puede llegar al prompt; ya no calcula
  encabezados ni p90. En vez de un hash por documento guarda un único `seed_set_id` (SHA-256 de los ids ordenados).
- `load_profile(path)`: lee un perfil o un `run_manifest.json` (usa su `style_profile`) y lo devuelve con la forma de
  `build_profile`, aplicando las reglas de hoy: palabras solo como p10/p50 redondeadas a 10 y con `n_docs` ≥ k, abreviaturas solo
  de la lista blanca, y fuera encabezados, p90 e ids por documento (el `seed_set_id` se conserva o se deriva de los `doc_ids`).
  El manifiesto anota `style_profile_source` y `seed_docs.n` cuenta solo los documentos leídos en esa ejecución.
- `profile_hash()`: 16 hex de SHA-256 del perfil.
- `SeedIndex`: hashes de 6-gramas (`N = 6`) y tokens raros con aspecto de identificador (≥ 7 dígitos seguidos, o ≥ 7
  caracteres alfanuméricos sin «/», presentes en < 5 documentos). `overlaps()` y `rare_hits()` los consulta la auditoría.

**`prompts.py`** — plantillas.
- `SECTIONS`: `section_id` del diccionario del contexto por tipo; su orden fija `section_index`.
- `TYPE_DESCR`: descripción de cada tipo (con restricciones temporales para `IQ`, que se escribe al acabar la operación,
  `IA_VAL_INI` y `NOTA_CLIN`).
- `SYSTEM`: reglas fijas (solo los hechos, no negar lo que no consta, sin PII, fechas dd/mm/aaaa, solo un objeto JSON).
- `build_messages()`: `USER_TEMPLATE` con las frases de estilo (`STYLE_*`); longitud objetivo [p10·`LEN_LO_FACTOR` (1,15),
  p50 + `LEN_HI_SLACK` (60)] palabras (la mitad en `IR_IMAGE`); la lista de abreviaturas va tras `ABBR_MARKER`.
- `PROMPT_VERSION` (`2026-11-v4`) y `template_hash()`: SHA-256 de `PROMPT_VERSION`, `SECTIONS` y los mensajes que `build_messages`
  **renderiza** para una ficha y dos perfiles de prueba, así que cubre `SYSTEM`, `TYPE_DESCR`, el formato y las reglas de longitud
  (hoy `8e89626eabca4134`); un cambio solo de comentarios no lo altera. Los marcadores `"Hechos (JSON):"`, las líneas
  `"- CLAVE: descripción"` y `ABBR_MARKER` los usan la auditoría y el mock.

**`llm.py`** — backends.
- `DeepSeek`: único acceso a red del paquete. `POST api.deepseek.com/chat/completions` con `response_format=json_object`,
  temperatura 0,7, `max_tokens` 3000, sin razonamiento; hasta 7 intentos con espera de 2 a 60 s ante 429/5xx o errores de
  red; timeout de 180 s. La clave se lee de la variable de entorno o de `.env` al construir el backend. `deterministic = False`.
- `Mock`: sin red y determinista (`deterministic = True`); reparsea el prompt y escribe en cada sección el diagnóstico (y
  «Exitus» si corresponde).

**`audit.py`** — auditoría heurística, funciones puras. Los códigos de fallo son nombres de regla, como mucho con un recuento o
un valor de los hechos (`number_not_in_facts:2`, `afebrile_but_tmax_38.4`): nunca citan texto del informe.
- `audit_prompt()` (bloquea el envío): PII en la parte del prompt anterior a los hechos, `prompt:abbreviation_not_allowlisted`
  (una abreviatura tras `ABBR_MARKER` que no está en `CLINICAL_ABBR`: segunda línea de defensa), cualquier 6-grama compartido con
  las semillas y la fecha de nacimiento en cualquier formato (`has_date`, con límites de dígito: «4/3/1950» no casa dentro de
  «14/3/1950»).
- `audit_report(sections, facts, meta, seed_index)` (bloquea el guardado): PII (email, URL, teléfono, DNI/NIE, número largo,
  título + nombre —`person_title` también en mayúsculas: «DR. GARCIA», «DRA. PÉREZ», «dr. García»—, firma, centro real
  —`real_centre` distingue mayúsculas: «CLÍNIC» y «HOSPITAL CLÍNIC» pasan a propósito—, dirección y código postal —`C/` seguido de
  una palabra en mayúscula, así que «c/ 8 h» no cuenta; `CP`/`C.P.` + 5 dígitos—, fecha de nacimiento), ≥ 3 6-gramas compartidos
  con semillas (`MIN_HITS_FAIL`), tokens raros, alergia no respaldada (`al[eé]rg`), número con unidad ausente de los hechos
  (`NUM_UNIT` termina en `(?!\w)`, así que los porcentajes se comprueban; las lecturas de «0,150» o «1.200» salen de `_readings`),
  «afebril» con Tmax ≥ 38, contradicción de sexo y exitus mencionado o no según los hechos (solo `IA_ALTA` lleva `exitus`; las
  negaciones de `NEG_DEATH` admiten hasta cuatro palabras de relleno: «no se produjo exitus»). Avisos (no bloquean): fechas ajenas a
  los hechos, fecha ISO en el texto, fiebre con Tmax < 37,8 y diagnóstico principal no mencionado. La regla `sections_mismatch` y el
  parámetro `expected_keys` ya no existen (`normalise_sections` lo garantiza).

**`__main__.py`** — códigos de salida: 0 si terminó (aunque haya rechazos), 2 si en la última pasada algún prompt quedó
bloqueado antes del envío o si argparse rechazó la línea de comandos (p. ej. un `--types` desconocido), 1 si la carpeta `--seeds`
no existe (con mensaje) o (con traza) ante cualquier otra excepción.

## 8. Cliente y Jupyter

**`tools/fakenex_query.py`** (se sirve en `/tool`; solo biblioteca estándar, se puede copiar a cualquier sitio):
- `POST /v1/statement` con `X-Trino-User`, `X-Trino-Catalog` y `X-Trino-Schema`; sigue los `nextUri`; al superar `--max-rows`
  cancela la consulta con `DELETE` y avisa de que trunca. Ctrl-C también la cancela (`DELETE` del `nextUri` actual) y sale con
  código 130.
- Timeouts: `POST_TIMEOUT` = 330 s para el `POST` (más que los 300 s del proxy y que el plazo de 150 s del crecimiento) y
  `PAGE_TIMEOUT` = 120 s por página.
- Reintentos: si Trino responde «initializing» en el `POST` o en cualquier página antes de la primera fila, se reenvía la
  consulta entera, hasta 10 envíos cada 6 s.
- Errores: el error SQL va a stderr con código de salida 1. Los fallos de conexión, HTTP 403/407/451 y las respuestas que no son
  JSON de Trino (una página HTML de un proxy: «not a Trino answer», sin traza) añaden `NETWORK_HINT`, que pide al agente solicitar
  acceso de red y **no inventar resultados**. Un timeout esperando una respuesta que el servidor ya aceptó se informa sin esa pista
  («did not answer within N s; the query may still be running there»).
- Aviso del servidor: si la respuesta trae `X-FakeNex-Notice`, se imprime en stderr como `NOTICE from FakeNex: ...`.
- Formatos `table` (celdas cortadas a `--width`, NULL vacío, valores anidados en JSON), `csv` (anidados en JSON) y `json` (las
  columnas repetidas reciben sufijos `_2`, `_3`..., así que no se pierde ningún valor). SQL como argumento, con `-f FICHERO` o por
  stdin. Variables `FAKENEX_URL` (por defecto `https://fakenex.sliplane.app`) y `FAKENEX_USER` (por defecto `alumno-` + 8 hex
  aleatorios, nuevo en cada ejecución; también `--user`).

**`jupyter/startup.py`** (se instala como `00-datanex.py` en el arranque de IPython): toma `TRINO_HOST`, `TRINO_PORT` y
`TRINO_SCHEME` del entorno (`launch.py` los fija al puerto público para pasar por el proxy SQL) y `FAKENEX_USER` (el que fija
`launch.py`, o uno aleatorio por kernel si falta), define `q(sql, user=None)` → DataFrame (una conexión por llamada) y opciones de
presentación de pandas, y configura `%sql`/`%%sql` con el mismo usuario si jupysql está disponible.

## 9. Tests y CI

| Test | Qué cubre |
|---|---|
| `test_generator.py` | generación, escritura y validación; misma semilla ⇒ mismos ficheros (entre procesos) |
| `test_dictionaries.py` | cada código de laboratorio usado existe en el diccionario real y su descripción coincide; `rows()` devuelve copias; celdas normalizadas; primera fila de un código repetido |
| `test_sim_fixes.py` | G1–G3 y bajas del generador: modelo del paciente (sexo dado, refuerzos de crónicas, IMC y OBES, franjas de edad, creatinina en ERC, mortalidad < 40, crecimiento de los niños, grupo sanguíneo), eventos (bloques AM frente a agudos, partos espaciados, ventana COVID, `--rate-scale 0`), catálogos (SNOMED, ATC de la bolsa, medias de constantes), CLI y escritor/esquema estrictos |
| `test_clinical_fixes.py` | G4–G11 y bajas clínicas: invariantes sobre una población (500 pacientes, semilla 5) y escenarios forzados con `process_acute` (partos, HAH, UCI, muertes, noradrenalina, fármacos solapados, balance hídrico, procedimientos, problema agudo) |
| `test_validate.py` | el validador con un defecto inyectado por caso (claves duplicadas, fechas imposibles, int32, `(treatment_ref, enum)`, `rc.care_level_ref`, rarezas con `--no-quirks`, PES NULL) y ejecuciones sin cirugías o sin pacientes |
| `test_reproducibility.py` | solo con `FULL=1`: 2000 pacientes con semilla 42 reproducen `data/expected_row_counts.json` y el texto versionado sigue encajando (`check_text_refs`) |
| `test_text.py`, `test_text_fixes.py` | pipeline de texto con el backend `mock` o backends falsos en proceso y una fixture escrita a mano: auditoría (P1–P4, T8 y bajas), lista blanca, `template_hash`, fichas por tipo (T2, T3, `NOTA_CLIN`, `IA_VAL_INI`), `--resume`, `--passes`, `--types`, `--seeds` (T4–T7) |
| `test_sqlshim.py` | reescritura del `UNNEST` (nombres entre comillas, palabras reservadas, dos `UNNEST` en un FROM) y el proxy (cabeceras repetidas, propiedades de sesión, cuerpos inválidos y keep-alive con sockets crudos, `Date`/`Server`, 502, `X-FakeNex-Generated-Cases` y `X-FakeNex-Notice`, rutas con barra final) |
| `test_predicates.py` | extracción de filtros con el esquema real: negaciones y ámbitos (C1–C3, C13, C14), grupos parciales y «any» (C6, C7), instancias (C8), plausibilidad (C9, C10, C15, edades, `DX_RULES`, contradicciones), tipos al resolver (C22, C23), joins externos (C11, C12) |
| `test_cohort.py`, `test_grow.py`, `test_grow_fixes.py` | extracción, plausibilidad, sondas y `Augmenter`, y la generación de pacientes sin Trino real (un almacén exportado pequeño por test): nacimiento y muerte, plazos, claves por lote, cascada, filas forzadas, ficheros y limpieza, sondas, cliente interno contra un servidor HTTP falso, candado, límites, recién nacidos, negaciones parciales |
| `test_launch.py` | lectura de `.env` (`export`, comentarios), decisión de Jupyter, Caddyfile (`/v1/statement/`), usuario de los kernels |
| `test_jupyter_startup.py` | `jupyter/startup.py` con un módulo `trino` falso: el usuario por defecto es propio del kernel |
| `test_fakenex_query.py` | el cliente: formatos, protocolo contra un servidor falso (timeouts, «initializing», Ctrl-C, HTML, truncado, aviso), usuario aleatorio |
| `test_trino_check.py` | `trino_check` sin servidor: solo un «Access Denied» cuenta como rechazo, lista de rechazos, informe de discrepancias |
| `test_trino_export.py` | `check_text_refs` con fixtures pequeñas (nunca con el texto versionado) y los valores por defecto de la exportación |
| `test_image_config.py` | comprobaciones estáticas (sin Trino ni Docker): JSON y `.properties` válidos, reglas y selectores de grupos de recursos emulados, `requirements.txt` exacto, Dockerfile, `.dockerignore`, compose, CI y `build-metastore.sh` |

En total 354 tests, todos en verde con `FULL=1` (sin `FULL` se omite la reproducibilidad). Si el generador cambia y el texto
versionado no se regenera, `test_reproducibility.py` falla con `FULL=1` (es lo esperado). Los tests de regresión de las correcciones de noviembre de 2026
nombran el hallazgo que cubren (`test_c4_...`, `test_g3_...`, `test_t5_...`).

Ejecución: `python -m unittest discover -s tests` desde la raíz (con `FULL=1` para incluir la reproducibilidad). La
forma `python -m unittest tests.test_x` puede fallar si hay un paquete `tests` instalado en `site-packages`, porque la carpeta
`tests/` del repositorio no tiene `__init__.py`.

**CI** (`.github/workflows/ci.yml`, en cada push y PR):
1. job `tests`: Python 3.11, `requirements.txt` (versiones exactas, las de la imagen), `unittest discover` con `FULL=1`;
2. job `image` (si pasa el anterior): `docker build`, `docker run` sin variables, espera a `"starting":false` (falla
   explícitamente a los 2 minutos), `python -m datanex_fake.trino_check` (recuentos y tipos de las 31 tablas, una batería de
   consultas del dialecto Athena y de los patrones del contexto, el crecimiento de cohortes con umbral 10, comprobaciones extra
   —el proxy quita el límite de tiempo de la cabecera, `POST /v1/statement/` pasa por el proxy, el grupo de recursos es el cubo
   del usuario— y la lista `REFUSED`: `DROP`, `INSERT`, `DELETE`, `ALTER`, `CREATE TABLE`/`VIEW`, `CALL`, los dos `SET SESSION`,
   la cabecera de sesión y `system.runtime.queries`, cada uno con «Access Denied»), descarga de `/tool`, `/context` y `/guide` con
   `curl -fsS ... || exit 1` y comprobación de que no están vacíos, y ejecución del cliente descargado. Si algo falla, imprime las
   últimas 200 líneas de `docker logs`.

La CI **no despliega**: los despliegues en Sliplane son manuales.

## 10. Cómo cambiar el código sin romper nada

**Determinismo.** La imagen regenera los datos en cada build y el texto versionado debe seguir encajando con ellos. Cambia la
salida con la misma semilla:
- cualquier cambio en el orden o el número de llamadas a `self.r` (una extracción aleatoria nueva, quitar una rareza,
  reordenar una condición con `r.random()`...);
- reordenar entradas de `catalogs.py` o de `modules.MODULES`, o añadir y quitar entradas;
- recorrer un `set` sin ordenarlo (el orden depende de `PYTHONHASHSEED`).

Si un cambio altera la salida, hay que regenerar `data/expected_row_counts.json` (los recuentos de `--patients 2000 --seed 42`) y
el texto de `data/text/` (`python -m datanex_fake.text ...`, con coste de LLM), o el build fallará en `check_text_refs`, que ahora
compara también sexo, nación y fecha de cada informe. Es exactamente lo que pasó con las correcciones de noviembre de 2026:
cambiaron la secuencia aleatoria, `data/expected_row_counts.json` ya está regenerado y `data/text/` está pendiente de
regenerar (decisión y coste del propietario).

**Comentarios.** Para comprobar que un cambio solo toca comentarios y docstrings, compara el AST sin docstrings con el de
`HEAD` (es lo que se hizo en la revisión de noviembre de 2026; además se regeneró un conjunto de 400 pacientes y se comprobó
que los 30 CSV eran idénticos byte a byte). En los `.properties` solo valen comentarios de línea completa: un `# ...` al final
de una línea pasaría a formar parte del valor (`test_image_config.py` lo comprueba).

**Plantillas del LLM.** `template_hash()` se calcula sobre el prompt renderizado, así que cualquier cambio de un literal que llegue
al prompt (`SYSTEM`, `TYPE_DESCR`, `USER_TEMPLATE`, frases de estilo, reglas de longitud, `SECTIONS`) cambia el hash publicado; sube
también `PROMPT_VERSION`. No toques los marcadores (`"Hechos (JSON):"`, `"- CLAVE: descripción"`, `ABBR_MARKER`): la auditoría y el
mock dependen de ellos. Añadir una entrada a `style.CLINICAL_ABBR` cambia qué palabras de las semillas pueden llegar al LLM: solo
abreviaturas clínicas.

**Esquema.** Si cambia el documento de contexto, basta con volver a ejecutar: el esquema se parsea en cada ejecución. Un tipo
nuevo (por ejemplo `boolean`) hace fallar `schema.base_type` a propósito: necesita una familia en `FAMILIES`, formato en
`writer.fmt`, comprobación en `validate.py` y mapeo en `trino_export.py`.

**Constantes que van en pareja.** `grow.UNIT_SECONDS` ↔ `predicates.SPAN_UNITS`; `grow.INT_KEYS`/`STR_KEYS` ↔
`predicates.PATIENT_KEYS`; `cohort.MIN_RESULTS` ↔ `trino_check.GROWTH_MIN`; `launch.SHIM_PORT` ↔ `sqlshim.SHIM_PORT`; el puerto
8081 de `config.properties` ↔ `launch.TRINO_PORT` y `build-metastore.sh`; `MAX_GROWTHS_TOTAL` ≤ `MAX_BATCHES` (lo comprueba un
`assert` al importar `grow.py`).

**Documentación pública.** `docs/CONECTAR.md` se publica tal cual en `/guide` y `runtime/context_header.txt` va delante del
contexto en `/context`, ambos **sin autenticación**: lo que se escriba ahí es público.

## 11. Glosario de códigos

| Campo | Valores |
|---|---|
| `episodes.episode_type_ref` | `AM` ambulatorio · `EM` urgencias · `HOSP` hospitalización · `HOSP_IQ` ingreso quirúrgico · `HOSP_RN` recién nacido · `HAH` hospitalización a domicilio. Solo EM, HAH y HOSP\* tienen `care_levels` y `movements` |
| `care_levels.care_level_type_ref` | `WARD` planta · `ICU` UCI · `EM` urgencias · `HAH` · `SHORT` estancia corta (< 24 h) · (el contexto lista además `SPEC` y `PEND. CLAS`) |
| `diagnostics.class` | `P` principal (uno por hospitalización) · `S`/`H` secundarios · `E` urgencias · `A` ambulatorio |
| `procedures.place_ref` | `1` bloque quirúrgico (solo si hubo operación) · `2` gabinete diagnóstico y terapéutico · `3` cirugía menor · `4` radiología intervencionista o medicina nuclear · `5` sala de no intervención · `6` bloque obstétrico (a la hora del nacimiento) |
| `adm_disch.mot_type` | `ST` motivo de inicio · `END` motivo de fin |
| `adm_disch.mot_ref` | inicio: `10` acceso a urgencias por demanda propia (todo episodio EM) · `11` ingreso desde urgencias · `12` ingreso programado · `13` «Nacimiento» (el ingreso del parto y el episodio `HOSP_RN` del recién nacido); fin: `21` alta a domicilio · `22` traslado a otro centro · `23` exitus · `24` alta voluntaria · `25` ingreso hospitalario (EM seguido de ingreso, también HAH). `14` y `26` no se usan |
| `tags.tag_ref` | `1` UGO · `3` COVID · `4` QX · `5` PAL · `6` CRON (el `2` no se usa) |
| `demographics.sex` | 1 varón · 2 mujer · 3 otro · −1 no consta (un sexo dado, p. ej. por un filtro del crecimiento, se respeta tal cual) |
| `prescriptions.enum` | en una perfusión, `0` la bolsa (ATC del diluyente) y `1` la ampolla; la clave es `(treatment_ref, enum)` |
| `administrations.given` | `X` = **no** se administró |
| `rc.meas_type_ref` | 0 manual (con `ou_loc_ref`, también en UCI) · 1/2 automático (monitor) |
| `health_issues.end_motive` | `03` en el problema agudo de una estancia (se cierra a los 20–60 días del alta o el día de la muerte; NULL si el cierre cae después del periodo) |
| `surgery.mov_ref` | índice (desde 1) del movimiento de quirófano dentro del episodio; 0 en las cirugías con fechas NULL (rareza) |
| `patient_ref`, `episode_ref` | base original < 9.000.000; pacientes añadidos por el crecimiento ≥ 1.000.000.000 (`ID_BASE` + lote × 1.000.000) |
| `care_level_ref`, `treatment_ref`, `surgery_ref` añadidos | ≥ 100.000.001 (`KEY_BASE` + lote × 1.000.000 + rango); claves de texto añadidas con el sufijo `~g<lote>`; ids de informe añadidos ≥ 10¹⁰ |
| Cabeceras de respuesta del `POST` | `X-FakeNex-Generated-Cases`: pacientes generados por esa consulta · `X-FakeNex-Notice`: motivo cuando hacía falta crecer pero un límite lo impidió |
