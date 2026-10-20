#!/bin/bash
# Build-time only: starts the slim Trino (no access control), creates the schema/tables over the Parquet files and stops.
# The resulting file metastore (/data/metastore) is baked into the final image.
set -euo pipefail
cp -r /tmp/etc /tmp/etc-build
sed -i '/access-control/d; /web-ui/d; s#/etc/trino#/tmp/etc-build#g' /tmp/etc-build/config.properties
rm -f /tmp/etc-build/access-control.properties /tmp/etc-build/resource-groups.properties
mkdir -p /tmp/trino-build /opt/trino/etc
cd /opt/trino
/opt/jre/bin/java -server --add-modules=jdk.incubator.vector --enable-native-access=ALL-UNNAMED -Xmx1g \
  -Dnode.environment=build -Dnode.id=build -Dnode.data-dir=/tmp/trino-build -Dconfig=/tmp/etc-build/config.properties \
  -Dlog.levels-file=/tmp/etc-build/log.properties -cp '/opt/trino/lib/*' io.trino.server.TrinoServer > /tmp/trino-build.log 2>&1 &
PID=$!
CLI="/opt/jre/bin/java --enable-native-access=ALL-UNNAMED -jar /opt/trino-cli.jar --server http://localhost:8081 --user build"
for i in $(seq 1 90); do
  if $CLI --execute "SELECT 1" >/dev/null 2>&1; then break; fi
  sleep 2
done
$CLI --file /tmp/ddl.sql
$CLI --execute "SELECT count(*) AS tables FROM awsdatacatalog.information_schema.tables WHERE table_schema = 'datascope_gestor_prod'"
kill $PID
wait $PID || true
chmod -R a+rX /data
