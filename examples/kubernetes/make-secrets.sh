#!/bin/sh
# From a .env made by `fedisport new-env`, make:
#   settings.env              the settings, for the fedisport-env ConfigMap (commit it)
#   Secret fedisport-secrets  the secrets, in the cluster only (never commit them)
# Run once, before the first apply. It refuses to replace an existing Secret: a new
# key-encryption key would make every stored file unreadable.
#   docker run --rm ghcr.io/oculos/fedisport:0.1.0 fedisport new-env --domain run.example > .env
#   sh make-secrets.sh .env fedisport
set -eu
ENV=${1:?usage: make-secrets.sh path/to/.env [namespace]}
NS=${2:-fedisport}
SECRET_KEYS="FEDISPORT_KEY_ENCRYPTION_KEY FEDISPORT_SESSION_SECRET POSTGRES_PASSWORD KEYCLOAK_DB_PASSWORD KEYCLOAK_ADMIN_PASSWORD FEDISPORT_OIDC_CLIENT_SECRET FEDISPORT_IDP_ADMIN_CLIENT_SECRET KEYCLOAK_SMTP_PASSWORD"
COMPOSE_ONLY="COMPOSE_PROFILES COMPOSE_FILE FEDISPORT_BIND_ADDR FORWARDED_ALLOW_IPS"
kubectl get ns "$NS" >/dev/null 2>&1 || kubectl create ns "$NS"
if kubectl -n "$NS" get secret fedisport-secrets >/dev/null 2>&1; then
  echo "fedisport-secrets already exists in $NS: not touching it" >&2
  exit 1
fi
: >settings.env
set --
PG=""
while IFS= read -r line; do
  case "$line" in ''|\#*) continue ;; esac
  key=${line%%=*}; value=${line#*=}
  case " $COMPOSE_ONLY " in *" $key "*) continue ;; esac
  case " $SECRET_KEYS " in
    *" $key "*) set -- "$@" "--from-literal=$key=$value"
                [ "$key" = POSTGRES_PASSWORD ] && PG=$value ;;
    *) printf '%s=%s\n' "$key" "$value" >>settings.env ;;
  esac
done <"$ENV"
[ -n "$PG" ] || { echo "no POSTGRES_PASSWORD in $ENV" >&2; exit 1; }
# inside the cluster, Keycloak's admin API and discovery go straight to its Service
grep -q '^KEYCLOAK_ADMIN_URL=' settings.env || echo "KEYCLOAK_ADMIN_URL=http://localhost:8080" >>settings.env
kubectl -n "$NS" create secret generic fedisport-secrets "$@" \
  --from-literal=FEDISPORT_DATABASE_URL="postgresql+psycopg://fedisport:$PG@db:5432/fedisport" >/dev/null
echo "done: Secret fedisport-secrets in $NS, settings in settings.env"
echo "Keep a copy of FEDISPORT_KEY_ENCRYPTION_KEY outside the cluster: without it, nothing stored can be read."
