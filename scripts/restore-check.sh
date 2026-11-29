#!/usr/bin/env bash
# The restore drill, monthly from cron: restore the latest snapshot into a throwaway
# Postgres (compose.test.yaml), then compare it with the live instance. A backup that
# was never restored is only a hope.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/ops/common.sh

WORK=$(mktemp -d "$HOME/.fedisport-restore.XXXXXX")
cleanup() {
  docker compose -f compose.test.yaml down >/dev/null 2>&1 || true
  docker run --rm -v "$WORK:/w" alpine:3.20 rm -rf /w/backup >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
fail() { alert "Fedisport restore drill FAILED: $1"; exit 1; }
trap 'fail "restore-check.sh line $LINENO"' ERR

restic -v "$WORK:/restore" -- restore latest --tag nightly --target /restore
DUMP=$WORK/backup/stage/fedisport.dump
[ -s "$DUMP" ] || fail "no database dump in the latest snapshot"
[ -s "$WORK/backup/stage/env" ] || fail "no .env in the latest snapshot"

docker compose -f compose.test.yaml up -d --wait testdb >/dev/null
# a fresh database from template0: the postgis image puts its extensions into the
# default ones, and the dump brings its own
tdb() { docker compose -f compose.test.yaml exec -T testdb "$@"; }
tdb createdb -U fedisport -T template0 restored
tdb pg_restore -U fedisport -d restored --no-owner --exit-on-error <"$DUMP"

q='select count(*) from activities'
restored=$(tdb psql -U fedisport -d restored -Atc "$q")
live=$(docker compose exec -T db psql -U fedisport -d fedisport -Atc "$q")
files_backup=$(docker run --rm -v "$WORK/backup/uploads:/u:ro" alpine:3.20 find /u -type f | wc -l)
files_live=$(docker run --rm -v "${PROJECT}_uploads:/u:ro" alpine:3.20 find /u -type f | wc -l)

# the snapshot is from last night: allow what was uploaded since, not less than live minus that
age_ok=$(restic -- snapshots latest --tag nightly --json | jq -r \
  '.[0].time | sub("\\.[0-9]+"; "") | sub("(?<z>[+-][0-9]{2}):"; "\(.z)") | strptime("%Y-%m-%dT%H:%M:%S%z") | mktime > (now - 2*86400)')
echo "activities: restored $restored, live $live; upload files: backup $files_backup, live $files_live"
[ "$restored" -gt 0 ] || fail "the restored database has no activities"
[ "$restored" -le "$live" ] && [ $((live - restored)) -le 200 ] || fail "activities: restored $restored vs live $live"
[ "$files_backup" -gt 0 ] && [ $((files_live - files_backup)) -le 400 ] || fail "upload files: backup $files_backup vs live $files_live"
[ "$age_ok" = true ] || fail "the latest snapshot is more than two days old"

# Keycloak's accounts: the dump must restore and hold the users that sign in here
KC=$WORK/backup/stage/keycloak.dump
if [ -s "$KC" ]; then
  tdb createdb -U fedisport -T template0 restored_kc
  tdb pg_restore -U fedisport -d restored_kc --no-owner --exit-on-error <"$KC"
  kc_users=$(tdb psql -U fedisport -d restored_kc -Atc \
    "select count(*) from user_entity u join realm r on r.id = u.realm_id where r.name = 'fedisport'")
  echo "keycloak users in the fedisport realm: restored $kc_users"
  [ "$kc_users" -gt 0 ] || fail "the restored Keycloak database has no users"
fi
restic -- check --read-data-subset=5%
echo "restore drill passed: $(date -Is)"
