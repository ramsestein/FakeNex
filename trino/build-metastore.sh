#!/bin/bash
# Build-time only: starts the slim Trino (no access control), creates the schema/tables over the Parquet files and stops.
# The resulting file metastore (/data/metastore) is baked into the final image.
#
# Called by the Dockerfile (stage "build", RUN bash /tmp/build-metastore.sh) after these were put in place:
#   /tmp/etc            the repository's trino/etc with CR characters stripped (config, catalog, rules, resource groups, log levels)
#   /opt/jre            the jlinked Java runtime; /opt/trino/lib and /opt/trino/plugin/{hive,resource-group-managers}
#   /opt/trino-cli.jar  the Trino CLI taken from the official image
#   /data/warehouse     the Parquet files written by datanex_fake/trino_export.py (one directory per table)
#   /tmp/ddl.sql        CREATE SCHEMA + 31 CREATE TABLE ... WITH (format = 'PARQUET', external_location = 'file:///data/...')
# Output: /data/metastore (Trino's file metastore: schema and table definitions pointing at /data/warehouse).
# Nothing of this Trino run survives except /data; the runtime image starts its own Trino with the real configuration.

# Stop at the first failing command, unset variable or failing pipeline stage, so a broken DDL fails the image build.
set -euo pipefail
# Work on a copy of the configuration so the runtime files in /tmp/etc stay untouched (the Dockerfile copies those later).
cp -r /tmp/etc /tmp/etc-build
# In the copy: delete every line containing "access-control" (the read-only rules would forbid CREATE SCHEMA/TABLE) or "web-ui",
# and point the remaining paths (catalog directory) at the copy instead of /etc/trino, which does not exist in this stage.
sed -i '/access-control/d; /web-ui/d; s#/etc/trino#/tmp/etc-build#g' /tmp/etc-build/config.properties
# Without these two files the build-time Trino has no access control rules and no resource-group limits.
rm -f /tmp/etc-build/access-control.properties /tmp/etc-build/resource-groups.properties
# /tmp/trino-build is the node data directory of this temporary server. /opt/trino/etc is created empty: Trino reads
# etc/resource-groups.properties relative to its working directory, so this run finds none (the runtime image adds the file later).
mkdir -p /tmp/trino-build /opt/trino/etc
cd /opt/trino
# Start the server in the background on port 8081 (from config.properties) with a 1 GB heap and a node environment/id of "build".
# Its output goes to /tmp/trino-build.log; the end of that log is printed when the server does not come up.
/opt/jre/bin/java -server --add-modules=jdk.incubator.vector --enable-native-access=ALL-UNNAMED -Xmx1g \
  -Dnode.environment=build -Dnode.id=build -Dnode.data-dir=/tmp/trino-build -Dconfig=/tmp/etc-build/config.properties \
  -Dlog.levels-file=/tmp/etc-build/log.properties -cp '/opt/trino/lib/*' io.trino.server.TrinoServer > /tmp/trino-build.log 2>&1 &
PID=$!
# Trino CLI command line, expanded unquoted below on purpose so that it splits into words. User "build" (no authentication here).
CLI="/opt/jre/bin/java --enable-native-access=ALL-UNNAMED -jar /opt/trino-cli.jar --server http://localhost:8081 --user build"
# Wait until the server answers a query: up to 90 tries x 2 s = about 3 minutes, less if the server process exits meanwhile.
# If it never answers, the build fails here with the end of the server log.
ready=""
for i in $(seq 1 90); do
  if $CLI --execute "SELECT 1" >/dev/null 2>&1; then ready=1; break; fi
  if ! kill -0 "$PID" 2>/dev/null; then break; fi
  sleep 2
done
if [ -z "$ready" ]; then
  echo "build-metastore: the temporary Trino did not answer (attempt $i of 90); last lines of its log:" >&2
  tail -n 80 /tmp/trino-build.log >&2
  exit 1
fi
# Run the generated DDL; the CLI exits non-zero on the first failing statement, which aborts the build.
$CLI --file /tmp/ddl.sql
# The schema must now hold exactly one table per CREATE TABLE of the DDL (31 for the context file); otherwise fail the build.
# TSV output has no header and no quotes, so the value is the bare number.
expected=$(grep -c '^CREATE TABLE' /tmp/ddl.sql)
tables=$($CLI --output-format TSV --execute "SELECT count(*) FROM awsdatacatalog.information_schema.tables WHERE table_schema = 'datascope_gestor_prod'" | tr -d '[:space:]')
echo "build-metastore: $tables tables in datascope_gestor_prod ($expected in ddl.sql)"
if [ "$tables" != "$expected" ]; then
  echo "build-metastore: table count mismatch" >&2
  exit 1
fi
# Stop the temporary server. "|| true" because a JVM stopped by SIGTERM exits with status 143, which would end the script under
# set -e; the DDL has already completed and been verified above, and the file metastore is written synchronously by each
# statement, so nothing is lost however the server ends.
kill "$PID"
wait "$PID" || true
# Make the warehouse and the metastore readable (and directories traversable) by everyone; the Dockerfile later copies /data
# into the runtime image with owner 65532, the non-root user that runs Trino and the cohort growth.
chmod -R a+rX /data
