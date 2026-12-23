#!/bin/bash
# Datadog Database Monitoring setup for self-hosted Postgres 15+ (here 17).
# SQL follows https://docs.datadoghq.com/database_monitoring/setup_postgres/selfhosted/
#
# Idempotent. It runs in two places:
#   1. /docker-entrypoint-initdb.d on first start (empty volume, local socket)
#   2. the postgres-dbm-setup Job (PGHOST set), which re-applies grants when
#      the volume already existed before this script was added.
# The password comes from DD_POSTGRES_PASSWORD; nothing is hard-coded.
# (Plain $VAR expansions only: this file is rendered into the Flux overlay.)
set -eo pipefail
if [ -z "$DD_POSTGRES_PASSWORD" ] || [ -z "$POSTGRES_USER" ]; then
  echo "datadog-dbm-setup: DD_POSTGRES_PASSWORD and POSTGRES_USER must be set" >&2
  exit 1
fi
ADMIN_DB="$POSTGRES_DB"
[ -n "$ADMIN_DB" ] || ADMIN_DB=postgres

run_psql() {
  psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" "$@"
}

# Create (or refresh the password of) the datadog user once per cluster.
run_psql --dbname "$ADMIN_DB" -v ddpass="$DD_POSTGRES_PASSWORD" <<'SQL'
SELECT format('CREATE USER datadog WITH password %L', :'ddpass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'datadog') \gexec
ALTER USER datadog WITH PASSWORD :'ddpass';
ALTER ROLE datadog INHERIT;
SQL

# Schema, grants and functions in every database.
for db in $(run_psql --dbname "$ADMIN_DB" -At -c "SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate"); do
  echo "datadog-dbm-setup: configuring database $db"
  run_psql --dbname "$db" <<'SQL'
CREATE SCHEMA IF NOT EXISTS datadog;
GRANT USAGE ON SCHEMA datadog TO datadog;
GRANT USAGE ON SCHEMA public TO datadog;
GRANT pg_monitor TO datadog;
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE OR REPLACE FUNCTION datadog.explain_statement(
   l_query TEXT,
   OUT explain JSON
)
RETURNS SETOF JSON AS
$$
DECLARE
curs REFCURSOR;
plan JSON;

BEGIN
   SET TRANSACTION READ ONLY;

   OPEN curs FOR EXECUTE pg_catalog.concat('EXPLAIN (FORMAT JSON) ', l_query);
   FETCH curs INTO plan;
   CLOSE curs;
   RETURN QUERY SELECT plan;
END;
$$
LANGUAGE 'plpgsql'
RETURNS NULL ON NULL INPUT
SECURITY DEFINER;

CREATE OR REPLACE FUNCTION datadog.column_statistics()
RETURNS TABLE (
    schemaname name, tablename name, attname name,
    n_distinct real, avg_width integer, null_frac real,
    inherited boolean, correlation real, most_common_freqs real[]
) AS
$$ SELECT schemaname, tablename, attname, n_distinct, avg_width, null_frac,
          inherited, correlation, most_common_freqs
          FROM pg_catalog.pg_stats
          WHERE schemaname NOT IN ('pg_catalog', 'information_schema'); $$
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp;
SQL
done
echo "datadog-dbm-setup: done"
