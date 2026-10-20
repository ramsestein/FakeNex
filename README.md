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

- **Códigos ilustrativos**: ICD-10, ICD-10-PCS, ATC, LOINC, SNOMED, DRG, y códigos locales (`LAB*`, `MIC*`, `Q*`,
  unidades `ou_*`, `prov_ref`) son plausibles pero **no validados** contra catálogos oficiales; solo se respetan los
  citados en el contexto (p. ej. `LAB110`, `LAB1300`, `LAB1301`, `LAB1173`, `Q01972`…).
- `adm_disch.mot_type`: el contexto dice `ST`/`END` pero sus filas de ejemplo muestran `START`; se usa `ST`/`END`.
- `movements` no tiene `mov_ref`; `surgery.mov_ref` se rellena con el índice (1-based) del movimiento de quirófano dentro del episodio.
- `labs.care_level_ref` se informa mientras el episodio está activo pero, como en el contexto, no es clave de `care_levels` de forma fiable.
- Las proporciones **no** imitan a ningún hospital; sirven para probar consultas, no para estimar prevalencias.
- `clinical_reports_gestor` (texto) queda para la fase 2.
- Sobre `.env`: no se usa ni se lee.

## Estructura

`schema.py` (parser) · `catalogs.py` (unidades, analítica, fármacos, micro…) · `modules.py` (enfermedades) ·
`sim.py` (pacientes, eventos, ambulatorio) · `inpatient.py` (urgencias→ingreso→cirugía→codificación) ·
`clinical.py` (emisores de filas) · `writer.py` · `validate.py` · `cli.py` · `tests/`.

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
5. Servidor con **≥ 2 GB de RAM** (el contenedor usa ~1 GB; se ajusta con `JAVA_TOOL_OPTIONS`, por defecto `-Xmx768m`).

Los clientes se conectan por HTTPS al dominio de Sliplane: `jdbc:trino://<servicio>.sliplane.app:443/awsdatacatalog/datascope_gestor_prod?SSL=true`
(Trino interpreta las cabeceras `X-Forwarded-*` del proxy: `http-server.process-forwarded=true`). El build en Sliplane descarga
`trinodb/trino:483` (~1 GB, solo como fuente de jars) y tarda varios minutos.

### Jupyter para practicar (`jupyter/`)

JupyterLab como **segundo servicio** (Sliplane solo permite un puerto público por servicio): mismo repo, otro Dockerfile.
Trae el cliente de Trino, pandas, matplotlib y jupysql, ya conectado a `awsdatacatalog.datascope_gestor_prod`, y el notebook
`00_empezar.ipynb` (consultas de ejemplo, incluido el `UNNEST` de `clinical_reports_gestor`). Dentro de cualquier notebook:
`q("SELECT ...")` devuelve un DataFrame y `%%sql` funciona si jupysql está disponible.

En Sliplane (**Deploy Service → GitHub**, mismo repo):
1. Dockerfile `/jupyter/Dockerfile`, contexto `/`. **Expose Service** activado, TCP/HTTP, puerto `8888`.
2. Variable de entorno **`JUPYTER_PASSWORD`** (secreta, 12+ caracteres): sin ella el contenedor **se niega a arrancar**.
3. `TRINO_HOST=fakenex.internal` (valor por defecto; el nombre interno del servicio de Trino; ambos deben estar en el mismo servidor).
4. Health check: `/login`. Sin volúmenes (los cambios de cada alumno se pierden al redesplegar).
5. En el servicio de **Trino**, en *Deploy rules → Ignore paths*, añade `jupyter/**` para que un cambio del notebook no lo reconstruya (y viceversa, `Dockerfile`, `datanex_fake/**`, `trino/**`, `data/**` en el de Jupyter).

**Seguridad:** Jupyter ejecuta código arbitrario, así que todo el que tenga la contraseña puede usar el servidor (salida a internet
incluida; no se limita desde el repo). Hay una única contraseña compartida y sin límite de intentos: usa una larga y aleatoria, y
rótala si se filtra. Los terminales están desactivados, el usuario no es root y Trino sigue siendo de solo lectura.
Local (opcional): `$env:JUPYTER_PASSWORD='una-clave-larga-12+'; docker compose --profile jupyter up -d --build` → http://localhost:8888.
**Estado:** construido y comprobado solo en lo que no requiere Docker (compila, notebook válido, sus 7 consultas funcionan en producción).

### Publicar en GitHub: qué entra y qué no

- **Fuera** (`.gitignore`/`.dockerignore`): `.env` (claves de API), `docs_seed/` (documentos clínicos reales anonimizados), `out*/`.
- **Dentro**: código, `context_2026-09-09.txt` (necesario para el esquema; **revisa si puede ser público**: procede de fuentes del
  hospital y contiene notas operativas), `data/text/` (texto sintético + auditoría: prompts con hechos sintéticos, hashes e ids
  sha256 de las semillas, nunca su texto) y `data/expected_row_counts.json`.
- CI (`.github/workflows/ci.yml`): tests + reproducibilidad de los datos + build de la imagen + checks Athena contra el contenedor.
- Si cambias el generador o la semilla, regenera `data/text/` (`python -m datanex_fake.text ...`) y `data/expected_row_counts.json`.

Diferencias con Athena real: sin workgroups, sin límite de bytes escaneados, sin Glue (metastore en fichero), sin `OPTIMIZE`/`MSCK`,
y la versión exacta de Trino de Athena no es pública. **Aviso sobre el contexto:** el patrón `UNNEST(cr.sections) AS u(sec)` (y
`WITH ORDINALITY AS u(sec, section_pos)`) del contexto falla en Trino 483 (un `UNNEST` de `array(row)` expande cada campo a una
columna); funcionan `AS sec` o `AS u(section_id, section_index, section_text)`.

