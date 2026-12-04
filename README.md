# Fedisport

A federated home for your sport activities. Upload what your watch records, see your
year without a subscription, and share with friends anywhere on the fediverse,
while your GPS tracks and .fit files never leave your server.

**Status: early.** Fedisport works, and runs two small servers (fedisport.no and
fedisport.eu), but it's young: expect rough edges and changes between versions, keep
backups, and start your server with sign-ups by invitation or approval. Security
problems: see [SECURITY.md](SECURITY.md). Contributing: [CONTRIBUTING.md](CONTRIBUTING.md).
What changed: [CHANGELOG.md](CHANGELOG.md).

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

## A new instance

```sh
docker build -t fedisport:dev .   # (compose needs the .env this makes)
docker run --rm fedisport:dev fedisport new-env --domain run.example --name "Run Club" > .env
chmod 600 .env   # then fill in the email settings, and copy the key-encryption key somewhere safe
docker compose up -d   # Fedisport, Postgres, Keycloak; keycloak-setup creates the realm
docker compose exec web fedisport invite --note me   # the first account becomes admin
```

`new-env` writes every setting with fresh secrets; `.env.example` explains each one.

**On Kubernetes:** `deploy/` is a kustomize base, `examples/kubernetes/` an overlay to copy
(storage, ingress, network policies, backups as an optional component). See
[deploy/kubernetes/README.md](deploy/kubernetes/README.md) or
[docs.fedisport.org](https://docs.fedisport.org/admin/kubernetes/).
Point `run.example` and `auth.run.example` at your reverse proxy (TLS there), proxied to
`FEDISPORT_BIND_ADDR` ports 8000 and 8080.

## What a server needs

Measured on fedisport.no (a few people, ~1,500 activities, ~1,000 photos, maps on):

| | Minimum | Comfortable |
|---|---|---|
| Memory | 4 GB | 8 GB |
| CPU | 2 cores | 4 cores (imports and maps use them all) |
| Disk | 20 GB | 40 GB+, on SSD |

- **Memory, idle:** Keycloak ~550 MB, Postgres ~200–400 MB, web ~110 MB, worker ~80 MB.
  Parsing and imports start helper processes (each capped at 1.5 GB), so give the worker
  room during a big Strava import.
- **Disk:** the Docker images are ~2 GB. Activities are small in the database (~150
  activities per 10 MB, routes and charts included); originals and photos are the bulk
  (~2–3 GB for the numbers above). Street maps take what `FEDISPORT_MAP_MAX_GB` allows.
- **Keep headroom:** Postgres writes temporary files on the same disk for big queries,
  and a full disk takes the whole site down. Docker's build cache grows with every
  build: `docker builder prune` now and then if you build on the server, or use the
  published images.

## Upgrading

Read the [changelog](CHANGELOG.md) for the release, then:

```sh
git pull                      # or set the new image tag
docker compose up -d --build  # migrations run first (the migrate service), then the rest
```

The `migrate` service applies database migrations before web and worker start, and
`keycloak-setup` brings Keycloak in line; both run on every `up`. On Kubernetes the web
pod's init container migrates. Take a backup before a minor (0.x) upgrade.

## How it runs

- **web**: one Uvicorn process per container, asynchronous. It serves many requests at
  once: waiting on the database, other servers or the disk lets other requests go on.
  Uploads are read in chunks, so a 4 GB Strava archive doesn't hold anyone up. CPU-heavy
  work done during a request (a photo, a map picture) goes to a small process pool
  (`fedisport/cpu.py`, each job with a memory cap and a timeout); blocking file work
  to threads.
- **worker**: Procrastinate jobs: parsing uploads and imports, federation deliveries,
  maps, analysis, the nightly block-list sync. `--concurrency` jobs at once, with the same
  process pool for parsing, so long imports use every core given to it.
- **Scale by containers, not processes:** more `web` replicas behind the proxy for more
  visitors, more `worker` replicas (or concurrency) for heavy imports. Inside a
  container Python sees the host's cores, so set `FEDISPORT_CPU_WORKERS` to what the
  container may use.
- **Per process:** the inbox rate limits (so N web replicas allow N times as much) and
  short caches (domain blocks, logo, remote avatars; at most 30 s stale).
- **The reverse proxy** in front does TLS, and must allow large bodies (Strava archives,
  up to 4 GB: `client_max_body_size 4g` on nginx) and long timeouts for uploads. It
  should pass `X-Forwarded-For`/`-Proto`; set `FORWARDED_ALLOW_IPS` to its address.

## Joining

By invitation by default (members invite friends; Settings → Invites). An admin can
also let people join without one (Admin → Site → Who can join): **approval** (anyone can
ask with a few words; admins approve in Admin → People) or **open** (the account at once,
checked by its email link). Both need the bundled Keycloak with email. Against bots: a
hidden form field, 3 sign-ups an hour per address and 30 in all, and the email link;
accounts never set up are removed when their link expires. Start with approval.

## The Fedisport network

- **Update check:** once a day each server asks `api.joinfedisport.org` whether a newer
  Fedisport is out; Admin shows "Fedisport 0.2.0 is out" (and says when it has a
  security fix). Only the version is sent: no domain, nothing identifying, and the
  service keeps no record of who asked. `FEDISPORT_UPDATE_CHECK=false` turns it off.
- **Joining** is an admin's choice (Admin → Site → The Fedisport network): your server
  proves its domain, you confirm a contact email, and you hear about releases and security
  fixes by email. Optionally it's listed on joinfedisport.org, with what its public
  NodeInfo says (name, description, number of people, whether it takes sign-ups). Leaving
  is one button, or the link in any email from the network, and deletes what it kept.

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
- **The realm comes from the settings.** `fedisport setup-keycloak` signs in as
  Keycloak's bootstrap admin and creates or updates the `fedisport` realm from `.env` and
  the server's name (Admin → Site): passkeys, password reset, sign-in by email, no
  self-registration, the `fedisport` theme (`deploy/keycloak/themes/fedisport`), the
  sign-in client with its redirect URIs, the `fedisport-admin` service account with only
  `manage-users`, `view-users`, `query-users` and `view-realm`, and the username rules
  (3–30 characters, `a-z 0-9 _`: **the Keycloak username is the Fedisport handle**, and
  people can't rename themselves). On creation it also sets the password policy and
  brute-force protection; after that those are yours to tune in the console. The
  `keycloak-setup` service runs it on every `docker compose up`, so a changed setting
  or server name reaches Keycloak with the next deploy. `--check` only says what would
  change; nothing secret is printed.
- **Email:** set `KEYCLOAK_SMTP_HOST`, `_PORT`, `_SECURITY` (starttls, ssl or none),
  `_FROM`, `_USER` and `_PASSWORD`, and setup-keycloak configures it (the server's name
  is the sender's). Left empty, whatever is set in the console stays. Without email,
  "Forgot password" can't send anything, and invited friends get a one-time password on
  screen instead of a link.
- **The logo** from Admin → Site shows on Keycloak's pages too: Fedisport writes it into
  `brand/` in the uploads volume, which Keycloak's theme mounts.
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

## Licence

Fedisport is free software under the GNU Affero General Public License, version 3 or
later (see [LICENSE](LICENSE)). You may use, change and share it; if you run a changed
version for other people, you must offer them its source code too, under the same
licence. Point `FEDISPORT_SOURCE_URL` at where your changes are published: every page
links to it.

Fedisport comes with no warranty, and its authors accept no liability for its use (see
sections 15 and 16 of the licence).

## Credits

Fedisport is built on other people's free software and open data; the full list is in
[docs/credits.md](docs/credits.md). Map data © OpenStreetMap contributors (ODbL). The
fonts (Inter, Noto Sans; OFL) and map libraries (MapLibre, Protomaps, go-pmtiles; BSD)
fetched by scripts/fetch_map_assets.py keep their own licences, and their licence files
come along with them.
