# FakeNex — Descripción del proyecto de software para PhysioNet

## Ficha de descubrimiento

| Campo | Valor |
| --- | --- |
| Título | FakeNex: simulador del almacén de datos clínicos DataNex con completado de cohortes guiado por la consulta |
| Versión | 1.0.0 |
| Descripción breve | Software que genera y sirve bases de datos 100 % sintéticas con la estructura de 31 tablas de DataNex, el almacén de datos clínicos del Hospital Clínic de Barcelona, que no puede compartirse; sirve para preparar consultas y pipelines antes de colaborar con el hospital y para practicar con agentes text-to-SQL y speech-to-SQL. |
| Palabras clave | datos sintéticos; historia clínica electrónica; almacén de datos clínicos; text-to-SQL; Trino; Amazon Athena; simulación de pacientes; benchmarking |
| Licencia | MIT |
| Política de acceso | Acceso abierto |
| Autores | Ramses Marrero García (Hospital Clínic de Barcelona; Universitat de Barcelona) |
| Autor de correspondencia | Ramses Marrero García, rmarrero@clinic.cat |
| Repositorio del código | github.com/ramsestein/FakeNex (rama `main`) |

### Metadatos de código

Tabla de metadatos C1–C9 de la plantilla de Elsevier (SoftwareX y Software Impacts), por si el software se presenta también como artículo. SoftwareX solo acepta repositorios de GitHub en esta tabla.

| N.º | Metadato | Valor |
| --- | --- | --- |
| C1 | Versión actual del código | 1.0.0 (pendiente de etiquetar en `main`) |
| C2 | Enlace permanente al repositorio de esta versión | https://github.com/ramsestein/FakeNex |
| C3 | Enlace permanente a la cápsula reproducible | Este repositorio en Physionet |
| C4 | Licencia del código | MIT |
| C5 | Sistema de control de versiones | git |
| C6 | Lenguajes, herramientas y servicios | Python 3.11; Trino 483; Caddy 2; Docker; Apache Parquet (pyarrow); sqlglot; JupyterLab (opcional); API de DeepSeek u otra compatible con OpenAI, en la nube o local (solo la fase de texto) |
| C7 | Requisitos de compilación, entornos y dependencias | Python ≥ 3.11 con numpy, pandas, pyarrow y sqlglot en las versiones exactas de requirements.txt; Docker para el servicio (al menos 2 GB de RAM, 4 GB con JupyterLab); generador multiplataforma |
| C8 | Documentación para desarrolladores | README.md, docs/ARCHITECTURE.md, docs/CONTEXT\_SPEC.md, docs/CONNECT.md y docs/SKILL.md en el repositorio |
| C9 | Correo de soporte | rmarrero@clinic.cat |

## Resumen

DataNex es el almacén de datos clínicos institucional del Hospital Clínic de Barcelona: integra la actividad asistencial del hospital en 31 tablas que se consultan con Amazon Athena. La normativa de protección de datos impide compartirlo fuera del hospital, pero el hospital está abierto a colaborar caso a caso.&#32;

FakeNex no es un conjunto de datos, sino un software que simula DataNex: genera bajo demanda bases de datos sintéticas con su misma estructura, las sirve con su mismo dialecto SQL y las amplía según las consultas que recibe. Así, un colaborador puede desarrollar y probar consultas y pipelines sobre el esquema real y, dentro de una colaboración acordada, ejecutarlos después sobre DataNex sin que los datos salgan del hospital. También es un entorno de práctica para agentes, sistemas text-to-SQL y una herramienta para la docencia en datos clínicos. Un simulador de trayectorias de pacientes con semilla rellena las 30 tablas tabulares con datos clínica y temporalmente coherentes, derivados de conocimiento clínico y no de la cohorte del hospital, y reproduce las anomalías de calidad documentadas; el esquema y las reglas de generación de cada columna se leen de un único documento de contexto, que puede reescribirse para generar otra base de datos, y el laboratorio usa los diccionarios del hospital.

Una fase aparte redacta informes clínicos en español con un modelo de lenguaje a partir solo de hechos sintéticos. Un servicio Trino de solo lectura sirve las 31 tablas y, si una consulta con filtros devuelve menos de 10 pacientes, genera pacientes nuevos que los cumplen. La configuración por defecto (semilla 42, 2.133 pacientes) se reconstruye byte a byte. FakeNex no contiene datos de pacientes y no sirve para inferencia clínica.

## Antecedentes

DataNex es el almacén de datos clínicos institucional del Hospital Clínic de Barcelona. Reúne en un único esquema (`datascope_gestor_prod`, 31 tablas) actualizado a fecha de noviembre de 2026, la actividad asistencial registrada en los sistemas del hospital: episodios y movimientos, diagnósticos y procedimientos, laboratorio, constantes vitales, prescripción y administración de fármacos, microbiología, cirugía, anatomía patológica, formularios de enfermería e informes clínicos de texto libre. Se consulta con Amazon Athena, cuyo motor incorpora funcionalidad de Trino [\[1\]](https://docs.aws.amazon.com/athena/latest/ug/engine-versions-reference-0003.html), [\[2\]](https://trino.io/docs/current/), y combina códigos SAP locales, codificación CIE-9-MC y CIE-10, listas de problemas en SNOMED CT, parámetros de laboratorio mapeados a LOINC y texto en catalán y castellano.

Por tratarse de datos de salud de pacientes, la normativa de protección de datos impide compartir DataNex fuera del hospital. Consideramos que esto no debe ser motivo para cerrar la puerta a la investigación conjunta, el Hospital Clínic de Barcelona está abierto a colaborar caso a caso, en proyectos acordados en los que el análisis se ejecuta dentro del hospital. FakeNex existe para que esa colaboración pueda empezar antes de tocar ningún dato: un grupo externo puede escribir y depurar sus consultas, pipelines y modelos contra la estructura real de DataNex y llegar a la colaboración con el código ya probado.&#32;

FakeNex no es un conjunto de datos sintético, sino un software que simula el almacén. Lo que se distribuye es el generador, el validador y el servicio de consulta; los datos son su salida. Cada usuario puede generar una base del tamaño, el periodo y la semilla que necesite, regenerarla idéntica cuando quiera y servirla con el mismo motor y el mismo dialecto SQL que DataNex. Además, el software incluye un conjunto de pacientes simulados por defecto (2.133 pacientes, semilla 42) para los tests y las pruebas iniciales; es limitado y no representa ninguna realidad del hospital. Cómo se generan los pacientes, con todas sus lógicas, se explica en Métodos.

El mismo entorno sirve también para practicar con agentes y sistemas que traducen preguntas en lenguaje natural, escritas o habladas a SQL (text-to-SQL y speech-to-SQL). Dentro del hospital, FakeNex se usa además en la docencia interna y como herramienta de prácticas para que nuestros propios médicos e investigadores aprendan a trabajar con DataNex sin acceder a datos de pacientes, con el objetivo de preservar su privacidad y minimizar el uso de datos privados siempre que sea posible.

Por último, FakeNex se ofrece como un marco reutilizable para otras instituciones en la misma situación: centros cuyos datos clínicos no pueden salir de sus instalaciones pero que quieren colaborar con otros. Como el esquema y las reglas de generación viven en un único documento de contexto, cada centro puede reescribirlo para su propio almacén y publicar una réplica sintética con su estructura, sin cambiar el código. Así, varios centros pueden compartir la forma de sus datos, preparar consultas y pipelines comunes y llevar a cada hospital el código ya probado, lo que facilita la cooperación entre centros sin que ningún dato de pacientes salga de ellos.

Las bases de datos clínicas abiertas como MIMIC-IV, distribuidas a través de PhysioNet, han hecho posible la investigación reproducible sobre historias clínicas electrónicas fuera de los hospitales que las generaron [\[3\]](https://doi.org/10.1038/s41597-022-01899-x), [\[4\]](https://doi.org/10.1038/s44360-026-00096-z). También se han convertido en el entorno de referencia para el acceso en lenguaje natural a la historia clínica: MIMICSQL [\[5\]](https://doi.org/10.1145/3366423.3380120), EHRSQL [\[6\]](https://proceedings.neurips.cc/paper_files/paper/2022/hash/643e347250cf9289e5a2a6c1ed5ee42e-Abstract.html) y la tarea compartida EHRSQL 2024 [\[7\]](https://doi.org/10.18653/v1/2024.clinicalnlp-1.62) evalúan modelos text-to-SQL sobre MIMIC y eICU, y M3 conecta modelos de lenguaje con MIMIC-IV mediante el Model Context Protocol [\[8\]](https://doi.org/10.48550/arXiv.2507.01053).

FakeNex se inspira también en las versiones sintéticas de SUPREME, la plataforma de búsqueda de big data clínico para investigación del Seoul National University Hospital (SNUH) [\[9\]](https://simtri.snuh.org/static/site/download/SIMTRI.pdf), que trasladan la misma idea a otro hospital: ofrecer la estructura de los datos institucionales sin exponer los registros de los pacientes.

Los generadores de historias clínicas sintéticas evitan el riesgo de revelación simulando pacientes en lugar de transformar registros reales. Synthea simula la vida de los pacientes con módulos de enfermedad y exporta FHIR y CSV en su propio modelo de datos [\[10\]](https://doi.org/10.1093/jamia/ocx079). Usarlo para DataNex seguiría obligando a trasladar su modelo, sus códigos y su temporalidad a las tablas de DataNex, y no reproduciría los defectos documentados del almacén (por ejemplo, texto con doble codificación, constantes vitales sin clave de episodio o cambios de catálogo), que son precisamente lo que una herramienta de consulta tiene que aprender a manejar.

## Métodos

Arquitectura del sistema

FakeNex tiene tres componentes que se ejecutan en secuencia (un simulador tabular, una fase de texto y un servicio de consulta) y un sistema para adaptarlo a otras bases de datos. Ese sistema se apoya en el documento de contexto y en un motor de reglas: quien tenga un almacén con una estructura parecida a DataNex puede describirlo en su propio documento y reutilizar FakeNex sin cambiar el código.&#32;

Este software se desarrolló en la segunda mitad de 2026 en Python 3.11 a partir de la documentación de DataNex, que es la única fuente de verdad del esquema y de la generación: los nombres de columna, los tipos, las claves y las reglas sintéticas se leen de ella en cada ejecución, y sus patrones SQL tienen que funcionar sin cambios en el servicio.&#32;

Se encuentra desplegado como un único contenedor Docker y en producción funcionan el servicio de consulta, el proxy SQL con el completado de cohortes y los ficheros públicos; el simulador, el validador y el motor de reglas se ejecutan al construir la imagen, y la fase de texto no se ejecuta en el despliegue.

![Funcionamiento de FakeNex · construcción de la imagen y servicio en marcha](figures/fig1_funcionamiento.png)

La construcción es determinista: el documento de contexto y la semilla reconstruyen las mismas tablas, y el validador detiene la imagen ante cualquier error. En marcha, cada consulta pasa por el proxy SQL antes de llegar a Trino.

![Generación de casos a partir de una consulta · completado de cohortes](figures/fig2_generacion_casos.png)

Solo una consulta con menos de 10 pacientes y filtros verosímiles genera casos; en los demás casos la consulta se ejecuta tal cual. El completado está desactivado con FAKENEX\_COMPLETE=false o si el documento de contexto no es el de DataNex.

![FakeNex en producción · contenedor desplegado en fakenex.sliplane.app](figures/fig3_produccion.png)

Toda petición entra por Caddy: las consultas SQL pasan por el proxy antes de llegar a Trino, y solo el proxy escribe en el almacén cuando completa una cohorte.

| Componente | Estado en producción | Dónde |
| --- | --- | --- |
| Servicio Trino de solo lectura | En producción | fakenex.sliplane.app, puerto 443 |
| Proxy SQL y completado de cohortes | En producción, activado | Dentro del contenedor, delante de Trino |
| Ficheros públicos | En producción | /context, /tool, /guide |
| JupyterLab | Opcional; activo en el despliegue actual, con contraseña | /jupyter |
| Simulador tabular, motor de reglas y validador | Se ejecutan al construir la imagen, en cada despliegue | Primera etapa del Dockerfile |
| Fase de texto (LLM) | No se ejecuta en producción; el texto va versionado y se comprueba al construir | data/text/ |
| Cliente de consultas | Se distribuye y se ejecuta en la máquina del usuario | /tool, tools/fakenex\_query.py |

Sistema de simulación

### Simulador tabular

Toda la aleatoriedad procede de un único generador con semilla, de modo que la misma semilla y las mismas opciones producen ficheros idénticos en procesos distintos. Los parámetros (prevalencias, incidencias, estancias, rangos de laboratorio y constantes) proceden de conocimiento clínico general: buscan que cada trayectoria sea clínicamente coherente, pero no se han ajustado a la cohorte del Hospital Clínic ni a ningún otro dato de pacientes. Los pacientes se extraen de una pirámide de edad envejecida. Las enfermedades crónicas (hipertensión, diabetes tipo 2, dislipemia, fibrilación auricular, insuficiencia cardíaca, cardiopatía isquémica, EPOC, enfermedad renal crónica, hipotiroidismo, depresión, ictus previo, obesidad y cáncer) se asignan con prevalencias dependientes de la edad y el sexo, con interacciones (por ejemplo, la enfermedad renal es más probable con diabetes o hipertensión). Los niños siguen curvas de crecimiento, y la mortalidad de fondo sigue un riesgo de Gompertz [\[11\]](https://doi.org/10.1098/rstl.1825.0026) escalado por la comorbilidad.

Los eventos se muestrean por año natural a partir de 17 módulos de enfermedad, cada uno definido por su incidencia a los 70 años, una pendiente con la edad, factores de riesgo, pesos por sexo y estacionalidad (picos invernales; COVID-19 solo entre marzo de 2020 y junio de 2022). Los modos de entrada son urgencias, cirugía programada y parto; los bloques ambulatorios y las visitas de seguimiento completan la trayectoria. Cada ingreso recorre un itinerario (urgencias, planta, UCI, hospitalización a domicilio, quirófano) con estancias log-normales, y una trayectoria de gravedad modula los resultados de laboratorio, las constantes vitales, el ingreso en UCI, las perfusiones vasoactivas y de insulina y la muerte. Los planes de medicación se hacen coherentes (sin anticoagulantes solapados, paso de vía intravenosa a oral), y la codificación al alta asigna exactamente un diagnóstico principal por ingreso.

El simulador reproduce a propósito las anomalías documentadas del almacén real (constantes vitales sin clave de episodio, artefactos del monitor, números de acceso duplicados, texto con doble codificación, un cambio de catálogo tras el cual la noradrenalina pierde su código ATC, cirugías sin marcas de tiempo); cada una se puede desactivar. No reproduce los huecos de carga del circuito de producción.

### Simulador textual (informes clínicos)

La tabla `clinical_reports_gestor` contiene informes en español de seis tipos (alta, quirúrgico, imagen, valoración inicial, consulta y notas de evolución). Para cada informe se construye una ficha de hechos a partir de las tablas sintéticas, limitada a lo que se sabía en la fecha del informe (por ejemplo, un informe quirúrgico no ve nada posterior al final de la intervención). Se envía a un modelo de lenguaje (los informes versionados se generaron con la API de deepseek-flash) un prompt con la ficha y un perfil de estilo agregado (modificable para adaptarse al sistema objetivo), y la respuesta se normaliza a las secciones esperadas.&#32;

El conector del modelo es intercambiable: sirve cualquier modelo detrás de una API compatible con la de OpenAI, en la nube o en un servidor local (vLLM, Ollama, llama.cpp o LM Studio), que mantiene los prompts dentro de la institución. Todos los conectores reciben los mismos prompts auditados y pasan la misma auditoría de la respuesta. Dos auditorías bloquean las fugas: una antes de enviar el prompt y otra antes de guardar la respuesta (identificadores personales, nombres tras un tratamiento, direcciones, fechas de nacimiento, solapamiento de n-gramas con los documentos semilla, cifras no respaldadas, contradicciones de sexo y de fallecimiento).&#32;

El perfil de estilo se calcula localmente a partir de informes semilla desidentificados y solo publica estadísticas sobre al menos 5 documentos (cuantiles de longitud redondeados, longitud media de frase y abreviaturas clínicas de una lista permitida); ningún texto de las semillas llega al modelo ni al repositorio. Cada informe queda trazado hasta su prompt, sus hashes, el modelo, la versión de la plantilla y las filas de origen. El texto versionado en esta versión publicada (7.830 informes de 1.566 pacientes) se comprobaron en la construcción frente a las tablas actuales.

### Validación

Tras la generación, un validador comprueba cada fichero frente al esquema (cabeceras, tipos, validez de las fechas, rangos de enteros), las claves primarias y foráneas, la coherencia paciente–episodio, el orden temporal de 12 pares inicio/fin, que los movimientos queden dentro de su nivel asistencial y su episodio, un único diagnóstico principal por ingreso, los vínculos de tratamientos, cirugías, antibiogramas y anatomía patológica, la ausencia de actividad antes del nacimiento o después de la muerte, y la plausibilidad de los rangos de laboratorio, peso y edad. Cualquier error hace fallar la construcción de la imagen. El conjunto por defecto valida con 0 errores y 0 avisos.&#32;

Cuando el documento de contexto describe otra base de datos, se aplica en su lugar una comprobación estructural: tipos, unicidad de las claves primarias simples y existencia de los valores enlazados con \`ref\` y \`parent\`.

### Vocabularios y terminología simulada

Los parámetros de laboratorio toman su código local, su descripción y su código LOINC [\[12\]](https://doi.org/10.1373/49.4.624) del diccionario de laboratorio del hospital, que también se publica completo como la tabla `dic_lab_loinc` (5.114 filas). El contenido de SNOMED CT no se redistribuye: la lista de problemas y los diagnósticos de anatomía patológica llevan identificadores sintéticos construidos con la estructura de un SCTID (identificador de elemento, un espacio de nombres ficticio 9999999, partición 10 y dígito de control de Verhoeff) [\[13\]](https://docs.snomed.org/snomed-ct-specifications/snomed-ct-release-file-specification/snomed-ct-identifiers/6.2-sctid-representation), [\[14\]](https://ir.cwi.nl/pub/13045). Validan como SCTID pero no son conceptos de SNOMED CT. Los códigos CIE-10, ATC y GRD que usa el simulador son un conjunto ilustrativo reducido.

### El documento de contexto como especificación

El documento de contexto es a la vez la documentación que lee una persona o un agente SQL y la especificación completa del generador. Cada tabla de su capítulo `## Tables` lleva tres elementos que el generador lee: la tabla de columnas con una quinta columna `Synthetic` (la regla de cada columna), una línea `**Synthetic table:**` (cuántas filas tiene la tabla y de qué tabla padre cuelgan) y unas filas de ejemplo. En el documento de DataNex, las filas de ejemplo se tomaron de la salida sintética de FakeNex.

| Elemento | Ejemplos |
| --- | --- |
| Reglas de columna | `seq`, `enum(URG:59\|MIN:7\|…)`, `int(a..b)`, `float(a..b, d)`, `normal(media, de)`, `date(a..b)`, `timestamp(a..b)`, `after(extrac_date, 0..6 h)`, `pattern(LAB####)`, `examples`, `parent(columna)`, `ref(tabla.columna)`, `null`, `sim` |
| Modificadores | `null=p`, `min=x`, `max=x`, `unique` |
| Directivas de tabla | `rows=N`, `rows=patients`, `rows=per(care_levels, 9..64, p=0.786)`, `sim(tabla)` |

FakeNex puede rellenar las tablas de dos maneras:

- **Motor `auto` (por defecto).** El simulador clínico rellena las tablas y columnas de DataNex; las reglas del documento solo rellenan las tablas o columnas nuevas o renombradas.
- **Motor `generic`.** Toda la base se genera a partir de las reglas, sin el simulador.

En el documento de DataNex cada regla se escribe como `sim or <regla>`: con `auto` manda el simulador y con `generic` se aplica la regla. Por eso el documento basta por sí solo para generar una base completa con la estructura deseada. Las reglas usan un generador aleatorio propio, derivado de la semilla, así que no alteran la salida del simulador: con el documento de DataNex, la salida por defecto es idéntica byte a byte a la de la versión sin reglas.

Para describir otra base de datos basta con reescribir ese capítulo y volver a generar, sin cambiar el código. La herramienta `python -m datanex_fake.describe` redacta un borrador de las directivas y las reglas a partir de extractos CSV de la base que se quiere describir. Aplica control de revelación: los rangos son percentiles (p1–p99) y nunca el mínimo y el máximo, un `enum` solo incluye valores observados al menos 10 veces, y no copia texto libre ni filas. El borrador debe revisarse antes de publicar el documento. La guía completa está en `docs/CONTEXT_SPEC.md`.

### Servicio de consulta y completado de cohortes

Los apartados anteriores describen el sistema de simulación, que construye la base inicial antes de desplegarla. Este describe el sistema de autocompletado en línea: con el servicio en marcha, cuando una consulta selecciona menos de 10 pacientes, los mismos generadores crean pacientes nuevos que la cumplen y los añaden a la base antes de responder. El segundo diagrama del inicio de Métodos resume este flujo.

Una base sintética fija no contiene muchas de las cohortes que seleccionan las consultas realistas, y esas consultas devuelven resultados vacíos que no dicen nada sobre ellas. FakeNex lo resuelve con la generación de datos dirigida por la consulta, un principio de la investigación en bases de datos: QAGen construye una base de prueba para cada consulta de modo que produzca los resultados intermedios deseados [\[15\]](https://doi.org/10.1145/1247480.1247520), y XData genera datos que distinguen una consulta de sus mutaciones probables, aplicado a la corrección de consultas SQL de estudiantes [\[16\]](https://doi.org/10.1007/s00778-015-0395-0). FakeNex lo aplica a un simulador clínico: los pacientes que genera para una consulta son trayectorias clínicamente coherentes, no tuplas construidas solo para cumplir unos predicados.

El completado de cohortes se ejecuta en esa misma capa. La consulta se analiza con sqlglot y se extraen los filtros de las cláusulas `WHERE` y `JOIN ... ON` por instancia de tabla, incluidas edades, duraciones, ramas `OR`, `UNION`/`INTERSECT` y negaciones (`NOT EXISTS`, `NOT IN`, anti-joins, `NOT LIKE`). Una sonda cuenta los pacientes que cumplen; si son menos de 10, se generan hasta 10 con el mismo simulador: se elige el módulo que ya cumple más filtros, los valores que faltan se fuerzan en filas de ese paciente, las filas prohibidas se eliminan junto con sus dependientes y se descartan los pacientes que quedan incoherentes. Los filtros imposibles o inverosímiles (fechas futuras, edades por encima de 120 años, valores fisiológicamente imposibles, diagnósticos incompatibles con el sexo o la edad) no generan nada. Cada lote se escribe de forma atómica como ficheros Parquet adicionales con identificadores iguales o superiores a 1.000.000.000, y a continuación se ejecuta la consulta del usuario sin cambios. El completado se puede desactivar, y la base original siempre se recupera excluyendo esos identificadores.&#32;

Si la imagen se construye con un documento de contexto que no es el de DataNex, el completado sigue activo pero usa las reglas del documento en lugar del simulador clínico. Hace de "paciente" la tabla raíz del documento: la que tiene `rows=patients` o, si no hay ninguna, la primera tabla sin padre con clave primaria de una columna. Con menos de 10 entidades de esa tabla, el motor de reglas genera un lote pequeño en el que cada tabla del camino hasta las tablas filtradas tiene al menos una fila por padre, y fija con el mismo resolutor de filtros los valores filtrados de una fila por tabla, siempre dentro de la misma cadena de padres para que los JOIN por las claves compartidas sigan funcionando.&#32;

Los identificadores se desplazan a partir de 1.000.000.000, las referencias a diccionarios se toman de valores ya presentes en el almacén y el lote se escribe de forma atómica. No se generan casos para negaciones (`NOT EXISTS`, `NOT IN` con subconsulta, `EXCEPT`), duraciones entre fechas, filtros sobre identificadores ni filtros sobre tablas que no cuelgan de la raíz.

El simulador textual también se adapta a otro centro. En su documento, cada columna de texto libre lleva la regla `llm` y su descripción es la instrucción, escrita en el idioma en que se quiere el texto. El generador deja esas columnas vacías y `python -m datanex_fake.text.generic` las rellena con cualquiera de los conectores de modelo. La ficha de hechos de cada fila sale de las tablas generadas para ese centro: la fila de la entidad raíz y todas las filas que cuelgan de ella hasta la fecha de la fila, etiquetadas con las descripciones de columna del documento y sin identificadores. La auditoría de fugas se aplica igual (patrones de datos personales y, con semillas propias, solapamiento de n-gramas); las comprobaciones clínicas de sexo y fallecimiento son propias de la base original y no se aplican.

## Descripción del contenido

El proyecto es una única carpeta (unos 44 MB) con el código fuente, los diccionarios de DataNex, la documentación del esquema y el texto sintético versionado; los datos tabulares se regeneran a partir de ella.

| Ruta | Contenido |
| --- | --- |
| `README.md` | Visión general, uso, decisiones y límites |
| `LICENSE`, `THIRD_PARTY_NOTICES.md` | Licencia MIT (Hospital Clínic de Barcelona); terminologías y software de terceros |
| `requirements.txt` | Versiones exactas de numpy, pandas, pyarrow y sqlglot |
| `context_2026-``1``1``.txt` | Documentación del esquema de DataNex (31 tablas) y especificación de la generación (reglas por columna, directivas por tabla y filas de ejemplo sintéticas), leída en cada ejecución; sin volúmenes de producción |
| `datanex_fake/` | Simulador tabular, motor de reglas del documento de contexto, redactor de reglas, validador, exportación a Parquet, comprobación del servicio e identificadores SNOMED CT simulados |
| `datanex_fake/text/` | Flujo de generación de informes (fichas de hechos, prompts, conectores con el LLM, auditoría) |
| `dicc/` | 42 diccionarios código → descripción de DataNex (laboratorio con LOINC, constantes, fármacos, vías, microbiología, antibióticos, unidades, prestaciones, formularios, cirugía, procedimientos, diagnósticos CIE, etiquetas) |
| `data/text/` | 7.830 informes sintéticos, sus registros de auditoría y el manifiesto de la ejecución |
| `data/style_profile.json`, `data/expected_row_counts.json` | Estadísticas agregadas de estilo; recuentos de filas esperados del conjunto por defecto |
| `runtime/` | Lanzador del contenedor, capa de compatibilidad SQL y completado de cohortes (`cohort.py`, `grow.py`, `predicates.py`) |
| `trino/` | Configuración de Trino (reglas de solo lectura, grupos de recursos) y script de construcción del metastore |
| `tools/fakenex_query.py` | Cliente de consultas en un solo fichero, solo con la biblioteca estándar; script de mantenimiento que actualiza las filas de ejemplo del documento |
| `jupyter/` | Script de arranque y notebook de ejemplo del JupyterLab opcional |
| `docs/` | `ARCHITECTURE.md` (funcionamiento interno), `CONNECT.md` (clientes), `SKILL.md` (guía para agentes LLM), CONTEXT\_SPEC.md (cómo escribir el documento de contexto para otra base de datos) |
| `tests/` | 367 tests unitarios |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | Imagen, ejecución local, integración continua |

**Puntos de entrada**

| Orden | Para qué sirve |
| --- | --- |
| `python -m datanex_fake --patients 2000 --seed 42 --out out` | Generar y validar los datos tabulares |
| `python -m datanex_fake --context mi_hospital.md --engine generic --out out_mine` | Generar otra base de datos a partir de un documento de contexto reescrito (sin el simulador clínico con generic) |
| `python -m datanex_fake.describe --context mi_hospital.md --data extractos/ --write` | Redactar un borrador de las reglas a partir de extractos CSV (revisar antes de publicar) |
| `python -m datanex_fake.text --data out --out out_text ...` | Generar los informes de texto (DeepSeek por defecto, cualquier servidor compatible con OpenAI con --backend openai, o el conector `mock` sin red) |
| `python -m datanex_fake.trino_export --data out --out exp` | Convertir a Parquet y DDL, comprobando el texto versionado |
| `docker compose up -d --build` | Construir y arrancar el servicio Trino de solo lectura en el puerto 8080 |
| `python -m datanex_fake.trino_check` | Comprobar recuentos, tipos, patrones de Athena y control de acceso de un servicio en marcha |
| `python tools/fakenex_query.py "SELECT ..."` | Consultar el servicio desde cualquier máquina |
| `python -m unittest discover -s tests` | Ejecutar los tests (`FULL=1` añade la reproducibilidad completa) |

**Entradas:** el documento del esquema, los diccionarios y las opciones del generador (número de pacientes, semilla, periodo, factor de tasas, anomalías). La fase de texto necesita además un modelo de lenguaje: una clave de API de DeepSeek o de otro proveedor compatible con OpenAI, o un servidor local, que no necesita clave; o bien el conector `mock`. **Salidas:** un CSV en UTF-8 por tabla más un manifiesto (unos 169 MB para los 2.133 pacientes por defecto), ficheros Parquet y DDL, y los ficheros JSONL de informes.

**Hardware.** Generar y validar el conjunto por defecto tarda unos 30 s con 2 núcleos y 7 GB de RAM; la batería completa de tests tarda unos 80 s. El servicio necesita al menos 2 GB de RAM (alrededor de 1 GB para Trino), o 4 GB con JupyterLab, y la construcción de la imagen descarga alrededor de 1 GB.

### Servicio desplegado: endpoints, Jupyter y guías para agentes

El contenedor publica un único puerto HTTPS (fakenex.sliplane.app en el despliegue de referencia, o http://localhost:8080 en local). El acceso SQL es anónimo: cada usuario se identifica con un nombre libre en la cabecera X-Trino-User, sin contraseña.

| Ruta | Método | Qué devuelve |
| --- | --- | --- |
| `/v1/statement` | POST | Ejecuta una consulta SQL (dialecto de Athena) en el catálogo `awsdatacatalog`, esquema `datascope_gestor_prod`; pasa por el proxy SQL (reescritura de `UNNEST` y completado de cohortes). Devuelve la primera página de resultados y un `nextUri` |
| `nextUri` (bajo `/v1/statement/...`) | GET / DELETE | Páginas siguientes de resultados / cancelar la consulta |
| `/v1/info` | GET | Estado del servidor (`ACTIVE` o arrancando), para comprobar que está en marcha |
| `/context` | GET | Diccionario de datos en texto: una nota sobre el entorno más el documento de contexto completo (esquema, reglas y patrones SQL), listo para dárselo a un LLM |
| `/tool` | GET | Cliente de consultas en un solo fichero de Python (`fakenex_query.py`, solo biblioteca estándar), pensado para agentes |
| `/guide` | GET | Guía de conexión (`docs/CONNECT.md`): pandas, SQLAlchemy, `%%sql`, API REST, VSCode, agentes LLM y problemas frecuentes |
| `/` | GET | Página de inicio con estos enlaces, o redirección a JupyterLab si está activo |
| `/jupyter` | GET | JupyterLab con contraseña (solo si está activo) |

Las cabeceras de respuesta `X-FakeNex-Generated-Cases` y `X-FakeNex-Notice` informan de cuántos pacientes añadió el completado de cohortes y de si un límite lo impidió. Todo es de solo lectura: `CREATE`, `INSERT`, `DELETE` o `SET SESSION` devuelven "Access Denied". Cada consulta tiene límites de 384 MB y 10 minutos, con 4 consultas simultáneas en total.

**JupyterLab.** El mismo contenedor puede servir un JupyterLab en `/jupyter`, ya conectado a Trino: trae la función `q("SELECT ...")`, que devuelve un DataFrame de pandas, la magia `%%sql` y un notebook de ejemplo (`00_getting_started.ipynb`). Solo arranca si quien despliega fija `DEBUG=true` y una contraseña `JUPYTER_PASSWORD` de al menos 12 caracteres; la contraseña no se publica. Está activo en el despliegue actual.

**Guías para agentes.** Un agente LLM (Claude Code, Codex u otros) necesita tres cosas, todas públicas: el diccionario de datos (`/context`), el cliente (`/tool`) y la guía de conexión (`/guide`). El repositorio incluye además `docs/SKILL.md`, una guía en formato de skill para agentes. Explica cómo conectarse y las reglas SQL imprescindibles, trae pruebas con resultados esperados y obliga al agente a ejecutar de verdad las consultas contra la API, o a pedir permiso de red si no puede, en lugar de inventar resultados.

## Notas de uso

Se instalan las dependencias exactas (`pip install -r requirements.txt`, Python 3.11 o superior) y se genera con `python -m datanex_fake --patients 2000 --seed 42 --out out`; o bien se construye el servicio con `docker compose up -d --build` y se conecta cualquier cliente de Trino al catálogo `awsdatacatalog`, esquema `datascope_gestor_prod`. `docs/CONNECT.md` incluye ejemplos para pandas, SQLAlchemy, JDBC, la API REST y agentes LLM.

### Potencial de uso

- **Preparar colaboraciones con el Hospital Clínic.** Un grupo externo escribe y depura sobre FakeNex sus consultas, pipelines o modelos con la estructura exacta de DataNex; dentro de una colaboración acordada, ese código se ejecuta después sobre los datos reales en el hospital, sin que los datos salgan de él.
- **Desarrollo interno.** Prueba de consultas SQL, cuadros de mando y procesos de extracción escritos para DataNex antes de ejecutarlos con datos de producción.
- **Agentes y lenguaje natural a SQL.** Entrenamiento, práctica y evaluación de sistemas text-to-SQL y speech-to-SQL y de agentes sobre un esquema hospitalario distinto de MIMIC, con vocabulario clínico en castellano y catalán y trampas reales de calidad de datos; FakeNex ya es la base de una comparación interna entre benchmarks text-to-SQL escritos por personas y generados automáticamente para DataNex.
- **Docencia** de SQL y de gestión de datos clínicos con una base de datos que se comporta como el almacén de producción; en el hospital ya se usa para formar a médicos e investigadores en DataNex sin exponer datos de pacientes.
- **Métodos multicéntricos.** Prueba de métodos que despliegan modelos como SQL dentro del almacén, o que consultan varios hospitales con el mismo esquema.
- **Plantilla para otros hospitales.** El esquema y las reglas de generación viven en un único documento de contexto: otro hospital puede reescribirlo para su almacén (con \`describe\` como punto de partida) y generar una base sintética con su estructura sin cambiar el código.

### Limitaciones conocidas

- Las proporciones, incidencias y desenlaces son plausibles pero no imitan a ningún hospital; FakeNex no debe usarse para estimar prevalencias, efectos ni rendimiento sobre pacientes reales.
- Los códigos que usa el simulador fuera del diccionario de laboratorio (CIE-10, CIE-10-PCS, ATC, GRD y códigos locales) son un subconjunto ilustrativo; los códigos SNOMED CT son simulados y no se pueden mapear a SNOMED CT por problemas de propiedad intelectual.
- Las dosis no se validan, y la calidad del texto clínico solo se comprueba con una auditoría automática de formato, fugas y coherencia con las tablas.
- El sistema base no reproduce los huecos de carga de DataNex en producción.
- Con el motor genérico, las reglas describen cada columna por separado más tres vínculos (`parent`, `ref`, `after`): no hay coherencia clínica entre columnas (un código y su descripción se sortean por separado, y las frecuencias no dependen de la edad ni del sexo). Esa coherencia solo la aporta el simulador.
- El redactor de reglas aplica control de revelación, pero no garantiza el anonimato si se ejecuta sobre extractos reales; las reglas deben revisarse antes de publicar el documento.
- Como cualquier base sintética fija, el conjunto por defecto no contiene muchas de las cohortes que seleccionan las consultas realistas, que devolverían resultados vacíos. El completado de cohortes lo mitiga (véase Métodos), pero solo cuando la consulta devuelve menos de 10 pacientes y sus filtros son verosímiles.
- El completado de cohortes modifica la base mientras el servicio está en marcha: los recuentos crecen con el uso. Para benchmarks reproducibles hay que desactivarlo (`FAKENEX_COMPLETE=false`) o excluir `patient_ref ≥ 1000000000`, para que la respuesta de referencia no dependa del orden en que se lanzaron las consultas.
- El servicio no tiene autenticación; quien lo despliegue debe restringir el acceso de red si lo necesita.
- El texto versionado lo generó un LLM externo (DeepSeek), y solo se ha revisado esa salida. Regenerarlo, con DeepSeek, con otro modelo compatible con OpenAI o con uno local, produce un texto distinto, y la calidad depende del modelo elegido.

## Notas de versión

No son necesarias en la primera versión (1.0.0).

## Ética

FakeNex no contiene datos de pacientes, y su publicación fue autorizada por el departamento de Informática Clínica del Hospital Clínic de Barcelona.

- **Datos tabulares:** los produce un simulador basado en reglas. Ningún modelo, distribución o registro se ajustó a datos de pacientes ni se copió de ellos; los parámetros son aproximaciones clínicas elegidas por los autores.
- **Diccionarios** (`dicc/`): son las tablas de códigos locales de DataNex (códigos y descripciones), no registros. Antes de publicarlos se retiraron las terminologías de terceros sujetas a licencia (descripciones de SNOMED CT, el índice ATC y los catálogos SNOMED y ACR del diccionario de diagnósticos) y una lista de identificadores de muestras de anatomía patológica.
- **Documentación del esquema:** ya es pública en la documentación del hospital; en la copia publicada se eliminaron los volúmenes agregados de producción que citaba (recuentos de pacientes, filas e informes).
- **Informes de texto:** los redactó un LLM externo solo a partir de hechos sintéticos. El perfil de estilo se calculó localmente a partir de 15 informes semilla desidentificados; solo se enviaron estadísticas agregadas sobre al menos 5 documentos y abreviaturas clínicas de una lista permitida, y el texto de las semillas nunca salió de la máquina local ni se incluye.&#32;

**Beneficios.** Investigadores y desarrolladores ajenos al hospital pueden construir y probar herramientas para el esquema real de DataNex sin solicitar acceso a datos, y preparar así colaboraciones en las que el código, y no los datos, es lo que viaja, y el personal del hospital puede ensayar consultas antes de ejecutarlas con datos de producción.

**Riesgos y mitigación.** Los resultados sintéticos podrían confundirse con evidencia real: toda la documentación indica que los datos son sintéticos y no sirven para inferencia clínica, y los identificadores generados están marcados. Los códigos simulados podrían confundirse con terminología real: los identificadores SNOMED CT usan un espacio de nombres ficticio y así se documenta. El servicio público podría usarse para generar carga: es de solo lectura y tiene límites por consulta y por usuario.

## Agradecimientos

Agradecemos al Programa de Transformación Digital e Inteligencia Artificial del Hospital Clínic de Barcelona el acceso a la documentación y los diccionarios de DataNex y la autorización para publicarlos.

## Conflictos de interés

Los autores declaran no tener conflictos de interés.

## Referencias

Se mantienen en inglés y en formato APA, igual que en la versión que se envía, numeradas por orden de primera aparición en el texto.

1. Amazon Web Services. (n.d.). *Athena engine version 3*. Amazon Athena User Guide. Retrieved November 20, 2026, from <https://docs.aws.amazon.com/athena/latest/ug/engine-versions-reference-0003.html>
2. Trino Software Foundation. (n.d.). *Trino documentation*. Retrieved November 20, 2026, from <https://trino.io/docs/current/>
3. Johnson, A. E. W., Bulgarelli, L., Shen, L., Gayles, A., Shammout, A., Horng, S., Pollard, T. J., Hao, S., Moody, B., Gow, B., Lehman, L. H., Celi, L. A., & Mark, R. G. (2023). MIMIC-IV, a freely accessible electronic health record dataset. *Scientific Data, 10*, Article 1. <https://doi.org/10.1038/s41597-022-01899-x>
4. Pollard, T., Moody, B. E., Lehman, L.-W. H., Gow, B. J., Fernandes, C., Xie, C., Johnson, A., Mark, R. G., & Heldt, T. (2026). PhysioNet as a global platform for biomedical research. *Nature Health, 1*(8), 792–795. <https://doi.org/10.1038/s44360-026-00096-z>
5. Wang, P., Shi, T., & Reddy, C. K. (2020). Text-to-SQL generation for question answering on electronic medical records. In *Proceedings of The Web Conference 2020* (pp. 350–361). ACM. <https://doi.org/10.1145/3366423.3380120>
6. Lee, G., Hwang, H., Bae, S., Kwon, Y., Shin, W., Yang, S., Seo, M., Kim, J.-Y., & Choi, E. (2022). EHRSQL: A practical text-to-SQL benchmark for electronic health records. In *Advances in Neural Information Processing Systems 35 (NeurIPS 2022), Datasets and Benchmarks Track* (pp. 15589–15601). <https://proceedings.neurips.cc/paper_files/paper/2022/hash/643e347250cf9289e5a2a6c1ed5ee42e-Abstract.html>
7. Lee, G., Kweon, S., Bae, S., & Choi, E. (2024). Overview of the EHRSQL 2024 shared task on reliable text-to-SQL modeling on electronic health records. In *Proceedings of the 6th Clinical Natural Language Processing Workshop* (pp. 644–654). Association for Computational Linguistics. <https://doi.org/10.18653/v1/2024.clinicalnlp-1.62>
8. Al Attrach, R., Moreira, P., Fani, R., Umeton, R., Fiske, A., & Celi, L. A. (2025). *M3: Conversational LLMs simplify secure clinical data access, understanding, and analysis* (arXiv:2507.01053). arXiv. <https://doi.org/10.48550/arXiv.2507.01053>
9. Seoul National University Hospital Innovative Medical Technology Research Institute. (n.d.). *서울대학교병원 혁신의료기술연구소* \[SNUH Innovative Medical Technology Research Institute\] \[Brochure\]. Retrieved November 20, 2026, from <https://simtri.snuh.org/static/site/download/SIMTRI.pdf>
10. Walonoski, J., Kramer, M., Nichols, J., Quina, A., Moesel, C., Hall, D., Duffett, C., Dube, K., Gallagher, T., & McLachlan, S. (2018). Synthea: An approach, method, and software mechanism for generating synthetic patients and the synthetic electronic health care record. *Journal of the American Medical Informatics Association, 25*(3), 230–238. <https://doi.org/10.1093/jamia/ocx079>
11. Gompertz, B. (1825). On the nature of the function expressive of the law of human mortality, and on a new mode of determining the value of life contingencies. *Philosophical Transactions of the Royal Society of London, 115*, 513–583. <https://doi.org/10.1098/rstl.1825.0026>
12. McDonald, C. J., Huff, S. M., Suico, J. G., Hill, G., Leavelle, D., Aller, R., Forrey, A., Mercer, K., DeMoor, G., Hook, J., Williams, W., Case, J., & Maloney, P. (2003). LOINC, a universal standard for identifying laboratory observations: A 5-year update. *Clinical Chemistry, 49*(4), 624–633. <https://doi.org/10.1373/49.4.624>
13. SNOMED International. (n.d.). *SCTID representation*. SNOMED CT Release File Specification. Retrieved November 20, 2026, from <https://docs.snomed.org/snomed-ct-specifications/snomed-ct-release-file-specification/snomed-ct-identifiers/6.2-sctid-representation>
14. Verhoeff, J. (1969). *Error detecting decimal codes* (Mathematical Centre Tracts, No. 29). Mathematisch Centrum. <https://ir.cwi.nl/pub/13045>
15. Binnig, C., Kossmann, D., Lo, E., & Özsu, M. T. (2007). QAGen: Generating query-aware test databases. In *Proceedings of the 2007 ACM SIGMOD International Conference on Management of Data* (pp. 341–352). ACM. <https://doi.org/10.1145/1247480.1247520>
16. Chandra, B., Chawda, B., Kar, B., Reddy, K. V. M., Shah, S., & Sudarshan, S. (2015). Data generation for testing and grading SQL queries. *The VLDB Journal, 24*(6), 731–755. <https://doi.org/10.1007/s00778-015-0395-0>
