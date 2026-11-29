#!/bin/sh
# Runs once, when the data directory is first created (after the image's PostGIS
# setup): a separate role and database for Keycloak on the same server. Skipped when
# KEYCLOAK_DB_PASSWORD is unset (no bundled Keycloak).
set -eu
[ -n "${KEYCLOAK_DB_PASSWORD:-}" ] || exit 0
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v pw="$KEYCLOAK_DB_PASSWORD" <<'SQL'
CREATE ROLE keycloak LOGIN PASSWORD :'pw';
CREATE DATABASE keycloak OWNER keycloak;
SQL
