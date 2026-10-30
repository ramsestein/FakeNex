# syntax=docker/dockerfile:1
# DataNex synthetic warehouse on a minimal Trino ("Athena-like"). Single self-contained image: Sliplane / any Docker host can build it from
# this repo. Stage 1 generates the tabular data, stage 2 builds the Hive file metastore over Parquet, stage 3 is the runtime.

# ---------------------------------------------------------------- 1. data generation (deterministic: seed 42)
FROM python:3.11-slim AS gen
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY datanex_fake datanex_fake
COPY dicc dicc
COPY context_2026-09-09.txt .
COPY data/text data/text
RUN python -m datanex_fake --patients 2000 --seed 42 --out /gen/csv
RUN python -m datanex_fake.trino_export --context context_2026-09-09.txt --data /gen/csv --text data/text --out /gen/trino
# plain-text files served publicly by the proxy: /tool (query client), /context (data dictionary + environment note), /guide
COPY runtime/context_header.txt runtime/context_header.txt
COPY tools/fakenex_query.py tools/fakenex_query.py
COPY docs/CONECTAR.md docs/CONECTAR.md
RUN mkdir -p /gen/public && cat runtime/context_header.txt context_2026-09-09.txt > /gen/public/context.txt \
    && cp tools/fakenex_query.py /gen/public/tool.txt && cp docs/CONECTAR.md /gen/public/guide.txt

# ---------------------------------------------------------------- 2. slim Trino + metastore (official image used only as a jar source)
FROM trinodb/trino:483 AS build
USER root
COPY trino/etc /tmp/etc
COPY trino/build-metastore.sh /tmp/build-metastore.sh
RUN find /tmp/etc -type f -exec sed -i 's/\r$//' {} + && sed -i 's/\r$//' /tmp/build-metastore.sh
RUN /usr/lib/jvm/jdk-25.0.3+9/bin/jlink --add-modules java.base,java.logging,java.management,java.naming,java.security.jgss,java.security.sasl,java.sql,java.xml,java.xml.crypto,java.instrument,java.net.http,java.prefs,java.compiler,java.rmi,java.scripting,java.transaction.xa,java.management.rmi,jdk.incubator.vector,jdk.unsupported,jdk.management,jdk.management.agent,jdk.zipfs,jdk.crypto.ec,jdk.net,jdk.naming.dns,jdk.security.auth,jdk.attach --strip-java-debug-attributes --no-man-pages --no-header-files --compress=zip-9 --output /opt/jre
RUN mkdir -p /opt/trino/plugin && cp -r /usr/lib/trino/lib /opt/trino/lib && cp -r /usr/lib/trino/plugin/hive /opt/trino/plugin/hive && cp -r /usr/lib/trino/plugin/resource-group-managers /opt/trino/plugin/resource-group-managers && cp /usr/bin/trino /opt/trino-cli.jar
RUN cd /opt/trino/plugin/resource-group-managers && rm -f *ojdbc* *mysql* *postgresql*
RUN cd /opt/trino && rm -f lib/*osx* lib/*windows* lib/*aarch* lib/*riscv* lib/*macos* lib/*kqueue* lib/*brotli* plugin/hive/*osx* plugin/hive/*windows* plugin/hive/*aarch* plugin/hive/*riscv* plugin/hive/*macos* plugin/hive/*kqueue*
RUN cd /opt/trino/plugin/hive && rm -f *filesystem-gcs* *filesystem-azure* *filesystem-s3* *filesystem-cache-alluxio* *alluxio* *rocksdb* *grpc* *opencensus* *awssdk* *com.google.api* *com.google.cloud* *com.azure* *quic* *conscrypt*
COPY --from=gen /gen/trino/warehouse /data/warehouse
COPY --from=gen /gen/trino/ddl.sql /tmp/ddl.sql
RUN bash /tmp/build-metastore.sh

# ---------------------------------------------------------------- 3. runtime: Caddy (public) -> Trino (/) and JupyterLab (/jupyter, only if DEBUG=true)
# Python base on Debian 13 (glibc is new enough for the jlinked JRE, which was built on a newer distro than bookworm).
FROM python:3.11-slim-trixie
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1
RUN pip install "jupyterlab>=4.2,<5" "trino[sqlalchemy]>=0.330" "sqlalchemy>=2,<3" "pandas>=2.1" "matplotlib>=3.8" "jupysql>=0.10" "sqlglot>=25" "pyarrow>=14"
RUN jupyter labextension disable "@jupyterlab/apputils-extension:announcements" || true
RUN useradd -m -u 65532 -s /usr/sbin/nologin app && mkdir -p /home/app/work /home/app/.ipython/profile_default/startup && chown -R 65532:65532 /home/app
COPY --from=caddy:2 /usr/bin/caddy /usr/local/bin/caddy
COPY --from=build /opt/jre /opt/jre
COPY --from=build /opt/trino /opt/trino
COPY --from=build /opt/trino-cli.jar /opt/trino-cli.jar
COPY --from=build /tmp/etc /etc/trino
COPY --from=build /tmp/etc/resource-groups.properties /opt/trino/etc/resource-groups.properties
COPY --from=build --chown=65532:65532 /data /data
COPY --from=gen /gen/public /opt/public
COPY runtime/launch.py /opt/launch.py
COPY runtime/sqlshim.py /opt/sqlshim.py
COPY runtime/predicates.py /opt/predicates.py
COPY runtime/cohort.py /opt/cohort.py
COPY runtime/grow.py /opt/grow.py
COPY datanex_fake /opt/datanex_fake
COPY dicc /opt/dicc
COPY --chown=65532:65532 jupyter/startup.py /home/app/.ipython/profile_default/startup/00-datanex.py
COPY jupyter/notebooks/ /opt/notebooks/
WORKDIR /opt/trino
USER 65532:65532
ENV HOME=/home/app TRINO_JAVA_OPTS="-Xms128m -Xmx768m -XX:MaxDirectMemorySize=256m -XX:MaxMetaspaceSize=256m"
EXPOSE 8080
ENTRYPOINT ["python", "/opt/launch.py"]
