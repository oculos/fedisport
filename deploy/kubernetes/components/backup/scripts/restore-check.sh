#!/bin/sh
# Restore drill, step 2 (postgis image): restore both dumps into a throwaway Postgres in
# this pod, and compare with the live database. Failures go to /work/FAILED.
set -u
fail() { echo "$1" >>/work/FAILED; echo "$1" >&2; }
S=/work/backup/stage
[ -s "$S/fedisport.dump" ] || fail "no database dump in the latest snapshot"
[ -s "$S/keycloak.dump" ] || fail "no keycloak dump in the latest snapshot"
grep -q '^FEDISPORT_KEY_ENCRYPTION_KEY=.' "$S/secrets.env" 2>/dev/null \
  || fail "the snapshot has no key-encryption key"
[ -s /work/FAILED ] && exit 0

export PGDATA=/work/pg
initdb -U fedisport -A trust >/dev/null && pg_ctl -w -o "-k /work -c listen_addresses=''" \
  -l /work/pg.log start >/dev/null || { fail "the throwaway Postgres didn't start"; exit 0; }
t() { psql -h /work -U fedisport "$@"; }
createdb -h /work -U fedisport -T template0 restored
pg_restore -h /work -U fedisport -d restored --no-owner --exit-on-error "$S/fedisport.dump" \
  || fail "the fedisport dump doesn't restore"
createdb -h /work -U fedisport -T template0 restored_kc
pg_restore -h /work -U fedisport -d restored_kc --no-owner --exit-on-error "$S/keycloak.dump" \
  || fail "the keycloak dump doesn't restore"

q='select count(*) from activities'
restored=$(t -d restored -Atc "$q")
live=$(PGHOST=db psql -U fedisport -d fedisport -Atc "$q")
users_r=$(t -d restored -Atc 'select count(*) from users')
kc=$(t -d restored_kc -Atc "select count(*) from user_entity u join realm r on r.id = u.realm_id where r.name = 'fedisport'")
fb=$(cat /work/files_backup 2>/dev/null || echo 0)
fl=$(cat /work/files_live 2>/dev/null || echo 0)
echo "activities: restored $restored, live $live; users $users_r; keycloak users $kc; upload files: backup $fb, live $fl"
[ "${users_r:-0}" -gt 0 ] || fail "the restored database has no users"
[ "${restored:-0}" -le "${live:-0}" ] && [ $((live - restored)) -le 200 ] \
  || fail "activities: restored $restored vs live $live"
[ "${kc:-0}" -gt 0 ] || fail "the restored Keycloak database has no users"
[ $((fl - fb)) -le 400 ] || fail "upload files: backup $fb vs live $fl"
pg_ctl -w stop >/dev/null
