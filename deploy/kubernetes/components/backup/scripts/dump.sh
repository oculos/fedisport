#!/bin/sh
# Init container (postgis image): dump both databases and the app's Secret into /stage.
# Never exits non-zero: a failure is written to /stage/FAILED, so the restic container
# that runs next can raise the alert (this image has no HTTP client).
set -u
fail() { echo "$1" >>/stage/FAILED; echo "$1" >&2; }
export PGHOST=db PGUSER=fedisport
pg_dump -d fedisport -Fc -f /stage/fedisport.dump || fail "pg_dump fedisport failed"
[ "$(stat -c %s /stage/fedisport.dump 2>/dev/null || echo 0)" -gt 100000 ] \
  || fail "the fedisport dump is too small"
pg_dump -d keycloak -Fc -f /stage/keycloak.dump || fail "pg_dump keycloak failed"
[ "$(stat -c %s /stage/keycloak.dump 2>/dev/null || echo 0)" -gt 10000 ] \
  || fail "the keycloak dump is too small"
# the secrets a restore needs, as KEY=value lines (the repository itself is encrypted)
: >/stage/secrets.env
for f in /secrets/*; do
  printf '%s=%s\n' "$(basename "$f")" "$(cat "$f")" >>/stage/secrets.env
done
[ -s /stage/secrets.env ] || fail "the app Secret wasn't readable"
echo "dumps: $(ls -l /stage)"
