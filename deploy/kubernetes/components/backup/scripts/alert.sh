# Sourced. alert "message": one line to FEDISPORT_ALERT_WEBHOOK, if set (busybox wget).
# FEDISPORT_ALERT_FORMAT: discord {"content"}, slack/hookshot {"text"}, ntfy plain text.
alert() {
  msg="[${FEDISPORT_DOMAIN:-fedisport}] $1"
  echo "$msg" >&2
  [ -n "${FEDISPORT_ALERT_WEBHOOK:-}" ] || return 0
  esc=$(printf '%s' "$msg" | sed 's/\\/\\\\/g; s/"/\\"/g')
  type=application/json
  case "${FEDISPORT_ALERT_FORMAT:-discord}" in
    discord) body="{\"content\":\"$esc\"}" ;;
    slack | hookshot) body="{\"text\":\"$esc\"}" ;;
    ntfy) type=text/plain body=$msg ;;
    *) body="{\"text\":\"$esc\",\"content\":\"$esc\"}" ;;
  esac
  wget -q -T 20 -O /dev/null --header "Content-Type: $type" --post-data "$body" \
    "$FEDISPORT_ALERT_WEBHOOK" || echo "the alert webhook failed too" >&2
}
