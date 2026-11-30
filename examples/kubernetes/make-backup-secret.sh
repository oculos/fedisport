#!/bin/sh
# The fedisport-backup Secret for the backup component: where the restic repository is,
# its keys, and a new random repository password.
#   RESTIC_REPOSITORY=s3:https://s3.example/bucket S3_ACCESS_KEY=… S3_SECRET_KEY=… sh make-backup-secret.sh fedisport
# Optional: FEDISPORT_ALERT_WEBHOOK=https://… FEDISPORT_ALERT_FORMAT=discord|slack|hookshot|ntfy
# Then save the password elsewhere (command printed below): without it the backups can't be read.
set -eu
NS=${1:-fedisport}
: "${RESTIC_REPOSITORY:?set RESTIC_REPOSITORY}" "${S3_ACCESS_KEY:?set S3_ACCESS_KEY}" "${S3_SECRET_KEY:?set S3_SECRET_KEY}"
if kubectl -n "$NS" get secret fedisport-backup >/dev/null 2>&1; then
  echo "fedisport-backup already exists in $NS: not touching it" >&2
  exit 1
fi
kubectl -n "$NS" create secret generic fedisport-backup \
  --from-literal=RESTIC_REPOSITORY="$RESTIC_REPOSITORY" \
  --from-literal=AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY" \
  --from-literal=AWS_SECRET_ACCESS_KEY="$S3_SECRET_KEY" \
  --from-literal=RESTIC_PASSWORD="${RESTIC_PASSWORD:-$(openssl rand -base64 33)}" \
  --from-literal=FEDISPORT_ALERT_WEBHOOK="${FEDISPORT_ALERT_WEBHOOK:-}" \
  --from-literal=FEDISPORT_ALERT_FORMAT="${FEDISPORT_ALERT_FORMAT:-discord}" >/dev/null
echo "done. The repository password, for your password manager:"
echo "  kubectl -n $NS get secret fedisport-backup -o jsonpath='{.data.RESTIC_PASSWORD}' | base64 -d"
