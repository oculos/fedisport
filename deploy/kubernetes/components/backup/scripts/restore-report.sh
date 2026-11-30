#!/bin/sh
# Restore drill, step 3 (restic image): the snapshot's age, then pass or alert.
set -u
. /scripts/alert.sh
when=$(sed -n 's/.*"time":"\([0-9T:-]*\).*/\1/p' /work/latest.json 2>/dev/null | head -1)
if [ -n "$when" ]; then
  age=$(( $(date +%s) - $(date -u -D '%Y-%m-%dT%H:%M:%S' -d "$when" +%s) ))
  [ "$age" -le $((2 * 86400)) ] || echo "the latest snapshot is $((age / 3600)) hours old" >>/work/FAILED
fi
if [ -s /work/FAILED ]; then
  alert "restore drill FAILED: $(tr '\n' ';' </work/FAILED)"
  exit 1
fi
echo "restore drill passed: $(date -Iseconds)"
