#!/usr/bin/env bash
# Nightly, from cron. One encrypted restic snapshot of everything needed to rebuild the
# instance: a Postgres dump, the uploaded originals, Keycloak's data and .env.
# Map tiles aren't included: scripts/fetch_map_assets.py downloads them again.
#
#   scripts/backup.sh init    once: create the repository
#   scripts/backup.sh         back up, then apply retention (prune on Sundays)
#   scripts/backup.sh list    show snapshots
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/ops/common.sh

case "${1:-run}" in
  init) restic -- init; exit ;;
  list) restic -- snapshots; exit ;;
  run) ;;
  *) echo "usage: $0 [init|list]" >&2; exit 2 ;;
esac

STAGE=$(mktemp -d "$HOME/.fedisport-backup.XXXXXX")
cleanup() {
  rm -rf "$STAGE"
  docker compose start keycloak >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'alert "Fedisport backup FAILED (backup.sh line $LINENO). Check the cron log."' ERR

# 1. the database, dumped by the db container itself (custom format, compressed)
docker compose exec -T db pg_dump -U fedisport -d fedisport -Fc >"$STAGE/fedisport.dump"
[ "$(stat -c %s "$STAGE/fedisport.dump")" -gt 100000 ] || { echo "dump too small" >&2; false; }

# 2. Keycloak keeps users and passwords in an H2 file that isn't safe to copy while it
#    runs; it's tiny, so stop it for the copy (sign-ins pause for a few seconds)
if docker compose ps --status running --services | grep -qx keycloak; then
  docker compose stop -t 30 keycloak >/dev/null
  docker run --rm -v "${PROJECT}_keycloak-data:/kc:ro" -v "$STAGE:/out" alpine:3.20 \
    tar -C /kc -cf /out/keycloak-data.tar .
  docker compose start keycloak >/dev/null
fi

# 3. the secrets a restore needs (the repository itself is encrypted)
cp .env "$STAGE/env"

# 4. one snapshot: the stage plus the uploads volume, read-only
restic -v "$STAGE:/backup/stage:ro" -v "${PROJECT}_uploads:/backup/uploads:ro" -- \
  backup --tag nightly /backup

# 5. retention: 7 daily, 5 weekly, 12 monthly; pruning rewrites packs, so only weekly
if [ "$(date +%u)" = 7 ]; then
  restic -- forget --tag nightly --keep-daily 7 --keep-weekly 5 --keep-monthly 12 --prune
else
  restic -- forget --tag nightly --keep-daily 7 --keep-weekly 5 --keep-monthly 12
fi
echo "backup done: $(date -Is)"
