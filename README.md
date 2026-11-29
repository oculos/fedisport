# Fedisport

A federated home for your sport activities. Upload what your watch records, see your
year without a subscription, and share with friends anywhere on the fediverse,
while your GPS tracks and .fit files never leave your server.

**Status:** early, and invite-only. Uploads and Strava imports, privacy zones, the
activity pages, follows, likes and comments, and federation with Mastodon and other
Fedisport servers all work; open sign-ups wait for a security and anti-abuse review.

## Try it

```sh
uv sync
uv run pytest                                   # unit tests
scripts/test.sh                                 # everything, on a throwaway PostGIS
uv run fedisport inspect path/to/activity.fit   # what Fedisport makes of a file
uv run uvicorn fedisport.web.app:app --reload   # then open /preview/activity
```

## How it fits together

- **Login** is plain OpenID Connect, so any provider can sign people in. Keycloak ships
  as a compose profile (`docker compose --profile keycloak up`) with a ready realm, and
  it's the one Fedisport can do more with: see below.
- **Federation:** workouts go out as a plain ActivityPub `Note` (headline, caption,
  PNG map with start and end trimmed), so Mastodon and friends can show them.
  Other Fedisport instances also get a link to the full detail, served only to
  followers who are allowed to see it. Raw tracks never federate.
- **Privacy zones** trim the start and end of every route before anything is rendered.

## Keycloak

Fedisport needs an OpenID Connect provider for sign-in, and nothing more. With
**Keycloak and its admin API** (`FEDISPORT_IDP_ADMIN=keycloak`) it can also:

- **make the account from an invite.** A member creates an invite link; their friend
  opens it, chooses their own handle (checked as they type) and gives an email, and
  Fedisport makes the Keycloak account with that handle as its sign-in name. Keycloak
  emails them a link to set a password; without email set up, the invite page shows
  them a one-time password instead. Revoking an unused invite removes the account.
- **offer "Change password"** in Settings, which opens Keycloak's own form and comes
  back, and a link to Keycloak's account page for two-factor, passkeys and sessions.

With any other provider, people are given accounts there by hand, and the invite is
a code they type in at their first sign-in (`fedisport invite` prints one).

Set up:

- **Run it in production mode on Postgres** (what `compose.yaml` does): `start`, not
  `start-dev`, with its data in a `keycloak` database on the same Postgres server.
  Set `KEYCLOAK_DB_PASSWORD` in `.env` before the first `docker compose up`, and the
  database is created with the server's data directory
  (`deploy/postgres-init/20-keycloak-db.sh`).
- **The realm** (`deploy/keycloak/fedisport-realm.json`) is imported on first start
  only; later edits to the file aren't re-applied. It turns on passkeys, password
  reset, sign-in by email, and brute-force protection, and uses the `fedisport` sign-in
  theme (`deploy/keycloak/themes/fedisport`). People can't rename themselves: **the
  Keycloak username is the Fedisport handle**, so nobody has two names.
- **One thing by hand**, because the realm file can't carry it: Realm settings → User
  profile → username, set the length to 3–30, and add a *pattern* validator
  `^[a-z0-9_]+$`.
- **The admin client:** a confidential client `fedisport-admin` with only *Service
  accounts* enabled (no sign-in flows). Give its service account the realm-management
  roles `manage-users`, `view-users`, `query-users` and `view-realm`, and put its
  secret in `FEDISPORT_IDP_ADMIN_CLIENT_SECRET`.
- **Email** (Realm settings → Email): without SMTP, "Forgot password" can't send
  anything, and invited friends get a one-time password on screen instead of a link.
- **The admin console** isn't on the public host: it lives at `KEYCLOAK_ADMIN_URL`
  (LAN only, or through an SSH tunnel).

**Moving an older install off `start-dev`:** its accounts are in an H2 file in the
`keycloak-data` volume. Stop Keycloak, export with
`docker compose run --rm --no-deps --entrypoint /opt/keycloak/bin/kc.sh keycloak export --dir /opt/keycloak/data/export --users realm_file`,
create the `keycloak` role and database, then import with the bootstrap admin unset
(the export already has it):
`docker compose run --rm --no-deps --entrypoint sh keycloak -c "unset KC_BOOTSTRAP_ADMIN_USERNAME KC_BOOTSTRAP_ADMIN_PASSWORD; exec /opt/keycloak/bin/kc.sh import --dir /opt/keycloak/data/export"`.
Users, passwords, passkeys and the realm's signing keys all come across, so nobody
is signed out.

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
     dumps of both databases (Fedisport's and Keycloak's), the uploaded files and `.env`;
   - a restore drill on the 1st of each month, into a throwaway Postgres, compared
     against the live instance (and Keycloak's dump restored and checked for users);
   - a disk check every 15 minutes, which alerts past 80%;
   - a weekly `docker builder prune`.

A failed backup or drill, and the disk alarm, post to `FEDISPORT_ALERT_WEBHOOK`
(Discord, Slack, ntfy, or Matrix through hookshot). Logs go to `~/.fedisport-ops.log`.

To restore onto a new machine: `restic restore latest --target /somewhere`, copy
`stage/env` back to `.env`, then `docker compose up -d db`. Load `stage/fedisport.dump`
with `pg_restore -d fedisport --clean --if-exists` and `stage/keycloak.dump` with
`pg_restore -d keycloak --clean --if-exists`, and copy `uploads/` into its volume.
(Snapshots from before the move off `start-dev` have `keycloak-data.tar` instead:
untar it into the `keycloak-data` volume.)

License: MIT (see LICENSE). The font (Inter, OFL) and map libraries (MapLibre, Protomaps, go-pmtiles; BSD) fetched by scripts/fetch_map_assets.py keep their own licences, and their licence files come along with them.
