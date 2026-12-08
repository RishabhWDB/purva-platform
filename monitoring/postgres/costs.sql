-- The `costs` table Grafana reads is the collector's CSV (costs-data volume,
-- mounted at /costs). file_fdw ships with Postgres, so nothing is installed.
-- vm/sync.sh runs this after every `docker compose up`; safe to run again.
SET client_min_messages = warning;
CREATE EXTENSION IF NOT EXISTS file_fdw;
CREATE SERVER IF NOT EXISTS files FOREIGN DATA WRAPPER file_fdw;

-- An earlier version kept costs in an ordinary table.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_class WHERE relname = 'costs' AND relkind = 'r') THEN
    DROP TABLE costs;
  END IF;
END $$;

CREATE FOREIGN TABLE IF NOT EXISTS costs (
  day date, resource_group text, service text, cost double precision, currency text
) SERVER files OPTIONS (filename '/costs/costs.csv', format 'csv', header 'true');

GRANT SELECT ON costs TO grafana_reader;
