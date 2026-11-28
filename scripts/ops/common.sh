# Shared by the ops scripts: settings from backup.env, restic in a container, alerts.
# Sourced, not run. Expects to be called from the repo root.

ROOT=$PWD
OPS_ENV=${FEDISPORT_OPS_ENV:-$ROOT/backup.env}
if [ ! -r "$OPS_ENV" ]; then
  echo "missing $OPS_ENV: copy backup.env.example and fill it in" >&2
  exit 2
fi
set -a
# shellcheck disable=SC1090
. "$OPS_ENV"
set +a

PROJECT=${COMPOSE_PROJECT_NAME:-fedisport}
RESTIC_IMAGE=restic/restic:0.17.3

# Post one line to the webhook in FEDISPORT_ALERT_WEBHOOK. The body depends on the
# receiver: discord {"content"}, slack and Matrix hookshot {"text"}, ntfy plain text.
alert() {
  local msg="[$(hostname)] $1"
  echo "$msg" >&2
  [ -n "${FEDISPORT_ALERT_WEBHOOK:-}" ] || return 0
  local type=application/json body
  case "${FEDISPORT_ALERT_FORMAT:-discord}" in
    discord) body=$(jq -cn --arg m "$msg" '{content: $m}') ;;
    slack | hookshot) body=$(jq -cn --arg m "$msg" '{text: $m}') ;;
    ntfy) type=text/plain body=$msg ;;
    *) body=$(jq -cn --arg m "$msg" '{text: $m, content: $m}') ;;
  esac
  curl -fsS -m 20 -H "Content-Type: $type" --data-binary "$body" "$FEDISPORT_ALERT_WEBHOOK" \
    >/dev/null || echo "the alert webhook failed too" >&2
}

# restic with the repository settings from backup.env; extra docker args before "--"
restic() {
  local args=()
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do args+=("$1"); shift; done
  [ "${1:-}" = "--" ] && shift
  docker run --rm -i --hostname "$PROJECT" --env-file "$OPS_ENV" \
    -v "${PROJECT}_restic-cache:/root/.cache/restic" "${args[@]}" "$RESTIC_IMAGE" "$@"
}
