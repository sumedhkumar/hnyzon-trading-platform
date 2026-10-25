#!/bin/sh
# Creates the least-privilege runtime role used by the app. It is NOT the table owner, NOT a
# superuser and has NOBYPASSRLS, so row-level security always applies to it (ADR 0002).
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
CREATE ROLE hnyzon_app LOGIN PASSWORD '${APP_DB_PASSWORD}' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE ${POSTGRES_DB} TO hnyzon_app;
SQL
