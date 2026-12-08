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

-- AI provider spend (collector: /data/api-costs.csv). One row per key per day:
-- that key's spend so far this month in USD, and that day's USD->INR rate.
CREATE FOREIGN TABLE IF NOT EXISTS api_costs (
  day date, app text, provider text, key text, month_usd double precision, usd_inr double precision
) SERVER files OPTIONS (filename '/costs/api-costs.csv', format 'csv', header 'true');

-- Daily cost in INR: today's month-to-date minus the day before's (same month).
-- The first day a key is seen in a month carries everything spent before it.
CREATE OR REPLACE VIEW api_costs_daily AS
SELECT day, app, provider, key,
       greatest(month_usd - coalesce(lag(month_usd) OVER (
                  PARTITION BY key, date_trunc('month', day) ORDER BY day), 0), 0) * usd_inr AS cost
FROM api_costs;

GRANT SELECT ON api_costs, api_costs_daily TO grafana_reader;
