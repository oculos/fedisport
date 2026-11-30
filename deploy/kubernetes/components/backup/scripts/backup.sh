#!/bin/sh
# Main container (restic image): one encrypted snapshot of the dumps, the Secret and the
# uploads volume, then retention (7 daily, 5 weekly, 12 monthly; prune on Sundays).
set -u
. /scripts/alert.sh
if [ -s /backup/stage/FAILED ]; then
  alert "backup FAILED before restic: $(tr '\n' ';' </backup/stage/FAILED)"
  exit 1
fi
restic --retry-lock 15m cat config >/dev/null 2>&1 || restic --retry-lock 15m init || { alert "backup FAILED: can't open or create the repository"; exit 1; }
restic --retry-lock 15m backup --host "${BACKUP_HOST:-$FEDISPORT_DOMAIN}" --tag nightly /backup \
  || { alert "backup FAILED: restic backup"; exit 1; }
prune=""
[ "$(date +%u)" = 7 ] && prune="--prune"
restic --retry-lock 15m forget --host "${BACKUP_HOST:-$FEDISPORT_DOMAIN}" --tag nightly --keep-daily 7 --keep-weekly 5 \
  --keep-monthly 12 $prune || { alert "backup FAILED: restic forget"; exit 1; }
echo "backup done: $(date -Iseconds)"
