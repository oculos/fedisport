#!/usr/bin/env bash
# Install (or refresh) the fedisport block in this user's crontab, keeping other entries.
set -euo pipefail
cd "$(dirname "$0")/../.."
block=$(sed "s|@ROOT@|$PWD|g" scripts/ops/crontab)
current=$(crontab -l 2>/dev/null | sed '/^# >>> fedisport/,/^# <<< fedisport/d' || true)
printf '%s\n%s\n' "$current" "$(echo "$block" | sed -n '/^# >>> fedisport/,/^# <<< fedisport/p')" |
  { grep -q '^SHELL=' <<<"$current" || echo "$block" | grep -E '^(SHELL|PATH)='; cat; } | crontab -
crontab -l
