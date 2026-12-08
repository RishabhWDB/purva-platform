#!/bin/sh
# First start of the costs database only: a read-only login for Grafana.
set -eu
pw="$(cat /run/secrets/postgres-reader-password)"
psql -v ON_ERROR_STOP=1 -U postgres -d costs -v pw="$pw" <<'SQL'
CREATE ROLE grafana_reader LOGIN PASSWORD :'pw';
GRANT CONNECT ON DATABASE costs TO grafana_reader;
GRANT USAGE ON SCHEMA public TO grafana_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO grafana_reader;
SQL
