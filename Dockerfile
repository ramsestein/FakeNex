# syntax=docker/dockerfile:1
# DataNex synthetic warehouse on a minimal Trino ("Athena-like"). Single self-contained image: Sliplane / any Docker host can build it from
# this repo. Stage 1 generates the tabular data, stage 2 builds the Hive file metastore over Parquet, stage 3 is the runtime.

# ---------------------------------------------------------------- 1. data generation (deterministic: seed 42)
FROM python:3.11-slim AS gen
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY datanex_fake datanex_fake
COPY context_2026-09-09.txt .
COPY data/text data/text
RUN python -m datanex_fake --patients 2000 --seed 42 --out /gen/csv
RUN python -m datanex_fake.trino_export --context context_2026-09-09.txt --data /gen/csv --text data/text --out /gen/trino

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

# ---------------------------------------------------------------- 3. runtime
FROM gcr.io/distroless/base-debian13
COPY --from=build /opt/jre /opt/jre
COPY --from=build /opt/trino /opt/trino
COPY --from=build /opt/trino-cli.jar /opt/trino-cli.jar
COPY --from=build /tmp/etc /etc/trino
COPY --from=build /tmp/etc/resource-groups.properties /opt/trino/etc/resource-groups.properties
COPY --from=build /data /data
WORKDIR /opt/trino
USER 65532:65532
EXPOSE 8080
ENV JAVA_TOOL_OPTIONS="-Xms128m -Xmx768m -XX:MaxDirectMemorySize=256m -XX:MaxMetaspaceSize=256m"
ENTRYPOINT ["/opt/jre/bin/java", "-server", "--add-modules=jdk.incubator.vector", "--enable-native-access=ALL-UNNAMED", "-XX:+ExitOnOutOfMemoryError", "-XX:-OmitStackTraceInFastThrow", "-XX:ReservedCodeCacheSize=128M", "-Djdk.attach.allowAttachSelf=true", "-Dnode.environment=awsathena", "-Dnode.id=trino-lite", "-Dnode.data-dir=/tmp/trino", "-Dconfig=/etc/trino/config.properties", "-Dlog.levels-file=/etc/trino/log.properties", "-cp", "/opt/trino/lib/*", "io.trino.server.TrinoServer"]
