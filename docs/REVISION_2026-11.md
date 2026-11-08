# Revisión de código de FakeNex (noviembre de 2026)

Revisión completa del repositorio en el commit `efb2659`: generador tabular, itinerarios clínicos, validación y exportación,
imagen y despliegue, pipeline de texto, proxy SQL y crecimiento de la base. La revisión en sí **no cambió el comportamiento**:
solo añadió comentarios y docstrings al código y la documentación de [ARQUITECTURA.md](ARQUITECTURA.md). Los hallazgos se
corrigieron después, en noviembre de 2026, salvo tres puntos que el propietario decidió dejar como están; la sección siguiente
resume qué se hizo, cómo se comprobó y qué queda pendiente. El texto de cada hallazgo se conserva tal como se escribió en la
revisión (es el registro histórico y describe el código de entonces, en presente) y debajo lleva su **Estado** tras las
correcciones, con el test de regresión que lo cubre.

<a id="estado"></a>
## Estado tras las correcciones (noviembre de 2026)

**Qué se hizo.** Se corrigió por áreas, cada una en su propia copia del repositorio, y después se integró todo:

| Área | Ficheros | Hallazgos | Tests nuevos |
|---|---|---|---|
| Filtros del crecimiento | `runtime/predicates.py` | C1–C3, C6–C15, C22, C23, bajas de `predicates.py` y `Pred.key()` | `tests/test_predicates.py` (51) |
| Generación del crecimiento | `runtime/grow.py`, `runtime/cohort.py` | C4–C6, C16–C21, C25–C27, S5, S6, bajas del crecimiento | `tests/test_grow_fixes.py` (44) |
| Generador tabular | `sim.py`, `catalogs.py`, `modules.py`, `cli.py`, `dictionaries.py`, `writer.py`, `schema.py` | G1–G3, sus bajas y su código muerto | `tests/test_sim_fixes.py` (31) |
| Itinerario clínico | `inpatient.py`, `clinical.py` | G4–G11, sus bajas y su código muerto | `tests/test_clinical_fixes.py` (36) |
| Texto | `datanex_fake/text/*` | P1–P4, T1–T8, bajas del texto y su código muerto | `tests/test_text_fixes.py` (35) |
| Servicio, cliente, imagen y CI | `sqlshim.py`, `launch.py`, `tools/fakenex_query.py`, `jupyter/startup.py`, `validate.py`, `trino_check.py`, `trino_export.py`, `trino/`, `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `requirements.txt`, CI | S3, S4, S7, S8, C24, V1–V5, G12, bajas del proxy y de validación, exportación, cliente e imagen | `test_image_config.py` (10), `test_validate.py` (9), `test_trino_export.py` (6), `test_trino_check.py` (4), `test_jupyter_startup.py` (2) y tests nuevos en `test_sqlshim.py`, `test_launch.py` y `test_fakenex_query.py` |
| Documentación | README, SKILL, CONECTAR, `runtime/context_header.txt`, ARQUITECTURA y esta revisión | D1 y «Otras» | — |

**Cómo se comprobó.**
- Cada arreglo tiene un test de regresión escrito **antes** del arreglo y ejecutado contra el código original, donde fallaba;
  unos pocos tests, a propósito, protegen comportamientos que no debían cambiar y pasan en las dos versiones. El nombre del test
  va en el estado de cada hallazgo.
- Recuentos antes y después sobre conjuntos generados (800, 4.000 y 8.000 pacientes con semilla 7, y el conjunto por defecto,
  2.000 con semilla 42), con los scripts de la revisión, que sobre el código original reproducían exactamente las cifras de los
  hallazgos. Para el crecimiento, además, los experimentos de la revisión, un corpus de 80 consultas adversarias para
  `predicates.py` y una batería de 20–22 consultas con dos semillas comprobada con invariantes: ningún paciente generado incumple
  los filtros de su consulta ni las invariantes de coherencia.
- Determinismo: la misma salida con `PYTHONHASHSEED` 1, 2, 3, 777, 999, 4242 y aleatorio.
- Suite completa tras integrar y regenerar el texto: **354 tests, todos en verde con `FULL=1`** (incluida la reproducibilidad de
  `data/expected_row_counts.json` y del texto versionado). La exportación de la imagen (`trino_export`) con los datos de la semilla
  42 y el texto nuevo da las 31 tablas con los recuentos esperados.
- El conjunto por defecto (`--patients 2000 --seed 42`) valida con 0 errores y 0 avisos, y `data/expected_row_counts.json` se
  regeneró con él: 2.124 → 2.133 pacientes, 29.837 → 30.268 episodios, 453 → 481 exitus (todos los datos con semilla cambian,
  porque la secuencia aleatoria es otra) y `clinical_reports_gestor` 7.910 → 7.830.

**Decisiones del propietario** (no se corrigen):
- [S1](#s1): la contraseña de Jupyter sigue en `docs/CONECTAR.md` y, por tanto, en `/guide` («me da igual»).
- [S2](#s2): las rutas internas de Trino siguen accesibles a través de la ruta comodín de Caddy y no hay secreto interno («son
  públicas, no es problema»). Por eso `/v1/query` también sigue abierta y S4 queda parcial.
- El nombre real del centro, «CLÍNIC», debe poder aparecer: sigue en la lista blanca de abreviaturas (`style.CLINICAL_ABBR`), el
  patrón `real_centre` de la auditoría no cambió (las formas en mayúsculas pasan a propósito) y los 4 informes versionados que lo
  contienen se quedan. El resto de [P1](#p1) y [P2](#p2) (apellidos y títulos en mayúsculas) sí se corrigió.

**Pendiente o sin verificar.**
- **Texto versionado regenerado** (`data/text/`, 5 de noviembre de 2026, con la aprobación del propietario): DeepSeek
  (`deepseek-flash`), `PROMPT_VERSION` 2026-11-v4, `template_hash` 8e89626eabca4134, mismo plan que el texto anterior
  (`--per-patient 5 --patients 5000 --max-course 1 --seed 1`) sobre los datos de la semilla 42. Resultado: **7.830 informes de
  1.566 pacientes**, todos aceptados (9 rechazos en la primera pasada, aceptados al reintentar), 7.845 llamadas y unos 10,2 millones
  de tokens; `check_text_refs` pasa. `docs_seed/` estaba vacía en esta máquina, así que se reutilizó el **perfil de estilo**
  agregado con el que se generó el texto anterior (el de las 15 semillas reales, sin su texto), guardado en
  `data/style_profile.json` y filtrado con las reglas actuales: se fueron PAGE, BREAK, DE, ALTA y CURSO y se quedaron AAS, CLÍNIC,
  ECG, NIHSS, NRL, PAD, PAS y TC. Para ello se añadió `--style-profile` (y `--seeds-synthetic`, para usar informes de FakeNex como
  semillas sin la auditoría contra semillas, que con texto sintético solo daría falsos rechazos). Sin documentos semilla no se
  aplicaron las reglas `seed_overlap` y `seed_rare_tokens`; las demás auditorías, sí. Las longitudes por tipo se parecen a las del
  texto anterior (mediana de `IA_ALTA` 239 palabras frente a 240) y 4 informes nombran «CLÍNIC»; ninguno lleva un título
  «Dr./Dra.». SKILL.md (cifras y T5–T8) está actualizado.
- **No ejecutado contra Trino, Caddy ni Docker** (no había Docker ni red): las reglas nuevas de `rules.json` (propiedades de
  sesión, denegación de `system.runtime`, sección `tables`), los grupos de recursos por cubos de usuario, el emparejador de Caddy
  para `/v1/statement/`, los cambios del Dockerfile y de `build-metastore.sh` y, sobre todo, el rechazo de `CALL` (lo más
  incierto: si la CI muestra que se permite, hará falta una regla de denegación de procedimientos tras comprobar la sintaxis de
  Trino 483). `trino_check` comprueba todo eso en el job `image` de la CI.
- **V5 parcial:** las imágenes base siguen fijadas por etiqueta (los *digests* necesitan red).
- **`--rate-scale`:** documentado, no linealizado.
- **Noradrenalina:** la frase del contexto «filtrar por C01CA03 pierde aproximadamente la mitad de los expuestos» sigue sin
  reproducirse (antes del 23-11-2022 todos los tratamientos llevan la fila de la ampolla con C01CA03). Está fuera de los
  hallazgos.

**Arreglos adicionales** (encontrados al corregir o al integrar, fuera de la lista de hallazgos):
- **Coherencia de los recién nacidos en el crecimiento.** Al dejar de escribir el recién nacido de los partos generados, los
  filtros de `HOSP_RN` acababan forzados sobre episodios de adultos. Ahora un episodio `HOSP_RN` o un código Z38 solo puede estar
  en un episodio que empiece, como mucho, un día después del nacimiento del paciente, y el motivo «Nacimiento» solo en un recién
  nacido o en un parto; cuando los filtros piden un recién nacido, el paciente generado es el bebé (solo corren los módulos de parto)
  (`NewbornTests`, 4 tests).
- **`LEFT JOIN UNNEST(cr.sections) ON (true)`** se reescribía como `AS ON(true, ...)`; ahora una palabra reservada nunca se toma
  como alias (`test_keywords_are_never_taken_as_the_alias`).
- **Cabecera `X-FakeNex-Notice`.** Cuando hacía falta crecer pero un límite lo impidió (`grow.MAX_GROWTHS_PER_HOUR` = 30,
  `MAX_GROWTHS_TOTAL` = 500), `cohort.Result.notice` lleva el motivo; el proxy lo envía en esa cabecera, en una línea ASCII, y
  `tools/fakenex_query.py` lo imprime en stderr como `NOTICE from FakeNex: ...` (`test_hook_rewrites_post_statement_and_sets_header`,
  `test_growth_notice_header_is_printed_on_stderr`).
- Filtros: las columnas sin calificar se resuelven también en consultas con `WITH`; `NOT IN (literales)` convierte tipos como
  `IN`; el `NOT` de comparaciones, `AND` y `OR` se empuja hacia dentro; una conjunción imposible dentro de una negación anula el
  grupo; las cotas superiores de duración de más de 10 años se ignoran; se leen las subconsultas `LATERAL`; una CTE recursiva no
  se sigue dentro de sí misma.
- Crecimiento: las filas forzadas evitan las ventanas de fechas de una negación exacta («sin E11 fuera de 2020–2024»,
  `test_forced_rows_avoid_the_date_windows_of_an_exact_negation`); una cota superior de duración se fuerza a la mitad, no a N − 1
  (`test_an_upper_bounded_span_is_forced_well_inside_the_bound`); puntúan peor los intentos en los que una negación quitaría el
  diagnóstico principal (`harmed`); los pacientes generados reciben las visitas de seguimiento que programa su módulo.
- Generador: importar `datanex_fake.__main__` ya no ejecuta el generador (`test_main_module_import_does_not_run`); el parto
  vaginal y el nacimiento comparten la hora (`test_vaginal_birth_time_is_the_delivery_procedure_time`); constantes de planta,
  cribado de UCI e imagen del ingreso quedan dentro de su nivel o de la estancia; la analítica preoperatoria no cae dentro de una
  estancia anterior ni antes del periodo.
- Proxy: se quita `Expect` (el proxy ya respondió el `100 Continue`), `Host` solo se añade si faltaba y una respuesta que no es
  HTTP da 502 (`test_invalid_upstream_response_gives_502`).
- Al integrar: `catalogs.SURGERY` perdió su tercer campo (la especialidad, sin uso) y `clinical.emit_lab_set` su parámetro
  `_unused` (todas las llamadas actualizadas; salida idéntica byte a byte); `validate.py` lee las fechas con `format="ISO8601"`
  (sin el aviso de pandas, mismos resultados); `data/expected_row_counts.json` regenerado; comentarios de `sim.py`, `modules.py`,
  `catalogs.py`, `inpatient.py` y `clinical.py` alineados con el código integrado.

Los cambios que nota quien consulta el servicio están en el README, SKILL.md y CONECTAR.md; los internos, en
[ARQUITECTURA.md](ARQUITECTURA.md).

## Método

- Seis revisiones independientes, una por área, sobre una copia limpia del commit (para que las ediciones de comentarios no
  influyeran en las pruebas).
- Cada hallazgo se comprobó siguiendo el camino del código de principio a fin y, en la mayoría de los casos, **reproduciéndolo**
  con un experimento (generaciones de 100 a 8.000 pacientes, el pipeline de texto con el backend `mock`, el analizador de SQL con
  consultas concretas). Varios de los más graves los he vuelto a reproducir yo por separado.
- Confianza de cada hallazgo: **reproducido** (se ejecutó y se vio el fallo), **leído** (confirmado leyendo el código, sin
  ejecutar), **probable** (deducido del código o de la documentación de Trino; no se pudo ejecutar porque requiere el servicio
  desplegado).
- Se descartaron los comentarios de estilo y las refactorizaciones que no corrigen un fallo.
- Los números de línea (`ruta:N`) se refieren al código **en el momento de la revisión**: el commit `efb2659` más los comentarios
  que añadió la revisión. Las correcciones los han movido, así que cada enlace lleva al fichero (sin ancla de línea) y el número
  solo sirve para situarse en esa versión.

**Comprobaciones de que el código no cambió** (en la revisión, antes de las correcciones): el AST sin docstrings de los 39
ficheros tocados es idéntico al del commit; un conjunto de 400 pacientes con semilla 7 regenerado con el código comentado da los
mismos 30 CSV y el mismo manifiesto byte a byte; `template_hash()` seguía siendo `45e280d52236027e` (tras las correcciones es
`8e89626eabca4134`, con `PROMPT_VERSION` `2026-11-v4`); y los 92 tests de entonces pasaban con `FULL=1` (incluida la reproducción
de `data/expected_row_counts.json` y del texto versionado). Cómo se comprobaron las correcciones está en
[Estado tras las correcciones](#estado).

## Resumen

Unos 150 hallazgos en total (algunas entradas agrupan varios casos menores del mismo tipo):

| Severidad | Cuántos | Dónde se concentran | Estado tras las correcciones |
|---|---|---|---|
| Alta | 9 | seguridad del servicio (S1, S2), privacidad del texto (P1, P2), negaciones del crecimiento (C1–C3), datos generados imposibles o escritos a medias (C4, C5) | C1–C5 corregidos; P1 y P2 corregidos salvo «CLÍNIC»; S1 y S2 no se corrigen por decisión del propietario |
| Media | ~50 | crecimiento de la base, coherencia clínica del simulador, auditoría del texto, cliente y CI, documentación | corregidos; S3, S4 (parcial), V4 y la configuración nueva de Trino sin verificar contra el servicio; V5 parcial |
| Baja | el resto | casos límite, coherencia clínica menor, robustez y código muerto | corregidos, salvo `--rate-scale` (documentado, no lineal) y el `birth_date` ISO del JSONL (documentado) |

**Por dónde empezar** (la prioridad que proponía la revisión; hoy es historia): [S1](#s1); [P1](#p1) y [P2](#p2); [S2](#s2) y
[S3](#s3); [C1](#c1), [C2](#c2) y [C3](#c3); [C4](#c4) y [C5](#c5); [D1](#d1). Todos están corregidos salvo S1, S2 y el nombre del
centro de P1/P2, que se quedan por decisión del propietario; S3 está corregido pero sin verificar contra Trino.

**Qué queda** (detalle en [Estado tras las correcciones](#estado)):

1. ~~Regenerar `data/text/` con DeepSeek~~: hecho el 5 de noviembre de 2026 (ver «Estado»).
2. Pasar el job `image` de la CI para verificar contra Trino y Caddy la configuración nueva: `rules.json` (sobre todo el rechazo de
   `CALL`), los grupos de recursos, la ruta `/v1/statement/`, el Dockerfile y `build-metastore.sh`.
3. Fijar por *digest* las imágenes base (V5).

---

## Seguridad

<a id="s1"></a>**S1 · Alta · leído + reproducido** — La contraseña de Jupyter se publica sin autenticación.
[docs/CONECTAR.md:147](../docs/CONECTAR.md) dice «La contraseña por defecto es pwd_fakenex_42», y ese fichero se sirve tal cual en `/guide`
([Dockerfile:31](../Dockerfile), [runtime/launch.py:118](../runtime/launch.py)). `jupyter_decision("true", "pwd_fakenex_42")` devuelve `(True, 'enabled')`
([runtime/launch.py:83-99](../runtime/launch.py)): la comprobación solo mira longitud y dos subcadenas (también aceptan «aaaaaaaaaaaa» o
«fakenexfakenex»).
- *Escenario:* con `DEBUG=true` y esa contraseña, cualquiera que lea `/guide` ejecuta código como el uid 65532, el mismo que
  ejecuta Trino y Caddy y es propietario de `/data`: puede borrar o alterar la base y el metastore, parar Trino o usar la red
  saliente del servidor. Contradice «los usuarios siguen sin poder escribir» del README. Además, el filtro que quita la
  contraseña del entorno de los kernels ([runtime/launch.py:236](../runtime/launch.py)) no impide leerla de `/proc/1/environ`.
- *Arreglo:* quitarla del documento y rotarla; rechazar contraseñas que aparezcan en `/opt/public`; ejecutar Jupyter con otro
  uid sin escritura en `/data`.
- **Estado:** no se corrige por decisión del propietario («me da igual»). La contraseña sigue en `docs/CONECTAR.md` (y en `/guide`) y
  `jupyter_decision` no cambió.

<a id="s2"></a>**S2 · Alta · probable (no verificado contra el servicio)** — Todas las rutas de Trino son accesibles desde
internet. La ruta comodín del Caddyfile ([runtime/launch.py:163-164](../runtime/launch.py)) reenvía a Trino cualquier ruta, incluidas las internas
(`/v1/task`, `/v1/announcement`), y `config.properties` no define `internal-communication.shared-secret`. Según el código de
Trino, sin autenticación ni secreto compartido el secreto de los tokens internos se deriva de `node.environment`, que es
público en el repositorio.
- *Escenario:* un `X-Trino-Internal-Bearer` falsificado permitiría anunciar un worker falso (resultados falseados, ver
  fragmentos de planes de otros usuarios) o leer y cancelar tareas.
- *Arreglo:* en Caddy, reenviar solo `/v1/statement*` y `/v1/info*` (404 para el resto) y arrancar Trino con un
  `-Dinternal-communication.shared-secret` aleatorio. Es endurecimiento razonable aunque el ataque concreto no se confirme.
- **Estado:** no se corrige por decisión del propietario (las rutas de Trino «son públicas, no es problema»). La ruta comodín de Caddy
  sigue reenviando todo a Trino y no hay `internal-communication.shared-secret`; solo cambió la ruta del proxy SQL (también
  `/v1/statement/`, ver las bajas de V).

<a id="s3"></a>**S3 · Media-alta · probable** — `rules.json` no tiene reglas de propiedades de sesión, y sin ellas Trino permite
fijar cualquiera. Con `X-Trino-Session: query_max_run_time=24h,resource_overcommit=true` (o `SET SESSION`) un usuario se
salta el límite de 10 minutos y puede sobrecomprometer memoria; el proxy deja pasar esa cabecera.
- *Escenario:* cuatro consultas así ocupan los 4 huecos indefinidamente; una sobrecomprometida puede llevar el heap de 768 MB
  a OOM, `ExitOnOutOfMemoryError` mata Trino, `launch.py` para el contenedor y se pierden los pacientes añadidos. README,
  `/context`, CONECTAR y SKILL presentan 384 MB / 10 min como límites firmes.
- *Arreglo:* `"system_session_properties": [{"allow": false}]` y `"catalog_session_properties": [{"allow": false}]` (o una lista
  blanca).
- **Estado:** corregido, no verificado contra Trino — `rules.json` deniega todas las propiedades de sesión de sistema y de catálogo
  (sin lista blanca) y el proxy quita `query_max_run_time`/`query_max_execution_time` de `X-Trino-Session`, que JDBC envía por su
  cuenta con `setQueryTimeout()`, para que esos clientes sigan funcionando con el límite del servidor
  (`test_rules_deny_session_properties_and_system_runtime`, `test_client_time_limits_are_dropped_from_the_session_header`;
  `trino_check` lo comprueba en la CI de imagen).

**S4 · Media · probable** — Las consultas de todos los usuarios con el nombre por defecto son visibles. Trino deja ver y matar
las consultas propias, y «propias» significa «con el mismo `X-Trino-User`»; el cliente ([tools/fakenex_query.py:176](../tools/fakenex_query.py)), el
Jupyter y la documentación usan todos `alumno`. `GET /v1/query` con ese usuario lista el SQL y la IP de los demás, y
`DELETE /v1/query/{id}` las mata. *Arreglo:* bloquear `/v1/query*` en Caddy, denegar `system.runtime` y usar un usuario por
defecto aleatorio.
- **Estado:** parcial, no verificado contra Trino — el cliente usa por defecto `alumno-` + 8 hex aleatorios en cada ejecución, el
  Jupyter uno aleatorio por arranque del contenedor, la documentación propone `alumno-tunombre`, y `rules.json` (sección `tables`)
  deniega `system.runtime`. `/v1/query*` sigue abierto en Caddy (decisión de S2), así que quien use a propósito el mismo nombre que
  otro sigue viendo y cancelando sus consultas (`UserTests`, `test_default_user_is_private_to_the_kernel`,
  `test_jupyter_kernels_get_a_private_user_name`, `test_rules_deny_session_properties_and_system_runtime`).

**S5 · Media-baja · probable** — El usuario interno de las sondas es fijo y adivinable (`fakenex-internal`,
[runtime/cohort.py:141](../runtime/cohort.py)): con esa cabecera se ven en `system.runtime.queries` las sondas, que incluyen el FROM/WHERE de
consultas de otros usuarios. *Arreglo:* nombre aleatorio por proceso.
- **Estado:** corregido — `cohort.INTERNAL_USER` = `fakenex-internal-` + 24 hex aleatorios por proceso
  (`test_s5_the_internal_user_is_random`).

**S6 · Media-baja · probable** — El crecimiento no tiene tope: cada filtro inventado distinto (`code = 'ZZZ<aleatorio>'`) añade
10 pacientes y unos 30 ficheros Parquet ([runtime/launch.py:260](../runtime/launch.py)). Un script puede llenar el disco y ralentizar el listado de
ficheros de cada consulta. *Arreglo:* límite de crecimientos por hora o total.
- **Estado:** corregido — `grow.check_quota`: como mucho `MAX_GROWTHS_PER_HOUR` = 30 lotes en la última hora y `MAX_GROWTHS_TOTAL` =
  500 en total, contados en disco (sobreviven a un reinicio); al superarlos, `GrowLimit`, nada escrito y la cabecera
  `X-FakeNex-Notice` con el motivo (`test_s6_growth_is_capped_per_hour_and_in_total`).

**S7 · Baja · leído** — [.dockerignore:2-3](../.dockerignore): `.env` y `.env.*` solo se excluyen en la raíz (a diferencia de `.gitignore`); un
`.env` anidado entraría en el contexto de build. Hoy no pasa porque cada `COPY` nombra rutas explícitas. *Arreglo:* `**/.env`.
- **Estado:** corregido — `.dockerignore` añade `**/.env` y `**/.env.*` (y pierde el BOM de la primera línea)
  (`test_dockerignore_excludes_nested_env_files`).

**S8 · Baja · leído** — `docker-compose.yml` publica `8080:8080` en todas las interfaces ([docker-compose.yml:13](../docker-compose.yml)): con
Jupyter activo en local, es accesible desde la red local. *Arreglo:* `127.0.0.1:8080:8080`.
- **Estado:** corregido — `127.0.0.1:8080:8080`, con un comentario para compartirlo en la red a propósito
  (`test_compose_publishes_on_loopback_only`).

## Privacidad del pipeline de texto

<a id="p1"></a>**P1 · Alta · reproducido** — El nombre real del centro va en todos los prompts. Las «abreviaturas» del perfil de
estilo son cualquier palabra de 2–6 mayúsculas presente en ≥ 5 semillas, sin lista blanca ni filtro de PII
([datanex_fake/text/style.py:47](../datanex_fake/text/style.py), [datanex_fake/text/style.py:118](../datanex_fake/text/style.py) → [datanex_fake/text/prompts.py:110-111](../datanex_fake/text/prompts.py)). El
manifiesto versionado lista `CLÍNIC`, `PAGE`, `BREAK`, `DE`, `ALTA`, `CURSO`..., y los **7.910 registros** de
`data/text/reports_audit.jsonl` muestran que «CLÍNIC» se envió a DeepSeek en cada prompt. Con semillas de prueba que llevan un
apellido en mayúsculas en 6 documentos, `GARCÍA` y `PÉREZ` también se publican y `audit_prompt` no lo detecta.
- *Arreglo:* lista blanca curada de abreviaturas clínicas en lugar de un umbral sobre palabras crudas.
- **Estado:** corregido salvo «CLÍNIC», que se mantiene por decisión del propietario — lista blanca curada `style.CLINICAL_ABBR`
  (169 abreviaturas clínicas; incluye CLÍNIC y deja fuera a propósito ANA, EVA, MIR, BAS, MAS, ARA y SALA): una abreviatura se
  publica solo si está en la lista **y** en ≥ 5 semillas, y `audit_prompt` bloquea cualquier otra
  (`prompt:abbreviation_not_allowlisted`). Con semillas sintéticas la lista publicada pasó de `ALTA, BREAK, CLÍNIC, CURSO, DE,
  GARCÍA, HTA, PAGE, PÉREZ` a `CLÍNIC, HTA` (`test_p1_upper_case_surnames_and_artefacts_are_not_abbreviations`,
  `test_p1_surnames_never_reach_the_prompt`, `test_p1_prompt_audit_blocks_a_non_allowlisted_abbreviation`). Los 7.910 prompts
  versionados se bloquearían ahora (su línea de estilo lista ALTA, BREAK, CURSO, DE y PAGE): el texto debe regenerarse.

<a id="p2"></a>**P2 · Alta · reproducido** — La auditoría no detecta el centro ni los títulos en mayúsculas: los patrones
`real_centre` y `person_title` distinguen mayúsculas ([datanex_fake/text/audit.py:54](../datanex_fake/text/audit.py), [datanex_fake/text/audit.py:61](../datanex_fake/text/audit.py)),
así que «CLÍNIC», «HOSPITAL CLÍNIC», «clínic» o «DR. GARCIA» pasan las dos auditorías. **4 informes versionados** contienen el
nombre del centro (ids 4174869627, 5047319355, 2921322437, 6518805366; p. ej. «ingreso a cargo de CLÍNIC»).
- *Arreglo:* compilar con `re.I` (manteniendo `\b`, que sigue excluyendo «clínica») y regenerar o retirar esos informes.
- **Estado:** corregido salvo el nombre del centro, por decisión del propietario — `person_title` detecta los títulos en mayúsculas y
  minúsculas («DR. GARCIA», «DRA. PÉREZ», «dr. García», «Dr.García») sin falsos positivos nuevos («DRENAJE», «SRA renal»);
  `real_centre` no cambió (sigue distinguiendo mayúsculas: «CLÍNIC» y «HOSPITAL CLÍNIC» pasan a propósito) y los 4 informes con
  «CLÍNIC» se quedan. Ninguno de los 7.910 informes versionados contiene un título (`test_p2_titles_in_capitals_are_caught`,
  `test_p2_no_new_false_positives`, `test_p2_upper_case_centre_passes_on_purpose`).

**P3 · Baja · leído** — [datanex_fake/text/style.py:103-104](../datanex_fake/text/style.py): p10 y p50 son valores de un único documento (con exactamente 5
semillas, p10 es el recuento exacto de palabras del más corto), y el manifiesto publica encabezados, abreviaturas y hashes de
64 bits de las semillas.
- **Estado:** corregido — p10 y p50 son medias de k documentos redondeadas a 10 palabras; p90 y los encabezados ya no se calculan;
  un único `seed_set_id` sustituye a los hashes por documento (`test_p3_lengths_are_aggregates_of_k_documents`,
  `test_p3_manifest_has_no_per_document_hashes_nor_headings`).

**P4 · Baja · leído** — El README dice que de los rechazados solo se guarda «hash y motivo», pero el código de fallo
`number_not_in_facts:180 mg` cita texto del informe rechazado.
- **Estado:** corregido — el código es `number_not_in_facts:<n>`, sin valores; ningún otro código cita el informe y los registros de
  error guardan solo la clase de la excepción (`test_p4_failure_codes_do_not_quote_report_text`).

## Crecimiento de la base (`runtime/`)

### Negaciones y análisis de SQL (`predicates.py`)

<a id="c1"></a>**C1 · Alta · reproducido** — `NOT (EXISTS ...)` con paréntesis pierde la negación
([runtime/predicates.py:696-715](../runtime/predicates.py)): sqlglot construye `Not(Paren(Exists))` y el código solo mira si el padre es `Not`. Lo
prohibido pasa a ser **obligatorio**: `... AND NOT (EXISTS (SELECT 1 FROM exitus x WHERE ... x.exitus_date >= DATE '2025-01-01'))`
genera pacientes fallecidos en 2025. Lo mismo con `NOT (x IN (SELECT ...))`. *Arreglo:* saltar los `Paren` entre `Exists`/`In`
y `Not`.
- **Estado:** corregido — se cuentan los `NOT` a través de cualquier número de paréntesis: un número impar niega (`NOT NOT EXISTS` es
  positivo) (`test_c1_parenthesised_not_exists_and_not_in_stay_negated`, `test_c1_double_negation_is_positive`).

<a id="c2"></a>**C2 · Alta · reproducido** — Cualquier ámbito anidado dentro de una negación se extrae como positivo
([runtime/predicates.py:696-715](../runtime/predicates.py), [runtime/predicates.py:754-784](../runtime/predicates.py)): `NOT IN (SELECT ... FROM una_cte)`, antiunión sobre una
CTE o tabla derivada, `NOT EXISTS` sobre una subconsulta en `FROM`, `NOT IN (... UNION ...)`, un `IN` dentro de un `NOT EXISTS`,
la rama derecha de un `EXCEPT`. El README solo documenta el caso de la CTE, pero el documento de contexto recomienda «una CTE
por etapa», así que es el estilo habitual. Los pacientes generados quedan luego **excluidos por la propia consulta**.
*Arreglo:* propagar la negación por la cadena de ámbitos (incluidas las CTE que usa) o no generar cuando una subconsulta negada
tiene fuentes que no son tablas.
- **Estado:** corregido — recorrido por ámbitos (`_Walker`): la negación se propaga a sus CTE (leídas por referencia), tablas
  derivadas, subconsultas `IN`/`EXISTS` anidadas y `LATERAL`; un `UNION` dentro de una negación la divide; la rama derecha de un
  `EXCEPT` es un grupo prohibido; lo que no se puede expresar se descarta y deja el grupo como parcial
  (`test_c2_not_in_over_a_cte_is_negated` y otros siete `test_c2_*` en `tests/test_predicates.py`).

<a id="c3"></a>**C3 · Alta · reproducido** — Los ids de los grupos negados salen de `id()` de nodos de sqlglot
([runtime/predicates.py:165-173](../runtime/predicates.py), [runtime/predicates.py:714](../runtime/predicates.py), [runtime/predicates.py:771](../runtime/predicates.py)), distintos en cada parseo. La
forma canónica, la semilla y la memoria de intentos fallidos de `cohort` ([runtime/cohort.py:360-369](../runtime/cohort.py)) cambian en cada
petición: una consulta con negación que no llega a 10 pacientes **añade 10 pacientes más en cada ejecución**, sin fin.
Contradice SKILL.md («los mismos filtros generan siempre el mismo tipo de pacientes»). *Arreglo:* numerar los grupos por orden
de recorrido.
- **Estado:** corregido — ids de grupo (`n1`, `a2`, `x3`, `n1.0`...) y alias (`""`, `#1`...) numerados por orden de recorrido: forma
  canónica, semilla y `_unsatisfied` son estables, y una consulta negada que no llega a 10 crece una sola vez por proceso
  (`test_c3_group_ids_and_keys_are_stable_across_parses`, `test_negated_filters_that_never_reach_the_threshold_grow_once`).

**C6 · Media · reproducido** — El patrón de caso incidente (`d.code LIKE 'I21%' AND NOT EXISTS (... d2.code LIKE 'I21%' AND
d2.diag_date < d.diag_date)`) se rechaza como contradicción «tiene y no tiene» ([runtime/predicates.py:950-957](../runtime/predicates.py)): la
correlación `d2.diag_date < d.diag_date` se descarta y el grupo prohibido queda igual que el filtro positivo. Cuando las claves
difieren (`d.code = 'I21.9'` frente a `NOT LIKE 'I21%'`), `grow.enforce` borra la fila forzada y el paciente generado deja de
cumplir la consulta. *Arreglo:* marcar como «parciales» los grupos que perdieron condiciones y no aplicarles ni la
comprobación de contradicción ni el borrado sobre filas que exigen los filtros positivos.
- **Estado:** corregido — nuevo campo `Pred.partial` en los grupos que perdieron condiciones o abarcan varias tablas: no pasan por la
  comprobación de contradicción y `grow.enforce` nunca borra por ellos una fila que exigen los filtros positivos (un grupo
  completo que coincide con una fila exigida descarta al paciente en lugar de borrarla); además los `OR` dentro de una negación se
  distribuyen con las condiciones comunes (`test_c6_incident_case_is_partial_and_not_a_contradiction`,
  `test_c6_or_inside_a_negated_scope_keeps_the_common_conditions`, `test_c6_a_partial_group_never_removes_the_row_the_query_needs`,
  `test_c6_a_partial_group_on_episodes_keeps_the_required_episode` y otros cinco).

**C7 · Media · reproducido** — `op "any"` en todas las tablas sin filtro de un ámbito negado ([runtime/predicates.py:819-829](../runtime/predicates.py)):
`NOT EXISTS (SELECT 1 FROM diagnostics d2 JOIN episodes e2 ON ... WHERE d2.code LIKE 'I21%' ...)` prohíbe tener episodios, así
que no se puede generar ningún paciente. Con dos antiuniones en el mismo ámbito, cada grupo recibe además «any» sobre la otra
tabla ([runtime/predicates.py:826](../runtime/predicates.py)): en una prueba se borró una fila de laboratorio exigida. *Arreglo:* «any» solo para la
tabla de la que sale la clave de paciente, y `anti[name] == neg`.
- **Estado:** corregido — «any» solo cuando el grupo no tiene ningún filtro, sobre la instancia que lleva la clave de paciente; cada
  antiunión es su propio grupo (`test_c7_any_only_for_the_table_that_carries_the_patient_key`,
  `test_c7_two_anti_joins_do_not_share_their_any`).

**C8 · Media · reproducido** — Modelo de instancias ([runtime/predicates.py:577](../runtime/predicates.py)): las tablas de una fila por paciente se
convierten en varias instancias (`p.sex = 2 AND p.patient_ref IN (SELECT ... FROM demographics WHERE birth_date < ...)` escribe
**dos filas de `demographics`** para el mismo paciente; `sex = 1 INTERSECT sex = 2` fabrica un paciente que cumple ambas), y el
alias es el calificador tal como se escribe (`d.code` y `diag_date` sin calificar son dos instancias distintas). *Arreglo:* un
alias compartido para tablas por paciente y usar la fuente resuelta como alias.
- **Estado:** corregido — `demographics` y `exitus` (`PER_PATIENT`) son una sola instancia, el alias es la fuente resuelta y las
  ramas de `UNION` son alternativas; `sex = 1 INTERSECT sex = 2` es ahora `Implausible` (`test_c8_patient_level_tables_are_one_instance`,
  `test_c8_union_branches_are_alternatives`, `test_c8_alias_is_the_resolved_source`).

**C9 · Media · reproducido** — Rechazos indebidos por plausibilidad ([runtime/predicates.py:1055-1063](../runtime/predicates.py)): exceso de base < −5, PVC
< 0 (cualquier resultado negativo se rechaza), y patrones amplios que toman los límites de otro parámetro (`'%lactato%' > 300`
también es LDH en U/L; `'%potasio%' > 30` incluye potasio en orina; `'Creatinina%' > 1000` incluye la CK). Al revés, 11 de las 27
descripciones del almacén nunca casan con los límites (`pH arterial > 9` se acepta). *Arreglo:* regla de signo solo para
parámetros no negativos conocidos y límites solo por código o descripción exactos.
- **Estado:** corregido — los límites solo se aplican cuando un `=`/`IN` nombra el parámetro por código o por la descripción exacta
  del almacén (un patrón no se comprueba; exceso de base y PVC no tienen límites), y la regla de signo solo cuando no se nombra
  ninguno (`test_c9_parameters_that_can_be_negative_or_broad_patterns_are_not_rejected`, `test_c9_exact_warehouse_descriptions_are_checked`,
  `test_c9_limit_descriptions_are_the_warehouse_spelling`).

**C10 · Media · reproducido** — Unidades de `date_diff` no validadas ([runtime/predicates.py:551](../runtime/predicates.py),
[runtime/predicates.py:874](../runtime/predicates.py)): `date_diff('second', ...) > 7200` se rechaza (las unidades desconocidas cuentan como días) y
`> 600` se acepta pero `grow.span_ok` lanza `KeyError: 'second'` (también `millisecond`, `quarter`).
- **Estado:** corregido — solo las unidades de `SPAN_UNITS` (= `grow.UNIT_SECONDS`: minute, hour, day, week, month, year) dan una
  duración; las demás se ignoran (`test_c10_only_units_that_grow_converts_become_spans`).

**C11 · Media-baja · reproducido** — Las condiciones `ON` de un `LEFT/RIGHT JOIN` normal se leen como `WHERE`, incluidas las del
lado preservado ([runtime/predicates.py:781-784](../runtime/predicates.py)): `LEFT JOIN exitus x ON ... AND e.episode_type_ref = 'HOSP'` exige HOSP; en
una antiunión esa constante acaba en el grupo prohibido y se descartan los pacientes HOSP.
- **Estado:** corregido — el `ON` de un join externo normal no se lee; un `WHERE` que rechaza nulos sobre el lado externo lo convierte
  en interno; en una antiunión, las condiciones del lado preservado se descartan (grupo parcial)
  (`test_c11_on_of_an_ordinary_outer_join_is_not_a_filter`, `test_c11_where_on_the_outer_side_makes_the_join_inner`,
  `test_c11_anti_join_drops_conditions_on_the_preserved_side`).

**C12 · Media-baja · reproducido** — `IS NULL` sobre columnas de una tabla unida por fuera: `(x.exitus_date IS NULL OR
x.exitus_date > ...)` genera una fila de `exitus` **con fecha NULL** para un paciente vivo; `l.episode_ref IS NOT NULL` hace que
cohort no genere («filtro por id»).
- **Estado:** corregido — `IS NULL` sobre una fuente externa significa «no hay fila» y no da filtro; `IS NOT NULL` sobre
  `patient_ref`/`episode_ref` de una fuente unida tampoco (`test_c12_is_null_on_an_outer_joined_column_is_not_a_row_with_null`,
  `test_c12_is_not_null_on_an_id_column_is_not_an_id_filter`).

**C13 · Media-baja · reproducido** — Las subconsultas de la lista `SELECT` entran en la cohorte ([runtime/predicates.py:754](../runtime/predicates.py)):
una columna `CASE WHEN EXISTS (... code LIKE 'O%')` en una consulta de hombres provoca `IMPLAUSIBLE: embarazo / parto en
hombres`.
- **Estado:** corregido — solo se leen las subconsultas que son conjunciones de un `WHERE`/`ON` interno (o de una rama de `OR`); las
  de la lista `SELECT`, de un `CASE` o de una comparación, nunca (`test_c13_select_list_subqueries_do_not_shape_the_cohort`).

**C14 · Baja-media · reproducido** — `NOT IN` sobre una clave que no es de paciente (`d.code NOT IN (SELECT code FROM
diagnostics WHERE class = 'S')`) prohíbe las filas S del propio paciente, que no es lo que pide la consulta.
- **Estado:** corregido — `[NOT] IN (subconsulta)` solo se lee con una columna de `PATIENT_KEYS` a la izquierda y `EXISTS` solo con una
  correlación por esas claves (`test_c14_not_in_on_a_column_that_is_not_a_patient_key_is_ignored`).

**C15 · Baja-media · reproducido** — El rango de años 1880–2100 se aplica a cualquier operador ([runtime/predicates.py:885-887](../runtime/predicates.py)):
`end_date < TIMESTAMP '9999-12-31'` o `BETWEEN '2018-01-01' AND '2200-12-31'` (el contexto dice que hay fechas hasta 2201) se
rechazan aunque se cumplen trivialmente.
- **Estado:** corregido — `YEAR_RANGE` se aplica por sentido: una cota que toda fecha real cumple se ignora y una que ninguna cumple
  es `Implausible` (`test_c15_trivially_true_far_bounds_are_dropped_not_rejected`).

**Bajas (predicates.py):**
- Edades ([runtime/predicates.py:505-529](../runtime/predicates.py), [runtime/predicates.py:894-912](../runtime/predicates.py)): `year(current_date) - year(birth) < 18` da un
  límite desplazado; la edad en un evento fijado en 2010 se calcula desde hoy; `age = 120` se rechaza y `age < 0` se acepta
  (medianoche frente a «ahora»).
  **Estado:** corregido — aritmética de calendario exacta para cada forma; la edad en un evento usa las cotas que el mismo ámbito
  pone a la columna del evento; `age = 120` se acepta y `age < 0` se rechaza (`test_ages_from_calendar_year_differences_are_exact`,
  `test_age_at_a_pinned_event_uses_the_event_dates`, `test_age_window_edges`).
- `DX_RULES` limita el capítulo P a menores de 1 año ([runtime/predicates.py:1093](../runtime/predicates.py)), pero CIE-10-ES permite códigos P de por
  vida; los ejemplos de regex salen de 8 extracciones aleatorias y se pierden alternativas raras ([runtime/predicates.py:1115-1117](../runtime/predicates.py));
  `pathology_diagnostic.diag_code` no se comprueba.
  **Estado:** corregido — sin regla de edad para el capítulo P (Z38 sigue en 0–1 año); los ejemplos de regex enumeran todas las
  alternativas (como mucho 64); `pathology_diagnostic.diag_code` se comprueba (`test_dx_rules`).
- Contradicciones no detectadas ([runtime/predicates.py:918-948](../runtime/predicates.py)): `isnull` con `gt`, `LIKE 'I21%'` con `NOT LIKE 'I2%'`,
  duraciones `>= 7` y `< 3`, argumentos de `date_diff` invertidos.
  **Estado:** corregido — se detectan esas cuatro y además `> current_timestamp` y las fechas futuras de columnas `date` a
  precisión de día (`test_contradictions_that_were_not_detected`).
- Una rama imposible de un `OR` más otra posible pero no extraíble lanza «todas las alternativas imposibles»
  ([runtime/predicates.py:845-848](../runtime/predicates.py)).
  **Estado:** corregido — solo es `Implausible` si todas las ramas son imposibles; si las posibles no tienen nada extraíble, el `OR`
  se omite (`test_impossible_branch_and_unextractable_branch_is_not_implausible`).
- `> 1e400` da `OverflowError` y 1.200 `OR` encadenados `RecursionError` (los recoge el *catch-all* de cohort).
  **Estado:** corregido — literales infinitos tratados explícitamente; las cadenas `AND`/`OR` se recorren de forma iterativa
  (`test_infinite_literals_and_long_chains`).
- `upper(code) LIKE 'i21%'` se considera satisfacible; `substr(code, 1, 3) = 'I_%'` pasa a `LIKE 'I_%%'` (comodines literales).
  **Estado:** corregido — un literal que `lower()`/`upper()` no puede producir es `Implausible` (o se ignora en `<>`/`NOT LIKE`); un
  literal de `substr` con `%` o `_` pasa a una regex escapada (`test_case_functions_with_impossible_literals`,
  `test_substr_literals_with_wildcards_and_case`).

### Generación y escritura (`grow.py`, `cohort.py`)

<a id="c4"></a>**C4 · Alta · reproducido** — Los filtros de edad dan historias anteriores al nacimiento: `anchor` ignora
`birth_date` ([runtime/grow.py:503-533](../runtime/grow.py), [runtime/grow.py:552-569](../runtime/grow.py)). Con «edad < N», t0 sale del rango 2018–2025 y el
paciente nace cerca de hoy. En la prueba: nacido el 10-08-2026, episodio en 2023, 281 filas de laboratorio y 316 de constantes
antes de nacer. *Arreglo:* acotar t0 a nacimiento + unos días o anclar en la fecha de nacimiento.
- **Estado:** corregido — `Grower.birth_date` resuelve el nacimiento una vez; `anchor` pone t0 al menos `BIRTH_MARGIN` (7 días)
  después; solo se ofrecen los módulos cuya franja de edad contiene la del paciente; `incoherent` descarta a quien tenga actividad
  antes de nacer (`test_c4_age_filters_never_give_a_record_before_birth`).

<a id="c5"></a>**C5 · Alta · reproducido** — El presupuesto de 150 s no detiene un crecimiento: solo se comprueba dentro de
`TrinoClient.query` ([runtime/cohort.py:144-180](../runtime/cohort.py), [runtime/cohort.py:352-366](../runtime/cohort.py)); la simulación y `write()`
([runtime/grow.py:889-918](../runtime/grow.py)) no se interrumpen. Un crecimiento que se pasa del plazo **escribe igualmente** sus ficheros, la
sonda final lanza «time budget exceeded» y `augment` devuelve nota `"error"`: los pacientes quedan en la base sin cabecera
`X-FakeNex-Generated-Cases`, sin entrada en `_unsatisfied` y sin log. Contradice «deja la base como estaba». Prueba: presupuesto
de 4 s, 9,8 s de ejecución, 22 `grow_0000.parquet` escritos. *Arreglo:* pasar el plazo a `Grower.build`, comprobarlo por
paciente y antes de escribir; si `write` termina, informar de éxito.
- **Estado:** corregido — `grow(..., deadline=)` comprueba el plazo antes de cada paciente, de cada módulo y justo antes de escribir
  (`GrowTimeout`, nada escrito); un lote escrito siempre se informa como generado: la sonda final usa su propio cliente con 30 s y
  su fallo solo afecta a `_unsatisfied` (`test_c5_a_spent_deadline_stops_the_build_and_writes_nothing`,
  `test_c5_augmenter_timeout_leaves_the_warehouse_as_it_was`, `test_c5_written_batch_is_reported_even_if_the_final_probe_fails`).

**C16 · Media-alta · reproducido** — Colisión de `care_level_ref` entre lotes: el desplazamiento `100M × (lote % 20 + 1)` se repite
cada 20 lotes ([runtime/grow.py:469-482](../runtime/grow.py), [runtime/grow.py:873-886](../runtime/grow.py)) y `cl_counter` sale de `Random(42)` antes de sustituir
`sim.r`, así que todos los lotes empiezan en el mismo valor. Los lotes 0 y 20 comparten 6 claves: movimientos y laboratorio se
unen al nivel equivocado. *Arreglo:* desplazamiento que no cicle (p. ej. 100M + lote × 1M) o resembrar el contador por lote.
- **Estado:** corregido — cada lote tiene bloques disjuntos: claves enteras `KEY_BASE` (10⁸) + lote × 10⁶ + rango (un mapa común a
  todas las tablas), ids `ID_BASE` + lote × 10⁶ e ids de informe 10¹⁰ + lote × 10⁶; `next_batch` = mayor lote + 1
  (`test_c16_batches_0_and_20_share_no_surrogate_key`).

**C17 · Media · reproducido** — Los rangos sobre columnas de texto rompen la consulta de semillas ([runtime/grow.py:172-196](../runtime/grow.py),
[runtime/grow.py:438-454](../runtime/grow.py)): `ge/gt/le/lt` insertan el valor sin comillas (`code >= 'I20' AND code < 'I26'` → `"code" >= Z90`) y un
`IN` con fechas se escribe como `str(datetime)`. El crecimiento aborta; además el literal del usuario va sin escapar a una
consulta interna cuyas filas se copian a la base. *Arreglo:* `q()` para todos los operadores y `timestamp '...'` para fechas.
- **Estado:** corregido — `pred_sql` pone entre comillas y escapa todos los literales (`_lit`), los valores temporales no se usan en
  la consulta de semillas y `nin` pasa a `NOT IN`; un valor que no se puede resolver ya no aborta el crecimiento
  (`test_c17_pred_sql_quotes_every_literal`, `test_c17_a_text_range_does_not_abort_the_growth`).

**C18 · Media · reproducido** — Un exitus forzado se fecha en las primeras horas de la estancia mientras el paciente sigue vivo
en el simulador ([runtime/grow.py:661-733](../runtime/grow.py)): 225 filas de laboratorio, 225 administraciones y 481 de constantes **después de la
muerte**.
- **Estado:** corregido — `death_time` fija la muerte antes de simular, así que el simulador termina la estancia en ella (exitus
  hospitalario); `incoherent` descarta actividad posterior al día de la muerte (`test_c18_a_forced_death_comes_after_every_activity`).

**C19 · Media · reproducido** — Las negaciones borran filas solo de su tabla ([runtime/grow.py:796-815](../runtime/grow.py)): quedan referencias
colgantes (63 administraciones sin prescripción en «neumonía sin antibiótico», 11 movimientos sin nivel en «sin UCI», un
`adm_disch` «Exitus» sin fila en `exitus`). *Arreglo:* borrado en cascada (prescripciones → administraciones/perfusiones,
niveles → movimientos, cirugía → equipo/tiempos) o descartar al paciente.
- **Estado:** corregido — borrado en cascada (`CASCADE`: también micro → antibiogramas y muestra → diagnóstico de anatomía patológica,
  y `care_level_ref`/`antibiogram_ref` a NULL en el resto); `exitus` nunca se borra y se saltan los intentos cuyos episodios,
  `demographics` o `exitus` romperían una negación (`blocked`) (`test_c19_a_removed_prescription_takes_its_administrations`,
  `test_c19_a_removed_care_level_takes_its_movements`, `test_c19_alive_patients_have_no_exitus_discharge`).

**C20 · Media · reproducido** — La copia de filas reales arrastra `class`/`poa`/`diag_ref` y `PATCH_ROWS = 3` parchea también el
diagnóstico P ([runtime/grow.py:698-712](../runtime/grow.py)): episodios HOSP con diagnósticos de clase `A`, 10 de 10 episodios HOSP **pierden su
diagnóstico principal** y 3 códigos forzados idénticos por episodio. *Arreglo:* excluir `class`/`poa` de la copia y no parchear
nunca la fila P.
- **Estado:** corregido — no se copian las columnas de contexto (`CONTEXT_COLUMNS`: class, poa, catalog, diag_ref; `diag_ref` se
  recalcula); la fila P solo se recodifica si el filtro de clase acepta 'P'; solo las tablas de serie (`SERIES`) reciben
  `PATCH_ROWS` = 3 filas, las demás una (`test_c20_seed_rows_do_not_bring_their_coding_and_the_principal_diagnosis_stays`,
  `test_c20_a_secondary_class_filter_never_recodes_the_principal_diagnosis`).

**C21 · Media · reproducido** — Filas en blanco incoherentes ([runtime/grow.py:605-620](../runtime/grow.py)): inicio y fin se sortean por separado
(`end < start` en 11 cirugías y 10 niveles), las claves quedan NULL (24 `care_levels` con `care_level_ref` NULL), y forzar
`episode_type_ref` sobre el episodio principal lo convierte en `AM` con niveles WARD (29 niveles y 5 movimientos en un AM).
- **Estado:** corregido — las filas en blanco tienen fechas dentro de la estancia, fin posterior al inicio (`PAIRS`) y claves propias
  del simulador; los intentos con el tipo de episodio pedido puntúan antes, e `incoherent` descarta niveles en tipos de episodio
  sin ellos y hospitalizaciones sin exactamente un P («AM con UCI» ya no genera nada y se recuerda)
  (`test_c21_blank_rows_have_ordered_dates_and_own_keys`, `test_c21_an_episode_type_without_care_levels_never_gets_them`).

**C22 · Media · reproducido** — `date(cr.creation_date) = date 'X'` (`creation_date` es `varchar`) hace que `solve` devuelva un
`datetime`: `ArrowTypeError` al escribir, se pierde el crecimiento y quedan 19 ficheros `.tmp_grow` ([runtime/grow.py:776-792](../runtime/grow.py)).
- **Estado:** corregido — `predicates.candidates` devuelve valores del tipo de la columna (una fecha en un `varchar` sale como
  'YYYY-MM-DD'), `grow.reports` convierte al tipo y un fallo al escribir no deja ficheros
  (`test_c22_varchar_date_column_gets_a_formatted_string`).

**C23 · Media · reproducido** — `substr(CAST(ts AS varchar), 1, 7) = '2024-05'`, un ejemplo de SKILL.md, se convierte en un `LIKE`
sobre un timestamp: `anchor` lanza `NotConst` y el crecimiento aborta ([runtime/grow.py:503-533](../runtime/grow.py)).
- **Estado:** corregido — un prefijo con forma de fecha sobre un timestamp convertido a texto (`substr(...) = '2024-05'`, `LIKE
  '2024-05%'`) es un rango [inicio, fin) (`test_c23_substring_of_a_timestamp_cast_is_a_range`).

**C24 · Media · reproducido** — El proxy pierde cabeceras repetidas ([runtime/sqlshim.py:230](../runtime/sqlshim.py)): copia las de la petición a un
`dict`, que se queda con el último valor. JDBC envía una línea por cada `X-Trino-Session` / `X-Trino-Prepared-Statement`, así que
**se pierden propiedades de sesión y sentencias preparadas**. *Arreglo:* reenviar `self.headers.items()` como lista.
- **Estado:** corregido — el proxy reenvía las cabeceras línea a línea y en su orden original (`putheader`), las repetidas incluidas
  (`test_repeated_request_headers_are_all_forwarded`).

**C25 · Media-baja · reproducido** — Ficheros temporales y lotes a medias: `Path.glob("*.parquet")` también encuentra
`.tmp_grow_*` y, como «.» ordena primero, `read_schema(files[0])` lee el oculto ([runtime/grow.py:907-910](../runtime/grow.py)); uno truncado por un
`kill` hace fallar todos los crecimientos siguientes. Los renombrados son secuenciales y empiezan por `demographics`
([runtime/grow.py:916-918](../runtime/grow.py)): una consulta concurrente puede ver medio lote y un fallo a mitad deja un lote parcial permanente.
*Arreglo:* ignorar nombres con «.» o «_», limpiar temporales al arrancar y renombrar `demographics` el último.
- **Estado:** corregido — `parquet_files` ignora los nombres que empiezan por «.» o «_»; `cleanup` borra temporales y lotes sin
  `demographics` al crear el `Augmenter` y al empezar cada crecimiento; `write` renombra `demographics` el último y, ante
  cualquier error, borra todo el lote. Una consulta simultánea a los renombrados aún puede ver parte del lote un instante (no hay
  renombrado atómico de varios ficheros) (`test_c25_hidden_leftovers_and_incomplete_batches_are_ignored_and_cleaned`,
  `test_c25_the_augmenter_cleans_the_warehouse_at_start`, `test_c25_a_failure_while_renaming_leaves_nothing_and_demographics_comes_last`).

**C26 · Baja-media · reproducido** — La sonda toma `patient_ref` de la primera tabla ([runtime/cohort.py:199-261](../runtime/cohort.py)): con
`d RIGHT JOIN episodes e` cuenta el lado que puede ser NULL (infracuenta y genera sin necesidad); en `INTERSECT`/`UNION` de
`episode_ref` interseca pacientes (sobrecuenta).
- **Estado:** corregido — la sonda toma el paciente de una fuente que ningún join externo extiende con NULL, y en `INTERSECT`/`UNION`
  cada rama conserva las columnas del usuario además de su paciente (`test_c26_the_patient_comes_from_the_preserved_side_of_an_outer_join`,
  `test_c26_intersect_keeps_the_selected_columns`).

**C27 · Baja-media · leído** — `TimeoutError` de socket se trata como «initializing» y se reenvía el `POST` (hasta 40 veces); una
consulta abandonada al vencer el plazo no se cancela y ocupa uno de los 4 huecos; la espera del candado no tiene timeout y
consume el presupuesto ([runtime/cohort.py:144-180](../runtime/cohort.py)).
- **Estado:** corregido — solo se reintenta «initializing»; un timeout de socket es un error y cancela la consulta (`DELETE` de su
  `nextUri`); las esperas nunca superan el plazo; el candado se espera como mucho hasta que queden `MIN_GROW_SECONDS` = 45 s (nota
  «busy»). Un timeout en el primer `POST` no se puede cancelar (aún no hay id) (`test_c27_a_socket_timeout_is_not_retried_as_initializing`,
  `test_c27_an_abandoned_query_is_cancelled`, `test_c27_initializing_is_still_retried`, `test_c27_waiting_for_the_lock_is_bounded`).

**Bajas (runtime):**
- `<>`/`NOT IN` sobre una columna entera con fila en blanco: `solve` devuelve `"N/A"` → `ValueError` al escribir.
  **Estado:** corregido — los últimos recursos son del tipo de la columna (`test_not_equal_on_integer_columns_never_gives_text`).
- Fechas futuras: `health_issues.end_date` = alta + 20–60 días y `micro.res_date` pueden pasar de hoy (no se acotan).
  **Estado:** corregido — `cap_future` acota a «ahora»; un `end_date` futuro de `health_issues` pasa a NULL
  (`test_generated_rows_are_never_dated_after_now`).
- `GrowError` no se apunta en `_unsatisfied` ([runtime/cohort.py:365](../runtime/cohort.py)): la simulación completa se repite en cada ejecución.
  **Estado:** corregido — `_unsatisfied` guarda la forma canónica con el motivo (`test_grow_error_is_remembered`).
- SQL que empieza por un comentario o un paréntesis nunca se examina ([runtime/cohort.py:307](../runtime/cohort.py)).
  **Estado:** corregido — `is_query` salta espacios, comentarios y paréntesis (`test_a_leading_comment_or_parenthesis_is_examined`).
- Un filtro de texto a través de un alias de CTE no se detecta ([runtime/cohort.py:110](../runtime/cohort.py)).
  **Estado:** corregido — `has_text_filter` sigue los alias de forma transitiva, también las listas de columnas de CTE y tablas
  derivadas (`test_a_text_filter_through_a_cte_alias_is_detected`).
- `Pred.key()` no incluye el alias ([runtime/cohort.py:360](../runtime/cohort.py)): una autounión y su versión imposible comparten forma canónica.
  **Estado:** corregido — la clave incluye alias, grupo y `partial` (`test_key_tells_a_self_join_from_one_instance`,
  `test_key_does_not_depend_on_the_alias_spelling`).
- `AS "u"(sec)` se reescribe a `AS AS(sec, ...)` ([runtime/sqlshim.py:77](../runtime/sqlshim.py)); `UNNEST("cr"."sections")` y `u("sec")` no se
  reescriben; dos `UNNEST` de `sections` en un mismo `FROM` hacen ambiguos `section_id`/`section_text` ([runtime/sqlshim.py:120](../runtime/sqlshim.py)).
  **Estado:** corregido — nombres entre comillas aceptados y conservados, una palabra reservada nunca es alias, y solo el primer
  `UNNEST` de `sections` de un FROM expone los campos sueltos (los demás, solo el alias de fila); la parte de Trino de `ROW(e)` no
  está verificada (`test_quoted_relation_alias_is_kept`, `test_quoted_array_and_column_names_are_rewritten`,
  `test_keywords_are_never_taken_as_the_alias`, `test_two_unnests_in_one_from_expose_the_bare_fields_once`).
- Tras un 411/413 el cuerpo sin leer queda en la conexión *keep-alive*; un `Content-Length` negativo bloquea la lectura
  ([runtime/sqlshim.py:176-203](../runtime/sqlshim.py); Caddy lo valida antes).
  **Estado:** corregido — 411/413/400 cierran la conexión tras drenar el resto del cuerpo; `Content-Length` solo con dígitos ASCII y
  coherente si se repite; `chunked` estricto; un cuerpo mal formado da 400 en lugar de una traza
  (`test_rejected_bodies_close_the_connection`, `test_keep_alive_still_serves_several_requests`).
- `cr.type` inexistente genera informes de otros tipos; los informes se eligen con reemplazo; las negaciones sobre
  `clinical_reports_gestor` no se aplican ([runtime/grow.py:744-792](../runtime/grow.py)).
  **Estado:** corregido — si ningún informe tiene el tipo pedido el paciente se descarta; hasta cinco sin repetición; las copias que
  rompen una negación sobre el texto se saltan y `enforce` se aplica también al texto
  (`test_reports_respect_type_negations_and_are_not_repeated`).
- Los módulos de parto escriben también al recién nacido (20 pacientes escritos, 10 contados) sin comprobar las negaciones.
  **Estado:** corregido — solo se escriben las filas del paciente elegido, que es el contado; cuando los filtros piden un recién nacido,
  el paciente es el bebé (modo recién nacido, ver «Arreglos adicionales») (`test_every_written_patient_is_counted`, `NewbornTests`).
- A partir del lote 1.148, `ID_BASE + lote × 1M` supera el rango int32 de `patient_ref`.
  **Estado:** corregido — `MAX_BATCHES` = 1147 y `check_quota` rechaza más allá (`test_ids_and_keys_fit_in_int32_up_to_the_last_batch`).

## Generador tabular: modelo y coherencia clínica

**G1 · Media · reproducido** — `make_patient` cambia un sexo **dado** por 3 o −1 en el 1,2 % de los casos
([datanex_fake/sim.py:337-339](../datanex_fake/sim.py)). `grow.py` pasa `sex=2` en los partos, así que ~1 de cada 90 madres generadas tiene sexo 3/−1 con
diagnósticos O80/O82; y un filtro `sex = 1` puede producir un paciente que no lo cumple (20.000 llamadas con `sex=2`:
2: 19.773, 3: 115, −1: 112). *Arreglo:* aplicar el 1,2 % solo cuando `sex is None`.
- **Estado:** corregido — el sorteo del 1,2 % solo se hace cuando `sex is None`; un sexo dado se guarda tal cual
  (`test_g1_given_sex_is_never_replaced`, `test_g1_newborns_keep_their_given_sex`).

**G2 · Media · leído** — El refuerzo ×1,8 de insuficiencia cardiaca mira `{"HTN", "CAD"}`, pero `CHRONIC` sortea HF antes que CAD
([datanex_fake/sim.py:358](../datanex_fake/sim.py), [datanex_fake/catalogs.py:76-77](../datanex_fake/catalogs.py)): la cardiopatía isquémica nunca dispara el refuerzo.
*Arreglo:* evaluar las interacciones tras el bucle (cambia la salida con la misma semilla).
- **Estado:** corregido — dos pasadas: ERC e insuficiencia cardiaca (`sim.CHRONIC_BOOST`) se sortean después de las demás; el cociente
  P(IC | cardiopatía isquémica) / P(IC | sin ella) pasa de 0,91 a 1,83 (`test_g2_cad_boosts_heart_failure`).

**G3 · Media · reproducido** — Los bloques ambulatorios bloquean los eventos agudos: un bloque AM fija `p.busy` hasta su última
visita (hasta ~80 días) y `run()` descarta todo evento anterior ([datanex_fake/sim.py:630](../datanex_fake/sim.py), [datanex_fake/sim.py:761-762](../datanex_fake/sim.py)).
En 800 pacientes se perdieron 136 eventos agudos por esta causa (frente a 2.884 procesados), más en los pacientes crónicos.
- **Estado:** corregido — `process_am` termina el bloque antes del siguiente evento agudo de la cola (`next_acute`): 136 → 0 eventos
  perdidos en 800 pacientes (`test_g3_no_acute_event_lost_inside_an_outpatient_block`, `test_g3_block_ends_before_the_next_acute_event`).

**G4 · Media · reproducido** — Los partos duran la mitad de lo previsto: el factor de edad `(1 + 0,012·(edad − 70))` vale 0,40–0,70
en madres de 20–45 años ([datanex_fake/inpatient.py:193](../datanex_fake/inpatient.py)): mediana de 1,18 días (vaginal) y 1,83 (cesárea) frente a medias
declaradas de 2,4 y 4,0, y una cuarta parte de los niveles acaba como `SHORT`.
- **Estado:** corregido — sin factor de edad en los partos (`mode "direct"`): medianas de 2,24 y 3,98 días; los niveles `SHORT` en
  partos pasan de 106 a 2 en 8.000 pacientes (`test_delivery_stays_keep_the_module_length`).

**G5 · Media · reproducido** — En urgencias, las pruebas se sortean independientemente de la duración de la visita
([datanex_fake/inpatient.py:364-408](../datanex_fake/inpatient.py)): 3.296 de 17.036 visitas no ingresadas (19 %) tienen pruebas **después del alta** (7.979
filas de laboratorio, 3.313 de imagen, 32.427 de constantes). *Arreglo:* acotar las pruebas a la duración o alargar la visita.
- **Estado:** corregido — los desfases se multiplican por k = min(1, (minutos − 40)/200), así que toda prueba empieza al menos 40 min
  antes del alta (3.296 → 0 visitas con pruebas tras el alta) (`test_ed_workup_inside_the_visit`).

**G6 · Media · reproducido** — La rareza de la noradrenalina no se reproduce de verdad ([datanex_fake/clinical.py:281-289](../datanex_fake/clinical.py)):
solo la fila de la bolsa pasa a `'N.D.'` sin ATC; la de la ampolla conserva `C01CA03` y el texto «NORADRENALINA», así que los 73
tratamientos posteriores al 23-11-2022 se encuentran por ATC y por texto. La trampa que describen README y SKILL nunca ocurre.
- **Estado:** corregido — desde el 23-11-2022 la prescripción de la bolsa, la de la ampolla y las administraciones de la bolsa van como
  'N.D.' sin ATC: ni C01CA03 ni «NORADRENALINA» encuentran esos tratamientos (73/73 → 0/51); solo `drug_ref` y `perfusions`
  (`test_noradrenaline_invisible_by_atc_and_text_after_the_quirk_date`). La frase del contexto «filtrar por C01CA03 pierde
  aproximadamente la mitad de los expuestos» sigue sin reproducirse (antes de esa fecha la ampolla lleva el ATC en todos).

**G7 · Media · reproducido** — El ruido de ±15 % sobre el pico ([datanex_fake/clinical.py:137](../datanex_fake/clinical.py)) es absurdo para el pH: un pico de
7,12 puede salir 8,19. Cetoacidosis ingresadas con pH > 7,45: 107 de 553 (29 con ≥ 7,6); EPOC: 1.160 de 3.217. *Arreglo:* aplicar el
ruido a `(pico − basal)`.
- **Estado:** corregido — el ±15 % escala la distancia al pico; cetoacidosis ingresadas con pH > 7,45: 107/553 → 0/539
  (`test_ph_peak_jitter_keeps_its_direction`).

**G8 · Media · reproducido** — Colecistitis sin cirugía con colecistectomía codificada: cuando `surg_p` descarta la cirugía, el
procedimiento (probabilidad 1, lugar «1» = bloque quirúrgico) se sigue emitiendo ([datanex_fake/inpatient.py:174-175](../datanex_fake/inpatient.py),
[datanex_fake/inpatient.py:682-694](../datanex_fake/inpatient.py)): 108 episodios con `0FT44ZZ` y sin fila en `surgery`.
- **Estado:** corregido — los procedimientos de lugar «1» solo se codifican si hubo operación
  (`test_cholecystitis_without_surgery_codes_no_cholecystectomy`, `test_surgical_block_procedures_only_with_a_surgery`).

**G9 · Media · reproducido** — Partos y recién nacidos con motivo de inicio «Acceso a urgencias por demanda propia»
(`ed_walkin`) aunque no pasan por urgencias ([datanex_fake/inpatient.py:235](../datanex_fake/inpatient.py), [datanex_fake/inpatient.py:840](../datanex_fake/inpatient.py));
`ADM_MOTIVES["birth"]` nunca se usa.
- **Estado:** corregido — partos y recién nacidos usan `birth` (13 «Nacimiento»); el 10 queda solo en episodios EM
  (`test_birth_motives`).

**G10 · Media · reproducido** — PCR de COVID-19 antes de que existiera el virus: neumonías y EPOC en urgencias piden PCR en
cualquier fecha, con un 0,5 % de positivos fuera de la ventana COVID ([datanex_fake/inpatient.py:406-408](../datanex_fake/inpatient.py),
[datanex_fake/inpatient.py:422](../datanex_fake/inpatient.py)): 639 PCR antes de 2020, 5 «Detectat».
- **Estado:** corregido — no se pide PCR de COVID-19 antes de `COVID_WINDOW` y fuera de ella nunca es positiva (salvo el módulo covid);
  después de la ventana se sigue pidiendo, siempre negativa (`test_covid_pcr_only_with_the_virus`,
  `test_pcr_positive_only_inside_the_covid_window`).

**G11 · Media · reproducido** — En HAH, laboratorio y constantes se mueven a las 09 h / 10 h del día sin acotar a la estancia
([datanex_fake/inpatient.py:525-538](../datanex_fake/inpatient.py)): 1.202 constantes antes del inicio, 335 después del fin y filas hasta 8,3 h después de una
muerte en domicilio.
- **Estado:** corregido — en HAH la analítica y las constantes caen siempre dentro de [inicio, fin] (`test_hah_rows_inside_the_home_stay`,
  `test_hah_monitoring_inside_the_stay_also_after_a_death_at_home`).

**G12 · Media · reproducido** — `validate_dir` falla con `KeyError: 'ENTRADAQ'` cuando no se genera ninguna cirugía
([datanex_fake/validate.py:255-257](../datanex_fake/validate.py)): `--patients 3` o `--patients 0` terminan en traza, con los CSV ya escritos.
- **Estado:** corregido — sin cirugías se salta la comprobación de tiempos quirúrgicos; `--patients 0` y `--patients 3` validan con 0
  errores (`test_runs_without_surgery_or_without_patients_validate`).

**Bajas y medias-bajas (generador):**
- Partos del mismo paciente separados por 87, 138 y 233 días ([datanex_fake/sim.py:561-563](../datanex_fake/sim.py)).
  **Estado:** corregido — un parto a menos de `MIN_BIRTH_GAP` (365 días) del anterior se descarta
  (`test_deliveries_spaced_even_with_high_rates`, `test_deliveries_of_one_mother_a_year_apart`).
- Obesidad en la lista de problemas con IMC < 30 (112 de 524) porque se sortea aparte del IMC ([datanex_fake/sim.py:346-363](../datanex_fake/sim.py)).
  **Estado:** corregido — OBES da un IMC ≥ 30,1 y un IMC ≥ 30 añade OBES (`test_obesity_matches_the_stored_bmi`).
- El mismo SNOMED 230690007 para el ictus agudo y el «Ictus previo» ([datanex_fake/sim.py:104](../datanex_fake/sim.py), [datanex_fake/catalogs.py:82](../datanex_fake/catalogs.py)).
  **Estado:** corregido — «Ictus previo» es 275526006, del diccionario real (`test_snomed_codes_distinct_and_real`,
  `test_one_description_per_snomed_code`).
- Visitas AM que empiezan dentro de una estancia (4 de 14.474) o después del exitus, porque la hora se reajusta tras las
  comprobaciones ([datanex_fake/sim.py:701](../datanex_fake/sim.py), [datanex_fake/sim.py:708](../datanex_fake/sim.py)); analítica ambulatoria dentro de un ingreso o antes de
  2018 ([datanex_fake/sim.py:753](../datanex_fake/sim.py)).
  **Estado:** corregido — las comprobaciones se hacen sobre la hora reajustada y la analítica ambulatoria queda entre
  `max(p.busy + 1 h, inicio)` y la primera visita; la analítica preoperatoria de `inpatient.elective_prelude` se acota igual
  (`test_am_visits_never_inside_a_stay_nor_after_death`, `test_outpatient_labs_inside_the_period_and_outside_stays`,
  `test_am_visit_rechecked_after_retiming`).
- Las franjas de edad iniciales no se tocan: nadie tiene 17–18, 39–40, 64–65 ni 79–80 años al inicio ([datanex_fake/sim.py:332-333](../datanex_fake/sim.py)).
  **Estado:** corregido — `sim.AGE_BANDS` con franjas contiguas (`test_age_bands_touch`).
- Sin validación de argumentos: `--start` posterior a `--end` genera casi nada sin avisar; `--context` es relativo al directorio
  actual ([datanex_fake/cli.py:33](../datanex_fake/cli.py)).
  **Estado:** corregido — fechas ISO, inicio ≤ fin y valores no negativos, con código 2 antes de generar nada; `--context` relativo se
  busca también en la raíz del repositorio; aviso con periodos de 46 días o menos (`test_bad_arguments_are_rejected`,
  `test_default_context_found_from_another_directory`, `test_config_is_checked`).
- `--rate-scale` escala también partos y cirugía programada, y deja de ser lineal al llegar al tope de 0,6 ([datanex_fake/cli.py:40](../datanex_fake/cli.py)).
  **Estado:** parcial — documentado en la ayuda, en `Config` y en `sample_events` qué escala y dónde se satura; no se hizo lineal (eso
  cambiaría también el modelo con 1,0) (`test_rate_scale_zero_samples_only_outpatient_blocks`).
- El 30-06-2022 queda fuera de la ventana COVID ([datanex_fake/sim.py:120](../datanex_fake/sim.py)).
  **Estado:** corregido — `COVID_WINDOW` termina en el último instante de ese día (`test_covid_window_includes_its_last_day`).
- Por debajo de 40 años la mortalidad de fondo ignora las comorbilidades, contra lo que dice el docstring ([datanex_fake/sim.py:436](../datanex_fake/sim.py)).
  **Estado:** corregido — base de 0,0002/año multiplicada siempre por la comorbilidad, como dice el docstring
  (`test_background_mortality_below_40_counts_comorbidity`).
- La creatinina de mujeres con ERC puede bajar a 0,90 al aplicar el factor 0,82 tras el recorte ([datanex_fake/sim.py:415-428](../datanex_fake/sim.py)).
  **Estado:** corregido — el factor de sexo se aplica antes de la ERC, que nunca baja de 1,1 (`test_ckd_creatinine_stays_ckd_like_for_women`).
- La bolsa de noradrenalina dice «SG5%» pero lleva el ATC del cloruro sódico ([datanex_fake/catalogs.py:239](../datanex_fake/catalogs.py)).
  **Estado:** corregido — B05BA91 «Suero glucosado» del diccionario real (`test_perfusion_bag_atc_matches_its_diluent`).
- Talla y peso congelados desde el inicio: 54 niños con la misma talla en formularios separados 3+ años.
  **Estado:** corregido — `Patient.growth` y `update_body` antes de cada evento; los adultos no cambian (`test_children_grow_adults_do_not`).
- Problema agudo de `health_issues` que termina 20–60 días después del alta aunque el paciente muriera en el ingreso (684 filas)
  ([datanex_fake/inpatient.py:777-785](../datanex_fake/inpatient.py)).
  **Estado:** corregido — `acute_problem` y `close_acute_problems`: se cierra a medianoche del día de la muerte si llega antes, queda
  NULL si el cierre cae después del periodo y `load_date` sigue al cierre (`test_acute_problem_closed_by_death_and_loaded_after_closure`,
  `test_acute_problem_closed_at_the_in_hospital_death`, `test_earlier_acute_problem_closed_by_a_later_death`).
- `antibiograms.load_date` anterior al resultado en el 84 % de las filas ([datanex_fake/clinical.py:378](../datanex_fake/clinical.py)).
  **Estado:** corregido (`test_antibiograms_loaded_after_their_result`).
- El estadio de las úlceras difiere entre `value_text` y `value_descr` en 424 de 635 filas ([datanex_fake/clinical.py:535](../datanex_fake/clinical.py)).
  **Estado:** corregido — un solo sorteo para las dos columnas (`test_wound_stage_text_matches_its_description`).
- Las administraciones se cortan a los 21 días mientras la prescripción sigue (644 prescripciones) ([datanex_fake/clinical.py:238](../datanex_fake/clinical.py)).
  **Estado:** corregido — sin tope de días (`test_long_prescription_administered_until_its_end`).
- UCI posoperatoria que empieza 7 h después de entrar a quirófano, con un tramo de planta de ~5 h entre medias
  ([datanex_fake/inpatient.py:294-295](../datanex_fake/inpatient.py)); tramos de planta de exactamente 30 min tras la UCI (230 de 812)
  ([datanex_fake/inpatient.py:305](../datanex_fake/inpatient.py)).
  **Estado:** corregido — las filas de cirugía se escriben antes de los niveles y la UCI posoperatoria empieza al salir del quirófano;
  tras la UCI, 12–48 h de planta; los tramos de 20 min o menos se absorben (`test_postoperative_icu_starts_when_leaving_the_or`,
  `test_care_levels_cover_the_episode_without_gaps`).
- Balance hídrico: nunca en ingresos de 9+ días y turnos que se salen de la UCI o de la muerte ([datanex_fake/inpatient.py:649](../datanex_fake/inpatient.py),
  [datanex_fake/clinical.py:542-559](../datanex_fake/clinical.py)).
  **Estado:** corregido — balance en toda estancia en UCI, con los turnos cortados a la UCI y prorrateados
  (`test_fluid_balance_inside_the_icu_for_every_icu_stay`).
- Fármacos solapados (apixabán + enoxaparina, furosemida oral + IV, insulina en perfusión + aspart) ([datanex_fake/inpatient.py:583-607](../datanex_fake/inpatient.py));
  HbA1c repetida cada 8 h en la cetoacidosis; mismo germen dos veces en una muestra; el mismo profesional en dos papeles de una
  cirugía (357 de 2.290) ([datanex_fake/clinical.py:590-593](../datanex_fake/clinical.py)); stent sin cateterismo (64) y episodios con procedimientos sin
  ninguno de clase P (153).
  **Estado:** corregido — `EXCLUSIVE_DRUGS`, `IV_TO_ORAL` y `AFTER_INSULIN_DRIP`; HbA1c una vez por estancia (`SLOW_LABS`); el segundo
  germen distinto del primero; nadie en dos papeles; `PROC_REQUIRES` (stent tras cateterismo) y el primer procedimiento codificado
  es el P (`test_no_overlapping_drugs`, `test_hba1c_once_per_dka_event`, `test_second_organism_differs_from_the_first`,
  `test_nobody_in_two_roles_of_one_operation`, `test_stent_only_after_a_catheterisation`, `test_one_class_p_procedure_per_episode`).
- Constantes manuales de UCI sin `ou_loc_ref` aunque el contexto dice que va informado en los registros manuales
  ([datanex_fake/inpatient.py:522](../datanex_fake/inpatient.py)).
  **Estado:** corregido — unidades de UCI (ANE / ICU) (`test_manual_vitals_carry_their_unit`).
- La codificación (GRD, regla de delirio) usa la estancia sorteada y no la real ([datanex_fake/inpatient.py:263](../datanex_fake/inpatient.py)).
  **Estado:** corregido — estancia real `h_end − h_start` (`test_coding_uses_the_real_length_of_stay`).
- Otros límites de fecha: test de *C. difficile* tras el alta en estancias < 2 días, formulario LET fuera de la UCI (3 de 446),
  TC preoperatorio anterior al episodio al que se asocia (235), cirugía posterior a una muerte de fondo en casos forzados.
  **Estado:** corregido — *C. difficile* solo en estancias de más de 2 días, entre el día 2 y el alta; LET dentro de la UCI; TC o
  colonoscopia en la visita de decisión o de preanestesia; una operación que no puede terminar antes del fin de la estancia se
  cancela (`test_hospital_rows_inside_their_episode`, `test_let_form_inside_short_icu_stays`, `test_let_forms_inside_the_icu`,
  `test_elective_staging_study_not_before_its_episode`, `test_no_operation_after_a_background_death`).
- `dictionaries.py` dice copiar `dic_lab_loinc` «tal cual», pero `_clean` normaliza espacios y saltos de línea en 57 celdas, y
  `rows()` devuelve una tupla compartida (el docstring dice lista) ([datanex_fake/dictionaries.py:47-54](../datanex_fake/dictionaries.py)).
  **Estado:** corregido — el docstring describe la normalización (se mantiene); `rows()` devuelve una lista nueva de dicts nuevos;
  `lab()` se queda con la primera fila de un código repetido (`test_rows_returns_fresh_lists_of_fresh_dicts`,
  `test_cells_are_whitespace_normalised`, `test_lab_lookup_keeps_the_first_row_of_a_repeated_code`).
- `writer.py` solo comprueba la primera fila de cada tabla contra el esquema ([datanex_fake/writer.py:66-70](../datanex_fake/writer.py)) y un tipo nuevo del
  contexto caería al formato `str` sin comprobación ([datanex_fake/schema.py:67-82](../datanex_fake/schema.py)). Hoy no se pierde nada.
  **Estado:** corregido — se comprueban todas las filas; una columna o una tabla fuera del esquema y un tipo desconocido lanzan
  `ValueError` antes de escribir; la salida de las filas válidas es idéntica byte a byte (`test_unknown_column_in_any_row_fails`,
  `test_rows_of_a_table_outside_the_schema_fail`, `test_unknown_types_fail_loudly`, `test_writer_output_unchanged_for_known_rows`).

Determinismo: **sin problemas**. Mismos datos con `PYTHONHASHSEED` 1, 2, 999 y aleatorio. Tras las correcciones, sigue igual
(comprobado con `PYTHONHASHSEED` 1, 2, 3, 777, 999, 4242 y aleatorio).

## Pipeline de texto (resto)

**T1 · Media · reproducido** — `template_hash()` solo cubre `PROMPT_VERSION`, `SYSTEM` y `SECTIONS`
([datanex_fake/text/prompts.py:121-131](../datanex_fake/text/prompts.py)): un cambio en `TYPE_DESCR` (que contiene las reglas «no menciones alta ni exitus»), en el
formato del mensaje o en las reglas de longitud no cambia el hash publicado.
- **Estado:** corregido — el hash cubre `PROMPT_VERSION`, `SECTIONS` y los mensajes que `build_messages` renderiza para una ficha y dos
  perfiles de prueba; ahora `8e89626eabca4134` (`PROMPT_VERSION` `2026-11-v4`) (`test_t1_hash_covers_type_descr_layout_and_length_rules`).

**T2 · Media · reproducido** — Antecedentes del futuro: se listan todos los problemas abiertos sin mirar `start_date`
([datanex_fake/text/facts.py:74](../datanex_fake/text/facts.py), [datanex_fake/text/facts.py:148](../datanex_fake/text/facts.py)): 29 de 147 informes de alta citan un problema que empieza
después del ingreso (un episodio de 2019 con una cardiopatía de 2024).
- **Estado:** corregido — «antecedentes» son los problemas activos al ingreso (también los resueltos después, que antes se perdían)
  (`test_t2_antecedentes_are_the_issues_active_at_admission`).

**T3 · Media · reproducido** — El informe quirúrgico usa la ficha del alta ([datanex_fake/text/facts.py:226-231](../datanex_fake/text/facts.py)): su
`creation_date` es la del alta (≠ fecha de la cirugía en 26 de 29) y, si el paciente murió, la auditoría **exige** que el informe
del cirujano mencione la muerte (17 prompts versionados).
- **Estado:** corregido — ficha propia cortada al final de la primera operación, sin alta, estancia ni exitus, con `creation_date` =
  fecha de la cirugía (`test_t3_surgical_report_is_cut_at_the_surgery`).

**T4 · Media · reproducido** — `--resume` empareja por el id aleatorio ([datanex_fake/text/pipeline.py:127-174](../datanex_fake/text/pipeline.py)): cambiar `--types`
entre ejecuciones duplicó 13 informes (tipo, episodio) y saltó 25 de 69 trabajos por choque de id.
- **Estado:** corregido — un trabajo se identifica por (tipo, episodio) y uno nuevo nunca reutiliza el id de un informe conservado
  (`test_t4_resume_with_other_types_does_not_duplicate`, `test_t4_resume_does_not_skip_a_job_whose_id_was_taken`).

**T5 · Media · reproducido** — `--passes` (por defecto 3) es el número **total** de pasadas, la ayuda dice «extra» y el README no lo
menciona ([datanex_fake/text/pipeline.py:351-360](../datanex_fake/text/pipeline.py)); las ejecuciones nuevas no vacían `reports_audit_attempts.jsonl` y los
rechazos deterministas se reintentan.
- **Estado:** corregido — la ayuda dice «total» y el README lo documenta; las pasadas extra solo repiten rechazados o errores con un
  backend no determinista (con `mock`, una pasada); una ejecución nueva vacía `reports_audit_attempts.jsonl` y
  `rejected_debug.jsonl` (`test_t5_deterministic_problems_are_not_retried_and_fresh_runs_reset_attempts`,
  `test_t5_passes_is_the_total_and_stops_when_nothing_is_retryable`).

**T6 · Media · reproducido** — Un `content` nulo de la API lanza `AttributeError` sin reintento; el registro de error pierde el hash
del prompt, el modelo y el uso; `usage` y `response_sha256` se sobrescriben en cada reintento (se perdieron 1.003 tokens en la
prueba) ([datanex_fake/text/pipeline.py:186-188](../datanex_fake/text/pipeline.py), [datanex_fake/text/pipeline.py:221](../datanex_fake/text/pipeline.py)).
- **Estado:** corregido — una respuesta que no es texto se reintenta; `usage` se suma; claves nuevas `llm_calls` y
  `response_sha256_all`; el registro de error conserva la procedencia (`test_t6_null_content_is_retried_and_usage_accumulates`,
  `test_t6_error_record_keeps_provenance`).

**T7 · Media · reproducido** — `--types NOTA_CLIN` (o `IA_VAL_INI`, `IA_INTR`) termina en `ValueError`; con `--per-patient`, `--types`
se ignora sin avisar ([datanex_fake/text/facts.py:129](../datanex_fake/text/facts.py)).
- **Estado:** corregido — `--types` admite los seis tipos en los dos modos (y rechaza los demás con código 2); los planes por defecto
  no cambian (`test_t7_every_type_has_limit_mode_candidates`, `test_t7_make_jobs_limit_and_per_patient_honour_types`,
  `test_t7_cli_validates_types`).

**T8 · Media · reproducido** — Huecos de la auditoría: `NUM_UNIT` termina en `%\b` y nunca casa con «93 %» ni «93%.»
([datanex_fake/text/audit.py:34](../datanex_fake/text/audit.py)), así que una «Sat O2 41 %» inventada pasa; `ungrounded_allergy` busca «alerg» y no ve
«alérgica» ([datanex_fake/text/audit.py:191](../datanex_fake/text/audit.py)).
- **Estado:** corregido — `NUM_UNIT` termina en `(?!\w)` y la alergia se busca con `al[eé]rg`; ningún informe versionado se rechaza
  por ello (`test_t8_percentages_are_checked`, `test_t8_accented_allergy_words_are_caught`).

**Bajas (texto):** `NOTA_CLIN` cuenta días de UCI posteriores y no filtra el tratamiento por fecha; `IA_VAL_INI` toma la primera
analítica del episodio, no la del ingreso; falsos rechazos por negaciones con dos palabras («No se produjo exitus»)
([datanex_fake/text/audit.py:219](../datanex_fake/text/audit.py)); `postcode_addr` salta con «c/ 8 h»; una fecha de nacimiento «4/3/1950» casa dentro de
«14/3/1950»; `_canon("0,150")` da «0150»; un `--seeds` mal escrito desactiva en silencio el perfil y todas las auditorías contra
semillas; `--resume` sin salidas previas termina en `FileNotFoundError`; un `kill` puede dejar una línea truncada que rompe
`--resume`; `source_refs` omite `provisions` (la fuente principal de los informes de imagen); `check_text_refs` solo comprueba
paciente, episodio y fecha de nacimiento; `demographic_data.birth_date` va en ISO aunque el contexto dice `dd.MM.yyyy`, así que el
ejemplo de edad del contexto devuelve NULL en el JSONL (la exportación a Parquet sí la convierte); el README dice «tipos
distintos» por paciente pero se repiten.
- **Estado:**
  - `NOTA_CLIN`: corregido — tiempo de UCI y fármacos hasta «ahora», secundarios presentes al ingreso
    (`test_bajas_course_note_only_knows_the_past`).
  - `IA_VAL_INI`: corregido — por parámetro, el primer valor de las primeras 24 h (`test_bajas_initial_assessment_uses_the_admission_labs`).
  - Negaciones con dos palabras: corregido — `NEG_DEATH` admite hasta cuatro palabras de relleno (`test_bajas_longer_negations_of_death`).
  - `postcode_addr` con «c/ 8 h»: corregido — `C/` debe ir seguido de una palabra en mayúscula; se añade `CP` + 5 dígitos
    (`test_bajas_dosing_is_not_an_address`).
  - Fecha de nacimiento dentro de otra: corregido — `has_date` con límites de dígito (`test_bajas_birth_date_needs_digit_boundaries`).
  - `_canon("0,150")`: corregido — `_readings` devuelve las lecturas posibles (`test_bajas_decimal_with_leading_zero`).
  - `--seeds` mal escrito: corregido — una carpeta que no existe es un error y hay `--no-seeds` (`test_bajas_misspelt_seeds_folder_is_an_error`).
  - `--resume` sin salidas previas y línea truncada: corregido (`test_bajas_resume_without_previous_outputs`,
    `test_bajas_resume_survives_a_kill`).
  - `source_refs` sin `provisions`: corregido (`test_bajas_source_refs_list_provisions`).
  - `check_text_refs`: corregido — compara también sexo, nación y la fecha de cada informe (ver las bajas de V) (`CheckTextRefsTests`).
  - `birth_date` en ISO: documentado, sin cambio de formato — el JSONL sigue en ISO y solo `trino_export.reports_to_parquet`
    lo convierte a `dd.MM.yyyy`, así que el ejemplo de edad del contexto funciona en Trino.
  - «Tipos distintos»: corregido en el README («repartidos entre los tipos», que se repiten si faltan); el código no cambió.

## Validación, exportación, cliente, imagen y CI

**V1 · Media · reproducido** — El cliente corta antes que el servidor: timeout de 120 s ([tools/fakenex_query.py:74](../tools/fakenex_query.py)) frente a un
crecimiento de hasta 150 s más la espera del candado. Termina con «cannot reach the server» más `NETWORK_HINT`, que le dice al
agente que es un bloqueo del sandbox, mientras el servidor completa el crecimiento. *Arreglo:* ≥ 300 s para el `POST` y sin pista de
red en los *read timeouts*.
- **Estado:** corregido — `POST_TIMEOUT` = 330 s y `PAGE_TIMEOUT` = 120 s; un timeout de lectura se informa sin `NETWORK_HINT`
  (`test_read_timeout_is_not_reported_as_a_network_block`, `test_post_waits_longer_than_the_server_growth_budget`,
  `test_slow_post_ends_without_the_network_hint`).

**V2 · Media · reproducido (cliente) / probable (Trino)** — El reintento por «initializing» solo mira la respuesta del `POST`
([tools/fakenex_query.py:88-94](../tools/fakenex_query.py)), pero Trino lo devuelve en el primer `GET` de `nextUri`; SKILL y CONECTAR prometen reintentos
automáticos.
- **Estado:** corregido (cliente; la respuesta de Trino no se ha observado) — «initializing» en cualquier página antes de la primera
  fila reenvía la consulta, hasta 10 envíos cada 6 s (`test_initializing_on_the_first_page_resubmits_the_query`,
  `test_initializing_gives_up_after_ten_submissions`).

**V3 · Media · reproducido** — En la CI, un `curl` que falla dentro del bucle de `/tool /context /guide` no detiene el paso
([.github/workflows/ci.yml:56](../.github/workflows/ci.yml)): un 404 de `/guide` nunca rompe el job. *Arreglo:* `curl -fsS ... || exit 1`.
- **Estado:** corregido, no ejecutado en GitHub — `curl -fsS ... || exit 1` y comprobación de fichero vacío; la espera inicial falla a
  los 2 min; si algo falla se imprime `docker logs` (`test_ci_fetch_loop_fails_the_step`).

**V4 · Media · leído** — `trino_check` cuenta cualquier excepción como «bloqueado» (errores de conexión, 502, sintaxis)
([datanex_fake/trino_check.py:230-238](../datanex_fake/trino_check.py)), el `INSERT` fallaría aunque no hubiera control de acceso, y no se prueban `SET SESSION`,
`CALL`, `DELETE`, `ALTER` ni `CREATE VIEW`. *Arreglo:* exigir «Access Denied» en el mensaje y añadir esas sentencias.
- **Estado:** corregido, no verificado contra Trino — solo cuenta un «Access Denied»; se añadieron `DELETE`, `ALTER`, `CREATE VIEW`,
  `CALL`, los dos `SET SESSION`, la cabecera `X-Trino-Session` y `system.runtime.queries`, y comprobaciones extra (cabecera de
  tiempo quitada, `/v1/statement/`, cubo de recursos). El rechazo de `CALL` es lo más incierto: no se añadió una regla de
  procedimientos (`test_only_an_access_denied_error_counts_as_refused`, `test_the_refusal_list_covers_the_review_statements`).

**V5 · Baja-media · leído** — Reproducibilidad del build: imágenes por etiqueta, ruta del JDK `jdk-25.0.3+9` fija, `pip` del runtime
con rangos e independiente de `requirements.txt`, `sqlglot>=25` (una versión nueva puede desactivar en silencio el crecimiento,
porque sus fallos se capturan) y un paso con `|| true` ([Dockerfile:12](../Dockerfile), [Dockerfile:77](../Dockerfile)).
- **Estado:** parcial, no verificado en un build — `requirements.txt` exacto (numpy 2.3.5, pandas 2.2.3, pyarrow 23.0.1, sqlglot
  30.24.0) e instalado en las dos etapas Python; sqlalchemy y matplotlib fijados, jupyterlab, trino y jupysql acotados a una versión
  mayor; `jlink` se busca en `$JAVA_HOME` o en `/usr/lib/jvm/*/bin/jlink`; sin `|| true` en `labextension disable` (queda en
  `build-metastore.sh`, tras parar la JVM). Las imágenes base siguen por etiqueta: fijar *digests* necesita red
  (`test_requirements_are_pinned`, `test_dockerfile_has_no_hard_coded_jdk_or_ignored_failures`).

**Bajas:** una `episode_ref` duplicada o una fecha imposible (`2021-02-30`) hacen fallar el validador con una excepción en lugar del
error previsto ([datanex_fake/validate.py:163](../datanex_fake/validate.py), [datanex_fake/validate.py:212](../datanex_fake/validate.py)); el validador no detecta enteros fuera de int32
(la exportación sí falla), `treatment_ref` duplicados ni `rc.care_level_ref` no nulo, y su parámetro `cfg` no se usa
([datanex_fake/validate.py:33-34](../datanex_fake/validate.py)); el cliente fusiona columnas repetidas en `--format json`, escribe los valores anidados como
`repr` de Python en CSV, da traza ante una respuesta HTML de un proxy y no cancela la consulta con Ctrl-C
([tools/fakenex_query.py:143](../tools/fakenex_query.py), [tools/fakenex_query.py:149](../tools/fakenex_query.py)); `trino_check` imprime «match the context» aunque haya MISMATCH
([datanex_fake/trino_check.py:215](../datanex_fake/trino_check.py)); `check_text_refs` falla con una línea en blanco y `--text` apunta por defecto a
`out_text_full`, que no está en el repositorio ([datanex_fake/trino_export.py:210](../datanex_fake/trino_export.py)); `build-metastore.sh` abandona la espera en
silencio a los ~3 min y no compara el número de tablas ([trino/build-metastore.sh:37-44](../trino/build-metastore.sh)); `POST /v1/statement/` (con barra
final) se salta el proxy SQL; el lector de `.env` conserva `export ` en la clave y un `# comentario` en el valor; un grupo de
recursos único sin subgrupos por usuario deja que una consulta de CPU ocupe un hueco 10 minutos.
- **Estado:**
  - Clave duplicada o fecha imposible: corregido — búsquedas con la primera fila de una clave duplicada y formatos estrictos
    en la sección 1 (`test_duplicate_keys_are_errors_not_exceptions`, `test_impossible_calendar_dates_are_format_errors`).
  - Enteros fuera de int32: corregido (`test_integers_outside_their_type_range`).
  - `treatment_ref` duplicados: corregido con otra clave — `(treatment_ref, enum)` y un tratamiento en un solo episodio, porque
    la bolsa y la ampolla de una perfusión comparten `treatment_ref` (`test_duplicate_prescription_rows_and_shared_treatments`).
  - `rc.care_level_ref` no nulo: corregido (`test_rc_care_level_ref_must_be_null`).
  - `cfg` sin uso: corregido — con `--no-quirks` o `--no-mojibake` las rarezas son errores (`test_quirk_values_are_errors_when_the_run_had_quirks_off`,
    `test_null_weight_is_not_an_exception`).
  - Cliente (columnas repetidas en JSON, anidados en CSV, respuesta HTML, Ctrl-C): corregido — sufijos `_2`, `_3`...; JSON en
    CSV; error claro con `NETWORK_HINT`; Ctrl-C cancela con `DELETE` y sale con 130 (`test_json_keeps_every_column_when_names_repeat`,
    `test_csv_writes_nested_values_as_json`, `test_html_answer_from_a_proxy_is_reported_not_a_traceback`, `test_ctrl_c_cancels_the_running_query`).
  - «match the context» con MISMATCH: corregido (`test_mismatch_is_not_reported_as_a_match`).
  - `check_text_refs` (línea en blanco, `--text`): corregido — se saltan las líneas en blanco y `--text` vale `data/text`
    (`test_matching_reports_pass_and_blank_lines_are_skipped`, `test_text_defaults_to_the_versioned_copy`).
  - `build-metastore.sh`: corregido, no verificado en un build — espera de 90 × 2 s que falla con el final del log, y número de
    tablas igual al de `CREATE TABLE` del DDL (`test_build_metastore_checks_readiness_and_table_count`).
  - `POST /v1/statement/`: corregido, Caddy no ejecutado — el emparejador acepta las dos rutas y el proxy aplica el crecimiento
    también a `/v1/statement/` y `/v1/statement?x` (`test_statement_with_trailing_slash_also_goes_through_the_shim`,
    `test_hook_rewrites_post_statement_and_sets_header`).
  - Lector de `.env`: corregido — `export` y comentarios en línea como en docker compose
    (`test_read_dotenv_understands_export_and_inline_comments`).
  - Grupo de recursos único: corregido con cubos por usuario, no verificado contra Trino — subgrupos `u_<último carácter>` con
    2 en ejecución y 10 en cola (no uno por nombre exacto: Trino no borra los creados por plantilla)
    (`test_resource_groups_use_a_bounded_set_of_user_buckets`).

<a id="d1"></a>
## Documentación desalineada con el código

**D1 · Media · leído** — El umbral del crecimiento es **10** (`MIN_RESULTS = 10`, [runtime/cohort.py:86](../runtime/cohort.py), cambiado en `a355ce8`),
pero la documentación sigue diciendo 5 en: README.md (líneas 206, 218, 238 y 263), docs/SKILL.md (141, 176, 178, 192 y 308),
docs/CONECTAR.md (136 y 161) y **runtime/context_header.txt:22**, que se publica en `/context`.
- **Estado:** corregido — README, SKILL, CONECTAR y `runtime/context_header.txt` dicen 10, igual que los comentarios de `launch.py` y
  `trino_check.py` (que además exige ahora `GROWTH_MIN` = 10).

Otras:
- SKILL.md dice que la cabecera vale siempre `X-FakeNex-Generated-Cases: 10`; el código envía los pacientes realmente generados.
  **Estado:** corregido.
- README: «~340 MB … base distroless»; desde `92e5404` el runtime es `python:3.11-slim-trixie` con shell, apt, pip y JupyterLab.
  **Estado:** corregido.
- README: «13 tests» del proxy (hay 14); «la raíz / redirige» (solo con Jupyter activo); «cada usuario solo ve sus consultas»
  (solo por nombre de usuario, ver S4); «los generados nunca tienen fechas posteriores a hoy» (ver fechas futuras en runtime);
  «los rechazados: solo hash y motivo» (ver P4); `docs_seed/` «perfil con encabezados» (los encabezados se calculan pero no se envían).
  **Estado:** corregido — README actualizado; «nunca fechas posteriores a hoy» y «solo hash y motivo» son ciertas ahora por los
  arreglos del crecimiento y de P4, y los encabezados ya no se calculan.
- SKILL.md propone «ingresos con paso por UCI por año» sobre `care_levels`, mientras el documento de contexto advierte que en el
  DataNex real esa tabla está incompleta y no debe usarse para construir cohortes de ingresos (FakeNex no reproduce el hueco).
  **Estado:** corregido — SKILL.md advierte de la diferencia.
- SKILL.md dice «episodios de 2018-01 a 2025-11» y el README «por defecto 2018-01-01 → 2025-12-31»: ambos son correctos porque el
  simulador no muestrea eventos en los últimos 45 días; conviene decirlo en el README.
  **Estado:** corregido — el README lo dice.
- `llm.py` decía que la clave se lee «al llamar» (se lee al construir el backend); el antiguo docstring de `predicates.py` decía
  que `OR` y `NOT` se ignoran. Estos dos ya están corregidos en los comentarios de esta revisión.
  **Estado:** corregido en la revisión.

## Código muerto

Sin efecto en la salida; se puede limpiar cuando se toque cada fichero (algunas limpiezas cambian la secuencia aleatoria y, por
tanto, los datos: ver ARQUITECTURA §10).
- `catalogs.py`: valores de `CATEGORICAL_LABS` (sim.py tiene su propia copia), paneles `infection`/`cardiac`/`coag`, acenocumarol,
  muestras `wound`/`serum`/`skin`/`bone`, determinación `hcv`, campo `mean` de `VITALS`, `specialty` de `SURGERY`, el valor por
  defecto `"CONS1"`.
  **Estado:** corregido — quitados los paneles, el fármaco, las muestras, la determinación, el valor por defecto y el campo `specialty`
  de `SURGERY`; los valores de `CATEGORICAL_LABS` y la `mean` de `VITALS` ahora se usan (`test_blood_group_drawn_from_the_catalogue`,
  `test_vital_baseline_means_come_from_the_catalogue`).
- `sim.py`: parámetro `pid` de `make_patient`; imports `ADM_MOTIVES`, `DRG_NAMES`, `HOME_MEDS`, `TAGS`.
  **Estado:** corregido.
- `modules.py`: claves `new_chronic` (se usa `sim.NEW_CHRONIC`), `W = None`, `TAGS["ONC"]`, motivos `birth`/`transfer_in`/`hah`.
  **Estado:** corregido — quitados todos salvo `birth`, que ahora usan partos y recién nacidos (G9).
- `inpatient.py`: rama del tag CRON de insuficiencia cardiaca, `setting != "HAH"` siempre cierto, `or_out`/`ed_ep`/`ed_groups` y
  varios parámetros sin uso.
  **Estado:** corregido.
- `clinical.py`: `_unused`, `extra`, `units`, `amc_r`, `spec` en `surgery`; el texto del método «hcv» es inalcanzable.
  **Estado:** corregido (`_unused` se quitó al integrar, junto con su argumento en `sim.process_am`).
- `text/`: `sections_mismatch` no puede dispararse tras `normalise_sections`; `mode`, `self.exitus`, `used` y el `name` de las
  semillas sin uso; los encabezados del perfil se calculan y no se envían.
  **Estado:** corregido — `sections_mismatch` y el parámetro `expected_keys` quitados; `mode`, `self.exitus` (y la lectura de
  `exitus.csv`), `used` y `name` quitados; los encabezados (y p90) ya no se calculan.
- `runtime/`: `cur_heap` nunca se vacía (las visitas de seguimiento no se generan en el crecimiento), `MAX_ATTEMPTS = 24` nunca
  limita (hay 20 candidatos), el tipo `"nin"` de las semillas, `import random` e `ID_BASE` en cohort, cabeceras `Date`/`Server`
  duplicadas en el proxy; en `predicates.py`, el parámetro `v` de `_num` y la variable `flipped`.
  **Estado:** corregido — `cur_heap` tiene ahora uso (los pacientes generados reciben sus visitas de seguimiento), `MAX_ATTEMPTS`,
  `import random` e `ID_BASE` quitados, `nin` lo traduce `pred_sql`, una sola `Date`/`Server`, `_num(ctype, value)` y sin `flipped`
  (`test_unused_names_are_gone`, `test_follow_up_visits_of_an_attempt_are_generated`, `test_response_has_one_date_and_no_proxy_server_header`,
  `test_num_has_no_unused_parameter_and_flipped_is_gone`).
- `trino_check.py`: la rama `if False`; `trino_export.py`: `import re`.
  **Estado:** corregido — la rama se quitó; `re` se quitó y volvió a importarse para el formato de `creation_date`
  (`test_no_dead_conditional_in_the_battery`, `test_every_import_is_used`).

## Notas del entorno

- `python -m unittest tests.test_x` falla en esta máquina porque un paquete `tests` instalado en `site-packages` tapa la carpeta
  `tests/` del repositorio (no tiene `__init__.py`). La forma del README, `python -m unittest discover -s tests`, funciona.
- `_neg.py`, `_stress.py` y sus salidas están sin versionar en la raíz; no se han revisado ni tocado.
