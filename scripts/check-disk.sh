#!/usr/bin/env bash
# Every 15 minutes from cron: warn once when the disk passes FEDISPORT_DISK_ALERT_PCT
# (default 80), and once more when it's back under. A full disk is what took the site
# down on 2026-11-27 (Postgres temp files), and nothing said so until nginx did.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/ops/common.sh

limit=${FEDISPORT_DISK_ALERT_PCT:-80}
state=$HOME/.fedisport-disk-alert
used=$(df --output=pcent / | tail -1 | tr -dc 0-9)
if [ "$used" -ge "$limit" ]; then
  if [ ! -e "$state" ]; then
    alert "Disk at ${used}% (alert at ${limit}%). $(df -h --output=avail / | tail -1 | tr -d ' ') free. Try: docker builder prune"
    touch "$state"
  fi
elif [ -e "$state" ]; then
  alert "Disk back to ${used}%."
  rm -f "$state"
fi
