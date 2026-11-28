#!/bin/sh
# Run the whole suite, integration tests included, against a throwaway PostGIS
# (compose.test.yaml). The database is started if needed and left running for the next
# run; stop it with: docker compose -f compose.test.yaml down
set -eu
cd "$(dirname "$0")/.."
docker compose -f compose.test.yaml up -d --wait --quiet-pull >/dev/null
export FEDISPORT_TEST_DATABASE_URL="postgresql+psycopg://fedisport:test@127.0.0.1:55432/fedisport"
exec uv run pytest "$@"
