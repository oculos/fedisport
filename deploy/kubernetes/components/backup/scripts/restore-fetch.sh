#!/bin/sh
# Restore drill, step 1 (restic image): check part of the data, restore the latest
# snapshot's dumps and Secret, and count the upload files in it and live.
set -u
fail() { echo "$1" >>/work/FAILED; echo "$1" >&2; }
restic --retry-lock 15m check --read-data-subset=5% || fail "restic check found problems"
restic --retry-lock 15m restore latest --host "${BACKUP_HOST:-$FEDISPORT_DOMAIN}" --tag nightly --target /work \
  --include /backup/stage || fail "restic restore failed"
restic --retry-lock 15m ls --json --recursive latest --host "${BACKUP_HOST:-$FEDISPORT_DOMAIN}" --tag nightly /backup/uploads 2>/dev/null \
  | grep -c '"type":"file"' >/work/files_backup || true
restic --retry-lock 15m snapshots latest --host "${BACKUP_HOST:-$FEDISPORT_DOMAIN}" --tag nightly --json >/work/latest.json \
  || fail "no snapshot"
find /live-uploads -type f | wc -l >/work/files_live
