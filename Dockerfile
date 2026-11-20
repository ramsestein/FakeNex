# syntax=docker/dockerfile:1
# DataNex synthetic warehouse on a minimal Trino ("Athena-like"). Single self-contained image: Sliplane / any Docker host can build it from
# this repo. Stage 1 generates the tabular data, stage 2 builds the Hive file metastore over Parquet, stage 3 is the runtime.
#
# Only stage 3 ends up in the published image; stages 1 and 2 (their pip caches, CSV files, the full official Trino image, the
# data/text audit files) are discarded after their outputs are copied. Every COPY names explicit paths, so nothing else of the
# build context (for example .env or docs_seed/, which .dockerignore also excludes) can reach any stage.
# Reproducibility: the Python packages shared by the generator, the tests and the cohort growth (requirements.txt) are pinned to
# exact versions and installed in both Python stages, and the Jupyter-only packages are pinned or bounded to one major version.
# The base images are still referenced by tag (python:3.11-slim, trinodb/trino:483, python:3.11-slim-trixie, caddy:2), not by
# digest, so their OS packages (and Caddy's 2.x release) can differ between two builds of the same commit.

# ---------------------------------------------------------------- 1. data generation (deterministic: seed 42)
FROM python:3.11-slim AS gen
WORKDIR /app
# Generator dependencies (numpy, pandas, pyarrow, sqlglot; exact versions). Installed first so the layer is cached across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# The generator package, the DataNex dictionaries it reads, the schema source of truth and the versioned clinical text.
COPY datanex_fake datanex_fake
COPY dicc dicc
COPY context_2026-09-09.txt .
COPY data/text data/text
# Simulate 2000 initial patients with seed 42 and write one CSV per tabular table. The CLI also runs datanex_fake/validate.py
# and exits with status 1 when the validator reports errors, which fails the build here.
RUN python -m datanex_fake --patients 2000 --seed 42 --out /gen/csv
# CSV + data/text/clinical_reports_gestor.jsonl -> one Parquet file per table, ddl.sql and row_counts.json. It first checks that the
# versioned text belongs to these tabular data (check_text_refs) and aborts the build if not.
RUN python -m datanex_fake.trino_export --context context_2026-09-09.txt --data /gen/csv --text data/text --out /gen/trino
# plain-text files served publicly by the proxy: /tool (query client), /context (data dictionary + environment note), /guide
COPY runtime/context_header.txt runtime/context_header.txt
COPY tools/fakenex_query.py tools/fakenex_query.py
COPY docs/CONNECT.md docs/CONNECT.md
# /context = environment note + the context file unchanged; /tool = the client verbatim; /guide = docs/CONNECT.md verbatim
# (whatever that file contains is published without authentication, Jupyter section included).
RUN mkdir -p /gen/public && cat runtime/context_header.txt context_2026-09-09.txt > /gen/public/context.txt \
    && cp tools/fakenex_query.py /gen/public/tool.txt && cp docs/CONNECT.md /gen/public/guide.txt

# ---------------------------------------------------------------- 2. slim Trino + metastore (official image used only as a jar source)
FROM trinodb/trino:483 AS build
# Root is needed to write /opt, /data and /tmp/etc in this throw-away stage.
USER root
COPY trino/etc /tmp/etc
COPY trino/build-metastore.sh /tmp/build-metastore.sh
# Strip CR characters so a Windows checkout with CRLF line endings still yields valid properties/JSON files and a runnable script.
RUN find /tmp/etc -type f -exec sed -i 's/\r$//' {} + && sed -i 's/\r$//' /tmp/build-metastore.sh
# Build a reduced Java runtime with jlink from the JDK shipped in the official image. The JDK is found through JAVA_HOME (set by
# the official image) or, failing that, as the first /usr/lib/jvm/*/bin/jlink, so a Trino image with another JDK build still works;
# the step fails with a message if there is none. Only the modules Trino and its Hive connector need are kept; debug attributes,
# man pages and headers are dropped. jdk.incubator.vector matches --add-modules=jdk.incubator.vector in runtime/launch.py and
# trino/build-metastore.sh.
RUN for j in "${JAVA_HOME:-/nonexistent}/bin/jlink" /usr/lib/jvm/*/bin/jlink; do [ -x "$j" ] && break; done; \
    [ -x "$j" ] || { echo "jlink not found (JAVA_HOME=${JAVA_HOME:-unset}, /usr/lib/jvm)" >&2; exit 1; }; \
    echo "using $j"; "$j" --add-modules java.base,java.logging,java.management,java.naming,java.security.jgss,java.security.sasl,java.sql,java.xml,java.xml.crypto,java.instrument,java.net.http,java.prefs,java.compiler,java.rmi,java.scripting,java.transaction.xa,java.management.rmi,jdk.incubator.vector,jdk.unsupported,jdk.management,jdk.management.agent,jdk.zipfs,jdk.crypto.ec,jdk.net,jdk.naming.dns,jdk.security.auth,jdk.attach --strip-java-debug-attributes --no-man-pages --no-header-files --compress=zip-9 --output /opt/jre
# Keep only Trino's core libraries, the Hive connector and the resource-group managers (the official image ships every connector,
# about 2.4 GB); the CLI is an executable jar, copied for build-metastore.sh and for "docker exec" sessions at runtime.
RUN mkdir -p /opt/trino/plugin && cp -r /usr/lib/trino/lib /opt/trino/lib && cp -r /usr/lib/trino/plugin/hive /opt/trino/plugin/hive && cp -r /usr/lib/trino/plugin/resource-group-managers /opt/trino/plugin/resource-group-managers && cp /usr/bin/trino /opt/trino-cli.jar
# The file-based resource-group manager is used; the JDBC drivers of the database-backed manager are not needed.
RUN cd /opt/trino/plugin/resource-group-managers && rm -f *ojdbc* *mysql* *postgresql*
# Drop native libraries for other operating systems and CPU architectures (the image is built and run on linux/amd64; on an ARM
# host these deletions would also remove the aarch64 natives) and the brotli codec.
RUN cd /opt/trino && rm -f lib/*osx* lib/*windows* lib/*aarch* lib/*riscv* lib/*macos* lib/*kqueue* lib/*brotli* plugin/hive/*osx* plugin/hive/*windows* plugin/hive/*aarch* plugin/hive/*riscv* plugin/hive/*macos* plugin/hive/*kqueue*
# Drop the cloud object-store file systems, Alluxio caching and their client SDKs: the warehouse is on the local disk (file://).
RUN cd /opt/trino/plugin/hive && rm -f *filesystem-gcs* *filesystem-azure* *filesystem-s3* *filesystem-cache-alluxio* *alluxio* *rocksdb* *grpc* *opencensus* *awssdk* *com.google.api* *com.google.cloud* *com.azure* *quic* *conscrypt*
# The Parquet warehouse at the path the DDL's external_location values point to (file:///data/warehouse/datascope_gestor_prod/...).
COPY --from=gen /gen/trino/warehouse /data/warehouse
COPY --from=gen /gen/trino/ddl.sql /tmp/ddl.sql
# Whether the warehouse is the DataNex model (read by runtime/launch.py to switch the cohort completion off otherwise).
COPY --from=gen /gen/trino/spec.json /data/spec.json
# Start a temporary Trino without access control, run the DDL and stop: produces the file metastore in /data/metastore.
RUN bash /tmp/build-metastore.sh

# ---------------------------------------------------------------- 3. runtime: Caddy (public) -> Trino (/) and JupyterLab (/jupyter, only if DEBUG=true)
# Python base on Debian 13 (glibc is new enough for the jlinked JRE, which was built on a newer distro than bookworm).
# This is a regular Debian "slim" image (shell, apt, pip), not a distroless one.
FROM python:3.11-slim-trixie
# No pip cache in the image, no pip self-update check, unbuffered stdout so launch.py's log lines appear immediately.
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1
# Runtime Python packages:
#   requirements.txt (numpy, pandas, pyarrow, sqlglot at the exact versions of stage 1 and of the CI tests)  for the cohort growth
#     (runtime/cohort.py, grow.py, predicates.py and datanex_fake), so the patients added at runtime come from the same library
#     versions as the base data, and a new sqlglot release cannot silently switch the growth off (cohort.py catches its errors);
#   jupyterlab, trino[sqlalchemy], sqlalchemy, matplotlib, jupysql  for the optional JupyterLab (DEBUG=true): sqlalchemy and
#     matplotlib pinned, the other three bounded to their current major version (no offline way to choose exact releases).
# They are installed even when Jupyter stays off.
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt "jupyterlab>=4.2,<5" "trino[sqlalchemy]>=0.330,<0.400" "sqlalchemy==2.0.44" "matplotlib==3.10.7" "jupysql>=0.10,<0.12" \
    && rm /tmp/requirements.txt
# Hide JupyterLab's news/announcements prompt (JupyterLab 4.x plugin id; written to the sys-prefix page_config.json). A failure
# fails the build, so a renamed plugin is noticed instead of the setting silently not applying.
RUN jupyter labextension disable "@jupyterlab/apputils-extension:announcements"
# Unprivileged user "app" (uid 65532, no login shell) that runs every process: launch.py, Caddy, Trino, the shim and Jupyter.
# /home/app/work is Jupyter's root directory; the IPython startup directory receives jupyter/startup.py below.
RUN useradd -m -u 65532 -s /usr/sbin/nologin app && mkdir -p /home/app/work /home/app/.ipython/profile_default/startup && chown -R 65532:65532 /home/app
# Caddy binary from the official image (tag caddy:2, i.e. the newest 2.x at build time): the public HTTP front end.
COPY --from=caddy:2 /usr/bin/caddy /usr/local/bin/caddy
# Reduced JRE, Trino libraries/plugins and the CLI from stage 2 (owned by root: read-only for the app user).
COPY --from=build /opt/jre /opt/jre
COPY --from=build /opt/trino /opt/trino
COPY --from=build /opt/trino-cli.jar /opt/trino-cli.jar
# The CR-stripped Trino configuration (config, catalog, rules.json, resource groups, log levels), owned by root.
COPY --from=build /tmp/etc /etc/trino
# Trino reads etc/resource-groups.properties relative to its working directory (WORKDIR /opt/trino below), so it goes here too.
COPY --from=build /tmp/etc/resource-groups.properties /opt/trino/etc/resource-groups.properties
# Warehouse + metastore, owned by the app user because the cohort growth (runtime/grow.py) appends Parquet files at runtime.
# Every process of the container runs as that same user, Jupyter kernels included.
COPY --from=build --chown=65532:65532 /data /data
# The three public text files (/tool, /context, /guide) served by Caddy's file_server, owned by root.
COPY --from=gen /gen/public /opt/public
# Entrypoint and the HTTP proxy layer: launch.py (PID 1), sqlshim.py (POST /v1/statement rewrite), cohort/predicates/grow (growth).
COPY runtime/launch.py /opt/launch.py
COPY runtime/sqlshim.py /opt/sqlshim.py
COPY runtime/predicates.py /opt/predicates.py
COPY runtime/cohort.py /opt/cohort.py
COPY runtime/grow.py /opt/grow.py
COPY runtime/gengrow.py /opt/gengrow.py
# The simulator and its dictionaries, imported by runtime/grow.py to generate the added patients (the whole package is copied,
# including datanex_fake/text, which is not used at runtime).
COPY datanex_fake /opt/datanex_fake
COPY dicc /opt/dicc
# The context document the warehouse was built from: the rule-based growth (runtime/gengrow.py) reads it when it is not
# the DataNex model.
COPY context_2026-09-09.txt /opt/context.txt
# IPython startup file: every notebook kernel gets q("SELECT ...") and the %sql magic preconfigured.
COPY --chown=65532:65532 jupyter/startup.py /home/app/.ipython/profile_default/startup/00-datanex.py
# Example notebooks, copied into /home/app/work by launch.py when Jupyter starts (existing files are not overwritten).
COPY jupyter/notebooks/ /opt/notebooks/
# Working directory of launch.py and therefore of Trino (needed for the relative etc/resource-groups.properties lookup).
WORKDIR /opt/trino
USER 65532:65532
# JVM sizing used by launch.py's trino_command() (the same values are its fallback default); override TRINO_JAVA_OPTS in the service
# settings to resize Trino. -Xmx768m is the heap from which config.properties carves the 608 MB query memory pool.
ENV HOME=/home/app TRINO_JAVA_OPTS="-Xms128m -Xmx768m -XX:MaxDirectMemorySize=256m -XX:MaxMetaspaceSize=256m"
# Documentation of the public port (Caddy). launch.py listens on $PORT when it is set, otherwise on 8080.
EXPOSE 8080
# launch.py is PID 1: it starts the shim thread, Trino, optionally Jupyter, and Caddy, and stops the container if Trino or Caddy exit.
ENTRYPOINT ["python", "/opt/launch.py"]
