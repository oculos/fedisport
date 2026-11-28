# Fedisport

A federated home for your sport activities. Upload what your watch records, see your
year without a subscription, and share with friends anywhere on the fediverse,
while your GPS tracks and .fit files never leave your server.

**Status:** early rewrite (M0). The ingest pipeline, privacy zones, federated workout
format and the web shell are in; the database, login and federation are next.

## Try it

```sh
uv sync
uv run pytest                                   # unit tests
scripts/test.sh                                 # everything, on a throwaway PostGIS
uv run fedisport inspect path/to/activity.fit   # what Fedisport makes of a file
uv run uvicorn fedisport.web.app:app --reload   # then open /preview/activity
```

## How it fits together

- **Login** works with any OpenID Connect provider. Keycloak ships as an optional
  compose profile (`docker compose --profile keycloak up`) with a ready realm.
- **Federation:** workouts go out as a plain ActivityPub `Note` (headline, caption,
  PNG map with start and end trimmed), so Mastodon and friends can show them.
  Other Fedisport instances also get a link to the full detail, served only to
  followers who are allowed to see it. Raw tracks never federate.
- **Privacy zones** trim the start and end of every route before anything is rendered.

## Keycloak

The bundled realm (`deploy/keycloak/fedisport-realm.json`) uses the `fedisport` sign-in
theme (`deploy/keycloak/themes/fedisport`), and doesn't let people rename themselves:
**the Keycloak username is the Fedisport handle**, so nobody has two names. Fedisport
only asks for a handle when the sign-in name can't be one.

Set one thing by hand in a new realm, because the realm file can't carry it. Go to
Realm settings → User profile → username, set the length to 3–30, and add a *pattern*
validator `^[a-z0-9_]+$`.

**Invites that make the account** (`FEDISPORT_IDP_ADMIN=keycloak`): add a confidential client
`fedisport-admin` with only *Service accounts* enabled (no sign-in flows). Give its service
account the realm-management roles `manage-users`, `view-users`, `query-users` and
`view-realm`, then put its secret in `FEDISPORT_IDP_ADMIN_CLIENT_SECRET`. Members can then
invite a friend by handle: Fedisport creates the Keycloak account, and Keycloak asks the
friend for a new password at first sign-in. With SMTP set up in the realm, they get a
set-your-password email instead of a one-time password. Without this,
`fedisport invite` prints a bare code, and you make the account in Keycloak yourself.

The admin console isn't on the public host: it lives at `KEYCLOAK_ADMIN_URL`
(LAN only).

## Backups and alerts

Self-hosting means your activities live on one disk, so set this up on day one.

1. Make an S3-compatible bucket (Backblaze B2, Hetzner, MinIO, AWS...) and a key that
   can only reach it.
2. `cp backup.env.example backup.env && chmod 600 backup.env` and fill it in. Keep a copy
   of `RESTIC_PASSWORD` somewhere that isn't this server: without it the backups are
   unreadable.
3. `scripts/backup.sh init`, then `scripts/backup.sh` and `scripts/restore-check.sh`
   once by hand.
4. `scripts/ops/install-cron.sh` adds four entries to your crontab:
   - a backup every night at 03:30: an encrypted [restic](https://restic.net) snapshot of
     a database dump, the uploaded files, Keycloak's data and `.env`;
   - a restore drill on the 1st of each month, into a throwaway Postgres, compared
     against the live instance;
   - a disk check every 15 minutes, which alerts past 80%;
   - a weekly `docker builder prune`.

A failed backup or drill, and the disk alarm, post to `FEDISPORT_ALERT_WEBHOOK`
(Discord, Slack, ntfy, or Matrix through hookshot). Logs go to `~/.fedisport-ops.log`.

To restore onto a new machine: `restic restore latest --target /somewhere`, copy
`stage/env` back to `.env`, then `docker compose up -d db`. Load `stage/fedisport.dump`
with `pg_restore -d fedisport --clean --if-exists`, and untar `keycloak-data.tar` and
`uploads/` into their volumes.

License: CC0 1.0.
